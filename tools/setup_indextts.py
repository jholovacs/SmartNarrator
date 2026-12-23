#!/usr/bin/env python3
"""
Clone / sync / download IndexTTS into vendor/index-tts.

Usage (from SmartNarrator repo root):

    uv run python tools/setup_indextts.py
    uv run python tools/setup_indextts.py --download-model 2.5
    uv run python tools/setup_indextts.py --skip-sync
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
VENDOR = REPO_ROOT / "vendor" / "index-tts"
REPO_URL = "https://github.com/index-tts/index-tts.git"


def run(cmd: list[str], *, cwd: Path | None = None) -> None:
    print(f"+ {' '.join(cmd)}", flush=True)
    subprocess.run(cmd, cwd=str(cwd) if cwd else None, check=True)


def ensure_clone() -> None:
    VENDOR.parent.mkdir(parents=True, exist_ok=True)
    if (VENDOR / ".git").exists() or (VENDOR / "pyproject.toml").is_file():
        print(f"[setup] IndexTTS already present at {VENDOR}", flush=True)
        return
    run(["git", "clone", "--depth", "1", REPO_URL, str(VENDOR)])


def uv_sync(*, extras: bool) -> None:
    uv = shutil.which("uv")
    if not uv:
        raise SystemExit("uv not found on PATH — install uv first")
    cmd = [uv, "sync"]
    # DeepSpeed only builds on Linux/CUDA; Windows and macOS get the webui extra only.
    if extras:
        if not sys.platform.startswith("linux"):
            cmd += ["--extra", "webui"]
        else:
            cmd.append("--all-extras")
    run(cmd, cwd=VENDOR)
    # Not part of IndexTTS's own lockfile (so `uv sync` would remove it): the acting /perform
    # endpoint (tools/performance.py) uses Praat for pitch and timing edits.
    run([uv, "pip", "install", "praat-parselmouth"], cwd=VENDOR)


def download_model(version: str) -> None:
    uv = shutil.which("uv")
    if not uv:
        raise SystemExit("uv not found on PATH")
    # Ensure huggingface-cli via uv tool
    run([uv, "tool", "install", "huggingface-hub"])
    if version in {"2.5", "auto"}:
        dest = VENDOR / "checkpoints"
        run(
            [
                "hf",
                "download",
                "IndexTeam/IndexTTS-2.5",
                f"--local-dir={dest}",
            ]
        )
    elif version == "2":
        dest = VENDOR / "checkpoints_2"
        run(
            [
                "hf",
                "download",
                "IndexTeam/IndexTTS-2",
                f"--local-dir={dest}",
            ]
        )
    else:
        raise SystemExit(f"unknown model version: {version}")


def download_whisper(model: str) -> None:
    """Speech-to-text for voice commands; the server reads Hugging Face models from checkpoints/hf_cache."""
    run(["hf", "download", model, f"--cache-dir={VENDOR / 'checkpoints' / 'hf_cache'}"])
    # Word aligner for stress edits and reading analysis (torch hub cache, about 1.2 GB).
    uv = shutil.which("uv") or "uv"
    run(
        [uv, "run", "python", "-c", "import torchaudio; torchaudio.pipelines.MMS_FA.get_model(with_star=False)"],
        cwd=VENDOR,
    )


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--skip-clone", action="store_true")
    ap.add_argument("--skip-sync", action="store_true")
    ap.add_argument(
        "--download-model",
        choices=["2", "2.5", "auto", "none"],
        default="none",
        help="Download HuggingFace checkpoints into vendor/index-tts (large)",
    )
    ap.add_argument(
        "--whisper-model",
        default=os.environ.get("SMARTNARRATOR_WHISPER_MODEL") or "openai/whisper-large-v3-turbo",
        help="Speech-to-text model downloaded with --download-model ('none' skips it)",
    )
    ap.add_argument(
        "--no-extras",
        action="store_true",
        help="uv sync without extras",
    )
    args = ap.parse_args()

    if not args.skip_clone:
        ensure_clone()
    if not args.skip_sync:
        uv_sync(extras=not args.no_extras)
    if args.download_model != "none":
        download_model("2.5" if args.download_model == "auto" else args.download_model)
        if args.whisper_model != "none":
            download_whisper(args.whisper_model)

    print(
        "\n[setup] Done.\n"
        f"  Root: {VENDOR}\n"
        "  Serve: make serve-engines (both engines) or make serve-tts (IndexTTS only)\n"
        "  Then: make config FORCE_CONFIG=1 TTS_ENGINE=indextts2 TTS_ENDPOINT=local && make check\n",
        flush=True,
    )


if __name__ == "__main__":
    main()
