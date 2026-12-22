"""
AI voice casting: collect story evidence per cast slot and compile an objective
acoustic VoiceDesign prompt with the casting LLM.

Each cast slot (narration vs dialogue are separate slots, even for the same
person) gets `voices/<slot_slug>/casting.json` holding the evidence bundle and
the compiled spec. The file is meant to be inspected and hand-edited before any
audio is generated; a reused file is never silently recompiled.
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from smartnarrator.llm.client import LlmClient
from smartnarrator.llm.schema_call import schema_call, validate_against_schema
from smartnarrator.log import utc_now
from smartnarrator.paths import load_prompt, load_schema
from smartnarrator.tts.emotion import canonical_slot_slug, slot_slug_candidates
from smartnarrator.voices.spec_validator import (
    NARRATION_CALM_WORDS,
    NARRATION_HARSH_WORDS,
    PROMPT_MAX_WORDS,
    SpecValidation,
    find_words,
    validate_voice_casting_spec,
)

CASTING_FILENAME = "casting.json"
CASTING_FORMAT = "smartnarrator.voice_casting"
CASTING_VERSION = 1

# First call plus one retry carrying the exact validation errors
# (matches the default `casting.max_retries: 1`).
CASTING_MAX_ATTEMPTS = 2

MAX_REPRESENTATIVE_LINES = 8
MAX_NARRATION_SNIPPETS = 6
MAX_SPEECH_VERBS = 8
MAX_MOOD_TAGS = 8
SNIPPET_MAX_CHARS = 260

# Medium-length lines carry the most cadence information for casting.
_IDEAL_LINE_WORDS = 16
_MEDIUM_LINE_WORDS = (6, 35)
_MIN_LINE_WORDS = 3

# Words that describe how a voice physically sounds (ranked above generic cues).
STRONG_VOICE_CUES: tuple[str, ...] = (
    "voice", "voiced", "tone", "accent", "gravelly", "husky", "hoarse", "raspy",
    "rasp", "rasped", "rasps", "rumbling", "rumble", "rumbled", "rumbles", "deep",
    "shrill", "nasal", "drawl", "drawled", "drawls", "lilt", "breathy", "booming",
    "pitch", "croaked", "croaks", "growled", "growls", "barked", "barks", "murmured",
    "murmurs", "whispered", "whispers", "muttered", "mutters", "snapped", "snaps",
    "hissed", "hisses", "stammered", "stammers", "stuttered", "stutters",
)
# Generic cues from the casting brief; only count when near the character's name.
WEAK_VOICE_CUES: tuple[str, ...] = (
    "said", "says", "old", "young", "quiet", "quietly", "loud", "loudly", "soft",
    "softly", "shouted", "shouts", "yelled", "yells", "laughed", "laughs", "sighed",
    "sighs",
)
VOICE_CUE_WORDS: tuple[str, ...] = STRONG_VOICE_CUES + WEAK_VOICE_CUES

# Canonical (past-tense) speech verb -> present-tense form; books use both.
SPEECH_VERBS: dict[str, str] = {
    "said": "says", "asked": "asks", "replied": "replies", "answered": "answers",
    "muttered": "mutters", "murmured": "murmurs", "whispered": "whispers",
    "snapped": "snaps", "shouted": "shouts", "yelled": "yells", "screamed": "screams",
    "growled": "growls", "barked": "barks", "hissed": "hisses", "drawled": "drawls",
    "rasped": "rasps", "rumbled": "rumbles", "croaked": "croaks", "sighed": "sighs",
    "laughed": "laughs", "chuckled": "chuckles", "sneered": "sneers",
    "stammered": "stammers", "stuttered": "stutters", "pleaded": "pleads",
    "begged": "begs", "demanded": "demands", "insisted": "insists",
    "declared": "declares", "added": "adds", "continued": "continues",
    "called": "calls", "cried": "cries", "sobbed": "sobs", "groaned": "groans",
    "grumbled": "grumbles", "breathed": "breathes", "teased": "teases",
    "warned": "warns", "explained": "explains",
}
_SPEECH_VERB_RES = {
    past: re.compile(rf"\b(?:{past}|{present})\b") for past, present in SPEECH_VERBS.items()
}
# A cue must sit this close to the name mention to describe that character.
_CUE_WINDOW_CHARS = 120

_NARRATION_PROMPT_CALM_WORDS: tuple[str, ...] = (
    "calm",
    "steady",
    "composed",
    "measured",
    "even",
    "relaxed",
)
_NARRATION_DEFAULT_BASELINE = "calm, steady, and composed"

_STAGE_DIRECTION_RE = re.compile(r"\[[^\]]*\]|\([^)]*\)")
_PAREN_SUFFIX_RE = re.compile(r"\s*\([^)]*\)\s*$")
_WORD_RE = re.compile(r"[A-Za-z0-9'’]+(?:-[A-Za-z0-9'’]+)*")


class CastingError(RuntimeError):
    """Casting failure for one slot (bad evidence, LLM failure, invalid edits)."""


@dataclass
class CastSlot:
    """One voice slot (narration and dialogue are always separate slots)."""

    character_id: str
    entity_key: str
    canonical_name: str
    slot_type: str  # "narration" | "dialogue"
    slot_slug: str
    is_narrator: bool
    gender: str = "unknown"
    age_bracket: str = "unknown"
    accent: str | None = None
    vocal_traits: list[str] = field(default_factory=list)
    notes: str | None = None
    aliases: list[str] = field(default_factory=list)
    voice_profile_id: str | None = None
    reference_audio_path: str | None = None
    explicit_reference_bank: dict[str, str] = field(default_factory=dict)
    beat_count: int = 0

    @property
    def display_name(self) -> str:
        return _PAREN_SUFFIX_RE.sub("", self.canonical_name).strip() or self.canonical_name

    @property
    def has_assigned_clip(self) -> bool:
        return bool(self.reference_audio_path) or bool(self.explicit_reference_bank)

    def matches(self, selector: str) -> bool:
        sel = selector.strip().casefold()
        if not sel:
            return False
        names = {
            self.slot_slug.casefold(),
            self.entity_key.casefold(),
            self.canonical_name.casefold(),
        }
        names.update(
            s.casefold()
            for s in slot_slug_candidates(
                self.entity_key, self.canonical_name, is_narrator=self.is_narrator
            )
        )
        return sel in names


# ---------------------------------------------------------------------------
# Step 1: slot discovery + evidence collection
# ---------------------------------------------------------------------------


def _json_list(raw: Any) -> list[str]:
    try:
        data = json.loads(raw or "[]")
    except (TypeError, json.JSONDecodeError):
        return []
    if not isinstance(data, list):
        return []
    return [str(x).strip() for x in data if str(x).strip()]


def _json_dict(raw: Any) -> dict[str, Any]:
    try:
        data = json.loads(raw or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def list_cast_slots(conn: sqlite3.Connection, job_id: str) -> list[CastSlot]:
    """
    Cast slots for a job: the narrator plus every unmerged character with beats.

    Each slot owns exactly one folder, `voices/<canonical_slot_slug>/`, which is
    also the only folder mood-bank discovery reads for that slot.
    """
    rows = conn.execute(
        """
        SELECT c.id, c.entity_key, c.canonical_name, c.gender, c.age_bracket,
               c.accent, c.vocal_traits, c.notes, c.is_narrator,
               c.speaks_audible_dialogue,
               vp.id AS voice_profile_id, vp.reference_audio_path, vp.engine_params,
               (SELECT COUNT(*) FROM audio_beats b
                 WHERE b.job_id = c.job_id AND b.speaker_id = c.id) AS beat_count
        FROM characters c
        LEFT JOIN voice_assignments va
          ON va.character_id = c.id AND va.job_id = c.job_id
        LEFT JOIN voice_profiles vp ON vp.id = va.voice_profile_id
        WHERE c.job_id = ? AND c.merged_into_id IS NULL
        ORDER BY c.is_narrator DESC, c.canonical_name
        """,
        (job_id,),
    ).fetchall()
    alias_rows = conn.execute(
        "SELECT character_id, alias FROM character_aliases WHERE job_id = ? ORDER BY alias",
        (job_id,),
    ).fetchall()
    aliases: dict[str, list[str]] = {}
    for a in alias_rows:
        aliases.setdefault(a["character_id"], []).append(str(a["alias"]))

    slots: list[CastSlot] = []
    used_slugs: set[str] = set()
    for r in rows:
        is_narrator = bool(r["is_narrator"])
        beat_count = int(r["beat_count"] or 0)
        if not is_narrator and beat_count == 0 and not r["speaks_audible_dialogue"]:
            continue
        slug = canonical_slot_slug(
            r["entity_key"], r["canonical_name"], is_narrator=is_narrator
        )
        if not slug or slug in used_slugs:
            print(
                f"cast: skipping {r['canonical_name']!r}: voices/{slug}/ already "
                "belongs to another slot (rename the character to disambiguate)",
                file=sys.stderr,
            )
            continue
        used_slugs.add(slug)
        engine_params = _json_dict(r["engine_params"])
        bank = engine_params.get("reference_bank")
        explicit_bank = (
            {str(k): str(v) for k, v in bank.items() if v} if isinstance(bank, dict) else {}
        )
        slots.append(
            CastSlot(
                character_id=r["id"],
                entity_key=r["entity_key"],
                canonical_name=r["canonical_name"],
                slot_type="narration" if is_narrator else "dialogue",
                slot_slug=slug,
                is_narrator=is_narrator,
                gender=r["gender"] or "unknown",
                age_bracket=r["age_bracket"] or "unknown",
                accent=(r["accent"] or None),
                vocal_traits=_json_list(r["vocal_traits"]),
                notes=(r["notes"] or None),
                aliases=aliases.get(r["id"], []),
                voice_profile_id=r["voice_profile_id"],
                reference_audio_path=r["reference_audio_path"] or None,
                explicit_reference_bank=explicit_bank,
                beat_count=beat_count,
            )
        )
    return slots


@dataclass(frozen=True)
class _Beat:
    idx: int
    beat_type: str
    speaker_id: str | None
    text: str
    tenor: str
    delivery: dict[str, Any]


def _load_beats(conn: sqlite3.Connection, job_id: str) -> list[_Beat]:
    rows = conn.execute(
        """
        SELECT b.beat_type, b.speaker_id, b.raw_text, b.tenor_mood_tone, b.delivery_notes
        FROM audio_beats b
        JOIN chapters ch ON ch.id = b.chapter_id
        WHERE b.job_id = ?
        ORDER BY ch.chapter_index, b.start_offset, b.beat_order
        """,
        (job_id,),
    ).fetchall()
    return [
        _Beat(
            idx=i,
            beat_type=r["beat_type"],
            speaker_id=r["speaker_id"],
            text=" ".join(str(r["raw_text"] or "").split()),
            tenor=str(r["tenor_mood_tone"] or "").strip(),
            delivery=_json_dict(r["delivery_notes"]),
        )
        for i, r in enumerate(rows)
    ]


def _word_count(text: str) -> int:
    return len(_WORD_RE.findall(text))


def _contains_word(text_low: str, words: Sequence[str]) -> str | None:
    for w in words:
        if re.search(rf"\b{re.escape(w)}\b", text_low):
            return w
    return None


def _name_variants(slot: CastSlot) -> list[str]:
    raw = [slot.display_name, *slot.aliases]
    if slot.entity_key and "narrat" not in slot.entity_key.casefold():
        raw.append(slot.entity_key.replace("_", " "))
    out: list[str] = []
    seen: set[str] = set()
    for name in raw:
        n = " ".join(str(name).split())
        key = n.casefold()
        if len(n) < 3 or key in seen or "narrat" in key:
            continue
        seen.add(key)
        out.append(n)
    # Longest first so "Mr. Sylvester Grant" wins over "Sylvester" in snippet centering.
    return sorted(out, key=len, reverse=True)


def _mentions(text: str, variants: Sequence[str]) -> re.Match[str] | None:
    for name in variants:
        m = re.search(rf"(?<![A-Za-z]){re.escape(name)}(?![A-Za-z])", text, re.IGNORECASE)
        if m:
            return m
    return None


def _trim_snippet(text: str, center: int, max_chars: int = SNIPPET_MAX_CHARS) -> str:
    if len(text) <= max_chars:
        return text
    half = max_chars // 2
    start = max(0, center - half)
    end = min(len(text), start + max_chars)
    start = max(0, end - max_chars)
    # Snap to word boundaries.
    if start > 0:
        sp = text.find(" ", start)
        start = sp + 1 if 0 <= sp < center else start
    if end < len(text):
        sp = text.rfind(" ", center, end)
        end = sp if sp > center else end
    out = text[start:end].strip()
    return ("…" if start > 0 else "") + out + ("…" if end < len(text) else "")


def select_representative_lines(
    texts: Sequence[str], *, limit: int = MAX_REPRESENTATIVE_LINES
) -> list[str]:
    """
    Pick up to `limit` lines, preferring medium length and spreading picks across
    the book (story order is preserved in the output).
    """
    seen: set[str] = set()
    pool: list[tuple[int, str]] = []
    for i, t in enumerate(texts):
        text = " ".join(str(t).split())
        key = text.casefold()
        if not text or key in seen or _word_count(text) < _MIN_LINE_WORDS:
            continue
        seen.add(key)
        pool.append((i, text))
    if len(pool) <= limit:
        return [t for _, t in pool]

    lo, hi = _MEDIUM_LINE_WORDS
    medium = [p for p in pool if lo <= _word_count(p[1]) <= hi]
    chosen: list[tuple[int, str]] = []
    if medium:
        if len(medium) <= limit:
            chosen = list(medium)
        else:
            step = len(medium) / limit
            chosen = [medium[int(k * step)] for k in range(limit)]
    if len(chosen) < limit:
        taken = {p[0] for p in chosen}
        rest = sorted(
            (p for p in pool if p[0] not in taken),
            key=lambda p: abs(_word_count(p[1]) - _IDEAL_LINE_WORDS),
        )
        chosen.extend(rest[: limit - len(chosen)])
    chosen.sort(key=lambda p: p[0])
    return [t for _, t in chosen]


def _dialogue_neighbors(beats: Sequence[_Beat], speaker_id: str) -> set[int]:
    """Indices of narration beats directly around this speaker's dialogue (attribution tags)."""
    out: set[int] = set()
    for b in beats:
        if b.speaker_id != speaker_id or b.beat_type not in ("dialogue", "internal_monologue"):
            continue
        for j in (b.idx - 1, b.idx + 1):
            if 0 <= j < len(beats) and beats[j].beat_type == "narration":
                out.add(j)
    return out


