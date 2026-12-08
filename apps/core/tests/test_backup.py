"""Encrypted backups (apps/core/backup.py, `manage.py backup`)."""
import hashlib
import io
import json
import os
import shutil
import socket
import sqlite3
import stat
import subprocess
import tarfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from moto import mock_aws

from apps.core import backup
from apps.core.backup import (BackupConfig, BackupError, backup_name, parse_backup_time, run_backup, select_prune,
                              validate_recipients)

NOW = datetime(2026, 12, 7, 3, 4, 5, tzinfo=timezone.utc)
RECIPIENT = "age1" + "q" * 58
PREFIX = "_backups/"
BUCKET = "ocr-files"


def mode(p):
    return stat.S_IMODE(os.lstat(p).st_mode)


def name_at(dt):
    return backup_name(dt)


# --- pure logic --------------------------------------------------------------------------------------------


def test_backup_name_format():
    assert backup_name(NOW) == "ocr-backup-20261207T030405Z.tar.age"
    # converted to UTC
    est = NOW.astimezone(timezone(timedelta(hours=-5)))
    assert backup_name(est) == "ocr-backup-20261207T030405Z.tar.age"
    assert parse_backup_time(PREFIX + backup_name(NOW), PREFIX) == NOW


@pytest.mark.parametrize("key", [
    "ocr-backup-20261207T030405Z.tar.age",              # outside the prefix
    "_backups/ocr-backup-20261207T030405Z.tar.age.bak",
    "_backups/ocr-backup-20261207T030405Z.tar",
    "_backups/ocr-backup-20261207T0304Z.tar.age",
    "_backups/sub/ocr-backup-20261207T030405Z.tar.age",
    "_backups/x-ocr-backup-20261207T030405Z.tar.age",
    "_backups/ocr-backup-20261399T030405Z.tar.age",     # regex-shaped but not a date
    "_backups/.ocr-backup-20261207T030405Z.tar.age.partial",
    "_backups/ocr-backup-20261207T030405Z.tar.age\n",
])
def test_parse_rejects_non_backup_keys(key):
    assert parse_backup_time(key, PREFIX) is None


def test_prefix_is_matched_literally():
    assert parse_backup_time("a.b/ocr-backup-20261207T030405Z.tar.age", "a.b/") == NOW
    assert parse_backup_time("axb/ocr-backup-20261207T030405Z.tar.age", "a.b/") is None


def test_prune_selection_keeps_recent_and_three_newest():
    backups = [PREFIX + name_at(NOW - timedelta(days=d)) for d in (0, 1, 13, 15, 20, 400)]
    strangers = ["w/abc/def/file.gcode", "_backups/notes.txt", "ocr-backup-20200101T000000Z.tar.age",
                 "_backups/ocr-backup-20200101T000000Z.tar.age.old", "_backups/ocr-backup-20201399T000000Z.tar.age"]
    doomed = select_prune(backups + strangers, PREFIX, NOW, keep_days=14)
    assert doomed == sorted(PREFIX + name_at(NOW - timedelta(days=d)) for d in (15, 20, 400))
    assert not set(doomed) & set(strangers)


def test_prune_keeps_three_newest_even_if_old():
    old = [PREFIX + name_at(NOW - timedelta(days=d)) for d in (100, 200, 300, 400)]
    assert select_prune(old, PREFIX, NOW, keep_days=14) == [PREFIX + name_at(NOW - timedelta(days=400))]
    assert select_prune(old[:3], PREFIX, NOW, keep_days=1) == []
    assert select_prune([], PREFIX, NOW, keep_days=1) == []


def test_prune_boundary_is_strictly_older():
    keys = [PREFIX + name_at(NOW - timedelta(days=d)) for d in (0, 1, 2, 14)]
    assert select_prune(keys, PREFIX, NOW, keep_days=14) == []  # exactly keep_days old stays


