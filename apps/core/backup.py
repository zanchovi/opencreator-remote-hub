"""Encrypted backups: one age-encrypted tar of the database dump and DATA_DIR (`manage.py backup`).

Archive (before encryption), in this order:
  db.dump | db.sqlite3   pg_dump --format=custom --no-owner --no-privileges, or sqlite3 Connection.backup
  data/...               DATA_DIR minus *.tmp, sockets/FIFOs/devices, a nested backup dir and the live SQLite files
  MANIFEST.json          created_at, app_version, db_engine, file_count, db sha256 (written last: it needs both)

The pipeline is tar (writer thread) -> `age --encrypt -r ...` -> upload/local file/discard, so the archive is never
held in memory. A tar header needs the member size up front, so the database dump alone is spooled to a private
temp dir (0700, under the system temp dir, i.e. /tmp in the image) and removed in `finally`.
Only public keys (age recipients) ever reach the server; decryption needs the offline identity.
"""
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

NAME_PREFIX = "ocr-backup-"
NAME_SUFFIX = ".tar.age"
TIME_FORMAT = "%Y%m%dT%H%M%SZ"
KEEP_NEWEST = 3
RECIPIENT_RE = re.compile(r"^age1[0-9a-z]{58}$")
_CHUNK = 1024 * 1024
_ERR_MAX = 300  # chars of a tool's stderr carried into the single error line


class BackupError(Exception):
    """A backup failed; the message is one line, safe to print (never contains credentials)."""


# --- names, recipients, prune selection ---------------------------------------------------------------------


def backup_name(now: datetime) -> str:
    """ocr-backup-<UTC %Y%m%dT%H%M%SZ>.tar.age"""
    return f"{NAME_PREFIX}{now.astimezone(timezone.utc).strftime(TIME_FORMAT)}{NAME_SUFFIX}"


def name_regex(prefix: str = "") -> re.Pattern:
    return re.compile("^" + re.escape(prefix) + r"ocr-backup-(\d{8}T\d{6}Z)\.tar\.age$")


def parse_backup_time(key: str, prefix: str = "") -> datetime | None:
    """The UTC timestamp in a backup key/name, or None unless the key fully matches the backup pattern."""
    m = name_regex(prefix).fullmatch(key)  # fullmatch: "$" alone would accept a trailing newline
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), TIME_FORMAT).replace(tzinfo=timezone.utc)
    except ValueError:  # matches the regex but is not a real date (e.g. month 13): not ours, leave it alone
        return None


def select_prune(keys, prefix: str, now: datetime, keep_days: int, keep_newest: int = KEEP_NEWEST) -> list[str]:
    """Keys to delete: backup-pattern keys whose name timestamp is older than keep_days, never one of the
    keep_newest newest backups. Keys that don't match the pattern are never selected."""
    dated = sorted(((t, k) for k in set(keys) if (t := parse_backup_time(k, prefix)) is not None), reverse=True)
    cutoff = now - timedelta(days=keep_days)
    return sorted(k for t, k in dated[keep_newest:] if t < cutoff)


def validate_recipients(recipients) -> list[str]:
    recipients = list(recipients or [])
    if not recipients:
        raise BackupError("BACKUP_AGE_RECIPIENTS is empty; refusing to write an unencrypted or unreadable backup")
    for i, r in enumerate(recipients):
        if not isinstance(r, str) or not RECIPIENT_RE.fullmatch(r):
            raise BackupError(f"BACKUP_AGE_RECIPIENTS entry {i + 1} is not an age X25519 public key (age1...)")
    return recipients


def encrypt_argv(recipients) -> list[str]:
    argv = ["age", "--encrypt"]
    for r in recipients:
        argv += ["-r", r]
    return argv


def build_manifest(created_at: datetime, app_version: str, db_engine: str, file_count: int, db_name: str,
                   db_sha256: str, db_size: int) -> dict:
    return {
        "format": 1,
        "created_at": created_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "app_version": app_version,
        "db_engine": db_engine,
        "file_count": file_count,
        "db": {"name": db_name, "sha256": db_sha256, "size": db_size},
    }


# --- configuration ------------------------------------------------------------------------------------------


