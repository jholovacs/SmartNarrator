#!/usr/bin/env python3
"""
Create the isolated qwen-tts venv under vendor/qwen-tts (Qwen3-TTS VoiceDesign).

Usage (from SmartNarrator repo root):

    uv run python tools/setup_qwen_tts.py
    uv run python tools/setup_qwen_tts.py --download-model
    uv run python tools/setup_qwen_tts.py --skip-sync --download-model
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
VENDOR = REPO_ROOT / "vendor" / "qwen-tts"
MODEL_ID = "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign"

PYPROJECT = """\
[project]
name = "smartnarrator-qwen-tts"
version = "0.1.0"
description = "Isolated Qwen3-TTS VoiceDesign runtime for SmartNarrator voice casting"
requires-python = ">=3.10,<3.13"
dependencies = [
  "qwen-tts",
  "torch>=2.6",
  "torchaudio>=2.6",
  "soundfile",
  "numpy",
  "huggingface-hub[cli]",
]

[tool.uv]
package = false

[tool.uv.sources]
torch = [
  { index = "pytorch-cuda", marker = "sys_platform == 'linux' or sys_platform == 'win32'" },
]
torchaudio = [
  { index = "pytorch-cuda", marker = "sys_platform == 'linux' or sys_platform == 'win32'" },
]

[[tool.uv.index]]
name = "pytorch-cuda"
url = "https://download.pytorch.org/whl/cu128"
explicit = true
"""


def run(cmd: list[str], *, cwd: Path | None = None) -> None:
    print(f"+ {' '.join(cmd)}", flush=True)
    subprocess.run(cmd, cwd=str(cwd) if cwd else None, check=True)


def ensure_project(*, overwrite: bool) -> None:
    VENDOR.mkdir(parents=True, exist_ok=True)
    pyproject = VENDOR / "pyproject.toml"
    if pyproject.is_file() and not overwrite:
        print(f"[setup] keeping existing {pyproject}", flush=True)
        return
    pyproject.write_text(PYPROJECT, encoding="utf-8")
    print(f"[setup] wrote {pyproject}", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--skip-sync", action="store_true")
    ap.add_argument(
        "--download-model",
        action="store_true",
        help=f"Pre-download {MODEL_ID} into the HuggingFace cache (~4 GB)",
    )
    ap.add_argument(
        "--overwrite-pyproject",
        action="store_true",
        help="Rewrite vendor/qwen-tts/pyproject.toml from the template",
    )
    args = ap.parse_args()

    uv = shutil.which("uv")
    if not uv:
        raise SystemExit("uv not found on PATH — install uv first")
    ensure_project(overwrite=args.overwrite_pyproject)
    if not args.skip_sync:
        run([uv, "sync"], cwd=VENDOR)
    if args.download_model:
        run([uv, "run", "hf", "download", MODEL_ID], cwd=VENDOR)

    print(
        "\n[setup] Done.\n"
        f"  Root: {VENDOR}\n"
        "  Preview prompts: uv run smartnarrator cast-voices --job <job_id> --dry-run\n"
        "  Render seeds:    uv run smartnarrator cast-voices --job <job_id>\n",
        flush=True,
    )


if __name__ == "__main__":
    main()
