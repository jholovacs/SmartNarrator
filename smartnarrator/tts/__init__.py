"""TTS engine adapters."""

from smartnarrator.tts.base import SynthRequest, SynthResult, Synthesizer, VoiceParams
from smartnarrator.tts.factory import get_synthesizer
from smartnarrator.tts.indextts2 import IndexTTS2Synthesizer
from smartnarrator.tts.stub import StubSynthesizer

__all__ = [
    "IndexTTS2Synthesizer",
    "SynthRequest",
    "SynthResult",
    "Synthesizer",
    "StubSynthesizer",
    "VoiceParams",
    "get_synthesizer",
]
