"""Preparse-mode analysis: span artifacts, director requests, beat assembly."""

from __future__ import annotations

import ast
import re
import sqlite3
from collections.abc import Collection
from typing import Any

from smartnarrator.analysis import registry as reg
from smartnarrator.analysis.coalesce import BeatDraft, coalesce, trim_locked
from smartnarrator.analysis.preparse import (
    HIGH,
    LOW,
    NARRATOR_KEY,
    PREPARSE_VERSION,
    QUOTE,
    guess_pov,
    preparse_chapter,
    spans_in_range,
    tag_spans,
)
from smartnarrator.config import AppConfig

DEFAULT_DELIVERY: dict[str, Any] = {
    "pace": "moderate",
    "intensity": "medium",
    "whisper": False,
    "shout": False,
    "hesitation": False,
}
_DELIVERY_KEYS = tuple(DEFAULT_DELIVERY)
_PRONOUN_ALIASES = {"i", "me", "he", "she", "they", "we", "you", "him", "her", "them"}


def is_preparse_artifact(data: dict[str, Any] | None) -> bool:
    return bool(data) and data.get("engine") == "preparse"


def _span_dict(sp: Any, attr: Any, text: str, *, with_text: bool) -> dict[str, Any]:
    out = {
        "span_id": sp.span_id,
        "kind": sp.kind,
        "start": sp.start_offset,
        "end": sp.end_offset,
        "para": sp.para_index,
        "scene": sp.scene_index,
        "cont": sp.continues_from_prev,
        "speaker": attr.speaker_key if attr else None,
        "confidence": attr.confidence if attr else LOW,
        "evidence": attr.evidence if attr else "",
        "candidate": attr.candidate_speaker if attr else None,
        "tag": attr.tag_surface if attr else None,
    }
    if with_text:
        out["text"] = text[sp.start_offset : sp.end_offset]
    return out


def _norm_text(text: str) -> str:
    return " " + re.sub(r"[^\w\s]", " ", text.casefold()) + " "


def build_pass1_artifact(
    conn: sqlite3.Connection,
    *,
    job_id: str,
    chunk: sqlite3.Row,
    source_text: str,
    config: AppConfig,
) -> dict[str, Any]:
    """Deterministic Pass 1: chapter-wide preparse + fast-path tags for one chunk."""
    chapter = conn.execute(
        "SELECT * FROM chapters WHERE id = ?", (chunk["chapter_id"],)
    ).fetchone()
    scene_offsets = [
        r["start_offset"]
        for r in conn.execute(
            "SELECT start_offset FROM chunks WHERE chapter_id = ? AND scene_break_before = 1",
            (chunk["chapter_id"],),
        )
    ]
    spans = preparse_chapter(
        source_text,
        chapter_index=chapter["chapter_index"],
        start=chapter["start_offset"],
        end=chapter["end_offset"],
        scene_break_patterns=config.ingest.scene_break_patterns,
        scene_break_offsets=scene_offsets,
    )
    aliases = reg.alias_index(conn, job_id)
    fp_key = reg.first_person_key(conn, job_id, chapter["id"])
    tags = tag_spans(
        source_text,
        spans,
        alias_index=aliases,
        first_person_key=fp_key,
        use_spacy=config.pipeline.use_spacy,
    )
    attrs = tags.attributions

    chunk_start, chunk_end = chunk["start_offset"], chunk["end_offset"]
    in_chunk = spans_in_range(spans, chunk_start, chunk_end)
    first_i = spans.index(in_chunk[0]) if in_chunk else 0
    last_i = spans.index(in_chunk[-1]) if in_chunk else -1
    n_before = max(0, config.pipeline.director_context_before)
    n_after = max(0, config.pipeline.director_context_after)
    before = spans[max(0, first_i - n_before) : first_i] if in_chunk else []
    after = spans[last_i + 1 : last_i + 1 + n_after] if in_chunk else []

    referenced = {
        attrs[s.span_id].speaker_key for s in in_chunk if s.span_id in attrs
    } | {attrs[s.span_id].candidate_speaker for s in in_chunk if s.span_id in attrs}
    new_chars = [
        {"entity_key": k, "canonical_name": name}
        for k, name in sorted(tags.new_characters.items())
        if k in referenced
    ]

    # Scene cast: characters named (or speaking) in the scene up to the lookahead.
    scene_cast: set[str] = set()
    if in_chunk:
        scene = in_chunk[0].scene_index
        scene_start = next(s.start_offset for s in spans if s.scene_index == scene)
        window_end = after[-1].end_offset if after else chunk_end
        hay = _norm_text(source_text[scene_start:window_end])
        for alias, key in {**aliases, **{n["canonical_name"].casefold(): n["entity_key"] for n in new_chars}}.items():
            if alias and alias not in _PRONOUN_ALIASES and f" {alias} " in hay:
                scene_cast.add(key)
        for s in spans:
            if s.scene_index == scene and s.start_offset < window_end:
                a = attrs.get(s.span_id)
                if a and a.speaker_key and a.speaker_key != NARRATOR_KEY:
                    scene_cast.add(a.speaker_key)
    if fp_key:
        scene_cast.add(fp_key)

    return {
        "engine": "preparse",
        "version": PREPARSE_VERSION,
        "chunk_start": chunk_start,
        "chunk_end": chunk_end,
        "pov": guess_pov(source_text, spans),
        "first_person_key": fp_key,
        "spans": [
            _span_dict(s, attrs.get(s.span_id), source_text, with_text=False) for s in in_chunk
        ],
        "context_before": [
            _span_dict(s, attrs.get(s.span_id), source_text, with_text=True) for s in before
        ],
        "context_after": [
            _span_dict(s, attrs.get(s.span_id), source_text, with_text=True) for s in after
        ],
        "new_characters": new_chars,
        "scene_cast": sorted(scene_cast),
    }


