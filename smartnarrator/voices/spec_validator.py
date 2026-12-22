"""
Post-generation validator for `voice_casting_spec` objects.

Runs after the casting LLM (errors become retry feedback) and again right
before VoiceDesign rendering, so a bad prompt never reaches Qwen3-TTS.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Sequence

PROMPT_MAX_WORDS = 40
SAMPLE_LINE_MIN_WORDS = 16
SAMPLE_LINE_MAX_WORDS = 45
SAMPLE_LINE_TARGET_WORDS = (20, 32)

PERSONALITY_WORDS: tuple[str, ...] = (
    "brave",
    "complex",
    "mysterious",
    "loyal",
    "intelligent",
    "conflicted",
    "determined",
    "charismatic",
    "kind",
    "evil",
    "noble",
    "kindhearted",
    "smart",
    "clever",
    "cruel",
    "heroic",
    "villainous",
    "wise",
    "cunning",
    "calculating",
    "manipulative",
    "honest",
    "ambitious",
    "stubborn",
    "likable",
    "arrogant",
    "selfish",
    "generous",
    "devious",
    "sinister",
    "tortured",
)

# Each pair: words on one side may not appear with words on the other.
CONTRADICTORY_PAIRS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (
        ("deep", "bass", "low-pitched", "low pitch"),
        ("high-pitched", "high pitch", "squeaky", "shrill"),
    ),
    (
        ("fast", "rapid", "rushed", "quick-paced"),
        ("slow", "measured", "unhurried", "leisurely"),
    ),
    (
        ("loud", "booming"),
        ("whisper", "whispery", "whispered", "whispering", "soft-spoken", "hushed"),
    ),
    (
        ("youthful", "childlike", "boyish", "girlish"),
        ("elderly", "aged voice", "old man", "old woman"),
    ),
)

# The prompt forbids stacking near-synonyms ("warm, gentle, soft, soothing").
SOFTNESS_SYNONYMS: tuple[str, ...] = (
    "warm",
    "gentle",
    "soft",
    "soothing",
    "tender",
    "mellow",
    "velvety",
)

NARRATION_CALM_WORDS: tuple[str, ...] = ("calm", "steady", "composed")
NARRATION_HARSH_WORDS: tuple[str, ...] = (
    "shouting",
    "shout",
    "shouts",
    "screaming",
    "frantic",
    "aggressive",
    "panicked",
    "panicky",
    "hysterical",
    "manic",
    "furious",
    "breathless",
    "harsh",
    "theatrical",
)

_CELEBRITY_RE = re.compile(
    r"\b(?:like|resembling|reminiscent of|impression of|style of|in the manner of)\s+"
    r"[A-Z][a-z]+(?:\s+[A-Z][a-z'\-]+)+"
)
_QUOTE_CHARS = ('"', "“", "”", "„", "«", "»", "‘")
_STAGE_DIRECTION_RE = re.compile(r"\[[^\]]*\]|\([^)]*\)|\{[^}]*\}|\*[^*]+\*")
_PROSODY_MARKS = ("?", "—", ",")
_WORD_RE = re.compile(r"[A-Za-z0-9'’]+(?:-[A-Za-z0-9'’]+)*")


@dataclass
class SpecValidation:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def word_count(text: str) -> int:
    return len(_WORD_RE.findall(text))


def find_words(text: str, words: Sequence[str]) -> list[str]:
    """Whole-word / whole-phrase hits (case-insensitive), in `words` order."""
    low = text.casefold()
    hits = []
    for w in words:
        pattern = rf"\b{re.escape(w)}\b"
        if w == "kind":
            pattern += r"(?!\s+of\b)"  # "a kind of rasp" is not a personality label
        if re.search(pattern, low):
            hits.append(w)
    return hits


def _validate_prompt(prompt: str, slot_type: str | None, out: SpecValidation) -> None:
    words = word_count(prompt)
    if words > PROMPT_MAX_WORDS:
        out.errors.append(
            f"voice_design_prompt has {words} words; maximum is {PROMPT_MAX_WORDS}"
        )
    traits = find_words(prompt, PERSONALITY_WORDS)
    if traits:
        out.errors.append(
            "voice_design_prompt contains abstract personality words "
            f"({', '.join(traits)}); describe only audible vocal qualities"
        )
    if _CELEBRITY_RE.search(prompt):
        out.errors.append(
            "voice_design_prompt appears to reference a real person; remove names and comparisons"
        )
    for side_a, side_b in CONTRADICTORY_PAIRS:
        hits_a = find_words(prompt, side_a)
        hits_b = find_words(prompt, side_b)
        if hits_a and hits_b:
            out.errors.append(
                f"voice_design_prompt has contradictory descriptors "
                f"({hits_a[0]!r} vs {hits_b[0]!r}); keep one"
            )
    soft = find_words(prompt, SOFTNESS_SYNONYMS)
    if len(soft) >= 3:
        out.errors.append(
            f"voice_design_prompt stacks redundant synonyms ({', '.join(soft)}); keep one"
        )
    if slot_type == "narration":
        harsh = find_words(prompt, NARRATION_HARSH_WORDS)
        if harsh:
            out.errors.append(
                "narration voice_design_prompt must stay calm; remove: " + ", ".join(harsh)
            )


def _validate_baseline(baseline: str, slot_type: str | None, out: SpecValidation) -> None:
    if slot_type != "narration":
        return
    harsh = find_words(baseline, NARRATION_HARSH_WORDS)
    if harsh:
        out.errors.append(
            "narration emotional_baseline must stay calm and steady; remove: "
            + ", ".join(harsh)
        )
    if not find_words(baseline, NARRATION_CALM_WORDS):
        out.errors.append("narration emotional_baseline must be calm, steady, and composed")


def _validate_sample_line(line: str, out: SpecValidation) -> None:
    quotes = sorted({ch for ch in line if ch in _QUOTE_CHARS})
    if quotes:
        out.errors.append(
            f"sample_line must not contain quotation marks (found {' '.join(quotes)})"
        )
    directions = _STAGE_DIRECTION_RE.findall(line)
    if directions:
        out.errors.append(
            "sample_line must not contain bracketed stage directions "
            f"({', '.join(directions[:3])})"
        )
    if not any(mark in line for mark in _PROSODY_MARKS):
        out.errors.append(
            "sample_line needs at least one question mark, em-dash (—), or comma "
            "for prosody variation"
        )
    words = word_count(line)
    if words < SAMPLE_LINE_MIN_WORDS or words > SAMPLE_LINE_MAX_WORDS:
        out.errors.append(
            f"sample_line has {words} words; write 1-2 sentences of roughly 20-32 words"
        )
    elif not SAMPLE_LINE_TARGET_WORDS[0] <= words <= SAMPLE_LINE_TARGET_WORDS[1]:
        out.warnings.append(
            f"sample_line has {words} words; 20-32 words gives a 10-15s reference clip"
        )
    if len(re.findall(r"[.!?]+(?=\s|$)", line)) > 3:
        out.errors.append("sample_line must be at most 2 sentences")


def validate_voice_casting_spec(
    spec: Any, *, slot_type: str | None = None
) -> SpecValidation:
    """
    Check a `voice_casting_spec` against the casting rules.

    `slot_type` is the slot's real type; it defaults to the spec's own echo.
    """
    out = SpecValidation()
    if not isinstance(spec, dict):
        out.errors.append("voice_casting_spec must be a JSON object")
        return out
    echoed = spec.get("slot_type")
    effective = slot_type or (echoed if isinstance(echoed, str) else None)
    if slot_type is not None and echoed != slot_type:
        out.errors.append(f"slot_type must be {slot_type!r} for this slot (got {echoed!r})")

    _validate_prompt(str(spec.get("voice_design_prompt") or ""), effective, out)
    _validate_baseline(str(spec.get("emotional_baseline") or ""), effective, out)
    _validate_sample_line(str(spec.get("sample_line") or ""), out)
    return out