def test_validate_recipients():
    assert validate_recipients([RECIPIENT]) == [RECIPIENT]
    for bad in ([], None, ["age1short"], [RECIPIENT, "AGE1" + "q" * 58], [RECIPIENT + "q"], ["age1" + "Q" * 58],
                ["ssh-ed25519 AAAA"], [" " + RECIPIENT], [RECIPIENT + "\n"], ["-r" + "q" * 60]):
        with pytest.raises(BackupError):
            validate_recipients(bad)


def test_encrypt_argv_one_r_per_recipient():
    r2 = "age1" + "p" * 58
    assert backup.encrypt_argv([RECIPIENT, r2]) == ["age", "--encrypt", "-r", RECIPIENT, "-r", r2]


def test_pg_env_strips_inherited_pg_vars():
    env = backup.pg_env({"HOST": "db", "PORT": 5432, "USER": "u", "PASSWORD": "pw", "NAME": "n",
                         "OPTIONS": {"sslmode": "require"}}, base={"PATH": "/bin", "PGPASSFILE": "/x"})
    assert env == {"PATH": "/bin", "PGHOST": "db", "PGPORT": "5432", "PGUSER": "u", "PGPASSWORD": "pw",
                   "PGDATABASE": "n", "PGSSLMODE": "require"}


# --- fixtures ------------------------------------------------------------------------------------------------


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    d = tmp_path / "data"
    (d / "mqtt_keys").mkdir(parents=True)
    (d / "secret_key").write_bytes(b"k" * 50)
    (d / "blob_hmac.key").write_bytes(os.urandom(32))
    (d / "mqtt_keys" / "state.json").write_text('{"kid": "a"}')
    (d / "mqtt_keys" / ".state.json.1.ab.tmp").write_text("partial")
    blob = d / "blobs" / "w" / "ws" / "f"
    blob.mkdir(parents=True)
    (blob / "benchy test.gcode").write_bytes(b"G1 X0\n" * 1000)
    for p in [d, *d.rglob("*")]:
        os.chmod(p, 0o700 if p.is_dir() else 0o600)
    monkeypatch.chdir(d)  # AF_UNIX paths are length-limited; bind relative to the data dir
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind("agent.sock")
    (d / "backups").mkdir()  # nested backup dir: must not be archived
    (d / "backups" / "ocr-backup-20200101T000000Z.tar.age").write_bytes(b"old")
    yield d
    sock.close()


def sqlite_db(path):
    con = sqlite3.connect(path)
    con.execute("create table t (x text)")
    con.execute("insert into t values ('hello')")
    con.commit()
    con.close()
    return {"ENGINE": "django.db.backends.sqlite3", "NAME": path}


def config(data_dir, database, **kw):
    kw.setdefault("target", "local")
    kw.setdefault("local_dir", data_dir / "backups")
    return BackupConfig(recipients=kw.pop("recipients", [RECIPIENT]), database=database, data_dir=data_dir,
                        keep_days=kw.pop("keep_days", 14), app_version="test-1", **kw)


@pytest.fixture
def no_encrypt(monkeypatch):
    """Swap age for cat so the pipeline is exercised without the binary; the archive is then plain tar."""
    monkeypatch.setattr(backup, "encrypt_argv", lambda recipients: ["cat"])


def members(tar_bytes):
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as tar:
        return {m.name: (m, tar.extractfile(m).read() if m.isfile() else None) for m in tar.getmembers()}


EXPECTED_DATA = {"data/secret_key", "data/blob_hmac.key", "data/mqtt_keys/state.json",
                 "data/blobs/w/ws/f/benchy test.gcode"}


def check_archive(m, data_dir, db_name, engine):
    files = {n for n, (info, _) in m.items() if info.isfile() and n.startswith("data/")}
    assert files == EXPECTED_DATA  # no *.tmp, socket, nested backups, live sqlite db
    assert not any("backups" in n or n.endswith(".tmp") or n.endswith(".sock") for n in m)
    for name in EXPECTED_DATA:
        assert m[name][1] == (data_dir / name.removeprefix("data/")).read_bytes()
        assert m[name][0].mode == 0o600
    assert list(m)[0] == db_name and list(m)[-1] == "MANIFEST.json"
    manifest = json.loads(m["MANIFEST.json"][1])
    assert manifest["db"] == {"name": db_name, "sha256": hashlib.sha256(m[db_name][1]).hexdigest(),
                              "size": len(m[db_name][1])}
    assert manifest["db_engine"] == engine and manifest["file_count"] == len(EXPECTED_DATA)
    assert manifest["app_version"] == "test-1" and manifest["created_at"] == "2026-12-07T03:04:05Z"
    return manifest