@dataclass
class BackupConfig:
    recipients: list
    target: str                    # "s3" | "local"
    database: dict                 # a Django DATABASES entry
    data_dir: Path
    keep_days: int
    app_version: str = "dev"
    s3_prefix: str = "_backups/"
    local_dir: Path | None = None
    s3: dict = field(default_factory=dict)  # endpoint, bucket, access_key, secret_key, region

    @classmethod
    def from_settings(cls, keep_days=None):
        from django.conf import settings

        return cls(
            recipients=settings.BACKUP_AGE_RECIPIENTS,
            target=settings.BACKUP_TARGET,
            database=settings.DATABASES["default"],
            data_dir=Path(settings.DATA_DIR),
            keep_days=settings.BACKUP_KEEP_DAYS if keep_days is None else keep_days,
            app_version=settings.APP_VERSION,
            s3_prefix=settings.BACKUP_S3_PREFIX,
            local_dir=Path(settings.BACKUP_LOCAL_DIR),
            s3={"endpoint": settings.S3_ENDPOINT, "bucket": settings.S3_BUCKET, "access_key": settings.S3_ACCESS_KEY,
                "secret_key": settings.S3_SECRET_KEY, "region": settings.S3_REGION},
        )

    def check(self):
        validate_recipients(self.recipients)
        if self.target not in {"s3", "local"}:
            raise BackupError("BACKUP_TARGET must be s3 or local")
        if isinstance(self.keep_days, bool) or not isinstance(self.keep_days, int) or self.keep_days < 1:
            raise BackupError("keep-days must be a positive integer")
        if self.target == "s3" and not self.s3.get("bucket"):
            raise BackupError("BACKUP_TARGET=s3 but S3_BUCKET is not set")
        if self.target == "local" and not self.local_dir:
            raise BackupError("BACKUP_TARGET=local but BACKUP_LOCAL_DIR is not set")
        if not Path(self.data_dir).is_dir():
            raise BackupError(f"DATA_DIR {self.data_dir} is not a directory")
        db_engine(self.database)


@dataclass
class BackupResult:
    name: str       # object key (s3), file path (local) or bare name (dry run)
    size: int       # encrypted bytes
    duration_s: float
    pruned: list


# --- database dump ------------------------------------------------------------------------------------------


def db_engine(db: dict) -> str:
    engine = db.get("ENGINE", "")
    if "postgresql" in engine or "postgis" in engine:
        return "postgresql"
    if "sqlite3" in engine:
        return "sqlite"
    raise BackupError(f"unsupported database engine {engine!r}")


def pg_env(db: dict, base=None) -> dict:
    """Environment for pg_dump: connection settings (password included) go here, never on the command line."""
    env = {k: v for k, v in (os.environ if base is None else base).items() if not k.startswith("PG")}
    for var, key in (("PGHOST", "HOST"), ("PGPORT", "PORT"), ("PGUSER", "USER"), ("PGPASSWORD", "PASSWORD"),
                     ("PGDATABASE", "NAME")):
        if db.get(key) not in (None, ""):
            env[var] = str(db[key])
    sslmode = (db.get("OPTIONS") or {}).get("sslmode")
    if sslmode:
        env["PGSSLMODE"] = str(sslmode)
    return env


def _tool_error(what: str, stderr: bytes | str | None) -> str:
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", "replace")
    detail = " ".join((stderr or "").split())[:_ERR_MAX]
    return f"{what}: {detail}" if detail else what


def dump_postgres(db: dict, dest: Path) -> None:
    argv = ["pg_dump", "--format=custom", "--no-owner", "--no-privileges", "--no-password", f"--file={dest}"]
    try:
        proc = subprocess.run(argv, env=pg_env(db), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.PIPE)
    except FileNotFoundError:
        raise BackupError("pg_dump not found on PATH") from None
    if proc.returncode != 0:
        raise BackupError(_tool_error(f"pg_dump exited {proc.returncode}", proc.stderr))
    if not dest.is_file() or dest.stat().st_size == 0:
        raise BackupError("pg_dump produced no output")


