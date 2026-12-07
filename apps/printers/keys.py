"""ES256 signing keys for MQTT JWTs in DATA_DIR/keys/mqtt (PROTOCOL.md 1.1). Ported from the FastAPI hub,
mqtt purpose only.

Layout: DATA_DIR/keys/mqtt/<kid>.pem (0600), plus state.json (0600), dirs 0700:
  {"active": "<kid>", "keys": {"<kid>": {"created_at": int, "activate_after": int, "retired_at": int|null}}}
A key is published (JWKS) from creation; it is used for signing only once now >= activate_after
(created_at + 600 s for rotations; immediately for the very first key). Retired keys stay published for
max TTL + 600 s after retired_at, then are deleted. state.json changes are serialized across processes
(web workers, the MQTT worker, `manage.py rotate_mqtt_keys`) with flock on .lock."""
import base64
import contextlib
import copy
import fcntl
import json
import os
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

ROTATION_DELAY_S = 600      # > the broker's JWKS refresh interval (300 s) before a new key signs
RETIRE_GRACE_S = 600        # retired keys stay published for max TTL + this


@dataclass(frozen=True)
class SigningKey:
    kid: str
    private_pem: bytes


@dataclass(frozen=True)
class _Loaded:
    sig: tuple                      # (inode, mtime_ns, size) of state.json when read
    state: dict
    pems: dict[str, bytes]
    public: dict[str, object]       # kid -> EllipticCurvePublicKey


def _b64url_uint(n: int) -> str:
    return base64.urlsafe_b64encode(n.to_bytes(32, "big")).rstrip(b"=").decode()


def _mkdir_private(path: str) -> None:
    os.makedirs(path, mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)


def _write_private(path: str, data: bytes, *, exclusive: bool) -> None:
    flags = os.O_WRONLY | os.O_CREAT | (os.O_EXCL if exclusive else os.O_TRUNC)
    fd = os.open(path, flags, 0o600)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)


