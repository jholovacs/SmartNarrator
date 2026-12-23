"""Resolve a Synthesizer from config."""

from __future__ import annotations

from smartnarrator.config import TtsConfig
from smartnarrator.tts.base import Synthesizer
from smartnarrator.tts.indextts2 import IndexTTS2Synthesizer
from smartnarrator.tts.stub import StubSynthesizer


def get_synthesizer(config: TtsConfig) -> Synthesizer:
    engine = (config.engine or "stub").casefold().replace("_", "").replace("-", "")
    if engine == "stub":
        return StubSynthesizer(sample_rate=config.sample_rate)
    if engine in {"indextts2", "indextts25", "indextts"}:
        from smartnarrator.tts.paths import DEFAULT_ENDPOINT, resolve_model_dir

        # Prefer HTTP to `indextts-serve`. In-process only when model_dir is set
        # and endpoint is explicitly empty string.
        if config.model_dir and config.endpoint == "":
            endpoint = None
            model_dir: str | None = config.model_dir
        elif config.model_dir and not config.endpoint:
            # model_dir alone → in-process if importable, else still need server.
            endpoint = None
            model_dir = config.model_dir
        else:
            endpoint = config.endpoint or DEFAULT_ENDPOINT
            model_dir = None
            if not endpoint and not model_dir:
                resolved = resolve_model_dir(config.version)
                model_dir = str(resolved) if resolved else None

        return IndexTTS2Synthesizer(
            endpoint=endpoint,
            model_dir=model_dir,
            cfg_path=config.cfg_path,
            sample_rate=config.sample_rate,
            use_fp16=config.use_fp16,
            use_bf16=config.use_bf16,
            version=config.version,
            timeout_s=config.timeout_s,
            transfer=config.transfer,
            max_chunk_chars=config.max_chunk_chars,
            chunk_gap_ms=config.chunk_gap_ms,
        )
    raise ValueError(
        f"unknown tts.engine {config.engine!r}; supported: stub, indextts2"
    )
