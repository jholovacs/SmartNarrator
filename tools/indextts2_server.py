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
  POST /tts  JSON body with text plus either
             - spk_audio_prompt + output_path (file paths on *this* machine), or
             - spk_audio_b64 [+ emo_audio_b64] and return_audio=true (WAV bytes;
               the result comes back as audio_b64). Use this when SmartNarrator
               runs on another machine (e.g. this server on a Mac Studio).

Path mode lets callers read and write files by path, so it is only enabled when
listening on localhost, unless --allow-paths is given.
"""

from __future__ import annotations

import argparse
import base64
import ipaddress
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
    "device": "",
    "allow_paths": True,
}
LOCK = threading.Lock()


def _mps_gb() -> tuple[float, float] | None:
    """(allocated, driver) Metal memory in GB, or None when not running on MPS."""
    try:
        import torch  # type: ignore

        if not torch.backends.mps.is_available():
            return None
        return (
            torch.mps.current_allocated_memory() / 1e9,
            torch.mps.driver_allocated_memory() / 1e9,
        )
    except Exception:  # noqa: BLE001
        return None


def _release_memory() -> None:
    """Hand cached tensors/graphs back after each request (MPS keeps them otherwise)."""
    import gc

    gc.collect()
    try:
        import torch  # type: ignore

        if torch.backends.mps.is_available():
            torch.mps.empty_cache()
    except Exception:  # noqa: BLE001
        pass


def _guard_memory() -> None:
    """
    Exit cleanly (the supervisor restarts us) when Metal memory has grown past the limit.

    A runaway server otherwise gets killed by macOS for low swap, which also evicts other
    processes. Clients retry while the server restarts.
    """
    limit = float(STATE.get("max_mps_gb") or 0)
    mem = _mps_gb()
    if not limit or mem is None:
        return
    if mem[1] > limit:
        print(
            f"[indextts2_server] Metal memory {mem[1]:.1f} GB exceeds --max-mps-gb {limit:.0f}; "
            "restarting to release it",
            flush=True,
        )
        threading.Timer(0.5, os._exit, args=(0,)).start()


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
                device=str(getattr(tts, "device", "")),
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
                device=str(getattr(tts, "device", "")),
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


def _write_b64(data: str, tmp_dir: str, name: str) -> str:
    path = os.path.join(tmp_dir, name)
    with open(path, "wb") as fh:
        fh.write(base64.b64decode(data.encode("ascii"), validate=True))
    return path


def synthesize(payload: dict[str, Any]) -> dict[str, Any]:
    """Run one synthesis. Returns {"output_path"} (path mode) or {"audio_b64"} (upload mode)."""
    text = (payload.get("text") or "").strip()
    if not text:
        raise ValueError("text is required")
    upload = bool(payload.get("spk_audio_b64"))
    with tempfile.TemporaryDirectory(prefix="sn_indextts_in_") as tmp_dir:
        payload = dict(payload)
        if upload:
            payload["spk_audio_prompt"] = _write_b64(payload.pop("spk_audio_b64"), tmp_dir, "spk.wav")
            if payload.get("emo_audio_b64"):
                payload["emo_audio_prompt"] = _write_b64(payload.pop("emo_audio_b64"), tmp_dir, "emo.wav")
            payload["output_path"] = os.path.join(tmp_dir, "out.wav")
        else:
            if not STATE["allow_paths"]:
                raise PermissionError(
                    "this server only accepts uploaded audio (spk_audio_b64); "
                    "set tts.transfer: upload on the client, or start the server with --allow-paths"
                )
            payload.pop("emo_audio_b64", None)
        out = _synthesize_paths(payload)
        if upload or payload.get("return_audio"):
            with open(out, "rb") as fh:
                audio = base64.b64encode(fh.read()).decode("ascii")
            return {"audio_b64": audio}
        return {"output_path": out}


def _emo_vector_from_free_text(text: str) -> tuple[list[float], float]:
    """Map free-form mood descriptions when QwenEmotion is not loaded."""
    # [happy, angry, sad, afraid, disgusted, melancholic, surprised, calm]
    rules: list[tuple[tuple[str, ...], list[float], float]] = [
        (("whisper", "murmur", "hushed", "under breath", "sotto"), [0.0, 0.0, 0.05, 0.2, 0.0, 0.3, 0.0, 0.3], 0.55),
        (("furious", "rage", "enraged", "scream", "yell", "shout", "livid", "snarl", "snapped", "barked", "hostile", "venom", "angry", "anger"), [0.0, 0.85, 0.0, 0.0, 0.1, 0.0, 0.05, 0.0], 0.85),
        (("disgust", "scorn", "contempt", "sneer", "scoff", "revolted"), [0.0, 0.2, 0.0, 0.0, 0.75, 0.05, 0.0, 0.0], 0.8),
        (("frantic", "panic", "desperate", "urgent", "urgency", "breathless", "plead", "beg", "hurried", "rushed"), [0.0, 0.3, 0.0, 0.4, 0.0, 0.0, 0.3, 0.0], 0.85),
        (("sarcas", "mock", "smirk", "teas", "playful", "wry", "ironic", "chuckl", "laugh", "giggle", "amused", "flirt", "grin", "sardonic", "cheerful", "excited"), [0.75, 0.0, 0.0, 0.0, 0.0, 0.0, 0.2, 0.0], 0.8),
        (("sob", "weep", "cry", "grief", "heartbroken", "despair", "mourn", "sorrow", "sad", "bittersweet", "resign", "weary", "tired", "exhaust", "defeat", "groan", "sigh", "hurt", "regret"), [0.0, 0.0, 0.75, 0.0, 0.0, 0.2, 0.0, 0.0], 0.7),
        (("terrif", "afraid", "fear", "scared", "dread", "tense", "nervous", "anxious", "hesita", "stammer", "uncertain", "wary", "suspicio", "annoy", "irritat", "frustrat", "bitter", "defiant", "sharp", "cold", "stern", "reluctan", "awkward", "fluster"), [0.0, 0.2, 0.0, 0.55, 0.0, 0.1, 0.15, 0.0], 0.8),
        (("shock", "startl", "surpris", "disbelief", "gasp"), [0.1, 0.0, 0.0, 0.15, 0.0, 0.0, 0.75, 0.0], 0.8),
    ]
    for cues, vec, alpha in rules:
        if any(c in text for c in cues):
            return vec, alpha
    return [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.85], 0.5


def _synthesize_paths(payload: dict[str, Any]) -> str:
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

        # If emo_text requested but 2.5 without qwen emo, map free-text cues to an
        # expressive emotion vector instead of collapsing every mood to calm.
        if kwargs.get("use_emo_text") and STATE["version"] == "2.5" and not STATE["use_qwen_emo"]:
            emo_txt = str(kwargs.pop("emo_text", "") or "").casefold()
            kwargs.pop("use_emo_text", None)
            vec, default_alpha = _emo_vector_from_free_text(emo_txt)
            kwargs.setdefault("emo_vector", vec)
            kwargs.setdefault("emo_alpha", default_alpha)

        with LOCK:
            tts.infer(**kwargs)
            _release_memory()
            mem = _mps_gb()
            if mem is not None:
                print(
                    f"[indextts2_server] metal memory: {mem[0]:.1f} GB allocated, "
                    f"{mem[1]:.1f} GB driver",
                    flush=True,
                )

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
                    "device": STATE["device"],
                    "transfer": ["upload", "path"] if STATE["allow_paths"] else ["upload"],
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
            result = synthesize(payload)
            self._json(
                200,
                {
                    "ok": True,
                    "engine": STATE["engine"],
                    "version": STATE["version"],
                    **result,
                    "elapsedSec": round(time.time() - t0, 2),
                },
            )
            _guard_memory()
        except PermissionError as exc:
            self._json(403, {"ok": False, "error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._json(500, {"ok": False, "error": str(exc)})


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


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
    ap.add_argument(
        "--allow-paths",
        action="store_true",
        help="Accept file paths from clients even when not bound to localhost "
        "(only for a filesystem shared with trusted machines)",
    )
    ap.add_argument(
        "--max-mps-gb",
        type=float,
        default=float(os.environ.get("INDEXTTS_MAX_MPS_GB", "40")),
        help="Restart the server after a request once Metal memory exceeds this many GB "
        "(0 disables). Guards against runaway growth being killed by macOS.",
    )
    args = ap.parse_args()
    STATE["max_mps_gb"] = args.max_mps_gb
    STATE["allow_paths"] = args.allow_paths or _is_loopback(args.host)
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