def collect_evidence(
    conn: sqlite3.Connection,
    job_id: str,
    slot: CastSlot,
    *,
    all_slots: Sequence[CastSlot] = (),
    beats: Sequence[_Beat] | None = None,
) -> dict[str, Any]:
    """
    Build the evidence bundle the casting LLM sees for one slot.

    Narration slots draw representative lines from their narration beats;
    dialogue slots from the character's spoken lines. Neither ever borrows the
    other slot's delivery cues, so the narrator baseline stays separate.
    """
    if beats is None:
        beats = _load_beats(conn, job_id)
    variants = _name_variants(slot)

    own = [b for b in beats if b.speaker_id == slot.character_id]
    if slot.slot_type == "narration":
        line_beats = [b for b in own if b.beat_type == "narration"]
        line_source = "narration"
    else:
        line_beats = [b for b in own if b.beat_type == "dialogue"]
        if not line_beats:
            line_beats = [b for b in own if b.beat_type == "internal_monologue"]
        line_source = "dialogue"
    representative = select_representative_lines([b.text for b in line_beats])

    # Narration snippets that describe this person's voice: name mentions plus
    # the attribution narration right around their dialogue.
    neighbor_idx = (
        _dialogue_neighbors(beats, slot.character_id)
        if slot.slot_type == "dialogue"
        else set()
    )
    own_keys = {v.casefold() for v in variants}
    other_variants = [
        v
        for other in all_slots
        if other.character_id != slot.character_id
        for v in _name_variants(other)
        if v.casefold() not in own_keys
    ]
    # (rank, story index, snippet); lower rank = stronger evidence.
    hits: list[tuple[int, int, str]] = []
    verb_counter: Counter[str] = Counter()
    seen_snips: set[str] = set()
    for b in beats:
        if b.beat_type != "narration" or not b.text:
            continue
        mention = _mentions(b.text, variants) if variants else None
        is_neighbor = b.idx in neighbor_idx
        if mention is None and not is_neighbor:
            continue
        # Attribution narration that names someone else describes that person.
        if mention is None and other_variants and _mentions(b.text, other_variants):
            continue
        low = b.text.casefold()
        if mention is not None:
            lo = max(0, mention.start() - _CUE_WINDOW_CHARS)
            region = low[lo : mention.end() + _CUE_WINDOW_CHARS]
        else:
            lo, region = 0, low
        for verb, pattern in _SPEECH_VERB_RES.items():
            n = len(pattern.findall(region))
            if n:
                verb_counter[verb] += n
        cue_match: re.Match[str] | None = None
        strong = False
        for cues, is_strong in ((STRONG_VOICE_CUES, True), (WEAK_VOICE_CUES, False)):
            cue = _contains_word(region, cues)
            if cue is not None:
                cue_match = re.search(rf"\b{re.escape(cue)}\b", region)
                strong = is_strong
                break
        if cue_match is None:
            continue
        snip = _trim_snippet(b.text, lo + cue_match.start())
        key = snip.casefold()
        if key in seen_snips:
            continue
        seen_snips.add(key)
        rank = (0 if strong else 2) + (0 if mention is not None else 1)
        hits.append((rank, b.idx, snip))
    hits.sort(key=lambda h: (h[0], h[1]))
    snippets = [s for _, _, s in hits[:MAX_NARRATION_SNIPPETS]]

    mood_counter: Counter[str] = Counter()
    flags: Counter[str] = Counter()
    for b in own:
        if line_source == "narration" and b.beat_type != "narration":
            continue
        if line_source == "dialogue" and b.beat_type == "narration":
            continue
        if b.tenor:
            mood_counter[b.tenor.casefold()] += 1
        for flag in ("whisper", "shout", "hesitation"):
            if b.delivery.get(flag) is True:
                flags[flag] += 1
        for dim in ("intensity", "pace"):
            val = b.delivery.get(dim)
            if isinstance(val, str) and val.strip():
                flags[f"{dim}_{val.strip().casefold()}"] += 1

    same_person: dict[str, Any] | None = None
    for other in all_slots:
        if other.character_id == slot.character_id or other.slot_type == slot.slot_type:
            continue
        if other.display_name.casefold() == slot.display_name.casefold():
            same_person = {
                "slot_type": other.slot_type,
                "canonical_name": other.canonical_name,
                "gender": other.gender,
                "age_bracket": other.age_bracket,
                "accent": other.accent,
                "vocal_traits": other.vocal_traits,
            }
            break

    known_traits: dict[str, Any] = {}
    if slot.gender not in ("unknown", "unspecified", ""):
        known_traits["gender"] = slot.gender
    if slot.age_bracket not in ("unknown", ""):
        known_traits["age_bracket"] = slot.age_bracket
    if slot.accent:
        known_traits["accent"] = slot.accent
    if slot.vocal_traits:
        known_traits["vocal_traits"] = list(slot.vocal_traits)
    if slot.notes:
        known_traits["notes"] = slot.notes
    if mood_counter:
        known_traits["typical_moods"] = [t for t, _ in mood_counter.most_common(MAX_MOOD_TAGS)]
    if flags:
        known_traits["delivery_tendencies"] = dict(sorted(flags.items()))
    if same_person:
        known_traits["same_person_other_slot"] = same_person

    return {
        "slot_slug": slot.slot_slug,
        "slot_type": slot.slot_type,
        "character_name": slot.display_name,
        "aliases": list(slot.aliases),
        "known_traits": known_traits,
        "top_speech_verbs": [v for v, _ in verb_counter.most_common(MAX_SPEECH_VERBS)],
        "narration_mentions": snippets,
        # Narration slots sample their own narration beats so dialogue delivery
        # never leaks into the calm narrator baseline.
        "sample_dialogue_lines": representative,
    }