# --- end to end with the real age ------------------------------------------------------------------------------


@pytest.mark.skipif(not (shutil.which("age") and shutil.which("age-keygen")), reason="age not installed")
def test_end_to_end_sqlite_local_with_age(tmp_path, data_dir):
    identity = tmp_path / "identity.txt"
    subprocess.run(["age-keygen", "-o", str(identity)], check=True, capture_output=True)
    public = next(line.split(": ", 1)[1] for line in identity.read_text().splitlines()
                  if line.startswith("# public key: "))
    live = data_dir / "hub.sqlite3"
    db = sqlite_db(live)
    cfg = config(data_dir, db, recipients=[public])

    result = run_backup(cfg, now=NOW)

    out = data_dir / "backups" / "ocr-backup-20261207T030405Z.tar.age"
    assert result.name == str(out) and result.size == out.stat().st_size > 0
    assert mode(out) == 0o600 and mode(data_dir / "backups") == 0o700
    raw = out.read_bytes()
    assert raw.startswith(b"age-encryption.org/v1") and b"G1 X0" not in raw
    # the old (6-year) backup is one of the 3 newest, so it survives
    assert result.pruned == [] and (data_dir / "backups" / "ocr-backup-20200101T000000Z.tar.age").exists()

    plain = subprocess.run(["age", "--decrypt", "-i", str(identity), str(out)], check=True,
                           capture_output=True).stdout
    m = members(plain)
    check_archive(m, data_dir, "db.sqlite3", "sqlite")
    restored = tmp_path / "restored.sqlite3"
    restored.write_bytes(m["db.sqlite3"][1])
    assert sqlite3.connect(restored).execute("select x from t").fetchall() == [("hello",)]

    dry = run_backup(cfg, dry_run=True, now=NOW + timedelta(seconds=1))
    assert dry.name == "ocr-backup-20261207T030406Z.tar.age" and dry.size > 0
    assert not (data_dir / "backups" / dry.name).exists()


@pytest.mark.skipif(not shutil.which("age"), reason="age not installed")
def test_age_failure_is_reported_and_leaves_no_file(tmp_path, data_dir, monkeypatch):
    monkeypatch.setattr(backup, "encrypt_argv", lambda r: ["age", "--encrypt", "-r", "age1notakey"])
    cfg = config(data_dir, sqlite_db(tmp_path / "db.sqlite3"))
    with pytest.raises(BackupError, match="age exited"):
        run_backup(cfg, now=NOW)
    assert sorted(p.name for p in (data_dir / "backups").iterdir()) == ["ocr-backup-20200101T000000Z.tar.age"]


# --- pipeline without age ----------------------------------------------------------------------------------------


def test_local_target_and_prune(tmp_path, data_dir, no_encrypt):
    bdir = data_dir / "backups"
    for d in (1, 20, 30, 40):
        (bdir / name_at(NOW - timedelta(days=d))).write_bytes(b"x")
    (bdir / "keep-me.txt").write_bytes(b"x")
    (bdir / "ocr-backup-20000101T000000Z.tar.age.bak").write_bytes(b"x")

    result = run_backup(config(data_dir, sqlite_db(tmp_path / "db.sqlite3")), now=NOW)

    # newest three: today's, 1 day, 20 days -> 30, 40 and the 2020 one go
    assert result.pruned == sorted([name_at(NOW - timedelta(days=30)), name_at(NOW - timedelta(days=40)),
                                    "ocr-backup-20200101T000000Z.tar.age"])
    assert sorted(p.name for p in bdir.iterdir()) == sorted(
        ["keep-me.txt", "ocr-backup-20000101T000000Z.tar.age.bak", backup_name(NOW),
         name_at(NOW - timedelta(days=1)), name_at(NOW - timedelta(days=20))])
    check_archive(members((bdir / backup_name(NOW)).read_bytes()), data_dir, "db.sqlite3", "sqlite")


