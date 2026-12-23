#!/usr/bin/env python3
"""
Qwen3-TTS VoiceDesign HTTP server (runs inside vendor/qwen-tts's own venv).

Lets `smartnarrator cast-voices` render takes on another machine, e.g. a Mac
Studio (Apple Silicon / MPS) while SmartNarrator runs elsewhere:

    smartnarrator voicedesign-serve --host 0.0.0.0 --port 9881

SmartNarrator config on the client:

    voicedesign:
      endpoint: "http://mac-studio.local:9881"

Endpoints:
  GET  /health
  POST /design  {"jobs": [{"instruct", "text", "seed", "language"}]}
                -> {"ok": true, "results": [{"ok", "sample_rate", "audio_b64", "error"}]}

Imports nothing from smartnarrator so the GPU stack stays isolated.
"""

from __future__ import annotations

import argparse
import base64
import json
import sys
import tempfile
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from qwen_voicedesign_worker import (  # noqa: E402
    DEFAULT_MODEL,
    load_model,
    render_job,
    resolve_device,
)

MAX_JOBS_PER_REQUEST = 32
MAX_BODY_BYTES = 4 * 1024 * 1024

STATE: dict[str, Any] = {
    "ready": False,
    "error": "",
    "model": None,
    "model_id": DEFAULT_MODEL,
    "device": "",
    "loaded_sec": 0.0,
}
LOCK = threading.Lock()


def _log(msg: str) -> None:
    print(f"[voicedesign-server] {msg}", file=sys.stderr, flush=True)


def _load(model_id: str, device: str, dtype: str, attn: str) -> None:
    t0 = time.monotonic()
    try:
        STATE["device"] = resolve_device(device)
        STATE["model"] = load_model(model_id, STATE["device"], dtype, attn)
        STATE["loaded_sec"] = round(time.monotonic() - t0, 1)
        STATE["ready"] = True
        _log(f"VoiceDesign ready on {STATE['device']} in {STATE['loaded_sec']}s")
    except Exception as exc:  # noqa: BLE001
        STATE["error"] = str(exc)
        traceback.print_exc()


def design(jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    import soundfile as sf

    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="sn_voicedesign_srv_") as tmp, LOCK:
        for n, job in enumerate(jobs, start=1):
            out = Path(tmp) / f"take_{n}.wav"
            _log(f"[{n}/{len(jobs)}] seed {job.get('seed')}")
            try:
                for key in ("instruct", "text", "seed"):
                    if job.get(key) in (None, ""):
                        raise ValueError(f"{key} is required")
                sr = render_job(STATE["model"], job, out, sf)
                results.append(
                    {
                        "ok": True,
                        "sample_rate": sr,
                        "audio_b64": base64.b64encode(out.read_bytes()).decode("ascii"),
                    }
                )
            except Exception as exc:  # noqa: BLE001
                traceback.print_exc()
                results.append({"ok": False, "error": str(exc)})
    return results


class Handler(BaseHTTPRequestHandler):
    def _json(self, code: int, data: dict[str, Any]) -> None:
        body = json.dumps(data).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        return

    def do_GET(self) -> None:  # noqa: N802
        if not self.path.startswith("/health"):
            self._json(404, {"ok": False, "error": "not found"})
            return
        self._json(
            200,
            {
                "ok": True,
                "engine": "qwen3-tts-voicedesign",
                "model": STATE["model_id"],
                "ready": STATE["ready"],
                "error": STATE["error"],
                "device": STATE["device"],
                "loadedSec": STATE["loaded_sec"],
            },
        )

    def do_POST(self) -> None:  # noqa: N802
        if not self.path.startswith("/design"):
            self._json(404, {"ok": False, "error": "not found"})
            return
        if not STATE["ready"]:
            self._json(503, {"ok": False, "error": STATE["error"] or "model loading"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY_BYTES:
                raise ValueError("request too large")
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            jobs = payload.get("jobs")
            if not isinstance(jobs, list) or not jobs:
                raise ValueError("jobs must be a non-empty list")
            if len(jobs) > MAX_JOBS_PER_REQUEST:
                raise ValueError(f"at most {MAX_JOBS_PER_REQUEST} jobs per request")
            t0 = time.monotonic()
            results = design(jobs)
            self._json(
                200,
                {"ok": True, "results": results, "elapsedSec": round(time.monotonic() - t0, 1)},
            )
        except (ValueError, json.JSONDecodeError) as exc:
            self._json(400, {"ok": False, "error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._json(500, {"ok": False, "error": str(exc)})


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=9881)
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--device", default="auto", help="auto | cuda:0 | mps | cpu")
    ap.add_argument("--dtype", default="auto", choices=["auto", "bfloat16", "float16", "float32"])
    ap.add_argument("--attn", default="auto", choices=["auto", "flash_attention_2", "sdpa", "eager"])
    args = ap.parse_args()
    STATE["model_id"] = args.model
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    threading.Thread(
        target=_load, args=(args.model, args.device, args.dtype, args.attn), daemon=True
    ).start()
    _log(f"listening on http://{args.host}:{args.port} (loading {args.model})…")
    server.serve_forever()


if __name__ == "__main__":
    main()
