"""Acting script export from proofed / edited beats."""

from __future__ import annotations

import json
import re
from typing import Any

from smartnarrator.textutil import is_speakable_text

_EDGE_QUOTES = frozenset("\"'“”‘’«»‹›")


def clean_spoken_line(text: str | None) -> str:
    """Strip whitespace and leading/trailing quotation marks."""
    if not text:
        return ""
    s = str(text).strip()
    while s and (s[0] in _EDGE_QUOTES or s[-1] in _EDGE_QUOTES):
        if s and s[0] in _EDGE_QUOTES:
            s = s[1:].lstrip()
        if s and s[-1] in _EDGE_QUOTES:
            s = s[:-1].rstrip()
    return s.strip()


def stage_direction(beat: dict[str, Any]) -> str:
    """Build a bracket stage direction from mood + notable delivery flags."""
    parts: list[str] = []
    mood = (beat.get("tenor_mood_tone") or "").strip()
    if mood:
        # Split on commas for multi-mood strings
        for piece in re.split(r"\s*,\s*", mood):
            if piece and piece.casefold() not in {p.casefold() for p in parts}:
                parts.append(piece)

    delivery = beat.get("delivery_notes") or {}
    if isinstance(delivery, str):
        try:
            delivery = json.loads(delivery or "{}")
        except json.JSONDecodeError:
            delivery = {}

    pace = (delivery.get("pace") or "moderate").casefold()
    intensity = (delivery.get("intensity") or "medium").casefold()
    if pace and pace != "moderate":
        parts.append(pace)
    if intensity and intensity != "medium":
        parts.append(f"{intensity} intensity")
    if delivery.get("whisper"):
        parts.append("whisper")
    if delivery.get("shout"):
        parts.append("shout")
    if delivery.get("hesitation"):
        parts.append("hesitation")
    return ", ".join(parts)


def speaker_label(beat: dict[str, Any]) -> str:
    speaker = beat.get("speaker") or {}
    name = (speaker.get("canonical_name") or beat.get("speaker_label") or "").strip()
    if beat.get("beat_type") == "narration" and not name:
        return "NARRATOR"
    if not name or name.casefold() in {"narrator", "unknown"}:
        if beat.get("beat_type") == "narration":
            return "NARRATOR"
        return (name or "UNKNOWN").upper()
    return name.upper()


def build_acting_script(
    *,
    title: str,
    beats: list[dict[str, Any]],
) -> str:
    """Format an acting script from speakable beats in manuscript order."""
    lines: list[str] = [title.strip() or "Untitled", ""]
    for beat in beats:
        text = beat.get("tts_ready_text")
        if text is None:
            text = beat.get("raw_text")
        cleaned = clean_spoken_line(text)
        if not is_speakable_text(cleaned):
            continue
        lines.append(speaker_label(beat))
        direction = stage_direction(beat)
        if direction:
            lines.append(f"[{direction}]")
        lines.append(cleaned)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def script_filename(title: str) -> str:
    slug = re.sub(r"[^\w\s-]+", "", title or "script", flags=re.UNICODE)
    slug = re.sub(r"\s+", "_", slug.strip())[:80] or "script"
    return f"{slug}_script.txt"
