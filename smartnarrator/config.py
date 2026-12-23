"""Load and validate config.yaml."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


DEFAULT_CONFIG_PATHS = (
    Path("config.yaml"),
    Path("config.example.yaml"),
)


@dataclass(frozen=True)
class LlmConfig:
    base_url: str = "http://localhost:11434/v1"
    model_name: str = "llama3.2"
    num_ctx: int = 8192
    temperature: float = 0.0
    json_mode: str = "json_object"
    timeout_s: float = 120.0
    max_retries: int = 3
    # Sent as a Bearer token when non-empty (Ollama ignores it; hosted APIs need it).
    api_key: str = ""

    def __post_init__(self) -> None:
        temp = min(0.1, max(0.0, float(self.temperature)))
        object.__setattr__(self, "temperature", temp)
        if self.json_mode not in {"schema", "json_object", "prompt_only"}:
            raise ValueError(f"invalid llm.json_mode: {self.json_mode}")


@dataclass(frozen=True)
class IngestConfig:
    max_chunk_chars: int = 4000
    synthesize_frontmatter: bool = False
    chapter_heading_patterns: tuple[str, ...] = (
        r"(?im)^chapter\s+(\d+|[ivxlcdm]+)\b.*$",
        r"(?im)^#{1,3}\s+chapter\s+.+$",
        r"(?im)^part\s+(\d+|[ivxlcdm]+)\b.*$",
    )
    scene_break_patterns: tuple[str, ...] = (
        r"(?m)^\s*\*{3,}\s*$",
        r"(?m)^\s*-{3,}\s*$",
        r"(?m)^\s*(?:\*\s*){3,}$",
    )
    frontmatter_title_patterns: tuple[str, ...] = (
        r"(?i)^(copyright|dedication|epigraph|acknowledg(e)?ments|contents|"
        r"table of contents|title page|about the author)\b",
    )


@dataclass(frozen=True)
class NormalizeConfig:
    heteronyms: bool = True
    numbers: bool = True
    abbreviations: bool = True
    heteronym_words: tuple[str, ...] = (
        "read",
        "lead",
        "wind",
        "tear",
        "bow",
        "live",
        "minute",
        "bass",
        "record",
        "object",
        "close",
        "desert",
        "refuse",
    )


TRANSFER_MODES = ("auto", "path", "upload")


@dataclass(frozen=True)
class TtsConfig:
    engine: str = "stub"  # stub | indextts2
    endpoint: str | None = None  # e.g. http://127.0.0.1:9880 for IndexTTS server
    sample_rate: int = 48000
    model_dir: str | None = None  # optional in-process IndexTTS checkpoints dir
    cfg_path: str | None = None
    version: str = "2.5"  # 2 | 2.5 | auto
    use_fp16: bool = True
    use_bf16: bool = True
    timeout_s: float = 300.0
    # How audio reaches the server: path (shared filesystem), upload (send/receive
    # WAV bytes; works across machines), or auto (upload unless endpoint is localhost).
    transfer: str = "auto"

    def __post_init__(self) -> None:
        if self.transfer not in TRANSFER_MODES:
            raise ValueError(f"tts.transfer must be one of {', '.join(TRANSFER_MODES)}")


@dataclass(frozen=True)
class VoiceDesignConfig:
    """Qwen3-TTS VoiceDesign (cast-voices takes): local subprocess or a remote server."""

    # null = run the worker locally from vendor/qwen-tts; else e.g. http://mac-studio:9881
    endpoint: str | None = None
    device: str = "auto"  # auto | cuda:0 | mps | cpu (local worker only)
    timeout_s: float = 1800.0


@dataclass(frozen=True)
class MasteringConfig:
    target_lufs: float = -23.0
    true_peak_dbfs: float = -3.0
    lra: float = 11.0
    gap_ms: int = 250
    output_format: str = "wav"
    keep_chapter_wavs: bool = False
    normalize_beats: bool = True
    trim_silence: bool = True
    silence_threshold_db: float = -55.0


@dataclass(frozen=True)
class PipelineConfig:
    stop_after: str = "awaiting_review"
    continue_on_chunk_failure: bool = True
    prompt_version: str = "v1"
    allow_unknown_speakers: bool = False
    # "preparse": deterministic spans + fast-path tags, LLM only as tie-breaker.
    # "legacy": LLM extracts spans (Pass 1) and assembles beats (Pass 2).
    analysis_mode: str = "preparse"
    llm_mood_tagging: bool = True
    use_spacy: bool = True
    director_context_before: int = 4
    director_context_after: int = 2
    director_fallback: bool = True
    # Ollama model for the director pass only (e.g. an abliterated build);
    # None uses llm.model_name.
    director_model: str | None = None


@dataclass(frozen=True)
class CastingConfig:
    """AI voice casting LLM (separate from llm.model_name / its 0.1 temperature clamp)."""

    model_name: str = "qwen3:14b"
    temperature: float = 0.2
    # Retries after the first call; each retry carries the exact validation errors.
    max_retries: int = 1

    def __post_init__(self) -> None:
        if not str(self.model_name).strip():
            raise ValueError("casting.model_name must be non-empty")
        if not 0.0 <= float(self.temperature) <= 1.0:
            raise ValueError("casting.temperature must be between 0 and 1")
        if int(self.max_retries) < 0:
            raise ValueError("casting.max_retries must be >= 0")


@dataclass(frozen=True)
class PathsConfig:
    work_dir: Path = field(default_factory=lambda: Path("work"))


@dataclass(frozen=True)
class AppConfig:
    llm: LlmConfig = field(default_factory=LlmConfig)
    ingest: IngestConfig = field(default_factory=IngestConfig)
    normalize: NormalizeConfig = field(default_factory=NormalizeConfig)
    tts: TtsConfig = field(default_factory=TtsConfig)
    mastering: MasteringConfig = field(default_factory=MasteringConfig)
    pipeline: PipelineConfig = field(default_factory=PipelineConfig)
    casting: CastingConfig = field(default_factory=CastingConfig)
    voicedesign: VoiceDesignConfig = field(default_factory=VoiceDesignConfig)
    paths: PathsConfig = field(default_factory=PathsConfig)

    def to_snapshot(self) -> dict[str, Any]:
        """JSON-serializable snapshot for pipeline_jobs.config_snapshot."""
        return {
            "llm": self.llm.__dict__,
            "ingest": {
                **{k: v for k, v in self.ingest.__dict__.items() if k != "chapter_heading_patterns"},
                "chapter_heading_patterns": list(self.ingest.chapter_heading_patterns),
                "scene_break_patterns": list(self.ingest.scene_break_patterns),
                "frontmatter_title_patterns": list(self.ingest.frontmatter_title_patterns),
            },
            "normalize": {
                **{k: v for k, v in self.normalize.__dict__.items() if k != "heteronym_words"},
                "heteronym_words": list(self.normalize.heteronym_words),
            },
            "tts": self.tts.__dict__,
            "mastering": self.mastering.__dict__,
            "pipeline": self.pipeline.__dict__,
            "casting": self.casting.__dict__,
            "paths": {"work_dir": str(self.paths.work_dir)},
        }


def _section(data: dict[str, Any], key: str) -> dict[str, Any]:
    value = data.get(key, {})
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"config.{key} must be a mapping")
    return value


def load_config(path: Path | str | None = None) -> AppConfig:
    """Load config from path, or the first existing default path, or built-ins."""
    cfg_path: Path | None
    if path is not None:
        cfg_path = Path(path)
        if not cfg_path.is_file():
            raise FileNotFoundError(f"config not found: {cfg_path}")
    else:
        cfg_path = next((p for p in DEFAULT_CONFIG_PATHS if p.is_file()), None)

    raw: dict[str, Any] = {}
    if cfg_path is not None:
        with cfg_path.open(encoding="utf-8") as fh:
            loaded = yaml.safe_load(fh) or {}
        if not isinstance(loaded, dict):
            raise ValueError("config root must be a mapping")
        raw = loaded

    llm_raw = _section(raw, "llm")
    ingest_raw = _section(raw, "ingest")
    normalize_raw = _section(raw, "normalize")
    tts_raw = _section(raw, "tts")
    mastering_raw = _section(raw, "mastering")
    pipeline_raw = _section(raw, "pipeline")
    casting_raw = _section(raw, "casting")
    voicedesign_raw = _section(raw, "voicedesign")
    paths_raw = _section(raw, "paths")

    def as_tuple(key: str, default: tuple[str, ...], source: dict[str, Any]) -> tuple[str, ...]:
        if key not in source:
            return default
        value = source[key]
        if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
            raise ValueError(f"config value for {key} must be a list of strings")
        return tuple(value)

    ingest = IngestConfig(
        max_chunk_chars=int(ingest_raw.get("max_chunk_chars", 4000)),
        synthesize_frontmatter=bool(ingest_raw.get("synthesize_frontmatter", False)),
        chapter_heading_patterns=as_tuple(
            "chapter_heading_patterns", IngestConfig.chapter_heading_patterns, ingest_raw
        ),
        scene_break_patterns=as_tuple(
            "scene_break_patterns", IngestConfig.scene_break_patterns, ingest_raw
        ),
        frontmatter_title_patterns=as_tuple(
            "frontmatter_title_patterns",
            IngestConfig.frontmatter_title_patterns,
            ingest_raw,
        ),
    )

    normalize = NormalizeConfig(
        heteronyms=bool(normalize_raw.get("heteronyms", True)),
        numbers=bool(normalize_raw.get("numbers", True)),
        abbreviations=bool(normalize_raw.get("abbreviations", True)),
        heteronym_words=as_tuple(
            "heteronym_words", NormalizeConfig.heteronym_words, normalize_raw
        ),
    )

    work_dir = Path(paths_raw.get("work_dir", "work"))

    return AppConfig(
        llm=LlmConfig(**{k: llm_raw[k] for k in LlmConfig.__dataclass_fields__ if k in llm_raw}),
        ingest=ingest,
        normalize=normalize,
        tts=TtsConfig(**{k: tts_raw[k] for k in TtsConfig.__dataclass_fields__ if k in tts_raw}),
        mastering=MasteringConfig(
            **{k: mastering_raw[k] for k in MasteringConfig.__dataclass_fields__ if k in mastering_raw}
        ),
        pipeline=PipelineConfig(
            **{k: pipeline_raw[k] for k in PipelineConfig.__dataclass_fields__ if k in pipeline_raw}
        ),
        casting=CastingConfig(
            **{k: casting_raw[k] for k in CastingConfig.__dataclass_fields__ if k in casting_raw}
        ),
        voicedesign=VoiceDesignConfig(
            **{
                k: voicedesign_raw[k]
                for k in VoiceDesignConfig.__dataclass_fields__
                if k in voicedesign_raw
            }
        ),
        paths=PathsConfig(work_dir=work_dir),
    )
