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


JSON_MODES = ("schema", "json_object", "prompt_only")
LLM_ROLES = ("default", "analysis", "director", "casting", "normalize", "proof", "acting")


def _normalize_endpoints(
    base_url: str | None,
    base_urls: tuple[str, ...] | list[str] = (),
) -> tuple[str, ...]:
    """Ordered, deduplicated `/v1` base URLs from `base_urls` or comma-split `base_url`."""
    raw_items: list[str] = list(base_urls) if base_urls else (str(base_url or "").split(","))
    seen: dict[str, None] = {}
    for item in raw_items:
        cleaned = str(item or "").strip().rstrip("/")
        if cleaned:
            seen.setdefault(cleaned, None)
    return tuple(seen.keys())


@dataclass(frozen=True)
class LlmConfig:
    base_url: str = "http://localhost:11434/v1"
    # Optional pool of OpenAI-compatible `/v1` endpoints hosting `model_name`.
    # Concurrent calls distribute across them (least-in-flight + round-robin).
    base_urls: tuple[str, ...] = ()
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
        if self.base_urls is None:
            object.__setattr__(self, "base_urls", ())
        elif isinstance(self.base_urls, list):
            object.__setattr__(self, "base_urls", tuple(str(x) for x in self.base_urls))
        if self.json_mode not in JSON_MODES:
            raise ValueError(f"invalid llm.json_mode: {self.json_mode}")
        if not _normalize_endpoints(self.base_url, self.base_urls):
            raise ValueError("llm.base_url (or base_urls) must contain at least one URL")

    @property
    def endpoints(self) -> tuple[str, ...]:
        """All configured `/v1` base URLs for this LLM role (at least one)."""
        return _normalize_endpoints(self.base_url, self.base_urls)


@dataclass(frozen=True)
class LlmRoleConfig:
    """Optional per-role LLM server/model override; `None` fields inherit from `llm`."""

    base_url: str | None = None
    base_urls: tuple[str, ...] = ()
    api_key: str | None = None
    model_name: str | None = None
    num_ctx: int | None = None
    temperature: float | None = None
    json_mode: str | None = None
    timeout_s: float | None = None
    max_retries: int | None = None

    def __post_init__(self) -> None:
        if self.base_urls is None:
            object.__setattr__(self, "base_urls", ())
        elif isinstance(self.base_urls, list):
            object.__setattr__(self, "base_urls", tuple(str(x) for x in self.base_urls))
        if self.json_mode is not None and self.json_mode not in JSON_MODES:
            raise ValueError(f"invalid role json_mode: {self.json_mode}")
        if self.temperature is not None and not 0.0 <= float(self.temperature) <= 1.0:
            raise ValueError("role temperature must be between 0 and 1")
        if self.max_retries is not None and int(self.max_retries) < 0:
            raise ValueError("role max_retries must be >= 0")

    def has_server_override(self) -> bool:
        """True when this role points at its own server/auth/runtime settings."""
        return any(
            (
                bool((self.base_url or "").strip()),
                bool(self.base_urls),
                self.api_key is not None,
                self.num_ctx is not None,
                self.json_mode is not None,
                self.timeout_s is not None,
                self.max_retries is not None,
            )
        )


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
    # Optional dedicated LLM server/model for heteronym disambiguation; null inherits `llm`.
    llm_base_url: str | None = None
    llm_base_urls: tuple[str, ...] = ()
    llm_api_key: str | None = None
    llm_model_name: str | None = None
    llm_timeout_s: float | None = None
    llm_max_retries: int | None = None

    def __post_init__(self) -> None:
        if self.llm_base_urls is None:
            object.__setattr__(self, "llm_base_urls", ())
        elif isinstance(self.llm_base_urls, list):
            object.__setattr__(self, "llm_base_urls", tuple(str(x) for x in self.llm_base_urls))
        if self.llm_max_retries is not None and int(self.llm_max_retries) < 0:
            raise ValueError("normalize.llm_max_retries must be >= 0")


