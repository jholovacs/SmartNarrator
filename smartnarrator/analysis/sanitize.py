"""LLM output checks.

``reject_unknown_refs`` is the preparse-mode check: it never repairs, it only
reports references to span/character ids outside the request's closed sets.
The ``sanitize_pass1``/``sanitize_pass2`` repairers serve legacy analysis mode.
"""

from __future__ import annotations

import re
from copy import deepcopy
from typing import Any

_QUOTE_SPAN_RE = re.compile(
    r"[“\"]([^”\"]+)[”\"]"  # curly or straight double quotes
    r"|[‘']([^’']+)[’']"  # curly or straight single quotes
)


_DIRECTION_MAP = {
    "before": "before",
    "after": "after",
    "interrupting": "interrupting",
    "interrupt": "interrupting",
    "none": "none",
    "unknown": "none",
    "": "none",
    # Common model mistakes
    "dialogue": "after",
    "dialog": "after",
    "speech": "after",
    "said": "after",
    "says": "after",
    "asked": "after",
    "replied": "after",
    "following": "after",
    "preceding": "before",
    "mid": "interrupting",
    "middle": "interrupting",
}

_QUOTE_STYLE_MAP = {
    "double": "double",
    "single": "single",
    "dash": "dash",
    "guillemet": "guillemet",
    "other": "other",
    '"': "double",
    "'": "single",
    "“": "double",
    "”": "double",
    "«": "guillemet",
}


