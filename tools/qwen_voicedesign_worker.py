#!/usr/bin/env python3
"""
Qwen3-TTS VoiceDesign batch worker (runs inside vendor/qwen-tts's own venv).

Reads a JSON list of jobs `{instruct, text, seed, out_path, language}`, loads
the model once, renders every job to a raw WAV, and writes a JSON result list
`{out_path, ok, sample_rate, error}`. Launched by `smartnarrator cast-voices`:

    cd vendor/qwen-tts
    uv run python ../../tools/qwen_voicedesign_worker.py --jobs jobs.json --results out.json

Imports nothing from smartnarrator so the GPU stack stays isolated.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
import traceback
from pathlib import Path

DEFAULT_MODEL = "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign"


def _log(msg: str) -> None:
    print(f"[voicedesign] {msg}", file=sys.stderr, flush=True)


def _seed_everything(seed: int) -> None:
    import torch

    random.seed(seed)
    try:
        import numpy as np

        np.random.seed(seed % (2**32))
    except ImportError:
        pass
    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(seed)


def _attn_impl(requested: str, device: str = "cuda") -> str:
    if requested != "auto":
        return requested
    if not device.startswith("cuda"):
        return "sdpa"
    try:
        import flash_attn  # noqa: F401

        return "flash_attention_2"
    except ImportError:
        return "sdpa"


def resolve_device(requested: str) -> str:
    """auto -> cuda:0, else Apple Silicon mps, else cpu; explicit devices fall back the same way."""
    import torch

    req = (requested or "auto").strip().lower()
    mps_ok = hasattr(torch.backends, "mps") and torch.backends.mps.is_available()
    if req == "auto":
        if torch.cuda.is_available():
            return "cuda:0"
        return "mps" if mps_ok else "cpu"
    if req.startswith("cuda") and not torch.cuda.is_available():
        _log("CUDA not available; falling back")
        return "mps" if mps_ok else "cpu"
    if req == "mps" and not mps_ok:
        _log("MPS not available; falling back to CPU (slow)")
        return "cpu"
    return req


def resolve_dtype(device: str, dtype_name: str) -> str:
    """bfloat16 on CUDA; float32 on mps/cpu (half precision is unreliable there)."""
    if dtype_name != "auto":
        return dtype_name
    return "bfloat16" if device.startswith("cuda") else "float32"


def load_model(model_id: str, device: str, dtype_name: str, attn: str):
    import torch
    from qwen_tts import Qwen3TTSModel

    device = resolve_device(device)
    dtype_name = resolve_dtype(device, dtype_name)
    dtype = {"bfloat16": torch.bfloat16, "float16": torch.float16, "float32": torch.float32}[
        dtype_name
    ]
    impl = _attn_impl(attn, device)
    _log(f"loading {model_id} on {device} ({dtype_name}, attn={impl})…")
    t0 = time.monotonic()
    try:
        model = Qwen3TTSModel.from_pretrained(
            model_id, device_map=device, dtype=dtype, attn_implementation=impl
        )
    except Exception:
        if impl == "sdpa":
            raise
        _log(f"{impl} failed; retrying with sdpa")
        model = Qwen3TTSModel.from_pretrained(
            model_id, device_map=device, dtype=dtype, attn_implementation="sdpa"
        )
    _log(f"model ready in {time.monotonic() - t0:.1f}s")
    return model


def render_job(model, job: dict, out: Path, sf) -> int:
    """Render one take to `out`; returns the sample rate."""
    _seed_everything(int(job["seed"]))
    wavs, sr = model.generate_voice_design(
        text=job["text"],
        language=job.get("language") or "English",
        instruct=job["instruct"],
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(out), wavs[0], sr)
    return int(sr)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--jobs", type=Path, required=True)
    ap.add_argument("--results", type=Path, required=True)
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--device", default="auto", help="auto | cuda:0 | mps | cpu")
    ap.add_argument(
        "--dtype", default="auto", choices=["auto", "bfloat16", "float16", "float32"]
    )
    ap.add_argument(
        "--attn", default="auto", choices=["auto", "flash_attention_2", "sdpa", "eager"]
    )
    args = ap.parse_args()

    jobs = json.loads(args.jobs.read_text(encoding="utf-8"))
    results: list[dict] = []
    try:
        import soundfile as sf

        model = load_model(args.model, args.device, args.dtype, args.attn)
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        results = [
            {"out_path": j["out_path"], "ok": False, "error": f"model load failed: {exc}"}
            for j in jobs
        ]
        args.results.write_text(json.dumps(results), encoding="utf-8")
        return 1

    for n, job in enumerate(jobs, start=1):
        out = Path(job["out_path"])
        _log(f"[{n}/{len(jobs)}] {job.get('slot_slug')} take {job.get('take')} seed {job['seed']}")
        try:
            sr = render_job(model, job, out, sf)
            results.append({"out_path": str(out), "ok": True, "sample_rate": int(sr)})
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            results.append({"out_path": str(out), "ok": False, "error": str(exc)})
        # Persist after every take so a crash keeps finished work.
        args.results.write_text(json.dumps(results), encoding="utf-8")

    args.results.write_text(json.dumps(results), encoding="utf-8")
    return 0 if all(r["ok"] for r in results) else 2


if __name__ == "__main__":
    raise SystemExit(main())
