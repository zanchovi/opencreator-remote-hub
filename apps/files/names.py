"""The agent's filename rule (PROTOCOL.md 5.2 step 2), applied by the hub too (6.2 Files and storage)."""
import os
import re

ALLOWED_EXT = (".gcode", ".gco", ".g", ".3mf")
MAX_FILENAME_LEN = 120
_NAME_OK = re.compile(r"[A-Za-z0-9._ -]+")


def sanitize_filename(name: str) -> str:
    """Basename only, [A-Za-z0-9._ -], one of ALLOWED_EXT (case-insensitive), 1..120 chars, not starting with
    '.' or ' '. Raises ValueError."""
    if not isinstance(name, str):
        raise ValueError("filename must be a string")
    base = os.path.basename(name.replace("\\", "/")).rstrip(" ")
    if not base or len(base) > MAX_FILENAME_LEN:
        raise ValueError("bad filename length")
    if base[0] in ". ":
        raise ValueError("filename must not start with '.' or space")
    if not _NAME_OK.fullmatch(base):
        raise ValueError("filename has disallowed characters")
    if not base.lower().endswith(ALLOWED_EXT):
        raise ValueError("file type not allowed")
    return base
