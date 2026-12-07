"""IDs and small secret helpers shared by every app."""
import hashlib
import secrets

from ulid import ULID


def new_id() -> str:
    """Lowercase 26-char ULID (sortable; used as primary key for users, workspaces, devices, files, jobs)."""
    return str(ULID()).lower()


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def random_token(nbytes: int = 32) -> str:
    """URL-safe random secret (43 chars for 32 bytes). Store only sha256_hex() of it."""
    return secrets.token_urlsafe(nbytes)


CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


def new_code(length: int = 8) -> str:
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(length))


def normalize_code(code: str) -> str:
    """Upper-case, drop dashes/spaces. Pairing codes and site invite short codes."""
    return "".join(ch for ch in str(code).upper() if ch not in "- ")


def format_code(code: str) -> str:
    return f"{code[:4]}-{code[4:]}"
