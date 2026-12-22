#!/usr/bin/env python3
"""
Companion HTTP server for IndexTTS-2 / 2.5.

Run this *inside* the official index-tts checkout (its own uv venv), not inside
SmartNarrator:

    cd /path/to/index-tts
    uv run python /path/to/SmartNarrator/tools/indextts2_server.py \\
        --root . --host 127.0.0.1 --port 9880

SmartNarrator config:

    tts:
      engine: indextts2
      endpoint: "http://127.0.0.1:9880"
      sample_rate: 48000

Endpoints:
  GET  /health
  POST /tts  JSON body with text, spk_audio_prompt, output_path, emo_* fields
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


STATE: dict[str, Any] = {
    "ready": False,
    "error": "",
    "tts": None,
    "engine": "indextts2",
    "version": "2",
    "use_qwen_emo": False,
    "loaded_sec": 0.0,
    "root": "",
}
LOCK = threading.Lock()


def detect_lang(text: str, explicit: str = "") -> str:
    if explicit and explicit.upper() in {"ZH", "EN", "JA", "ES", "AR"}:
        return explicit.upper()
    if re.search(r"[\u3040-\u30ff]", text or ""):
        return "JA"
    if re.search(r"[\u0600-\u06ff]", text or ""):
        return "AR"
    if re.search(r"[\u4e00-\u9fff]", text or ""):
        return "ZH"
    return "EN"


def load_engine(root: str, version: str) -> None:
    t0 = time.time()
    try:
        os.chdir(root)
        if root not in sys.path:
            sys.path.insert(0, root)

        root_p = Path(root)
        ckpt_25 = root_p / "checkpoints"
        ckpt_2 = root_p / "checkpoints_2"
        prefer_25 = version in {"2.5", "auto"} and (ckpt_25 / "config.yaml").is_file()
        prefer_2 = (ckpt_2 / "config.yaml").is_file() or (ckpt_25 / "config.yaml").is_file()

        if prefer_25:
            from indextts.infer_v2_5 import IndexTTS2  # type: ignore

            want_qwen = os.environ.get("INDEXTTS_QWEN_EMO", "0") == "1"
            tts = IndexTTS2(
                cfg_path=str(ckpt_25 / "config.yaml"),
                model_dir=str(ckpt_25),
                use_bf16=True,
                use_qwen_emo=want_qwen,
            )
            STATE.update(
                tts=tts,
                engine="indextts25",
                version="2.5",
                use_qwen_emo=want_qwen,
                ready=True,
                loaded_sec=round(time.time() - t0, 1),
            )
            print(f"[indextts2_server] IndexTTS-2.5 ready in {STATE['loaded_sec']}s", flush=True)
            return

        if prefer_2:
            from indextts.infer_v2 import IndexTTS2  # type: ignore

            model_dir = ckpt_2 if (ckpt_2 / "config.yaml").is_file() else ckpt_25
            tts = IndexTTS2(
                cfg_path=str(model_dir / "config.yaml"),
                model_dir=str(model_dir),
                use_fp16=True,
                use_cuda_kernel=False,
                use_deepspeed=False,
            )
            STATE.update(
                tts=tts,
                engine="indextts2",
                version="2",
                use_qwen_emo=True,
                ready=True,
                loaded_sec=round(time.time() - t0, 1),
            )
            print(f"[indextts2_server] IndexTTS-2 ready in {STATE['loaded_sec']}s", flush=True)
            return

        raise RuntimeError(
            f"No IndexTTS checkpoints under {root} "
            "(expected checkpoints/ or checkpoints_2/ with config.yaml)"
        )
    except Exception as exc:  # noqa: BLE001
        STATE["error"] = str(exc)
        traceback.print_exc()


def synthesize(payload: dict[str, Any]) -> str:
    tts = STATE["tts"]
    text = (payload.get("text") or "").strip()
    out = payload.get("output_path") or ""
    spk = payload.get("spk_audio_prompt") or payload.get("ref_audio_path") or ""
    if not text or not out:
        raise ValueError("text and output_path are required")
    if not spk or not Path(spk).is_file():
        raise ValueError(f"speaker reference not found: {spk}")

    os.makedirs(os.path.dirname(os.path.abspath(out)) or ".", exist_ok=True)
    fd, tmp_out = tempfile.mkstemp(prefix="sn_indextts_", suffix=".wav")
    os.close(fd)
    try:
        kwargs: dict[str, Any] = {
            "spk_audio_prompt": spk,
            "text": text,
            "output_path": tmp_out,
            "verbose": False,
        }
        if STATE["version"] == "2.5":
            kwargs["lang"] = detect_lang(text, payload.get("lang") or "")

        for key in (
            "emo_audio_prompt",
            "emo_alpha",
            "emo_vector",
            "use_emo_text",
            "emo_text",
            "duration_factor",
            "use_random",
        ):
            if key in payload and payload[key] is not None:
                kwargs[key] = payload[key]

        # If emo_text requested but 2.5 without qwen emo, fall back to calm vector.
        if kwargs.get("use_emo_text") and STATE["version"] == "2.5" and not STATE["use_qwen_emo"]:
            kwargs.pop("use_emo_text", None)
            kwargs.pop("emo_text", None)
            kwargs.setdefault("emo_vector", [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.85])
            kwargs.setdefault("emo_alpha", 0.5)

        with LOCK:
            tts.infer(**kwargs)

        if not os.path.exists(tmp_out) or os.path.getsize(tmp_out) < 64:
            raise RuntimeError("IndexTTS produced no audio")
        shutil.move(tmp_out, out)
        return out
    finally:
        if os.path.exists(tmp_out):
            try:
                os.remove(tmp_out)
            except OSError:
                pass


class Handler(BaseHTTPRequestHandler):
    def _json(self, code: int, data: dict[str, Any]) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        return

    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/health"):
            self._json(
                200,
                {
                    "ok": True,
                    "engine": STATE["engine"],
                    "version": STATE["version"],
                    "ready": STATE["ready"],
                    "error": STATE["error"],
                    "loadedSec": STATE["loaded_sec"],
                    "qwenEmo": STATE["use_qwen_emo"],
                },
            )
        else:
            self._json(404, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        if not self.path.startswith("/tts"):
            self._json(404, {"ok": False, "error": "not found"})
            return
        if not STATE["ready"]:
            self._json(503, {"ok": False, "error": STATE["error"] or "engine loading"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            t0 = time.time()
            out = synthesize(payload)
            self._json(
                200,
                {
                    "ok": True,
                    "engine": STATE["engine"],
                    "version": STATE["version"],
                    "output_path": out,
                    "elapsedSec": round(time.time() - t0, 2),
                },
            )
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._json(500, {"ok": False, "error": str(exc)})


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", required=True, help="Path to index-tts checkout")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=9880)
    ap.add_argument(
        "--version",
        default="auto",
        choices=["auto", "2", "2.5"],
        help="Prefer IndexTTS-2.5 when checkpoints/ exists (default: auto)",
    )
    args = ap.parse_args()
    root = str(Path(args.root).resolve())
    STATE["root"] = root
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    threading.Thread(
        target=load_engine, args=(root, args.version), daemon=True
    ).start()
    print(
        f"[indextts2_server] listening on http://{args.host}:{args.port} "
        f"(loading IndexTTS from {root})…",
        flush=True,
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
