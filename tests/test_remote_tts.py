"""Running IndexTTS / VoiceDesign on another machine: transfer mode, servers, runners."""

from __future__ import annotations

import base64
import importlib.util
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from smartnarrator.config import AppConfig, TtsConfig, VoiceDesignConfig, load_config
from smartnarrator.tts.base import SynthRequest, VoiceParams
from smartnarrator.tts.indextts2 import IndexTTS2Synthesizer
from smartnarrator.tts.stub import write_silent_wav
from smartnarrator.tts.transfer import is_local_endpoint, use_upload
from smartnarrator.voices.forge import (
    DesignRequest,
    HttpVoiceDesignRunner,
    SubprocessVoiceDesignRunner,
    runner_for_config,
)

ROOT = Path(__file__).resolve().parents[1]


def _load_tool(name: str):
    sys.path.insert(0, str(ROOT / "tools"))
    spec = importlib.util.spec_from_file_location(name, ROOT / "tools" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Recorder:
    """Tiny HTTP server: records JSON bodies, answers with a canned response."""

    def __init__(self, respond) -> None:
        self.bodies: list[dict[str, Any]] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *_a) -> None:
                return

            def do_POST(self) -> None:  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.bodies.append({"path": self.path, **body})
                code, data = respond(self.path, body)
                raw = json.dumps(data).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _wav_b64(tmp_path: Path, ms: int = 200, rate: int = 24000) -> str:
    p = tmp_path / f"canned_{ms}.wav"
    write_silent_wav(p, duration_ms=ms, sample_rate=rate)
    return base64.b64encode(p.read_bytes()).decode()


# ---------------------------------------------------------------- transfer mode


@pytest.mark.parametrize(
    ("endpoint", "local"),
    [
        ("http://127.0.0.1:9880", True),
        ("http://localhost:9880", True),
        ("http://[::1]:9880", True),
        ("http://mac-studio.local:9880", False),
        ("http://10.10.26.10:9880", False),
    ],
)
def test_is_local_endpoint(endpoint: str, local: bool) -> None:
    assert is_local_endpoint(endpoint) is local
    assert use_upload(endpoint, "auto") is (not local)
    assert use_upload(endpoint, "upload") is True
    assert use_upload(endpoint, "path") is False


def test_config_reads_transfer_and_voicedesign(tmp_path: Path) -> None:
    cfg_path = tmp_path / "c.yaml"
    cfg_path.write_text(
        "tts:\n  engine: indextts2\n  endpoint: http://mac:9880\n  transfer: upload\n"
        "voicedesign:\n  endpoint: http://mac:9881\n  timeout_s: 60\n",
        encoding="utf-8",
    )
    cfg = load_config(cfg_path)
    assert cfg.tts.transfer == "upload"
    assert cfg.voicedesign.endpoint == "http://mac:9881" and cfg.voicedesign.timeout_s == 60
    assert AppConfig().voicedesign.endpoint is None and AppConfig().tts.transfer == "auto"
    with pytest.raises(ValueError, match="transfer"):
        TtsConfig(transfer="ftp")


# ---------------------------------------------------------------- IndexTTS client


def _synth_request(ref: Path) -> SynthRequest:
    return SynthRequest(
        text="Hello there.",
        voice=VoiceParams(
            profile_id="p", name="v", engine="indextts2", version=1, speed=1.0, pitch=0.0,
            reference_audio_path=str(ref), emotion_baseline="calm", engine_params={},
            is_narrator=False,
        ),
        delivery_notes={},
        tenor_mood_tone="",
        sample_rate=24000,
    )


def test_indextts_upload_sends_bytes_and_writes_returned_audio(tmp_path: Path) -> None:
    ref = tmp_path / "ref.wav"
    write_silent_wav(ref, duration_ms=300, sample_rate=24000)
    canned = _wav_b64(tmp_path, ms=450)
    srv = _Recorder(lambda _p, _b: (200, {"ok": True, "audio_b64": canned}))
    try:
        synth = IndexTTS2Synthesizer(
            endpoint=srv.url, sample_rate=24000, transfer="upload", resample_output=False
        )
        dest = tmp_path / "out" / "beat.wav"
        result = synth.synthesize(_synth_request(ref), dest)
    finally:
        srv.close()
    body = srv.bodies[0]
    assert body["path"] == "/tts"
    assert "spk_audio_prompt" not in body and "output_path" not in body
    assert base64.b64decode(body["spk_audio_b64"]) == ref.read_bytes()
    assert body["return_audio"] is True and body["text"] == "Hello there."
    assert dest.is_file() and 400 <= result.duration_ms <= 500


def test_indextts_upload_against_old_server_explains(tmp_path: Path) -> None:
    ref = tmp_path / "ref.wav"
    write_silent_wav(ref, duration_ms=300, sample_rate=24000)
    srv = _Recorder(lambda _p, _b: (200, {"ok": True, "output_path": "/remote/x.wav"}))
    try:
        synth = IndexTTS2Synthesizer(endpoint=srv.url, transfer="upload", resample_output=False)
        with pytest.raises(Exception, match="audio_b64"):
            synth.synthesize(_synth_request(ref), tmp_path / "b.wav")
    finally:
        srv.close()


