"""Map SmartNarrator beat delivery metadata → mood buckets, reference clips, and IndexTTS emotion controls."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

CANONICAL_MOOD_BUCKETS: tuple[str, ...] = (
    "neutral",
    "calm",
    "tense",
    "angry",
    "whisper",
    "amused",
    "urgent",
    "sad",
)

# IndexTTS emotion vector order:
# [happy, angry, sad, afraid, disgusted, melancholic, surprised, calm]
_KEYWORD_VECTORS: dict[str, list[float]] = {
    "happy": [0.8, 0.0, 0.0, 0.0, 0.0, 0.0, 0.15, 0.0],
    "joyful": [0.8, 0.0, 0.0, 0.0, 0.0, 0.0, 0.15, 0.0],
    "amused": [0.75, 0.0, 0.0, 0.0, 0.0, 0.0, 0.2, 0.0],
    "excited": [0.6, 0.0, 0.0, 0.0, 0.0, 0.0, 0.35, 0.0],
    "angry": [0.0, 0.85, 0.0, 0.0, 0.1, 0.0, 0.05, 0.0],
    "furious": [0.0, 0.9, 0.0, 0.0, 0.1, 0.0, 0.0, 0.0],
    "sad": [0.0, 0.0, 0.75, 0.0, 0.0, 0.2, 0.0, 0.0],
    "sorrow": [0.0, 0.0, 0.65, 0.0, 0.0, 0.3, 0.0, 0.0],
    "afraid": [0.0, 0.0, 0.0, 0.8, 0.0, 0.1, 0.1, 0.0],
    "fear": [0.0, 0.0, 0.0, 0.8, 0.0, 0.1, 0.1, 0.0],
    "scared": [0.0, 0.0, 0.0, 0.8, 0.0, 0.1, 0.1, 0.0],
    "disgust": [0.0, 0.1, 0.0, 0.0, 0.8, 0.1, 0.0, 0.0],
    "melancholy": [0.0, 0.0, 0.3, 0.0, 0.0, 0.65, 0.0, 0.0],
    "surprised": [0.1, 0.0, 0.0, 0.1, 0.0, 0.0, 0.8, 0.0],
    "calm": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.85],
    "neutral": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.85],
    "gentle": [0.25, 0.0, 0.0, 0.0, 0.0, 0.05, 0.0, 0.55],
    "warm": [0.35, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.5],
    "tense": [0.0, 0.2, 0.0, 0.55, 0.0, 0.1, 0.15, 0.0],
    "urgent": [0.0, 0.3, 0.0, 0.4, 0.0, 0.0, 0.3, 0.0],
    "whisper": [0.0, 0.0, 0.05, 0.2, 0.0, 0.3, 0.0, 0.3],
}

_NARRATOR_DEFAULT_MOODS = frozenset(
    {
        "",
        "neutral",
        "calm",
        "narration",
        "default",
        "steady",
        "composed",
        "measured",
        "even",
        "matter-of-fact",
    }
)

_WHISPER_CUES = (
    "whisper",
    "murmur",
    "hushed",
    "under breath",
    "under her breath",
    "under his breath",
    "sotto voce",
)
_ANGRY_CUES = (
    "angry",
    "anger",
    "furious",
    "fury",
    "rage",
    "enraged",
    "irate",
    "outraged",
    "hostile",
    "snarl",
    "snapped",
    "barked",
    "bellow",
    "scream",
    "yell",
    "seeth",
    "livid",
    "aggress",
    "fierce",
    "scorn",
    "contempt",
    "disgust",
    "vitriol",
    "venom",
)
_CONFRONTATION_CUES = (
    "confront",
    "argument",
    "defiant",
    "annoy",
    "irritat",
    "frustrat",
    "bitterly",
    "bitterness",
    "resent",
    "accusing",
    "harsh",
    "sharp",
    "cold",
    "stern",
    "glar",
    "scoff",
    "sneer",
)
_URGENT_CUES = (
    "urgent",
    "urgency",
    "frantic",
    "panic",
    "desperate",
    "hurried",
    "rushed",
    "alarm",
    "plead",
    "beg",
    "insist",
    "breathless",
    "excited",
    "excitement",
)
_AMUSED_CUES = (
    "amused",
    "amusement",
    "playful",
    "teas",
    "smirk",
    "wry",
    "ironic",
    "chuckl",
    "laugh",
    "giggle",
    "cheerful",
    "happy",
    "joy",
    "lighthearted",
    "jok",
    "flirt",
    "banter",
    "sardonic",
    "humor",
    "delight",
    "grin",
    "quip",
)
_SAD_CUES = (
    "sad",
    "sorrow",
    "melanchol",
    "grief",
    "griev",
    "mourn",
    "tear",
    "cry",
    "sob",
    "weep",
    "heartbroken",
    "deject",
    "depress",
    "gloom",
    "bleak",
    "resign",
    "weary",
    "tired",
    "exhaust",
    "hurt",
    "lonely",
    "regret",
    "remorse",
    "bittersweet",
    "somber",
    "wistful",
    "defeat",
    "despair",
    "whimper",
)
_TENSE_CUES = (
    "tense",
    "tension",
    "nervous",
    "anxious",
    "uneasy",
    "afraid",
    "fear",
    "scared",
    "terrif",
    "dread",
    "wary",
    "guarded",
    "suspicio",
    "hesita",
    "uncertain",
    "stammer",
    "stutter",
    "shock",
    "startl",
    "defens",
    "grim",
    "strain",
    "stress",
    "tight",
    "doubt",
    "reluctan",
    "sheepish",
    "awkward",
    "uncomfortable",
    "confused",
    "disbelief",
    "surpris",
)
_CALM_CUES = (
    "calm",
    "serene",
    "peaceful",
    "gentle",
    "gently",
    "sooth",
    "warm",
    "soft",
    "steady",
    "measured",
    "composed",
    "relax",
    "tranquil",
    "reflective",
    "thoughtful",
    "tender",
    "reassur",
    "patient",
)
_NEUTRAL_CUES = (
    "neutral",
    "plain",
    "normal",
    "default",
    "flat",
    "deadpan",
    "stoic",
    "serious",
    "matter-of-fact",
    "curious",
    "assertive",
    "confident",
    "persistent",
)

_FINGERPRINT_CACHE: dict[tuple[str, int, int], str] = {}
_SKIP_BANK_DIRS = frozenset({"probes", "examples", "__pycache__"})


@dataclass(frozen=True)
class ResolvedReference:
    bucket: str
    path: Path | None
    source: str  # "bank:<bucket>" | "bank:neutral" | "bank:calm" | "legacy" | "none"
    matched_mood_clip: bool
    fingerprint: str | None


def file_audio_fingerprint(path: str | Path | None) -> str | None:
    """Return a fast mtime+size+sha256 fingerprint for an existing audio file."""
    if not path:
        return None
    p = Path(path)
    try:
        resolved = p.resolve()
        st = resolved.stat()
    except OSError:
        return None
    if not resolved.is_file():
        return None
    cache_key = (str(resolved), st.st_size, st.st_mtime_ns)
    cached = _FINGERPRINT_CACHE.get(cache_key)
    if cached is not None:
        return cached
    try:
        digest = hashlib.sha256(resolved.read_bytes()).hexdigest()[:16]
    except OSError:
        return None
    fp = f"{st.st_size}:{st.st_mtime_ns}:{digest}"
    if len(_FINGERPRINT_CACHE) > 512:
        _FINGERPRINT_CACHE.clear()
    _FINGERPRINT_CACHE[cache_key] = fp
    return fp


def normalize_reference_bank(bank: Mapping[str, Any] | None) -> dict[str, str]:
    """Keep canonical mood bucket keys with non-empty path strings."""
    if not isinstance(bank, Mapping):
        return {}
    out: dict[str, str] = {}
    allowed = set(CANONICAL_MOOD_BUCKETS)
    for k, v in bank.items():
        if v is None:
            continue
        key = str(k).strip().casefold()
        val = str(v).strip()
        if key in allowed and val:
            out[key] = val
    return out


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", value.casefold()).strip("_")
    return slug


def slot_slug_candidates(
    entity_key: str,
    canonical_name: str | None = None,
    *,
    is_narrator: bool = False,
) -> list[str]:
    """
    Directory slug candidates under `voices/<slot_slug>/` for a cast slot.

    Keeps narration slots (`Jenny (narration)` / `narrator`) strictly separate
    from dialogue slots (`Jenny (dialogue)` / `jenny`).
    """
    candidates: list[str] = []
    name_slug = _slugify(canonical_name or "")
    key_slug = _slugify(entity_key or "")
    if is_narrator:
        if name_slug and "narrat" in name_slug:
            candidates.append(name_slug)
        if key_slug and "narrat" in key_slug and key_slug not in candidates:
            candidates.append(key_slug)
        if "narrator" not in candidates:
            candidates.append("narrator")
    else:
        if name_slug and "narrat" not in name_slug:
            candidates.append(name_slug)
        if key_slug and key_slug != "narrator" and "narrat" not in key_slug:
            if key_slug not in candidates:
                candidates.append(key_slug)
    return candidates


def canonical_slot_slug(
    entity_key: str,
    canonical_name: str | None = None,
    *,
    is_narrator: bool = False,
) -> str:
    """The single `voices/<slot_slug>/` folder for a cast slot (first candidate)."""
    candidates = slot_slug_candidates(entity_key, canonical_name, is_narrator=is_narrator)
    return candidates[0] if candidates else _slugify(entity_key or "")


def discover_voice_banks(search_roots: Sequence[Path]) -> dict[str, dict[str, str]]:
    """
    Discover `voices/<slot_slug>/<mood>.wav` reference banks across search roots.

    Returns `{slot_slug: {mood: resolved_posix_path}}`.
    """
    banks: dict[str, dict[str, str]] = {}
    allowed = set(CANONICAL_MOOD_BUCKETS)
    for root in search_roots:
        if not root.is_dir():
            continue
        for sub in sorted(root.iterdir()):
            if not sub.is_dir():
                continue
            if sub.name.startswith("_") or sub.name.casefold() in _SKIP_BANK_DIRS:
                continue
            slug = _slugify(sub.name)
            if not slug:
                continue
            slot_map = banks.setdefault(slug, {})
            for wav in sorted(sub.glob("*.wav")):
                stem = _slugify(wav.stem)
                mood: str | None = None
                if stem in allowed:
                    mood = stem
                elif stem.startswith(slug + "_"):
                    tail = stem[len(slug) + 1 :]
                    if tail in allowed:
                        mood = tail
                if mood and mood not in slot_map:
                    slot_map[mood] = str(wav.resolve()).replace("\\", "/")
            if not slot_map:
                banks.pop(slug, None)
    return banks


def discover_slot_reference_bank(
    entity_key: str,
    *,
    canonical_name: str | None = None,
    is_narrator: bool = False,
    search_roots: Sequence[Path] = (),
) -> dict[str, str]:
    """Auto-discovered mood bank from the slot's canonical `voices/<slot_slug>/` only."""
    if not search_roots:
        return {}
    slug = canonical_slot_slug(entity_key, canonical_name, is_narrator=is_narrator)
    return dict(discover_voice_banks(search_roots).get(slug) or {})