def overlay_db_speakers(
    conn: sqlite3.Connection, chunk: sqlite3.Row, context: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Prefer speakers already written to audio_beats for context spans."""
    out = []
    for sp in context:
        row = conn.execute(
            """
            SELECT speaker_label FROM audio_beats
            WHERE chapter_id = ? AND chunk_id != ?
              AND start_offset < ? AND end_offset > ?
            ORDER BY is_user_locked DESC, start_offset LIMIT 1
            """,
            # Overlap, not containment: beats are trimmed of the span's quotation marks.
            (chunk["chapter_id"], chunk["id"], sp["end"], sp["start"]),
        ).fetchone()
        if row and row["speaker_label"]:
            sp = {**sp, "speaker": row["speaker_label"], "confidence": HIGH, "evidence": "db"}
        out.append(sp)
    return out


def build_cast(
    conn: sqlite3.Connection, job_id: str, artifact: dict[str, Any]
) -> list[dict[str, Any]]:
    """Closed speaker enum for the director: scene cast, else whole registry."""
    rows = conn.execute(
        """
        SELECT id, entity_key, canonical_name, gender FROM characters
        WHERE job_id = ? AND merged_into_id IS NULL
          AND entity_key NOT IN ('narrator', 'unknown')
        ORDER BY entity_key
        """,
        (job_id,),
    ).fetchall()
    registry = {
        r["entity_key"]: {
            "id": r["entity_key"],
            "name": r["canonical_name"],
            "gender": r["gender"],
            "aliases": [
                a["alias"]
                for a in conn.execute(
                    "SELECT alias FROM character_aliases WHERE character_id = ? ORDER BY alias LIMIT 6",
                    (r["id"],),
                )
            ],
        }
        for r in rows
    }
    for nc in artifact.get("new_characters") or []:
        registry.setdefault(
            nc["entity_key"],
            {
                "id": nc["entity_key"],
                "name": nc["canonical_name"],
                "gender": "unknown",
                "aliases": [nc["canonical_name"]],
            },
        )
    scene = [k for k in artifact.get("scene_cast") or [] if k in registry]
    keys = scene if len(scene) >= 2 else sorted(registry)
    cast = [registry[k] for k in keys]
    cast.append({"id": NARRATOR_KEY, "name": "Narrator", "gender": "unknown", "aliases": []})
    cast.append({"id": "unknown", "name": "Unknown", "gender": "unknown", "aliases": []})
    return cast


def plan_director(
    artifact: dict[str, Any],
    *,
    chunk_text: str,
    context_before: list[dict[str, Any]],
    context_after: list[dict[str, Any]],
    cast: list[dict[str, Any]],
    mood_tagging: bool,
) -> dict[str, Any] | None:
    """Compact director request, or None when no LLM call is needed."""
    chunk_start = artifact["chunk_start"]
    spans = artifact["spans"]
    targets = [s for s in spans if s["kind"] == QUOTE and s["confidence"] != HIGH]
    mood_only = (
        [s for s in spans if s["kind"] == QUOTE and s["confidence"] == HIGH]
        if mood_tagging
        else []
    )
    if not targets and not mood_only:
        return None

    ordered = [*context_before, *spans, *context_after]
    pos = {s["span_id"]: i for i, s in enumerate(ordered)}

    def text_of(s: dict[str, Any]) -> str:
        if "text" in s:
            return s["text"]
        return chunk_text[s["start"] - chunk_start : s["end"] - chunk_start]

    needed: set[str] = {s["span_id"] for s in mood_only}
    target_items = []
    for t in targets:
        i = pos[t["span_id"]]
        before_ids = [s["span_id"] for s in ordered[max(0, i - 4) : i]]
        after_ids = [s["span_id"] for s in ordered[i + 1 : i + 3]]
        needed.update(before_ids, after_ids, [t["span_id"]])
        item: dict[str, Any] = {
            "span_id": t["span_id"],
            "before": before_ids,
            "after": after_ids,
        }
        if t.get("speaker"):
            item["candidate"] = t["speaker"]
        if t.get("evidence"):
            item["hint"] = t["evidence"]
        target_items.append(item)

    span_table = {}
    for s in ordered:
        if s["span_id"] not in needed:
            continue
        entry: dict[str, Any] = {
            "kind": "quote" if s["kind"] == QUOTE else "narration",
            "text": text_of(s),
        }
        if s.get("speaker") and s["confidence"] == HIGH:
            entry["speaker"] = s["speaker"]
            entry["confidence"] = s["confidence"]
        span_table[s["span_id"]] = entry

    return {
        "cast": cast,
        "spans": span_table,
        "targets": target_items,
        "mood_only": [s["span_id"] for s in mood_only],
    }


def director_schema(base: dict[str, Any], request: dict[str, Any]) -> dict[str, Any]:
    """Fill the closed enums (target ids, mood ids, cast ids) into the schema."""
    import copy

    schema = copy.deepcopy(base)
    props = schema["properties"]
    target_ids = [t["span_id"] for t in request["targets"]]
    mood_ids = list(request["mood_only"])
    cast_ids = [c["id"] for c in request["cast"]]
    res_items = props["resolutions"]["items"]["properties"]
    res_items["span_id"]["enum"] = target_ids or ["__none__"]
    res_items["speaker_id"]["enum"] = cast_ids
    props["moods"]["items"]["properties"]["span_id"]["enum"] = mood_ids or ["__none__"]
    if not target_ids:
        props["resolutions"]["maxItems"] = 0
    if not mood_ids:
        props["moods"]["maxItems"] = 0
    return schema


def _delivery(item: dict[str, Any] | None) -> tuple[str, dict[str, Any]]:
    if not item:
        return "neutral", dict(DEFAULT_DELIVERY)
    mood = str(item.get("mood") or "neutral").strip() or "neutral"
    return mood, {k: item.get(k, DEFAULT_DELIVERY[k]) for k in _DELIVERY_KEYS}


FALLBACK_REASONS = ("timeout", "refusal", "schema_error", "unknown_ref", "transport")

_REFUSAL_RE = re.compile(
    r"\b(?:I\s+(?:can(?:no|')t|cannot|won't|will\s+not|am\s+(?:not\s+able|unable))"
    r"|I'm\s+(?:sorry|not\s+able|unable)|as\s+an\s+AI|unable\s+to\s+(?:help|assist|comply)"
    r"|(?:explicit|violent|harmful|sexual)\s+content|content\s+polic(?:y|ies))",
    re.IGNORECASE,
)
_TIMEOUT_RE = re.compile(r"time(?:d)?\s*out|timeout", re.IGNORECASE)
_UNKNOWN_REF_RE = re.compile(r"unknown (?:span_id|speaker_id)")
_ENUM_RE = re.compile(r"is not one of (\[.*\])\s*$")


def classify_director_failure(
    errors: list[str],
    raw: str | None,
    *,
    id_sets: Collection[Collection[str]] = (),
) -> str:
    """
    Bucket a failed director call into one of `FALLBACK_REASONS`.

    `id_sets` are the closed span/cast id enums of the request, so a schema
    enum violation on an id counts as `unknown_ref` rather than `schema_error`.
    """
    text = (raw or "").strip()
    if text and not text.startswith("{") and _REFUSAL_RE.search(text[:600]):
        return "refusal"
    if errors and all(e.startswith("transport/error") for e in errors):
        return "timeout" if any(_TIMEOUT_RE.search(e) for e in errors) else "transport"
    closed = [set(ids) for ids in id_sets if ids]
    for e in errors:
        if _UNKNOWN_REF_RE.search(e):
            return "unknown_ref"
        m = _ENUM_RE.search(e)
        if m and closed:
            try:
                allowed = set(ast.literal_eval(m.group(1)))
            except (ValueError, SyntaxError):
                continue
            if any(allowed == ids for ids in closed):
                return "unknown_ref"
    return "schema_error"


def assemble_payload(
    artifact: dict[str, Any],
    *,
    chunk_text: str,
    resolutions: dict[str, dict[str, Any]],
    moods: dict[str, dict[str, Any]],
    locked_ranges: list[tuple[int, int]],
) -> dict[str, Any]:
    """
    Build a Pass 2 payload (legacy shape, chunk-relative offsets) from spans
    plus director output. Locked beats win; drafts are coalesced afterwards.
    """
    chunk_start = artifact["chunk_start"]
    new_keys = {nc["entity_key"] for nc in artifact.get("new_characters") or []}
    confirmed = {r.get("speaker_id") for r in resolutions.values()}
    span_meta: dict[str, dict[str, Any]] = {}
    drafts: list[BeatDraft] = []
    for s in artifact["spans"]:
        sid = s["span_id"]
        if s["kind"] == QUOTE:
            res = resolutions.get(sid)
            if res:
                speaker = res["speaker_id"]
                confidence = res.get("confidence", LOW)
                evidence = f"llm:{res.get('evidence', '')}"
                mood, delivery = _delivery(res)
            else:
                speaker = s.get("speaker") or "unknown"
                confidence = s["confidence"]
                evidence = s.get("evidence") or ""
                if speaker in new_keys and speaker not in confirmed:
                    evidence = f"unconfirmed_new_name:{speaker}"
                    speaker, confidence = "unknown", LOW
                mood, delivery = _delivery(moods.get(sid))
            beat_type = "dialogue"
        else:
            speaker, confidence, evidence = NARRATOR_KEY, HIGH, "narration"
            beat_type = "narration"
            mood, delivery = "neutral", dict(DEFAULT_DELIVERY)
        span_meta[sid] = {
            "speaker": speaker,
            "confidence": confidence,
            "evidence": evidence,
            "candidate": s.get("candidate"),
        }
        drafts.append(
            BeatDraft(
                span_ids=(sid,),
                beat_type=beat_type,
                speaker_key=speaker,
                start=s["start"] - chunk_start,
                end=s["end"] - chunk_start,
                para_index=s["para"],
                scene_index=s["scene"],
                continues_from_prev=bool(s.get("cont")),
                tenor_mood_tone=mood,
                delivery_notes=delivery,
            )
        )

    rel_locked = [(a - chunk_start, b - chunk_start) for a, b in locked_ranges]
    drafts = trim_locked(drafts, rel_locked, chunk_text)
    beats = coalesce(drafts, rel_locked)

    out_beats = []
    for i, b in enumerate(beats):
        nxt = beats[i + 1] if i + 1 < len(beats) else None
        if nxt is None or nxt.scene_index != b.scene_index:
            pause = 600
        elif nxt.para_index != b.para_index:
            pause = 350
        else:
            pause = 150
        out_beats.append(
            {
                "beat_order": i,
                "beat_type": b.beat_type,
                "speaker_key": b.speaker_key,
                "start": b.start,
                "end": b.end,
                "tenor_mood_tone": b.tenor_mood_tone,
                "delivery_notes": b.delivery_notes,
                "pause_after_ms": pause,
                "span_ids": list(b.span_ids),
            }
        )

    used_speakers = {b["speaker_key"] for b in out_beats}
    characters = [
        {
            "entity_key": nc["entity_key"],
            "canonical_name": nc["canonical_name"],
            "aliases": [nc["canonical_name"]],
            "inferred_gender": "unknown",
            "age_bracket": "unknown",
            "accent_cues": [],
            "vocal_traits": [],
            "speaks_audible_dialogue": True,
            "voices_chapter_narration": False,
            "match_prior_id": None,
        }
        for nc in artifact.get("new_characters") or []
        if nc["entity_key"] in used_speakers
    ]
    pov = artifact.get("pov") or "unknown"
    focal = artifact.get("first_person_key") if pov == "first" else None
    return {
        "engine": "preparse",
        "narrator": {"pov": pov, "focal_character_key": focal},
        "characters": characters,
        "relationships": [],
        "beats": out_beats,
        "spans": span_meta,
    }