class KeyStore:
    def __init__(self, data_dir, max_ttl_s: int, clock: Callable[[], float] = time.time):
        self.data_dir = str(data_dir)
        self.max_ttl_s = max_ttl_s
        self.clock = clock
        self.root = os.path.join(self.data_dir, "keys")
        self.dir = os.path.join(self.root, "mqtt")
        self._lock = threading.RLock()
        self._cache: _Loaded | None = None
        self._parsed: dict[str, tuple[bytes, object]] = {}   # kid -> (pem, public key)

    # --- paths, locking, persistence -------------------------------------------------------------

    @property
    def _state_path(self) -> str:
        return os.path.join(self.dir, "state.json")

    @contextlib.contextmanager
    def _file_lock(self):
        """Cross-process lock around read-modify-write of state.json."""
        fd = os.open(os.path.join(self.dir, ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _read_state(self) -> dict:
        with open(self._state_path, "rb") as f:
            return json.load(f)

    def _write_state(self, state: dict) -> None:
        """Atomic: write a 0600 temp file in the same dir, fsync, rename over state.json."""
        tmp = os.path.join(self.dir, f".state.json.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        try:
            _write_private(tmp, json.dumps(state, sort_keys=True).encode(), exclusive=True)
            os.replace(tmp, self._state_path)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)
            raise
        # Our own write must never be masked by a (reused inode, same mtime, same size) stat signature.
        self._cache = None
        dfd = os.open(self.dir, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)

    def _new_key(self) -> str:
        """Generate a P-256 key and write <kid>.pem (0600). Returns the kid."""
        kid = secrets.token_hex(8)
        pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        _write_private(os.path.join(self.dir, f"{kid}.pem"), pem, exclusive=True)
        return kid

    def _unlink_pems(self, kids) -> None:
        for kid in kids:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(os.path.join(self.dir, f"{kid}.pem"))

    # --- state machine ---------------------------------------------------------------------------

    def _maintain(self, state: dict, now: int) -> list[str]:
        """Activate the newest due key (retiring the keys it supersedes) and drop expired retired keys.
        Mutates state; returns the pruned kids."""
        keys = state["keys"]
        due = [k for k, m in keys.items() if m["retired_at"] is None and m["activate_after"] <= now]
        if due:
            newest = max(due, key=lambda k: (keys[k]["activate_after"], keys[k]["created_at"], k))
            if newest != state["active"]:
                for k in due:
                    if k != newest:
                        keys[k]["retired_at"] = now
                state["active"] = newest
        pruned = [k for k, m in keys.items()
                  if k != state["active"] and m["retired_at"] is not None
                  and now >= m["retired_at"] + self.max_ttl_s + RETIRE_GRACE_S]
        for k in pruned:
            del keys[k]
        return pruned

    def _load(self) -> _Loaded:
        """state.json + PEMs, cached until state.json changes on disk (e.g. a rotate from the CLI)."""
        try:
            st = os.stat(self._state_path)
        except FileNotFoundError:
            raise RuntimeError(f"MQTT signing keys missing ({self._state_path}); KeyStore.ensure() was not run") from None
        sig = (st.st_ino, st.st_mtime_ns, st.st_size)
        cached = self._cache
        if cached is not None and cached.sig == sig:
            return cached
        state = self._read_state()
        pems: dict[str, bytes] = {}
        public: dict[str, object] = {}
        for kid in state["keys"]:
            if kid not in self._parsed:       # a kid's PEM never changes once written
                with open(os.path.join(self.dir, f"{kid}.pem"), "rb") as f:
                    pem = f.read()
                priv = serialization.load_pem_private_key(pem, password=None)
                if not isinstance(priv, ec.EllipticCurvePrivateKey) or not isinstance(priv.curve, ec.SECP256R1):
                    raise RuntimeError(f"MQTT signing key {kid} is not a P-256 key")
                self._parsed[kid] = (pem, priv.public_key())
            pems[kid], public[kid] = self._parsed[kid]
        for kid in [k for k in self._parsed if k not in state["keys"]]:
            del self._parsed[kid]
        if state["active"] not in pems:
            raise RuntimeError(f"active MQTT signing key {state['active']} is missing")
        loaded = _Loaded(sig, state, pems, public)
        self._cache = loaded
        return loaded

    def _current(self) -> _Loaded:
        with self._lock:
            loaded = self._load()
            now = int(self.clock())
            probe = copy.deepcopy(loaded.state)
            if self._maintain(probe, now) or probe != loaded.state:
                with self._file_lock():
                    state = self._read_state()     # fresh: another process may have written
                    pruned = self._maintain(state, now)
                    self._write_state(state)
                    self._unlink_pems(pruned)
                loaded = self._load()
            return loaded

    # --- public API ------------------------------------------------------------------------------

    def ensure(self) -> None:
        """Create the dirs (0700) and a first key if missing."""
        with self._lock:
            if not os.path.isdir(self.data_dir):
                _mkdir_private(self.data_dir)
            _mkdir_private(self.root)
            _mkdir_private(self.dir)
            with self._file_lock():
                if os.path.exists(self._state_path):
                    return
                now = int(self.clock())
                kid = self._new_key()
                self._write_state({
                    "active": kid,
                    "keys": {kid: {"created_at": now, "activate_after": now, "retired_at": None}},
                })

    def signing_key(self) -> SigningKey:
        """The key to sign with now (switches to a pending key once its activate_after has passed)."""
        loaded = self._current()
        kid = loaded.state["active"]
        return SigningKey(kid, loaded.pems[kid])

    def public_keys(self) -> dict[str, object]:
        """{kid: cryptography public key} of every published key (for verification)."""
        return dict(self._current().public)

    def jwks(self) -> dict:
        """{"keys": [JWK...]}. Each JWK: kty EC, crv P-256, x, y, kid, alg ES256, use sig."""
        out = []
        for kid, pub in sorted(self.public_keys().items()):
            nums = pub.public_numbers()
            out.append({"kty": "EC", "crv": "P-256", "x": _b64url_uint(nums.x), "y": _b64url_uint(nums.y),
                        "kid": kid, "alg": "ES256", "use": "sig"})
        return {"keys": out}

    def rotate(self) -> tuple[str, int]:
        """Create a new key that becomes active after ROTATION_DELAY_S; the old one is retired then.
        Returns (new kid, activate_after)."""
        self.ensure()
        with self._lock, self._file_lock():
            state = self._read_state()
            now = int(self.clock())
            pruned = self._maintain(state, now)
            kid = self._new_key()
            activate_after = now + ROTATION_DELAY_S
            state["keys"][kid] = {"created_at": now, "activate_after": activate_after, "retired_at": None}
            self._write_state(state)
            self._unlink_pems(pruned)
            return kid, activate_after


_stores: dict[tuple[str, int], KeyStore] = {}
_stores_lock = threading.Lock()


def max_ttl_s() -> int:
    from django.conf import settings

    return max(settings.USER_MQTT_TTL_S, settings.DEVICE_MQTT_TTL_S, settings.HUB_MQTT_TTL_S)


def get_keystore() -> KeyStore:
    """The process-wide KeyStore for settings.DATA_DIR; generates the first key on first use."""
    from django.conf import settings

    key = (str(settings.DATA_DIR), max_ttl_s())
    with _stores_lock:
        store = _stores.get(key)
        if store is None:
            store = KeyStore(key[0], key[1])
            store.ensure()
            _stores[key] = store
        return store