def _has_any(text: str, cues: tuple[str, ...]) -> bool:
    return any(cue in text for cue in cues)


def _bucket_from_mood_text(
    tenor: str, *, intensity: str, shout: bool
) -> str | None:
    if not tenor:
        return None
    if _has_any(tenor, _WHISPER_CUES):
        return "whisper"
    if "bittersweet" in tenor:
        return "sad"
    if _has_any(tenor, _ANGRY_CUES):
        return "angry"
    if _has_any(tenor, _CONFRONTATION_CUES) or re.search(r"\bbitter\b", tenor):
        return "angry" if (intensity == "high" or shout) else "tense"
    if _has_any(tenor, _URGENT_CUES):
        return "urgent"
    if shout:
        return "angry"
    if _has_any(tenor, _AMUSED_CUES):
        return "amused"
    if _has_any(tenor, _SAD_CUES):
        return "sad"
    if _has_any(tenor, _TENSE_CUES):
        return "tense"
    if _has_any(tenor, _CALM_CUES):
        return "calm"
    if _has_any(tenor, _NEUTRAL_CUES):
        return "neutral"
    return None


def is_narrator_beat_overridden(
    tenor_mood_tone: str, delivery_notes: Mapping[str, Any] | None
) -> bool:
    """True when a narrator beat explicitly overrides the calm baseline."""
    delivery = delivery_notes or {}
    if bool(delivery.get("whisper")) or bool(delivery.get("shout")):
        return True
    tenor = (tenor_mood_tone or "").strip().casefold()
    return tenor not in _NARRATOR_DEFAULT_MOODS