def collect_all_evidence(
    conn: sqlite3.Connection, job_id: str, slots: Sequence[CastSlot]
) -> dict[str, dict[str, Any]]:
    """Evidence bundles keyed by slot slug (beats are loaded once)."""
    beats = _load_beats(conn, job_id)
    return {
        s.slot_slug: collect_evidence(conn, job_id, s, all_slots=slots, beats=beats)
        for s in slots
    }


# ---------------------------------------------------------------------------
# Step 2: LLM acoustic spec
# ---------------------------------------------------------------------------


CASTING_PROMPT_NAME = "voice_casting.md"
CASTING_SCHEMA_NAME = "voice_casting.schema.json"


def casting_system_prompt() -> str:
    return load_prompt(CASTING_PROMPT_NAME)


def casting_schema() -> dict[str, Any]:
    return load_schema(CASTING_SCHEMA_NAME)


def _output_template(slot_type: str) -> str:
    """Key-by-key output contract (backs up servers that ignore response_format)."""
    schema = casting_schema()
    lines = []
    for key in schema.get("required", []):
        if key == "slot_type":
            lines.append(f'  "slot_type": "{slot_type}"')
            continue
        desc = str(schema["properties"].get(key, {}).get("description") or "string")
        lines.append(f'  "{key}": "<{desc}>"')
    return "{\n" + ",\n".join(lines) + "\n}"