def reject_unknown_refs(
    data: Any,
    *,
    target_ids: set[str],
    mood_ids: set[str],
    cast_ids: set[str],
) -> list[str]:
    """Errors for any director output outside the closed span/character sets."""
    if not isinstance(data, dict):
        return ["response must be a JSON object"]
    errors: list[str] = []
    seen: set[str] = set()
    for i, item in enumerate(data.get("resolutions") or []):
        if not isinstance(item, dict):
            errors.append(f"resolutions[{i}]: not an object")
            continue
        sid = item.get("span_id")
        if sid not in target_ids:
            errors.append(f"resolutions[{i}]: unknown span_id {sid!r}")
        elif sid in seen:
            errors.append(f"resolutions[{i}]: duplicate span_id {sid!r}")
        else:
            seen.add(sid)
        if item.get("speaker_id") not in cast_ids:
            errors.append(f"resolutions[{i}]: unknown speaker_id {item.get('speaker_id')!r}")
    missing = sorted(target_ids - seen)
    if missing:
        errors.append(f"resolutions: missing span_id(s) {missing}")
    mood_seen: set[str] = set()
    for i, item in enumerate(data.get("moods") or []):
        if not isinstance(item, dict):
            errors.append(f"moods[{i}]: not an object")
            continue
        sid = item.get("span_id")
        if sid not in mood_ids:
            errors.append(f"moods[{i}]: unknown span_id {sid!r}")
        elif sid in mood_seen:
            errors.append(f"moods[{i}]: duplicate span_id {sid!r}")
        else:
            mood_seen.add(sid)
    return errors


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def sanitize_pass1(data: dict[str, Any], chunk_text: str) -> dict[str, Any]:
    """Return a shallow-repaired Pass 1 object (does not mutate input)."""
    out = deepcopy(data) if isinstance(data, dict) else {}
    n = len(chunk_text)

    entities = []
    for ent in out.get("named_entities") or []:
        if not isinstance(ent, dict):
            continue
        surface = ent.get("surface")
        if not isinstance(surface, str) or not surface:
            continue
        start = _as_int(ent.get("start"), -1)
        end = _as_int(ent.get("end"), -1)
        if not (0 <= start < end <= n):
            # Try to locate surface in chunk if offsets are wrong.
            idx = chunk_text.find(surface)
            if idx < 0:
                continue
            start, end = idx, idx + len(surface)
        if chunk_text[start:end] != surface:
            continue
        kind = ent.get("kind") if ent.get("kind") in {
            "person", "place", "organization", "other"
        } else "other"
        entities.append(
            {"surface": surface, "start": start, "end": end, "kind": kind}
        )
    out["named_entities"] = entities

    original_had_dialogue = bool(out.get("dialogue_spans")) or bool(
        out.get("has_audible_dialogue")
    )
    dialogues = []
    for d in out.get("dialogue_spans") or []:
        if not isinstance(d, dict):
            continue
        # Models often misuse `surface` instead of `text`.
        text = d.get("text") if isinstance(d.get("text"), str) else None
        if not text and isinstance(d.get("surface"), str):
            text = d.get("surface")
        start = _as_int(d.get("start"), -1)
        end = _as_int(d.get("end"), -1)
        if isinstance(text, str) and text:
            if not (0 <= start < end <= n and chunk_text[start:end] == text):
                # Prefer locating the spoken text; also try curly-quoted forms.
                candidates = [text]
                if not (text.startswith(("“", '"', "'", "‘"))):
                    candidates.extend(
                        [
                            f"“{text}”",
                            f"\"{text}\"",
                            f"'{text}'",
                            f"‘{text}’",
                        ]
                    )
                found = False
                for cand in candidates:
                    idx = chunk_text.find(cand)
                    if idx >= 0:
                        start, end, text = idx, idx + len(cand), cand
                        found = True
                        break
                if not found:
                    continue
        elif 0 <= start < end <= n:
            text = chunk_text[start:end]
        else:
            continue
        if not isinstance(text, str) or not (0 <= start < end <= n):
            continue
        if chunk_text[start:end] != text:
            continue
        style = str(d.get("quote_style") or "other")
        style = _QUOTE_STYLE_MAP.get(style, _QUOTE_STYLE_MAP.get(style.casefold(), "other"))
        dialogues.append(
            {"start": start, "end": end, "quote_style": style, "text": text}
        )
    # Drop overlapping dialogue spans (keep earlier).
    dialogues.sort(key=lambda x: (x["start"], x["end"]))
    cleaned: list[dict[str, Any]] = []
    last_end = -1
    for d in dialogues:
        if d["start"] < last_end:
            continue
        cleaned.append(d)
        last_end = d["end"]
    if original_had_dialogue and not cleaned:
        # Last resort: recover quoted spans directly from the chunk text.
        for match in _QUOTE_SPAN_RE.finditer(chunk_text):
            start, end = match.span()
            if any(not (end <= c["start"] or start >= c["end"]) for c in cleaned):
                continue
            cleaned.append(
                {
                    "start": start,
                    "end": end,
                    "quote_style": "double"
                    if chunk_text[start] in "“\""
                    else "single",
                    "text": chunk_text[start:end],
                }
            )
        cleaned.sort(key=lambda x: (x["start"], x["end"]))
    out["dialogue_spans"] = cleaned
    out["has_audible_dialogue"] = bool(cleaned)

    person_surfaces = {
        e["surface"] for e in out.get("named_entities") or [] if e.get("kind") == "person"
    }
    tags = []
    for tag in out.get("speaker_tags") or []:
        if not isinstance(tag, dict):
            continue
        required = ("dialogue_index", "tag_text", "tag_start", "tag_end", "attributed_name")
        if any(k not in tag for k in required):
            continue
        di = _as_int(tag.get("dialogue_index"), -1)
        if di < 0 or di >= len(cleaned):
            continue
        tag_text = tag.get("tag_text")
        tag_start = _as_int(tag.get("tag_start"), -1)
        tag_end = _as_int(tag.get("tag_end"), -1)
        if not isinstance(tag_text, str):
            continue
        if tag_end < tag_start:
            continue
        if tag_end > tag_start:
            if not (0 <= tag_start < tag_end <= n) or chunk_text[tag_start:tag_end] != tag_text:
                idx = chunk_text.find(tag_text)
                if idx < 0:
                    continue
                tag_start, tag_end = idx, idx + len(tag_text)
                tag_text = chunk_text[tag_start:tag_end]
        direction = str(tag.get("direction") or "none").casefold().strip()
        direction = _DIRECTION_MAP.get(direction, "none")
        name = tag.get("attributed_name")
        if not isinstance(name, str) or not name:
            name = "unknown"
        if name != "unknown" and name not in person_surfaces:
            idx = chunk_text.find(name)
            if idx >= 0:
                out["named_entities"].append(
                    {
                        "surface": name,
                        "start": idx,
                        "end": idx + len(name),
                        "kind": "person",
                    }
                )
                person_surfaces.add(name)
            else:
                name = "unknown"
        tags.append(
            {
                "dialogue_index": di,
                "tag_text": tag_text,
                "tag_start": tag_start,
                "tag_end": tag_end,
                "attributed_name": name,
                "direction": direction,
            }
        )
    out["speaker_tags"] = tags

    segments = []
    for seg in out.get("narration_segments") or []:
        if not isinstance(seg, dict):
            continue
        start = _as_int(seg.get("start"), -1)
        end = _as_int(seg.get("end"), -1)
        if 0 <= start < end <= n:
            segments.append({"start": start, "end": end})
    if not segments and n > 0:
        # Ensure at least one narration span covering non-dialogue content when empty.
        left = next((i for i, ch in enumerate(chunk_text) if not ch.isspace()), 0)
        right = n - next(
            (i for i, ch in enumerate(reversed(chunk_text)) if not ch.isspace()), 0
        )
        if left < right:
            segments = [{"start": left, "end": right}]
    out["narration_segments"] = segments

    pronouns = out.get("pov_pronouns") or []
    out["pov_pronouns"] = [p for p in pronouns if isinstance(p, str) and p]

    return out