def classify_mood_bucket(
    *,
    tenor_mood_tone: str = "",
    delivery_notes: Mapping[str, Any] | None = None,
    is_narrator: bool = False,
    emotion_baseline: str | None = None,
) -> str:
    """
    Map beat mood + delivery flags to one of `CANONICAL_MOOD_BUCKETS`.

    Narrator slots default to `calm` unless the beat explicitly overrides mood
    or delivery (`whisper`/`shout`).
    """
    delivery = delivery_notes or {}
    whisper = bool(delivery.get("whisper"))
    shout = bool(delivery.get("shout"))
    hesitation = bool(delivery.get("hesitation"))
    intensity = str(delivery.get("intensity") or "medium").casefold()
    pace = str(delivery.get("pace") or "moderate").casefold()
    tenor = (tenor_mood_tone or "").strip().casefold()

    if whisper or _has_any(tenor, _WHISPER_CUES):
        return "whisper"

    if is_narrator and not is_narrator_beat_overridden(tenor_mood_tone, delivery):
        return "calm"

    matched = _bucket_from_mood_text(tenor, intensity=intensity, shout=shout)
    if matched is not None:
        return matched

    if shout:
        return "angry"
    if hesitation:
        return "tense"
    if intensity == "high" and pace == "fast":
        return "urgent"
    if intensity == "high":
        return "tense"

    if is_narrator:
        return "calm"

    if not tenor and emotion_baseline:
        base = emotion_baseline.strip().casefold()
        if base not in {"", "calm", "neutral"}:
            base_match = _bucket_from_mood_text(
                base, intensity="medium", shout=False
            )
            if base_match:
                return base_match

    return "neutral"