TRANSFER_MODES = ("auto", "path", "upload")
LOCAL_VOICEDESIGN_ENDPOINT = "http://127.0.0.1:9881"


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
    # Long beats (whole paragraphs) are spoken in sentence-sized pieces and joined: a request
    # of ~300 characters can exhaust memory on the Mac (MPS) TTS server. 0 disables chunking.
    max_chunk_chars: int = 260
    chunk_gap_ms: int = 140
    # Acted performances: Qwen3-TTS acts beats that carry acting direction, then the IndexTTS
    # server converts the read into the character's voice and applies word/syllable stress.
    # acting_endpoint defaults to voicedesign.endpoint, or a VoiceDesign server on this machine
    # (LOCAL_VOICEDESIGN_ENDPOINT, started by `make serve-engines`) when that is null.
    acting: bool = False
    acting_endpoint: str | None = None
    acting_timeout_s: float = 600.0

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
    # Optional dedicated server/auth/runtime; null fields inherit from `llm`.
    base_url: str | None = None
    base_urls: tuple[str, ...] = ()
    api_key: str | None = None
    num_ctx: int | None = None
    json_mode: str | None = None
    timeout_s: float | None = None

    def __post_init__(self) -> None:
        if self.base_urls is None:
            object.__setattr__(self, "base_urls", ())
        elif isinstance(self.base_urls, list):
            object.__setattr__(self, "base_urls", tuple(str(x) for x in self.base_urls))
        if not str(self.model_name).strip():
            raise ValueError("casting.model_name must be non-empty")
        if not 0.0 <= float(self.temperature) <= 1.0:
            raise ValueError("casting.temperature must be between 0 and 1")
        if int(self.max_retries) < 0:
            raise ValueError("casting.max_retries must be >= 0")
        if self.json_mode is not None and self.json_mode not in JSON_MODES:
            raise ValueError(f"invalid casting.json_mode: {self.json_mode}")


@dataclass(frozen=True)
class PathsConfig:
    work_dir: Path = field(default_factory=lambda: Path("work"))


def _resolve_role_llm(base: LlmConfig, role: LlmRoleConfig, *, fallback_model: str | None = None) -> LlmConfig:
    """Merge an `LlmRoleConfig` over `base`, keeping `base` wherever `role` is unset."""
    if role.base_urls:
        base_urls = role.base_urls
        base_url = (role.base_url or role.base_urls[0]).strip()
    elif (role.base_url or "").strip():
        base_url = role.base_url.strip()  # type: ignore[union-attr]
        base_urls = ()
    else:
        base_url = base.base_url
        base_urls = base.base_urls
    model = (role.model_name or "").strip() or (fallback_model or "").strip() or base.model_name
    return LlmConfig(
        base_url=base_url,
        base_urls=base_urls,
        model_name=model,
        num_ctx=base.num_ctx if role.num_ctx is None else int(role.num_ctx),
        temperature=base.temperature if role.temperature is None else float(role.temperature),
        json_mode=base.json_mode if role.json_mode is None else role.json_mode,
        timeout_s=base.timeout_s if role.timeout_s is None else float(role.timeout_s),
        max_retries=base.max_retries if role.max_retries is None else int(role.max_retries),
        api_key=base.api_key if role.api_key is None else role.api_key,
    )


def _redact_llm_dict(d: dict[str, Any]) -> dict[str, Any]:
    out = dict(d)
    for key in ("base_urls", "llm_base_urls"):
        if key in out and isinstance(out[key], tuple):
            out[key] = list(out[key])
    for key in ("api_key", "llm_api_key"):
        if out.get(key):
            out[key] = "***"
    return out


