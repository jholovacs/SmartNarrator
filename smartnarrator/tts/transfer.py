"""How audio moves between SmartNarrator and a TTS server (same box or across the LAN)."""

from __future__ import annotations

import base64
import ipaddress
from pathlib import Path
from urllib.parse import urlparse

_LOCAL_NAMES = {"localhost", "localhost.localdomain", ""}


def is_local_endpoint(endpoint: str | None) -> bool:
    """True when the server runs on this machine, so it can read our file paths."""
    host = (urlparse(endpoint or "").hostname or "").casefold()
    if host in _LOCAL_NAMES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def use_upload(endpoint: str | None, mode: str) -> bool:
    """`upload` sends/receives WAV bytes; `path` relies on a shared filesystem."""
    if mode == "upload":
        return True
    if mode == "path":
        return False
    return not is_local_endpoint(endpoint)


def encode_file(path: str | Path) -> str:
    return base64.b64encode(Path(path).read_bytes()).decode("ascii")


def decode_to_file(data: str, dest: str | Path) -> Path:
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(base64.b64decode(data.encode("ascii"), validate=True))
    return dest