def resolve_reference_clip(
    *,
    reference_audio_path: str | Path | None,
    reference_bank: Mapping[str, Any] | None = None,
    tenor_mood_tone: str = "",
    delivery_notes: Mapping[str, Any] | None = None,
    is_narrator: bool = False,
    emotion_baseline: str | None = None,
) -> ResolvedReference:
    """
    Select the reference WAV for a beat:
      1. `reference_bank[bucket]` if present and valid on disk
      2. `reference_bank["neutral"]` (and `reference_bank["calm"]` for narrators)
      3. Legacy `reference_audio_path`
    """
    bucket = classify_mood_bucket(
        tenor_mood_tone=tenor_mood_tone,
        delivery_notes=delivery_notes,
        is_narrator=is_narrator,
        emotion_baseline=emotion_baseline,
    )
    bank = normalize_reference_bank(reference_bank)

    direct = bank.get(bucket)
    if direct:
        p = Path(direct)
        if p.is_file():
            resolved = p.resolve()
            return ResolvedReference(
                bucket=bucket,
                path=resolved,
                source=f"bank:{bucket}",
                matched_mood_clip=True,
                fingerprint=file_audio_fingerprint(resolved),
            )

    fallbacks: list[tuple[str, str]] = []
    if bucket != "neutral":
        fallbacks.append(("neutral", "bank:neutral"))
    if is_narrator and bucket != "calm":
        fallbacks.append(("calm", "bank:calm"))

    for fb_key, fb_source in fallbacks:
        cand = bank.get(fb_key)
        if cand:
            p = Path(cand)
            if p.is_file():
                resolved = p.resolve()
                if bucket == "whisper":
                    from smartnarrator.audio.refprep import ensure_whisper_clip_for_ref

                    derived = ensure_whisper_clip_for_ref(resolved)
                    if derived is not None:
                        wres = derived.resolve()
                        return ResolvedReference(
                            bucket="whisper",
                            path=wres,
                            source="bank:whisper",
                            matched_mood_clip=True,
                            fingerprint=file_audio_fingerprint(wres),
                        )
                return ResolvedReference(
                    bucket=bucket,
                    path=resolved,
                    source=fb_source,
                    matched_mood_clip=False,
                    fingerprint=file_audio_fingerprint(resolved),
                )

    if reference_audio_path:
        p = Path(reference_audio_path)
        if p.is_file():
            resolved = p.resolve()
            if bucket == "whisper":
                from smartnarrator.audio.refprep import ensure_whisper_clip_for_ref

                derived = ensure_whisper_clip_for_ref(resolved)
                if derived is not None:
                    wres = derived.resolve()
                    return ResolvedReference(
                        bucket="whisper",
                        path=wres,
                        source="bank:whisper",
                        matched_mood_clip=True,
                        fingerprint=file_audio_fingerprint(wres),
                    )
            return ResolvedReference(
                bucket=bucket,
                path=resolved,
                source="legacy",
                matched_mood_clip=False,
                fingerprint=file_audio_fingerprint(resolved),
            )

    return ResolvedReference(
        bucket=bucket,
        path=None,
        source="none",
        matched_mood_clip=False,
        fingerprint=None,
    )


