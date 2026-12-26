from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import numpy as np

from smartnarrator.tts.base import SynthRequest, VoiceParams
from smartnarrator.tts.indextts2 import IndexTTS2Synthesizer
from smartnarrator.tts.pauses import PAUSE_MS, rebase_pauses, split_pause_marks
from smartnarrator.tts.stub import write_silent_wav

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import performance  # noqa: E402


def test_split_pause_marks_strips_and_indexes_words() -> None:
    clean, pauses = split_pause_marks("I ask. \u2016 sil-VESS-ter rubs his beard.")
    assert clean == "I ask. sil-VESS-ter rubs his beard."
    assert pauses == [{"after_word": 1, "ms": PAUSE_MS}]


def test_split_pause_marks_repeats_lengthen_and_edges_drop() -> None:
    clean, pauses = split_pause_marks("\u2016 Wait\u2016\u2016 what? \u2016", pause_ms=300)
    assert clean == "Wait what?"
    assert pauses == [{"after_word": 0, "ms": 600}]


def test_split_pause_marks_without_marks_is_identity() -> None:
    assert split_pause_marks("Plain line.") == ("Plain line.", [])


def test_rebase_pauses_per_chunk() -> None:
    pieces = ["One two three.", "Four five six."]
    pauses = [{"after_word": 0, "ms": 300}, {"after_word": 2, "ms": 300}, {"after_word": 4, "ms": 350}]
    assert rebase_pauses(pauses, pieces) == [
        [{"after_word": 0, "ms": 300}],
        [{"after_word": 1, "ms": 350}],
    ]


def test_insert_pauses_widens_gap_to_requested_length(monkeypatch) -> None:
    sr = 1000
    tone = np.ones(500, dtype=np.float32) * 0.5
    wav = np.concatenate([tone, np.zeros(50, dtype=np.float32), tone])
    # "ab cd": letters a,b end at 0.5 s; c,d start at 0.55 s
    times = [(0.0, 0.25), (0.25, 0.5), (0.55, 0.8), (0.8, 1.05)]
    bounds = [("ab", 0, 2), ("cd", 2, 4)]
    monkeypatch.setattr(performance, "align_chars", lambda *_: (times, bounds))
    out, applied, warnings = performance.insert_pauses(wav, sr, "ab cd", [{"after_word": 0, "ms": 350}])
    assert applied == 1 and not warnings
    assert len(out) == len(wav) + 300
    silent = np.flatnonzero(np.abs(out) < 1e-6)
    assert silent.size >= 340


def test_insert_pauses_skips_when_gap_already_long(monkeypatch) -> None:
    times = [(0.0, 0.2), (0.8, 1.0)]
    monkeypatch.setattr(performance, "align_chars", lambda *_: (times, [("a", 0, 1), ("b", 1, 2)]))
    wav = np.zeros(1000, dtype=np.float32)
    out, applied, _ = performance.insert_pauses(wav, 1000, "a b", [{"after_word": 0, "ms": 350}])
    assert applied == 0 and len(out) == 1000


def test_http_sends_clean_text_and_pauses(tmp_path: Path) -> None:
    ref = tmp_path / "ref.wav"
    write_silent_wav(ref, duration_ms=200)
    bodies: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])).decode("utf-8"))
            bodies.append(body)
            write_silent_wav(Path(body["output_path"]), duration_ms=300)
            data = json.dumps({"ok": True, "output_path": body["output_path"], "pauses_applied": 1}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args) -> None:  # noqa: ANN002
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        text, pauses = split_pause_marks("I ask. \u2016 He shrugs.")
        IndexTTS2Synthesizer(endpoint=f"http://127.0.0.1:{server.server_address[1]}", transfer="path").synthesize(
            SynthRequest(
                text=text,
                pauses=tuple(pauses),
                voice=VoiceParams(
                    profile_id="vp1", name="N", engine="indextts2", version=1, speed=1.0, pitch=0.0,
                    reference_audio_path=str(ref), emotion_baseline="calm", engine_params={},
                ),
                delivery_notes={},
                tenor_mood_tone="neutral",
                sample_rate=48000,
            ),
            tmp_path / "out.wav",
        )
    finally:
        server.shutdown()
    assert bodies[0]["text"] == "I ask. He shrugs."
    assert bodies[0]["pauses"] == [{"after_word": 1, "ms": PAUSE_MS}]