def build_casting_user_message(evidence: dict[str, Any]) -> str:
    slot_type = evidence.get("slot_type", "dialogue")
    return (
        f"slot_type: {slot_type}\n"
        "Cast this slot from the evidence below. Return ONLY one JSON object with "
        "exactly these keys (all required, all strings, no extra keys):\n"
        f"{_output_template(slot_type)}\n\n"
        "Evidence:\n"
        + json.dumps(evidence, ensure_ascii=False, indent=1)
    )


def _clean_text(value: Any) -> str:
    return " ".join(str(value or "").split())


def sanitize_spec(data: Any, *, slot_type: str) -> Any:
    """Deterministic fixes applied before validation (slot echo, quotes, narrator calm)."""
    if not isinstance(data, dict):
        return data
    out = {k: (_clean_text(v) if isinstance(v, str) else v) for k, v in data.items()}
    out["slot_type"] = slot_type

    line = out.get("sample_line")
    if isinstance(line, str):
        line = _STAGE_DIRECTION_RE.sub("", line)
        line = line.strip().strip('"“”\'').strip()
        out["sample_line"] = " ".join(line.split())

    prompt = out.get("voice_design_prompt")
    if isinstance(prompt, str):
        out["voice_design_prompt"] = prompt.strip().strip('"“”').strip()

    if slot_type == "narration":
        baseline = str(out.get("emotional_baseline") or "")
        # Neutral/unspecified baselines get the calm default; harsh ones are left
        # for the validator so the model is told why and retries.
        if not find_words(baseline, NARRATION_CALM_WORDS) and not find_words(
            baseline, NARRATION_HARSH_WORDS
        ):
            out["emotional_baseline"] = _NARRATION_DEFAULT_BASELINE
        prompt = str(out.get("voice_design_prompt") or "")
        if (
            prompt
            and _contains_word(prompt.casefold(), _NARRATION_PROMPT_CALM_WORDS) is None
            and _word_count(prompt) <= PROMPT_MAX_WORDS - 5
        ):
            body = prompt.rstrip(" .")
            out["voice_design_prompt"] = f"{body}, with a calm, steady delivery."

    rationale = out.get("rationale")
    if isinstance(rationale, str) and len(rationale) > 300:
        out["rationale"] = rationale[:297].rstrip() + "…"
    return out


