"""IndexTTS-2 adapter: emotion mapping + HTTP synthesizer."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from smartnarrator.tts.base import SynthRequest, VoiceParams
from smartnarrator.tts.emotion import build_emotion_controls
from smartnarrator.tts.factory import get_synthesizer
from smartnarrator.tts.indextts2 import IndexTTS2Error, IndexTTS2Synthesizer
from smartnarrator.tts.stub import write_silent_wav
from smartnarrator.config import TtsConfig


def test_emotion_from_tenor_and_delivery() -> None:
    emo = build_emotion_controls(
        tenor_mood_tone="angry and urgent",
        delivery_notes={"pace": "fast", "intensity": "high", "whisper": False, "shout": True},
        emotion_baseline="calm",
    )
    assert emo["duration_factor"] == pytest.approx(0.85)
    assert emo["emo_alpha"] == pytest.approx(0.75)
    assert emo.get("emo_vector") == [
        0.0,
        0.7,
        0.0,
        0.0,
        0.1,
        0.0,
        0.05,
        0.0,
    ] or "emo_text" in emo


def test_emotion_free_text_fallback() -> None:
    emo = build_emotion_controls(
        tenor_mood_tone="bittersweet reminiscence",
        delivery_notes={"pace": "slow", "intensity": "low"},
        emotion_baseline=None,
    )
    assert emo["duration_factor"] == pytest.approx(1.2)
    assert emo["use_emo_text"] is True
    assert "bittersweet" in emo["emo_text"]


def test_engine_params_override() -> None:
    emo = build_emotion_controls(
        tenor_mood_tone="happy",
        delivery_notes={},
        engine_params={
            "emo_vector": [0, 0, 0.9, 0, 0, 0, 0, 0],
            "emo_alpha": 0.4,
            "lang": "en",
        },
    )
    assert emo["emo_vector"][2] == 0.9
    assert emo["emo_alpha"] == 0.4
    assert emo["lang"] == "EN"


def test_factory_indextts2() -> None:
    syn = get_synthesizer(
        TtsConfig(engine="indextts2", endpoint="http://127.0.0.1:9880")
    )
    assert isinstance(syn, IndexTTS2Synthesizer)
    assert syn.engine_name == "indextts2"


def test_indextts2_http_synth(tmp_path: Path) -> None:
    ref = tmp_path / "ref.wav"
    write_silent_wav(ref, duration_ms=200)
    out_calls: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            out_calls.append(body)
            dest = Path(body["output_path"])
            write_silent_wav(dest, duration_ms=300)
            payload = json.dumps(
                {"ok": True, "output_path": str(dest), "engine": "mock"}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args) -> None:  # noqa: ANN002
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        syn = IndexTTS2Synthesizer(endpoint=f"http://127.0.0.1:{port}", sample_rate=48000)
        dest = tmp_path / "out.wav"
        result = syn.synthesize(
            SynthRequest(
                text="Hello there.",
                voice=VoiceParams(
                    profile_id="vp1",
                    name="Narrator",
                    engine="indextts2",
                    version=1,
                    speed=1.0,
                    pitch=0.0,
                    reference_audio_path=str(ref),
                    emotion_baseline="calm",
                    engine_params={},
                ),
                delivery_notes={"pace": "moderate", "intensity": "medium"},
                tenor_mood_tone="warm",
                sample_rate=48000,
            ),
            dest,
        )
        assert dest.is_file()
        assert result.duration_ms > 0
        assert out_calls
        assert out_calls[0]["text"] == "Hello there."
        assert out_calls[0]["spk_audio_prompt"] == str(ref.resolve())
    finally:
        server.shutdown()


def test_missing_reference_raises(tmp_path: Path) -> None:
    syn = IndexTTS2Synthesizer(endpoint="http://127.0.0.1:9", sample_rate=48000)
    with pytest.raises(IndexTTS2Error, match="reference_audio_path"):
        syn.synthesize(
            SynthRequest(
                text="x",
                voice=VoiceParams(
                    profile_id="vp1",
                    name="X",
                    engine="indextts2",
                    version=1,
                    speed=1.0,
                    pitch=0.0,
                    reference_audio_path=None,
                    emotion_baseline=None,
                    engine_params={},
                ),
                delivery_notes={},
                tenor_mood_tone="",
                sample_rate=48000,
            ),
            tmp_path / "o.wav",
        )
