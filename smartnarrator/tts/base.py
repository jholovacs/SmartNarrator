"""TTS synthesizer protocol."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol


@dataclass(frozen=True)
class VoiceParams:
    profile_id: str
    name: str
    engine: str
    version: int
    speed: float
    pitch: float
    reference_audio_path: str | None
    emotion_baseline: str | None
    engine_params: dict[str, Any]
    reference_bank: dict[str, str] | None = None
    is_narrator: bool = False
    voice_design_prompt: str | None = None


@dataclass(frozen=True)
class SynthRequest:
    text: str
    voice: VoiceParams
    delivery_notes: dict[str, Any]
    tenor_mood_tone: str
    sample_rate: int
    # Acting direction (see smartnarrator.acting); engines that cannot act ignore it.
    acting: dict[str, Any] | None = None
    # Breath pauses from ‖ marks (smartnarrator.tts.pauses); `text` has the marks removed.
    pauses: tuple[dict[str, int], ...] = ()


@dataclass(frozen=True)
class SynthResult:
    wav_path: Path
    duration_ms: int
    sample_rate: int


class Synthesizer(Protocol):
    """Engine adapter. Real engines (Fish Speech, etc.) plug in here later."""

    engine_name: str

    def synthesize(self, request: SynthRequest, dest: Path) -> SynthResult:
        """Write a WAV to dest and return duration metadata."""
        ...
