"""Deterministic silent-WAV stub synthesizer (no network, no model)."""

from __future__ import annotations

import wave
from pathlib import Path

from smartnarrator.tts.base import SynthRequest, SynthResult


def _duration_ms(text: str) -> int:
    """Deterministic duration from text length (~15 chars/sec speaking rate)."""
    chars = max(1, len(text.strip()) or 1)
    # ~67 ms per character ≈ 15 chars/s; floor 80 ms so tiny beats still have a gap.
    return max(80, int(chars * 67))


def write_silent_wav(
    dest: Path,
    *,
    duration_ms: int,
    sample_rate: int = 48000,
    sample_width: int = 3,
) -> None:
    """Write a mono silent PCM WAV (default 48 kHz 24-bit)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    n_frames = max(1, int(sample_rate * duration_ms / 1000))
    silence = b"\x00" * (sample_width * n_frames)
    with wave.open(str(dest), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(sample_width)
        wf.setframerate(sample_rate)
        wf.writeframes(silence)


def read_wav_duration_ms(path: Path) -> int:
    with wave.open(str(path), "rb") as wf:
        frames = wf.getnframes()
        rate = wf.getframerate() or 1
        return int(round(1000 * frames / rate))


class StubSynthesizer:
    """Writes a silent WAV whose duration depends only on text length."""

    engine_name = "stub"

    def __init__(self, sample_rate: int = 48000) -> None:
        self.sample_rate = sample_rate

    def synthesize(self, request: SynthRequest, dest: Path) -> SynthResult:
        duration_ms = _duration_ms(request.text)
        speed = request.voice.speed or 1.0
        if speed > 0 and abs(speed - 1.0) > 1e-6:
            duration_ms = max(40, int(duration_ms / speed))
        rate = request.sample_rate or self.sample_rate
        write_silent_wav(dest, duration_ms=duration_ms, sample_rate=rate)
        return SynthResult(wav_path=dest, duration_ms=duration_ms, sample_rate=rate)