def spec_guard(data: dict[str, Any], *, slot_type: str) -> list[str]:
    """Casting-rule violations beyond JSON schema (returned as retry feedback)."""
    return validate_voice_casting_spec(data, slot_type=slot_type).errors


_CASTING_RETRY_HINT = (
    "Keep voice_design_prompt to audible qualities only (max 40 words); "
    "sample_line needs a question mark, em-dash, or comma and no quotes or "
    "bracketed directions."
)


def compile_acoustic_spec(
    client: LlmClient,
    evidence: dict[str, Any],
    *,
    json_mode: str = "schema",
    max_retries: int = CASTING_MAX_ATTEMPTS,
) -> tuple[dict[str, Any], str]:
    """
    Ask the casting LLM for an objective acoustic spec; returns (spec, raw).

    `json_mode="schema"` binds `response_format` (and Ollama `format`) to
    `schemas/voice_casting.schema.json`; the result is re-validated locally
    (schema + `validate_voice_casting_spec`) and any errors are fed back verbatim
    in a single retry.
    """
    slot_type = str(evidence.get("slot_type") or "dialogue")
    if slot_type not in ("narration", "dialogue"):
        raise CastingError(f"invalid slot_type: {slot_type!r}")
    try:
        data, raw = schema_call(
            client,
            system=casting_system_prompt(),
            user=build_casting_user_message(evidence),
            schema=casting_schema(),
            json_mode=json_mode,
            max_retries=max_retries,
            guard=lambda d: spec_guard(d, slot_type=slot_type),
            sanitize=lambda d: sanitize_spec(d, slot_type=slot_type),
            retry_hint=_CASTING_RETRY_HINT,
        )
    except Exception as exc:
        errors = getattr(exc, "errors", None) or []
        detail = f": {errors[0]}" if errors else ""
        raise CastingError(f"casting LLM failed for {evidence.get('slot_slug')}{detail}") from exc
    return data, raw


