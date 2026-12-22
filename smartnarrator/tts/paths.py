"""Resolve the vendored IndexTTS checkout inside this repo."""

from __future__ import annotations

from pathlib import Path

from smartnarrator.paths import REPO_ROOT

VENDOR_INDEXTTS = REPO_ROOT / "vendor" / "index-tts"
DEFAULT_CHECKPOINTS_25 = VENDOR_INDEXTTS / "checkpoints"
DEFAULT_CHECKPOINTS_2 = VENDOR_INDEXTTS / "checkpoints_2"
DEFAULT_ENDPOINT = "http://127.0.0.1:9880"
DEFAULT_SERVER_SCRIPT = REPO_ROOT / "tools" / "indextts2_server.py"


def indextts_root() -> Path:
    return VENDOR_INDEXTTS


def resolve_model_dir(version: str = "2.5") -> Path | None:
    """Return the first existing checkpoints dir for the requested version."""
    v = (version or "2.5").casefold()
    if v in {"2.5", "auto"}:
        if (DEFAULT_CHECKPOINTS_25 / "config.yaml").is_file():
            return DEFAULT_CHECKPOINTS_25
        if v == "2.5":
            return DEFAULT_CHECKPOINTS_25 if DEFAULT_CHECKPOINTS_25.is_dir() else None
    if (DEFAULT_CHECKPOINTS_2 / "config.yaml").is_file():
        return DEFAULT_CHECKPOINTS_2
    if (DEFAULT_CHECKPOINTS_25 / "config.yaml").is_file():
        return DEFAULT_CHECKPOINTS_25
    return None


def is_vendored() -> bool:
    return (VENDOR_INDEXTTS / "pyproject.toml").is_file() or (
        VENDOR_INDEXTTS / "indextts"
    ).is_dir()