def build_emotion_controls(
    *,
    tenor_mood_tone: str,
    delivery_notes: dict[str, Any],
    emotion_baseline: str | None = None,
    engine_params: dict[str, Any] | None = None,
    is_narrator: bool = False,
    matched_mood_clip: bool = False,
) -> dict[str, Any]:
    """
    Produce IndexTTS infer kwargs for emotion / speed.

    Prefer explicit engine_params overrides, then delivery flags, then tenor text.
    For narrator slots without an explicit beat override, preserve a calm baseline.
    """
    params = dict(engine_params or {})
    params.pop("reference_bank", None)
    out: dict[str, Any] = {}

    # Explicit overrides from voice profile engine_params.
    if params.get("emo_audio_prompt"):
        out["emo_audio_prompt"] = params["emo_audio_prompt"]
    if params.get("emo_vector") is not None:
        out["emo_vector"] = list(params["emo_vector"])
    if params.get("emo_text"):
        out["emo_text"] = str(params["emo_text"])
        out["use_emo_text"] = True
    if "emo_alpha" in params:
        out["emo_alpha"] = float(params["emo_alpha"])
    if "duration_factor" in params:
        out["duration_factor"] = float(params["duration_factor"])
    if params.get("lang"):
        out["lang"] = str(params["lang"]).upper()

    delivery = delivery_notes or {}
    pace = str(delivery.get("pace") or "moderate").casefold()
    intensity = str(delivery.get("intensity") or "medium").casefold()
    whisper = bool(delivery.get("whisper"))
    shout = bool(delivery.get("shout"))
    hesitation = bool(delivery.get("hesitation"))

    if "duration_factor" not in out:
        if pace == "slow":
            out["duration_factor"] = 1.2
        elif whisper:
            out["duration_factor"] = 1.15
        elif pace == "fast":
            out["duration_factor"] = 0.85
    else:
        # Modulate around the voice's configured base rate when beat pace is explicit.
        base_df = float(out["duration_factor"])
        if whisper or pace == "slow":
            out["duration_factor"] = round(min(2.0, base_df * 1.12), 3)
        elif pace == "fast":
            out["duration_factor"] = round(max(0.5, base_df * 0.9), 3)

    if "emo_alpha" not in out:
        if intensity == "high":
            alpha = 0.9
        elif intensity == "low":
            alpha = 0.55
        else:
            alpha = 0.8
        if matched_mood_clip:
            # Let the dedicated mood reference clip's natural prosody lead.
            alpha = round(min(alpha, 0.45), 2)
        out["emo_alpha"] = alpha

    tenor = (tenor_mood_tone or "").strip()
    baseline = "calm" if is_narrator else (emotion_baseline or "").strip()
    is_whisper_beat = whisper or _has_any(tenor.casefold(), _WHISPER_CUES)

    if "emo_audio_prompt" not in out and "emo_vector" not in out and "emo_text" not in out:
        if is_narrator and not is_narrator_beat_overridden(tenor_mood_tone, delivery):
            out["emo_vector"] = list(_KEYWORD_VECTORS["calm"])
            if "emo_alpha" not in params:
                out["emo_alpha"] = min(float(out.get("emo_alpha", 0.5)), 0.5)
            return out

        if is_whisper_beat and matched_mood_clip:
            # A dedicated whisper reference clip is already unvoiced; mixing voiced
            # emotion prototypes from IndexTTS's emo_matrix would re-introduce voicing.
            if "emo_alpha" not in params:
                out["emo_alpha"] = 0.0
            return out

        vector = _vector_from_text(tenor)
        if vector is None and not tenor:
            vector = _vector_from_text(baseline)
        if whisper:
            vector = list(_KEYWORD_VECTORS["whisper"])
        elif shout:
            vector = list(_KEYWORD_VECTORS["angry"])
        if vector is not None:
            out["emo_vector"] = vector
            if "emo_alpha" not in params and not matched_mood_clip:
                # Sad/melancholic prototypes drag long pauses above ~0.72; calm/neutral stay gentle.
                if vector[2] >= 0.5 or vector[5] >= 0.5:
                    out["emo_alpha"] = min(float(out["emo_alpha"]), 0.72)
                elif vector[7] >= 0.8:
                    out["emo_alpha"] = min(float(out["emo_alpha"]), 0.5)
        else:
            # Free-form description for Qwen emotion / emo_text path.
            bits = [p for p in (tenor, baseline) if p]
            if whisper:
                bits.append("speaking in a quiet whisper")
            if shout:
                bits.append("shouting loudly")
            if hesitation:
                bits.append("hesitant and uncertain")
            if pace == "slow":
                bits.append("speaking slowly")
            elif pace == "fast":
                bits.append("speaking quickly")
            if intensity == "high":
                bits.append("with strong emotional intensity")
            elif intensity == "low":
                bits.append("with restrained emotion")
            if bits:
                out["emo_text"] = "; ".join(bits)
                out["use_emo_text"] = True
            else:
                out["emo_vector"] = list(_KEYWORD_VECTORS["calm"])
                out["emo_alpha"] = min(float(out.get("emo_alpha", 0.6)), 0.5)

    elif whisper and "emo_text" not in out and "emo_vector" not in out:
        out["emo_text"] = f"{tenor or baseline or 'neutral'}; quiet whisper".strip("; ")
        out["use_emo_text"] = True

    return out


def _vector_from_text(text: str) -> list[float] | None:
    if not text:
        return None
    lowered = text.casefold()
    # Prefer longer keyword matches.
    for key in sorted(_KEYWORD_VECTORS, key=len, reverse=True):
        if key in lowered:
            return list(_KEYWORD_VECTORS[key])
    return None