def dump_sqlite(db: dict, dest: Path) -> None:
    src_path = Path(str(db.get("NAME", "")))
    if not src_path.is_file():  # sqlite3.connect would silently create an empty database
        raise BackupError(f"SQLite database {src_path} not found")
    try:
        src = sqlite3.connect(f"{src_path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            dst = sqlite3.connect(dest)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
    except sqlite3.Error as e:
        raise BackupError(f"SQLite backup failed: {e}") from None


def dump_database(db: dict, workdir: Path) -> tuple[Path, str]:
    """Dump into workdir; returns (path, archive name)."""
    if db_engine(db) == "postgresql":
        path = workdir / "db.dump"
        dump_postgres(db, path)
    else:
        path = workdir / "db.sqlite3"
        dump_sqlite(db, path)
    os.chmod(path, 0o600)
    return path, path.name


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(_CHUNK):
            h.update(chunk)
    return h.hexdigest()


# --- tar ------------------------------------------------------------------------------------------------------


def _excluded_paths(cfg: BackupConfig, workdir: Path) -> set[str]:
    """Real paths never archived under data/: the backup dir and our workdir if nested, and the live SQLite files
    (captured consistently as db.sqlite3; a raw copy of a database in use can be torn)."""
    out = {os.path.realpath(workdir)}
    if cfg.local_dir:
        out.add(os.path.realpath(cfg.local_dir))
    if db_engine(cfg.database) == "sqlite":
        live = os.path.realpath(str(cfg.database.get("NAME", "")))
        out |= {live, live + "-wal", live + "-shm", live + "-journal"}
    return out


def add_data_dir(tar: tarfile.TarFile, data_dir: Path, excluded: set[str]) -> int:
    """Add data_dir as data/... (no symlinks followed); returns the number of regular files added."""
    root = os.path.realpath(data_dir)
    count = 0
    tar.add(root, arcname="data", recursive=False)
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        rel = os.path.relpath(dirpath, root)
        arc_dir = "data" if rel == "." else f"data/{rel}"
        keep = []
        for d in sorted(dirnames):
            full = os.path.join(dirpath, d)
            if full in excluded or d.endswith(".tmp"):
                continue
            tar.add(full, arcname=f"{arc_dir}/{d}", recursive=False)
            if not os.path.islink(full):  # os.walk lists symlinks to dirs as dirs: store the link, don't descend
                keep.append(d)
        dirnames[:] = keep
        for name in sorted(filenames):
            full = os.path.join(dirpath, name)
            if full in excluded or name.endswith(".tmp"):
                continue
            try:
                st = os.lstat(full)
            except FileNotFoundError:
                continue  # removed since the listing (e.g. a blob deleted meanwhile)
            if stat.S_ISLNK(st.st_mode):
                tar.add(full, arcname=f"{arc_dir}/{name}", recursive=False)
            elif stat.S_ISREG(st.st_mode):
                try:
                    fd = os.open(full, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                except FileNotFoundError:
                    continue
                with os.fdopen(fd, "rb") as f:
                    if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                        continue  # replaced by something else since lstat
                    info = tar.gettarinfo(arcname=f"{arc_dir}/{name}", fileobj=f)
                    tar.addfile(info, f)
                count += 1
            # sockets, FIFOs and device nodes are skipped
    return count


def write_archive(out, cfg: BackupConfig, db_path: Path, db_name: str, created_at: datetime, workdir: Path) -> dict:
    """Stream the tar into the binary file object `out`; returns the manifest."""
    with tarfile.open(fileobj=out, mode="w|", format=tarfile.PAX_FORMAT) as tar:
        tar.add(db_path, arcname=db_name, recursive=False)
        file_count = add_data_dir(tar, cfg.data_dir, _excluded_paths(cfg, workdir))
        manifest = build_manifest(created_at, cfg.app_version, db_engine(cfg.database), file_count, db_name,
                                  _sha256(db_path), db_path.stat().st_size)
        body = json.dumps(manifest, indent=2, sort_keys=True).encode() + b"\n"
        info = tarfile.TarInfo("MANIFEST.json")
        info.size, info.mode, info.mtime = len(body), 0o600, int(created_at.timestamp())
        tar.addfile(info, io.BytesIO(body))
    return manifest


# --- encryption pipeline --------------------------------------------------------------------------------------


class EncryptedStream:
    """Readable, non-seekable stream of the encrypted archive (tar -> age).

    read() raises BackupError at end of stream if the tar writer or age failed, so a consumer (an S3 upload, a
    local file) never completes on a truncated archive. close() tears everything down; always call it."""

    def __init__(self, argv: list[str], write_tar):
        self.size = 0
        self._done = False
        self._writer_error = None
        try:
            self._proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except FileNotFoundError:
            raise BackupError(f"{argv[0]} not found on PATH") from None
        self._thread = threading.Thread(target=self._write, args=(write_tar,), name="backup-tar", daemon=True)
        self._thread.start()

    def _write(self, write_tar):
        try:
            write_tar(self._proc.stdin)
        except BaseException as e:  # noqa: BLE001 - reported from the reading side
            self._writer_error = e
        finally:
            try:
                self._proc.stdin.close()
            except OSError as e:
                self._writer_error = self._writer_error or e

    def readable(self):
        return True

    def seekable(self):
        return False

    def read(self, n=-1):
        if self._done:
            return b""
        data = self._proc.stdout.read() if n is None or n < 0 else self._proc.stdout.read(n)
        self.size += len(data)
        if n is None or n < 0 or len(data) < n:  # a blocking BufferedReader returns short only at EOF
            self._finish()
        return data

    def _finish(self):
        self._done = True
        self._thread.join()
        rc = self._proc.wait()
        stderr = self._proc.stderr.read()
        if rc != 0:
            raise BackupError(_tool_error(f"age exited {rc}", stderr))
        if self._writer_error is not None:
            e = self._writer_error
            raise BackupError(e.args[0] if isinstance(e, BackupError) else f"writing archive failed: {e!r}")

    def drain(self, sink=None) -> int:
        """Read to the end (writing to sink if given); returns the encrypted size."""
        while chunk := self.read(_CHUNK):
            if sink is not None:
                sink.write(chunk)
        return self.size

    def close(self):
        if self._proc.poll() is None:
            self._proc.kill()
        self._proc.wait()
        self._thread.join()
        for f in (self._proc.stdout, self._proc.stderr):
            f.close()


# --- targets --------------------------------------------------------------------------------------------------


def s3_client(s3: dict):
    """Same client shape as apps.files.storage.S3Storage: internal endpoint, SigV4, path-style addressing."""
    import boto3
    from botocore.config import Config

    return boto3.client(
        "s3",
        endpoint_url=s3.get("endpoint") or None,
        region_name=s3.get("region") or None,
        aws_access_key_id=s3.get("access_key") or None,
        aws_secret_access_key=s3.get("secret_key") or None,
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
    )


def upload_s3(client, bucket: str, key: str, stream: EncryptedStream) -> None:
    from boto3.s3.transfer import TransferConfig

    # Non-seekable source: s3transfer buffers at most ~max_concurrency chunks in memory, no temp file.
    config = TransferConfig(multipart_threshold=16 * 1024 * 1024, multipart_chunksize=16 * 1024 * 1024,
                            max_concurrency=2)
    # The stream raises on its final read if tar or age failed, i.e. before the single PUT is sent or the
    # multipart upload completed (s3transfer then aborts it), so a failed backup never leaves an object behind.
    client.upload_fileobj(stream, bucket, key, Config=config)


def prune_s3(client, bucket: str, prefix: str, now: datetime, keep_days: int) -> list[str]:
    keys = []
    for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        keys += [o["Key"] for o in page.get("Contents", [])]
    doomed = select_prune(keys, prefix, now, keep_days)
    for key in doomed:
        client.delete_object(Bucket=bucket, Key=key)
    return doomed


def write_local(local_dir: Path, name: str, stream: EncryptedStream) -> Path:
    local_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(local_dir, 0o700)
    final = local_dir / name
    partial = local_dir / f".{name}.partial"  # never matches the backup pattern, so prune can't see it
    fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            os.fchmod(f.fileno(), 0o600)
            stream.drain(f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(partial, final)
    except BaseException:
        try:
            os.unlink(partial)
        except FileNotFoundError:
            pass
        raise
    return final


def prune_local(local_dir: Path, now: datetime, keep_days: int) -> list[str]:
    names = [e.name for e in os.scandir(local_dir) if e.is_file(follow_symlinks=False)]
    doomed = select_prune(names, "", now, keep_days)
    for name in doomed:
        os.unlink(local_dir / name)
    return doomed


# --- orchestration ------------------------------------------------------------------------------------------


def run_backup(cfg: BackupConfig, dry_run: bool = False, now: datetime | None = None) -> BackupResult:
    cfg.check()
    started = time.monotonic()
    now = now or datetime.now(timezone.utc)
    name = backup_name(now)
    workdir = Path(tempfile.mkdtemp(prefix="ocr-backup-"))  # 0700; /tmp in the image
    stream = None
    try:
        db_path, db_name = dump_database(cfg.database, workdir)
        stream = EncryptedStream(encrypt_argv(cfg.recipients),
                                 lambda out: write_archive(out, cfg, db_path, db_name, now, workdir))
        if dry_run:
            stream.drain()
            return BackupResult(name, stream.size, time.monotonic() - started, [])
        if cfg.target == "s3":
            client = s3_client(cfg.s3)
            where = cfg.s3_prefix + name
            upload_s3(client, cfg.s3["bucket"], where, stream)
            prune = lambda: prune_s3(client, cfg.s3["bucket"], cfg.s3_prefix, now, cfg.keep_days)  # noqa: E731
        else:
            where = str(write_local(Path(cfg.local_dir), name, stream))
            prune = lambda: prune_local(Path(cfg.local_dir), now, cfg.keep_days)  # noqa: E731
        size, duration = stream.size, time.monotonic() - started
        try:
            pruned = prune()
        except Exception as e:
            raise BackupError(f"backup {where} ({size} bytes) written, but pruning old backups failed: {e}") from e
        return BackupResult(where, size, duration, pruned)
    finally:
        if stream is not None:
            stream.close()
        shutil.rmtree(workdir, ignore_errors=True)