def test_writer_failure_fails_backup_without_output(tmp_path, data_dir, no_encrypt, monkeypatch):
    def boom(*a, **k):
        raise OSError("disk on fire")
    monkeypatch.setattr(backup, "add_data_dir", boom)
    with pytest.raises(BackupError, match="disk on fire"):
        run_backup(config(data_dir, sqlite_db(tmp_path / "db.sqlite3")), now=NOW)
    assert sorted(p.name for p in (data_dir / "backups").iterdir()) == ["ocr-backup-20200101T000000Z.tar.age"]


def test_refuses_without_valid_recipients(tmp_path, data_dir):
    for recipients in ([], ["not-a-key"]):
        with pytest.raises(BackupError, match="BACKUP_AGE_RECIPIENTS"):
            run_backup(config(data_dir, sqlite_db(tmp_path / f"{len(recipients)}.sqlite3"), recipients=recipients))


def test_missing_sqlite_db_is_an_error(tmp_path, data_dir, no_encrypt):
    cfg = config(data_dir, {"ENGINE": "django.db.backends.sqlite3", "NAME": tmp_path / "nope.sqlite3"})
    with pytest.raises(BackupError, match="not found"):
        run_backup(cfg, now=NOW)
    assert not (tmp_path / "nope.sqlite3").exists()


# --- postgres: secrets via env only ------------------------------------------------------------------------------


PG = {"ENGINE": "django.db.backends.postgresql", "HOST": "pg.internal", "PORT": 5432, "USER": "hub",
      "PASSWORD": "s3cr3t-pw", "NAME": "hubdb", "OPTIONS": {}}


def test_pg_dump_gets_credentials_from_env_not_argv(data_dir, no_encrypt, monkeypatch):
    monkeypatch.setenv("PGPASSWORD", "inherited-should-not-leak")
    calls = []

    def fake_run(argv, env=None, **kw):
        calls.append((argv, env))
        dest = next(a.split("=", 1)[1] for a in argv if a.startswith("--file="))
        Path(dest).write_bytes(b"PGDMP fake dump")
        return subprocess.CompletedProcess(argv, 0, b"", b"")
    monkeypatch.setattr(backup.subprocess, "run", fake_run)

    result = run_backup(config(data_dir, PG), now=NOW)

    (argv, env), = calls
    assert argv[0] == "pg_dump"
    assert {"--format=custom", "--no-owner", "--no-privileges"} <= set(argv)
    assert not any("s3cr3t-pw" in a or "postgres" in a for a in argv)
    assert not {"pg.internal", "5432", "hub", "hubdb"} & set(argv)
    assert not any(a.split("=")[0] in {"-h", "-p", "-U", "-d", "--host", "--port", "--username", "--dbname"}
                   for a in argv)
    assert env["PGPASSWORD"] == "s3cr3t-pw"
    assert (env["PGHOST"], env["PGPORT"], env["PGUSER"], env["PGDATABASE"]) == ("pg.internal", "5432", "hub", "hubdb")
    m = members(Path(result.name).read_bytes())
    manifest = json.loads(m["MANIFEST.json"][1])
    assert m["db.dump"][1] == b"PGDMP fake dump" and manifest["db_engine"] == "postgresql"
    assert manifest["db"]["name"] == "db.dump"


def test_pg_dump_failure_is_one_line_without_password(data_dir, no_encrypt, monkeypatch):
    monkeypatch.setattr(backup.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(
        argv, 1, b"", b'pg_dump: error: connection to server at "pg.internal" failed:\nFATAL:  password '
                      b'authentication failed for user "hub"\n'))
    with pytest.raises(BackupError) as e:
        run_backup(config(data_dir, PG), now=NOW)
    msg = str(e.value)
    assert msg.startswith("pg_dump exited 1: ") and "\n" not in msg and "s3cr3t-pw" not in msg
    assert sorted(p.name for p in (data_dir / "backups").iterdir()) == ["ocr-backup-20200101T000000Z.tar.age"]