def validate_spec(spec: Any, *, slot_type: str) -> SpecValidation:
    """Schema + casting-rule check for a stored or hand-edited spec."""
    schema_errors = validate_against_schema(spec, casting_schema())
    if schema_errors:
        return SpecValidation(errors=schema_errors)
    return validate_voice_casting_spec(spec, slot_type=slot_type)


# ---------------------------------------------------------------------------
# casting.json persistence
# ---------------------------------------------------------------------------


def slot_dir(voices_dir: Path, slot_slug: str) -> Path:
    return Path(voices_dir) / slot_slug


def casting_path(voices_dir: Path, slot_slug: str) -> Path:
    return slot_dir(voices_dir, slot_slug) / CASTING_FILENAME


def load_casting(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CastingError(f"could not read {path}: {exc}") from exc
    if not isinstance(doc, dict):
        raise CastingError(f"{path} is not a JSON object")
    return doc


def save_casting(path: Path, doc: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return path


def is_casting_locked(doc: dict[str, Any] | None) -> bool:
    """True when the user locked this slot's casting.json (`locked` is the legacy key)."""
    return bool(doc and (doc.get("is_user_locked") is True or doc.get("locked") is True))


def build_casting_doc(
    *,
    job_id: str,
    slot: CastSlot,
    evidence: dict[str, Any],
    spec: dict[str, Any],
    model: str,
    temperature: float,
    previous: dict[str, Any] | None = None,
) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "format": CASTING_FORMAT,
        "version": CASTING_VERSION,
        "is_user_locked": is_casting_locked(previous),
        "job_id": job_id,
        "entity_key": slot.entity_key,
        "canonical_name": slot.canonical_name,
        "slot_type": slot.slot_type,
        "slot_slug": slot.slot_slug,
        "compiled_at": utc_now(),
        "model": model,
        "temperature": temperature,
        "spec": spec,
        "payload": evidence,
    }
    if previous and isinstance(previous.get("forge"), dict):
        doc["forge"] = previous["forge"]
    return doc


def find_casting_doc(
    search_roots: Sequence[Path],
    entity_key: str,
    canonical_name: str | None,
    *,
    is_narrator: bool,
) -> tuple[Path, dict[str, Any]] | None:
    """Locate `<root>/<canonical_slot_slug>/casting.json` for a cast slot."""
    slug = canonical_slot_slug(entity_key, canonical_name, is_narrator=is_narrator)
    for root in search_roots:
        path = casting_path(Path(root), slug)
        try:
            doc = load_casting(path)
        except CastingError:
            continue
        if doc is not None:
            return path, doc
    return None