_DEFAULT_DELIVERY = {
    "pace": "moderate",
    "intensity": "medium",
    "whisper": False,
    "shout": False,
    "hesitation": False,
}

_BEAT_TYPES = {"narration", "dialogue", "internal_monologue", "sfx_cue"}
_GENDERS = {"female", "male", "nonbinary", "unknown", "unspecified"}
_AGES = {"child", "teen", "adult", "elder", "unknown"}
_POVS = {"first", "second", "third_limited", "third_omniscient", "unknown"}


def _default_delivery(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        out = dict(_DEFAULT_DELIVERY)
        pace = value.get("pace")
        if pace in {"slow", "moderate", "fast"}:
            out["pace"] = pace
        intensity = value.get("intensity")
        if intensity in {"low", "medium", "high"}:
            out["intensity"] = intensity
        for key in ("whisper", "shout", "hesitation"):
            if key in value:
                out[key] = bool(value[key])
        return out
    return dict(_DEFAULT_DELIVERY)


def _entity_key_from_name(name: str) -> str:
    key = "".join(ch.lower() if ch.isalnum() else "_" for ch in name).strip("_")
    key = "_".join(part for part in key.split("_") if part)
    return key or "unknown"


def _beats_from_pass1(chunk_text: str, pass1: dict[str, Any]) -> list[dict[str, Any]]:
    """Deterministic fallback script from Pass 1 spans when Pass 2 beats are unusable."""
    n = len(chunk_text)
    left = next((i for i, ch in enumerate(chunk_text) if not ch.isspace()), 0)
    right = n - next(
        (i for i, ch in enumerate(reversed(chunk_text)) if not ch.isspace()), 0
    )
    dialogues = sorted(
        [
            d
            for d in (pass1.get("dialogue_spans") or [])
            if isinstance(d, dict)
            and 0 <= _as_int(d.get("start")) < _as_int(d.get("end")) <= n
        ],
        key=lambda d: _as_int(d.get("start")),
    )
    speaker_by_dialogue: dict[int, str] = {}
    for tag in pass1.get("speaker_tags") or []:
        if not isinstance(tag, dict):
            continue
        di = _as_int(tag.get("dialogue_index"), -1)
        name = tag.get("attributed_name")
        if di < 0 or not isinstance(name, str) or not name:
            continue
        speaker_by_dialogue[di] = (
            "unknown" if name == "unknown" else _entity_key_from_name(name)
        )

    cursor = left
    beats: list[dict[str, Any]] = []
    for i, d in enumerate(dialogues):
        start = _as_int(d["start"])
        end = _as_int(d["end"])
        if start > cursor:
            beats.append(
                {
                    "beat_order": len(beats),
                    "beat_type": "narration",
                    "speaker_key": "narrator",
                    "start": cursor,
                    "end": start,
                    "tenor_mood_tone": "neutral",
                    "delivery_notes": dict(_DEFAULT_DELIVERY),
                    "pause_after_ms": 120,
                }
            )
        beats.append(
            {
                "beat_order": len(beats),
                "beat_type": "dialogue",
                "speaker_key": speaker_by_dialogue.get(i, "unknown"),
                "start": start,
                "end": end,
                "tenor_mood_tone": "neutral",
                "delivery_notes": dict(_DEFAULT_DELIVERY),
                "pause_after_ms": 150,
            }
        )
        cursor = max(cursor, end)
    if cursor < right:
        beats.append(
            {
                "beat_order": len(beats),
                "beat_type": "narration",
                "speaker_key": "narrator",
                "start": cursor,
                "end": right,
                "tenor_mood_tone": "neutral",
                "delivery_notes": dict(_DEFAULT_DELIVERY),
                "pause_after_ms": 250,
            }
        )
    if not beats and left < right:
        beats.append(
            {
                "beat_order": 0,
                "beat_type": "narration",
                "speaker_key": "narrator",
                "start": left,
                "end": right,
                "tenor_mood_tone": "neutral",
                "delivery_notes": dict(_DEFAULT_DELIVERY),
                "pause_after_ms": 250,
            }
        )
    return beats


def sanitize_pass2(
    data: dict[str, Any],
    chunk_text: str,
    pass1: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Repair common Pass 2 shape mistakes from local models."""
    raw = data if isinstance(data, dict) else {}
    out: dict[str, Any] = {}
    n = len(chunk_text)
    pass1 = pass1 or {}

    narrator = raw.get("narrator")
    if not isinstance(narrator, dict):
        narrator = {}
    if "pov" in raw and "pov" not in narrator:
        narrator["pov"] = raw.get("pov")
    if "focal_character_key" in raw and "focal_character_key" not in narrator:
        narrator["focal_character_key"] = raw.get("focal_character_key")
    pov = narrator.get("pov") if narrator.get("pov") in _POVS else "unknown"
    focal = narrator.get("focal_character_key")
    if focal is not None and not isinstance(focal, str):
        focal = None
    out["narrator"] = {"pov": pov, "focal_character_key": focal}

    characters: list[dict[str, Any]] = []
    for c in raw.get("characters") or []:
        if not isinstance(c, dict):
            continue
        entity_key = c.get("entity_key")
        name = c.get("canonical_name") or c.get("name")
        if not isinstance(entity_key, str) or not entity_key:
            if isinstance(name, str) and name:
                entity_key = _entity_key_from_name(name)
            else:
                continue
        if entity_key == "narrator":
            continue
        if not isinstance(name, str) or not name:
            name = entity_key.replace("_", " ").title()
        aliases = c.get("aliases") if isinstance(c.get("aliases"), list) else []
        aliases = [a for a in aliases if isinstance(a, str) and a]
        if name not in aliases:
            aliases = [name, *aliases]
        gender = c.get("inferred_gender") if c.get("inferred_gender") in _GENDERS else "unknown"
        age = c.get("age_bracket") if c.get("age_bracket") in _AGES else "unknown"
        accent = c.get("accent_cues") if isinstance(c.get("accent_cues"), list) else []
        accent = [a for a in accent if isinstance(a, str)]
        vocal = c.get("vocal_traits") if isinstance(c.get("vocal_traits"), list) else []
        vocal = [v for v in vocal if isinstance(v, str)]
        characters.append(
            {
                "entity_key": entity_key,
                "canonical_name": name,
                "aliases": aliases,
                "inferred_gender": gender,
                "age_bracket": age,
                "accent_cues": accent,
                "vocal_traits": vocal,
                "speaks_audible_dialogue": bool(c.get("speaks_audible_dialogue", True)),
                "voices_chapter_narration": bool(c.get("voices_chapter_narration", False)),
                "match_prior_id": c.get("match_prior_id")
                if isinstance(c.get("match_prior_id"), (str, type(None)))
                else None,
            }
        )

    # Ensure speakers referenced by pass1 tags exist as characters.
    for tag in pass1.get("speaker_tags") or []:
        if not isinstance(tag, dict):
            continue
        name = tag.get("attributed_name")
        if not isinstance(name, str) or name in {"", "unknown", "narrator"}:
            continue
        key = _entity_key_from_name(name)
        if any(c["entity_key"] == key for c in characters):
            continue
        characters.append(
            {
                "entity_key": key,
                "canonical_name": name,
                "aliases": [name],
                "inferred_gender": "unknown",
                "age_bracket": "unknown",
                "accent_cues": [],
                "vocal_traits": [],
                "speaks_audible_dialogue": True,
                "voices_chapter_narration": False,
                "match_prior_id": None,
            }
        )
    out["characters"] = characters

    known_keys = {c["entity_key"] for c in characters} | {"narrator"}
    relationships = []
    for rel in raw.get("relationships") or []:
        if not isinstance(rel, dict):
            continue
        from_key = rel.get("from_key") or rel.get("from")
        to_key = rel.get("to_key") or rel.get("to")
        relation = rel.get("relation") or rel.get("type")
        evidence = rel.get("evidence") or ""
        if not isinstance(from_key, str) or not isinstance(to_key, str):
            continue
        if from_key not in known_keys or to_key not in known_keys:
            continue
        if not isinstance(relation, str) or not relation:
            continue
        if not isinstance(evidence, str):
            evidence = ""
        relationships.append(
            {
                "from_key": from_key,
                "to_key": to_key,
                "relation": relation,
                "evidence": evidence,
            }
        )
    out["relationships"] = relationships

    beats: list[dict[str, Any]] = []
    for b in raw.get("beats") or []:
        if not isinstance(b, dict):
            continue
        beat_type = b.get("beat_type") or b.get("type")
        if beat_type not in _BEAT_TYPES:
            continue
        start = _as_int(b.get("start"), -1)
        end = _as_int(b.get("end"), -1)
        if not (0 <= start < end <= n):
            content = b.get("content") or b.get("text") or b.get("raw_text")
            if isinstance(content, str) and content:
                idx = chunk_text.find(content[:80] if len(content) > 80 else content)
                if idx >= 0 and len(content) <= n:
                    # Prefer exact full match when possible.
                    full = chunk_text.find(content)
                    if full >= 0:
                        start, end = full, full + len(content)
                    else:
                        start, end = idx, min(n, idx + len(content))
        if not (0 <= start < end <= n):
            continue
        speaker = b.get("speaker_key") or b.get("speaker") or "narrator"
        if not isinstance(speaker, str) or not speaker:
            speaker = "narrator"
        tenor = b.get("tenor_mood_tone")
        if not isinstance(tenor, str):
            # Models sometimes put the tone string where delivery_notes should be.
            if isinstance(b.get("delivery_notes"), str):
                tenor = b.get("delivery_notes")
            else:
                tenor = "neutral"
        delivery = _default_delivery(b.get("delivery_notes"))
        pause = _as_int(b.get("pause_after_ms"), 200)
        pause = max(0, min(10000, pause))
        beats.append(
            {
                "beat_order": len(beats),
                "beat_type": beat_type,
                "speaker_key": speaker,
                "start": start,
                "end": end,
                "tenor_mood_tone": tenor,
                "delivery_notes": delivery,
                "pause_after_ms": pause,
            }
        )

    # If model produced one giant/invalid beat blob, rebuild from Pass 1.
    rebuild = False
    if not beats:
        rebuild = True
    elif len(beats) == 1 and pass1.get("has_audible_dialogue") and pass1.get("dialogue_spans"):
        rebuild = True
    else:
        # Coverage check for non-whitespace
        left = next((i for i, ch in enumerate(chunk_text) if not ch.isspace()), 0)
        right = n - next(
            (i for i, ch in enumerate(reversed(chunk_text)) if not ch.isspace()), 0
        )
        covered = [False] * n
        for b in beats:
            for i in range(b["start"], b["end"]):
                covered[i] = True
        for i in range(left, right):
            if not chunk_text[i].isspace() and not covered[i]:
                rebuild = True
                break

    if rebuild:
        beats = _beats_from_pass1(chunk_text, pass1)

    out["beats"] = beats
    return out