# --- S3 (moto) ---------------------------------------------------------------------------------------------------


S3 = {"endpoint": "", "bucket": BUCKET, "access_key": "test-access", "secret_key": "test-secret",
      "region": "us-east-1"}


def test_s3_upload_and_prune(tmp_path, data_dir, no_encrypt):
    with mock_aws():
        client = backup.s3_client(S3)
        client.create_bucket(Bucket=BUCKET)
        old = [PREFIX + name_at(NOW - timedelta(days=d)) for d in (2, 3, 30, 31)]
        strangers = ["w/ws/f/ocr-backup-20200101T000000Z.tar.age", "ocr-backup-20200101T000000Z.tar.age",
                     PREFIX + "ocr-backup-20200101T000000Z.tar.age.keep", PREFIX + "README"]
        for k in old + strangers:
            client.put_object(Bucket=BUCKET, Key=k, Body=b"x")

        result = run_backup(config(data_dir, sqlite_db(tmp_path / "db.sqlite3"), target="s3", s3=S3,
                                   s3_prefix=PREFIX), now=NOW)

        key = PREFIX + backup_name(NOW)
        assert result.name == key
        assert result.pruned == [PREFIX + name_at(NOW - timedelta(days=d)) for d in (31, 30)]
        left = {o["Key"] for o in client.list_objects_v2(Bucket=BUCKET)["Contents"]}
        assert left == {key, old[0], old[1], *strangers}
        body = client.get_object(Bucket=BUCKET, Key=key)["Body"].read()
        assert len(body) == result.size
        check_archive(members(body), data_dir, "db.sqlite3", "sqlite")


def test_s3_dry_run_uploads_and_prunes_nothing(tmp_path, data_dir, no_encrypt):
    with mock_aws():
        client = backup.s3_client(S3)
        client.create_bucket(Bucket=BUCKET)
        ancient = [PREFIX + name_at(NOW - timedelta(days=d)) for d in (100, 101, 102, 103)]
        for k in ancient:
            client.put_object(Bucket=BUCKET, Key=k, Body=b"x")
        result = run_backup(config(data_dir, sqlite_db(tmp_path / "db.sqlite3"), target="s3", s3=S3,
                                   s3_prefix=PREFIX), dry_run=True, now=NOW)
        assert result.size > 0 and result.pruned == []
        assert {o["Key"] for o in client.list_objects_v2(Bucket=BUCKET)["Contents"]} == set(ancient)


# --- management command --------------------------------------------------------------------------------------------


def test_command_summary_line(monkeypatch):
    seen = {}

    def fake(cfg, dry_run=False):
        seen.update(keep_days=cfg.keep_days, dry_run=dry_run)
        return backup.BackupResult(PREFIX + backup_name(NOW), 3 * 1024 * 1024, 2.25, ["a", "b"])
    monkeypatch.setattr("apps.core.management.commands.backup.run_backup", fake)
    out = io.StringIO()
    call_command("backup", "--keep-days", "7", stdout=out)
    assert out.getvalue() == f"backup ok: {PREFIX}{backup_name(NOW)} 3.0 MiB (3145728 bytes) in 2.2s, pruned 2\n"
    assert seen == {"keep_days": 7, "dry_run": False}


def test_command_errors_are_one_line(monkeypatch):
    def fail(cfg, dry_run=False):
        raise RuntimeError("boom\nsecond line")
    monkeypatch.setattr("apps.core.management.commands.backup.run_backup", fail)
    with pytest.raises(CommandError) as e:
        call_command("backup", "--dry-run")
    assert str(e.value) == "backup failed: RuntimeError: boom second line"


def test_command_refuses_without_recipients(settings):
    settings.BACKUP_AGE_RECIPIENTS = []
    with pytest.raises(CommandError, match="BACKUP_AGE_RECIPIENTS is empty"):
        call_command("backup", "--dry-run")