@dataclass(frozen=True)
class AppConfig:
    llm: LlmConfig = field(default_factory=LlmConfig)
    director: LlmRoleConfig = field(default_factory=LlmRoleConfig)
    proof: LlmRoleConfig = field(default_factory=LlmRoleConfig)
    acting: LlmRoleConfig = field(default_factory=LlmRoleConfig)
    ingest: IngestConfig = field(default_factory=IngestConfig)
    normalize: NormalizeConfig = field(default_factory=NormalizeConfig)
    tts: TtsConfig = field(default_factory=TtsConfig)
    mastering: MasteringConfig = field(default_factory=MasteringConfig)
    pipeline: PipelineConfig = field(default_factory=PipelineConfig)
    casting: CastingConfig = field(default_factory=CastingConfig)
    voicedesign: VoiceDesignConfig = field(default_factory=VoiceDesignConfig)
    paths: PathsConfig = field(default_factory=PathsConfig)

    def llm_for(self, role: str = "default") -> LlmConfig:
        """Resolved `LlmConfig` for `default` | `analysis` | `director` | `casting` | `normalize` | `proof`."""
        if role in ("default", "analysis"):
            return self.llm
        if role == "director":
            return _resolve_role_llm(
                self.llm, self.director, fallback_model=self.pipeline.director_model
            )
        if role == "casting":
            role_cfg = LlmRoleConfig(
                base_url=self.casting.base_url,
                base_urls=self.casting.base_urls,
                api_key=self.casting.api_key,
                model_name=self.casting.model_name,
                num_ctx=self.casting.num_ctx,
                temperature=self.casting.temperature,
                json_mode=self.casting.json_mode,
                timeout_s=self.casting.timeout_s,
                max_retries=self.casting.max_retries,
            )
            return _resolve_role_llm(self.llm, role_cfg)
        if role == "normalize":
            role_cfg = LlmRoleConfig(
                base_url=self.normalize.llm_base_url,
                base_urls=self.normalize.llm_base_urls,
                api_key=self.normalize.llm_api_key,
                model_name=self.normalize.llm_model_name,
                timeout_s=self.normalize.llm_timeout_s,
                max_retries=self.normalize.llm_max_retries,
            )
            return _resolve_role_llm(self.llm, role_cfg)
        if role == "proof":
            return _resolve_role_llm(self.llm, self.proof)
        if role == "acting":
            return _resolve_role_llm(self.llm, self.acting)
        raise ValueError(f"unknown LLM role {role!r}; expected one of {', '.join(LLM_ROLES)}")

    def director_temperature(self) -> float:
        """Director runs deterministic (0.0) unless `director.temperature` overrides it."""
        return 0.0 if self.director.temperature is None else float(self.director.temperature)

    def to_snapshot(self) -> dict[str, Any]:
        """JSON-serializable snapshot for pipeline_jobs.config_snapshot."""
        return {
            "llm": _redact_llm_dict(self.llm.__dict__),
            "director": _redact_llm_dict(self.director.__dict__),
            "proof": _redact_llm_dict(self.proof.__dict__),
            "acting": _redact_llm_dict(self.acting.__dict__),
            "ingest": {
                **{k: v for k, v in self.ingest.__dict__.items() if k != "chapter_heading_patterns"},
                "chapter_heading_patterns": list(self.ingest.chapter_heading_patterns),
                "scene_break_patterns": list(self.ingest.scene_break_patterns),
                "frontmatter_title_patterns": list(self.ingest.frontmatter_title_patterns),
            },
            "normalize": _redact_llm_dict(
                {
                    **{k: v for k, v in self.normalize.__dict__.items() if k != "heteronym_words"},
                    "heteronym_words": list(self.normalize.heteronym_words),
                }
            ),
            "tts": self.tts.__dict__,
            "mastering": self.mastering.__dict__,
            "pipeline": self.pipeline.__dict__,
            "casting": _redact_llm_dict(self.casting.__dict__),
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

    llm_raw = dict(_section(raw, "llm"))
    if llm_raw.get("api_key") is None and "api_key" in llm_raw:
        llm_raw["api_key"] = ""
    director_raw = _section(raw, "director")
    proof_raw = _section(raw, "proof")
    acting_raw = _section(raw, "acting")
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

    norm_llm_keys = (
        "llm_base_url",
        "llm_base_urls",
        "llm_api_key",
        "llm_model_name",
        "llm_timeout_s",
        "llm_max_retries",
    )
    normalize = NormalizeConfig(
        heteronyms=bool(normalize_raw.get("heteronyms", True)),
        numbers=bool(normalize_raw.get("numbers", True)),
        abbreviations=bool(normalize_raw.get("abbreviations", True)),
        heteronym_words=as_tuple(
            "heteronym_words", NormalizeConfig.heteronym_words, normalize_raw
        ),
        **{k: normalize_raw[k] for k in norm_llm_keys if k in normalize_raw},
    )

    work_dir = Path(paths_raw.get("work_dir", "work"))

    return AppConfig(
        llm=LlmConfig(**{k: llm_raw[k] for k in LlmConfig.__dataclass_fields__ if k in llm_raw}),
        director=LlmRoleConfig(
            **{k: director_raw[k] for k in LlmRoleConfig.__dataclass_fields__ if k in director_raw}
        ),
        proof=LlmRoleConfig(
            **{k: proof_raw[k] for k in LlmRoleConfig.__dataclass_fields__ if k in proof_raw}
        ),
        acting=LlmRoleConfig(
            **{k: acting_raw[k] for k in LlmRoleConfig.__dataclass_fields__ if k in acting_raw}
        ),
        ingest=ingest,
        normalize=normalize,
        tts=TtsConfig(
            **{
                k: v
                for k, v in {
                    **tts_raw,
                    "acting_endpoint": tts_raw.get("acting_endpoint")
                    or voicedesign_raw.get("endpoint")
                    or LOCAL_VOICEDESIGN_ENDPOINT,
                }.items()
                if k in TtsConfig.__dataclass_fields__
            }
        ),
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
