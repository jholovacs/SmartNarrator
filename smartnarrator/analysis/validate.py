"""Post-schema forensic guards for Pass 1 and Pass 2."""

from __future__ import annotations

from typing import Any


def _slice_ok(text: str, start: int, end: int, expected: str, label: str) -> str | None:
    if not (0 <= start < end <= len(text)):
        return f"{label}: offsets [{start},{end}) out of range for len={len(text)}"
    actual = text[start:end]
    if actual != expected:
        return f"{label}: slice mismatch expected={expected!r} actual={actual!r}"
    return None


def _require_keys(obj: dict[str, Any], keys: tuple[str, ...], label: str) -> list[str]:
    missing = [k for k in keys if k not in obj]
    if missing:
        return [f"{label}: missing keys {missing}"]
    return []


def guard_pass1(chunk_text: str, data: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    dialogue = data.get("dialogue_spans") or []
    has_dialogue = bool(data.get("has_audible_dialogue"))
    if has_dialogue != bool(dialogue):
        errors.append("has_audible_dialogue must be true iff dialogue_spans is non-empty")

    try:
        spans = sorted(
            (int(d["start"]), int(d["end"]), i)
            for i, d in enumerate(dialogue)
            if isinstance(d, dict) and "start" in d and "end" in d
        )
    except (TypeError, ValueError) as exc:
        return [f"dialogue_spans: invalid offsets ({exc})"]

    for i in range(len(spans) - 1):
        if spans[i][1] > spans[i + 1][0]:
            errors.append(
                f"dialogue_spans overlap: index {spans[i][2]} and {spans[i + 1][2]}"
            )

    person_surfaces = {
        e.get("surface")
        for e in (data.get("named_entities") or [])
        if isinstance(e, dict) and e.get("kind") == "person" and e.get("surface")
    }

    for i, ent in enumerate(data.get("named_entities") or []):
        if not isinstance(ent, dict):
            errors.append(f"named_entities[{i}]: not an object")
            continue
        errors.extend(
            _require_keys(ent, ("surface", "start", "end", "kind"), f"named_entities[{i}]")
        )
        if errors and errors[-1].startswith(f"named_entities[{i}]"):
            continue
        err = _slice_ok(
            chunk_text, int(ent["start"]), int(ent["end"]), str(ent["surface"]),
            f"named_entities[{i}]",
        )
        if err:
            errors.append(err)

    for i, d in enumerate(dialogue):
        if not isinstance(d, dict):
            errors.append(f"dialogue_spans[{i}]: not an object")
            continue
        errors.extend(_require_keys(d, ("start", "end", "text"), f"dialogue_spans[{i}]"))
        if "start" not in d or "end" not in d or "text" not in d:
            continue
        err = _slice_ok(
            chunk_text, int(d["start"]), int(d["end"]), str(d["text"]),
            f"dialogue_spans[{i}]",
        )
        if err:
            errors.append(err)

    for i, tag in enumerate(data.get("speaker_tags") or []):
        if not isinstance(tag, dict):
            errors.append(f"speaker_tags[{i}]: not an object")
            continue
        needed = (
            "dialogue_index",
            "tag_text",
            "tag_start",
            "tag_end",
            "attributed_name",
            "direction",
        )
        missing = _require_keys(tag, needed, f"speaker_tags[{i}]")
        if missing:
            errors.extend(missing)
            continue
        tag_start = int(tag["tag_start"])
        tag_end = int(tag["tag_end"])
        if tag_end < tag_start:
            errors.append(f"speaker_tags[{i}]: tag_end < tag_start")
        elif tag_end > tag_start:
            err = _slice_ok(
                chunk_text,
                tag_start,
                tag_end,
                str(tag["tag_text"]),
                f"speaker_tags[{i}]",
            )
            if err:
                errors.append(err)
        di = int(tag["dialogue_index"])
        if di < 0 or di >= len(dialogue):
            errors.append(f"speaker_tags[{i}]: dialogue_index {di} out of range")
        name = tag["attributed_name"]
        if name != "unknown" and name not in person_surfaces:
            errors.append(
                f"speaker_tags[{i}]: attributed_name {name!r} must be a person "
                "entity surface or 'unknown'"
            )

    for i, seg in enumerate(data.get("narration_segments") or []):
        if not isinstance(seg, dict) or "start" not in seg or "end" not in seg:
            errors.append(f"narration_segments[{i}]: missing start/end")
            continue
        if not (0 <= int(seg["start"]) < int(seg["end"]) <= len(chunk_text)):
            errors.append(f"narration_segments[{i}]: invalid offsets")

    return errors


def guard_pass2(
    chunk_text: str,
    pass1: dict[str, Any],
    data: dict[str, Any],
    prior_keys: set[str],
    prior_ids: set[str],
    prior_names_aliases: set[str],
) -> list[str]:
    errors: list[str] = []
    beats = data.get("beats") or []
    characters = data.get("characters") or []
    payload_keys = {
        c["entity_key"] for c in characters if isinstance(c, dict) and "entity_key" in c
    }
    allowed_speakers = payload_keys | prior_keys | {"narrator", "unknown"}

    person_surfaces = {
        e.get("surface")
        for e in (pass1.get("named_entities") or [])
        if isinstance(e, dict) and e.get("kind") == "person" and e.get("surface")
    }
    known_names = person_surfaces | prior_names_aliases
    payload_names = {
        c.get("canonical_name")
        for c in characters
        if isinstance(c, dict) and c.get("canonical_name")
    } | {
        a
        for c in characters
        if isinstance(c, dict)
        for a in (c.get("aliases") or [])
    }

    for c in characters:
        if not isinstance(c, dict) or "entity_key" not in c:
            errors.append("characters: entry missing entity_key")
            continue
        mid = c.get("match_prior_id")
        if mid is not None and mid not in prior_ids:
            errors.append(
                f"character {c['entity_key']}: match_prior_id not in PRIOR_REGISTRY"
            )
        name = c.get("canonical_name")
        if (
            c["entity_key"] != "narrator"
            and name
            and name not in known_names
            and name not in payload_names
        ):
            errors.append(
                f"character {c['entity_key']}: canonical_name "
                f"{name!r} not evidenced in Pass1/PRIOR"
            )

    has_dialogue = bool(pass1.get("has_audible_dialogue"))
    if not has_dialogue:
        for i, b in enumerate(beats):
            if not isinstance(b, dict):
                continue
            if b.get("beat_type") not in {"narration", "sfx_cue"}:
                errors.append(
                    f"beats[{i}]: narration-only chunk cannot use beat_type {b.get('beat_type')}"
                )
            if b.get("speaker_key") != "narrator":
                errors.append(f"beats[{i}]: narration-only chunk speaker must be narrator")

    orders = [b.get("beat_order") for b in beats if isinstance(b, dict)]
    if orders != list(range(len(beats))):
        errors.append("beat_order must be contiguous 0..n-1")

    prev_end = -1
    for i, b in enumerate(beats):
        if not isinstance(b, dict):
            errors.append(f"beats[{i}]: not an object")
            continue
        missing = _require_keys(b, ("start", "end", "speaker_key", "beat_type"), f"beats[{i}]")
        if missing:
            errors.extend(missing)
            continue
        start, end = int(b["start"]), int(b["end"])
        if not (0 <= start < end <= len(chunk_text)):
            errors.append(f"beats[{i}]: offsets [{start},{end}) out of range")
            continue
        if prev_end >= 0:
            if start < prev_end:
                errors.append(f"beats[{i}]: overlaps previous beat")
            elif start > prev_end and chunk_text[prev_end:start].strip():
                errors.append(f"beats[{i}]: non-whitespace gap before beat")
        prev_end = end
        if b["speaker_key"] not in allowed_speakers:
            errors.append(f"beats[{i}]: unknown speaker_key {b['speaker_key']!r}")

    if beats and chunk_text.strip():
        left = next((i for i, ch in enumerate(chunk_text) if not ch.isspace()), 0)
        right = len(chunk_text) - next(
            (i for i, ch in enumerate(reversed(chunk_text)) if not ch.isspace()), 0
        )
        covered = [False] * len(chunk_text)
        for b in beats:
            if not isinstance(b, dict) or "start" not in b or "end" not in b:
                continue
            for idx in range(max(0, int(b["start"])), min(len(chunk_text), int(b["end"]))):
                covered[idx] = True
        for idx in range(left, right):
            if not chunk_text[idx].isspace() and not covered[idx]:
                errors.append("beats do not cover all non-whitespace chunk content")
                break

    for i, rel in enumerate(data.get("relationships") or []):
        if not isinstance(rel, dict):
            errors.append(f"relationships[{i}]: not an object")
            continue
        evidence = rel.get("evidence") or ""
        if evidence and evidence not in chunk_text and evidence not in known_names | payload_names:
            errors.append(f"relationships[{i}]: evidence not found in chunk/names")
        for key_field in ("from_key", "to_key"):
            key = rel.get(key_field)
            if key not in payload_keys | prior_keys | {"narrator"}:
                errors.append(
                    f"relationships[{i}]: {key_field} {key!r} not in registry"
                )

    return errors