def test_indextts_path_mode_keeps_paths(tmp_path: Path) -> None:
    ref = tmp_path / "ref.wav"
    write_silent_wav(ref, duration_ms=300, sample_rate=24000)

    def respond(_p, body):
        write_silent_wav(Path(body["output_path"]), duration_ms=250, sample_rate=24000)
        return 200, {"ok": True, "output_path": body["output_path"]}

    srv = _Recorder(respond)
    try:
        synth = IndexTTS2Synthesizer(endpoint=srv.url, transfer="auto", resample_output=False)
        synth.synthesize(_synth_request(ref), tmp_path / "c.wav")
    finally:
        srv.close()
    assert "spk_audio_b64" not in srv.bodies[0]
    assert Path(srv.bodies[0]["spk_audio_prompt"]) == ref.resolve()


# ---------------------------------------------------------------- IndexTTS server


def test_indextts_server_upload_roundtrip_and_path_guard(tmp_path: Path) -> None:
    mod = _load_tool("indextts2_server")
    seen: dict[str, Any] = {}

    class FakeTTS:
        def infer(self, **kw):
            seen.update(kw)
            assert Path(kw["spk_audio_prompt"]).read_bytes() == ref.read_bytes()
            write_silent_wav(Path(kw["output_path"]), duration_ms=200, sample_rate=22050)

    ref = tmp_path / "ref.wav"
    write_silent_wav(ref, duration_ms=100, sample_rate=22050)
    mod.STATE.update(tts=FakeTTS(), version="2", allow_paths=False, ready=True)
    out = mod.synthesize(
        {"text": "Hi.", "spk_audio_b64": base64.b64encode(ref.read_bytes()).decode(), "return_audio": True}
    )
    assert set(out) == {"audio_b64"} and len(base64.b64decode(out["audio_b64"])) > 64
    assert not Path(seen["spk_audio_prompt"]).exists()  # temp files are cleaned up

    with pytest.raises(PermissionError):
        mod.synthesize({"text": "Hi.", "spk_audio_prompt": str(ref), "output_path": str(tmp_path / "o.wav")})
    mod.STATE["allow_paths"] = True
    res = mod.synthesize({"text": "Hi.", "spk_audio_prompt": str(ref), "output_path": str(tmp_path / "o.wav")})
    assert Path(res["output_path"]).is_file()
    assert mod._is_loopback("127.0.0.1") and mod._is_loopback("localhost")
    assert not mod._is_loopback("0.0.0.0") and not mod._is_loopback("192.168.1.5")


# ---------------------------------------------------------------- VoiceDesign


def test_http_voicedesign_runner_writes_takes(tmp_path: Path) -> None:
    canned = _wav_b64(tmp_path, ms=300)

    def respond(path, body):
        assert path == "/design"
        results = [
            {"ok": True, "sample_rate": 24000, "audio_b64": canned} if i == 0 else {"ok": False, "error": "oom"}
            for i, _ in enumerate(body["jobs"])
        ]
        return 200, {"ok": True, "results": results}

    srv = _Recorder(respond)
    reqs = [
        DesignRequest(slot_slug="s", take=n, instruct="warm voice", text="Hello.", seed=n,
                      out_path=tmp_path / "s" / "candidates" / "_raw" / f"take_{n}.wav")
        for n in (1, 2)
    ]
    try:
        results = HttpVoiceDesignRunner(srv.url).generate(reqs)
    finally:
        srv.close()
    assert "out_path" not in srv.bodies[0]["jobs"][0]
    assert results[0].ok and reqs[0].out_path.is_file() and results[0].sample_rate == 24000
    assert not results[1].ok and results[1].error == "oom" and not reqs[1].out_path.exists()


def test_http_voicedesign_runner_reports_server_errors(tmp_path: Path) -> None:
    from smartnarrator.voices.forge import ForgeError

    srv = _Recorder(lambda _p, _b: (503, {"ok": False, "error": "model loading"}))
    req = DesignRequest(slot_slug="s", take=1, instruct="i", text="t", seed=1, out_path=tmp_path / "t.wav")
    try:
        with pytest.raises(ForgeError, match="model loading"):
            HttpVoiceDesignRunner(srv.url).generate([req])
    finally:
        srv.close()


def test_runner_for_config_picks_remote_or_local() -> None:
    remote = runner_for_config(AppConfig(voicedesign=VoiceDesignConfig(endpoint="http://mac:9881/")))
    assert isinstance(remote, HttpVoiceDesignRunner) and remote.endpoint == "http://mac:9881"
    local = runner_for_config(AppConfig(voicedesign=VoiceDesignConfig(device="mps")))
    assert isinstance(local, SubprocessVoiceDesignRunner) and local.device == "mps"


def test_worker_device_and_dtype_defaults() -> None:
    worker = _load_tool("qwen_voicedesign_worker")
    assert worker.resolve_dtype("cuda:0", "auto") == "bfloat16"
    assert worker.resolve_dtype("mps", "auto") == "float32"
    assert worker.resolve_dtype("cpu", "float16") == "float16"
    assert worker._attn_impl("auto", "mps") == "sdpa"
