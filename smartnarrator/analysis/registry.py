"""Lock-aware character / alias / relationship upserts and prior registry."""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from smartnarrator.ids import new_id
from smartnarrator.log import EventLogger
from smartnarrator.textutil import MAX_BEAT_WORDS, is_speakable_text, split_spans, trim_span


def normalize_alias(alias: str) -> str:
    return re.sub(r"[^\w\s]", "", alias.casefold()).strip()


def load_prior_registry(conn: sqlite3.Connection, job_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT id, entity_key, canonical_name, is_user_locked, merged_into_id
        FROM characters
        WHERE job_id = ? AND merged_into_id IS NULL
        ORDER BY entity_key
        """,
        (job_id,),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        aliases = [
            r["alias"]
            for r in conn.execute(
                "SELECT alias FROM character_aliases WHERE character_id = ? ORDER BY alias",
                (row["id"],),
            )
        ]
        out.append(
            {
                "id": row["id"],
                "entity_key": row["entity_key"],
                "canonical_name": row["canonical_name"],
                "aliases": aliases,
                "is_user_locked": bool(row["is_user_locked"]),
            }
        )
    return out


def _final_ids(conn: sqlite3.Connection, job_id: str) -> dict[str, tuple[str, str]]:
    """character_id -> (final character_id, final entity_key), following merges."""
    rows = {
        r["id"]: (r["entity_key"], r["merged_into_id"])
        for r in conn.execute(
            "SELECT id, entity_key, merged_into_id FROM characters WHERE job_id = ?",
            (job_id,),
        )
    }
    out: dict[str, tuple[str, str]] = {}
    for cid in rows:
        cur, seen = cid, set()
        while rows[cur][1] and rows[cur][1] in rows and cur not in seen:
            seen.add(cur)
            cur = rows[cur][1]
        out[cid] = (cur, rows[cur][0])
    return out


def alias_index(conn: sqlite3.Connection, job_id: str) -> dict[str, str]:
    """Normalized alias / canonical name / entity_key -> final entity_key."""
    finals = _final_ids(conn, job_id)
    index: dict[str, str] = {}
    for r in conn.execute(
        "SELECT id, entity_key, canonical_name FROM characters WHERE job_id = ? "
        "AND merged_into_id IS NULL AND entity_key NOT IN ('narrator', 'unknown')",
        (job_id,),
    ):
        index.setdefault(normalize_alias(r["canonical_name"]), r["entity_key"])
        index.setdefault(normalize_alias(r["entity_key"].replace("_", " ")), r["entity_key"])
    for r in conn.execute(
        "SELECT character_id, alias_normalized FROM character_aliases WHERE job_id = ?",
        (job_id,),
    ):
        final = finals.get(r["character_id"])
        if final and final[1] not in ("narrator", "unknown"):
            index[r["alias_normalized"]] = final[1]
    return index


def first_person_key(conn: sqlite3.Connection, job_id: str, chapter_id: str) -> str | None:
    """Entity key speaking first-person dialogue for a chapter, if known."""
    row = conn.execute(
        "SELECT narrator_character_id FROM chapters WHERE id = ?", (chapter_id,)
    ).fetchone()
    if not row or not row["narrator_character_id"]:
        return None
    final = _final_ids(conn, job_id).get(row["narrator_character_id"])
    if not final or final[1] in ("narrator", "unknown"):
        return None
    return final[1]


def prior_index(prior: list[dict[str, Any]]) -> tuple[set[str], set[str], set[str]]:
    keys = {p["entity_key"] for p in prior}
    ids = {p["id"] for p in prior}
    names: set[str] = set()
    for p in prior:
        names.add(p["canonical_name"])
        names.update(p["aliases"])
    return keys, ids, names


def _set_unlocked(conn: sqlite3.Connection, character_id: str, fields: dict[str, Any]) -> None:
    row = conn.execute(
        "SELECT is_user_locked FROM characters WHERE id = ?", (character_id,)
    ).fetchone()
    if row and row["is_user_locked"]:
        return
    cols = []
    vals: list[Any] = []
    for key, value in fields.items():
        cols.append(f"{key} = ?")
        vals.append(value)
    if not cols:
        return
    vals.append(character_id)
    conn.execute(f"UPDATE characters SET {', '.join(cols)} WHERE id = ?", vals)


def upsert_characters(
    conn: sqlite3.Connection,
    logger: EventLogger,
    job_id: str,
    characters: list[dict[str, Any]],
) -> dict[str, str]:
    """
    Upsert Pass 2 characters. Returns map entity_key -> character_id
    including resolved match_prior_id keys.
    """
    key_to_id: dict[str, str] = {
        r["entity_key"]: r["id"]
        for r in conn.execute(
            "SELECT id, entity_key FROM characters WHERE job_id = ? AND merged_into_id IS NULL",
            (job_id,),
        )
    }

    for c in characters:
        entity_key = c["entity_key"]
        if entity_key == "narrator":
            continue
        char_id: str | None = None
        mid = c.get("match_prior_id")
        if mid:
            row = conn.execute(
                "SELECT id, entity_key FROM characters WHERE id = ? AND job_id = ?",
                (mid, job_id),
            ).fetchone()
            if row:
                char_id = row["id"]
                key_to_id[entity_key] = char_id
                key_to_id[row["entity_key"]] = char_id

        if char_id is None and entity_key in key_to_id:
            char_id = key_to_id[entity_key]

        vocal = json.dumps(c.get("vocal_traits") or [], ensure_ascii=False)
        accent = ", ".join(c.get("accent_cues") or []) or None

        if char_id is None:
            char_id = new_id()
            conn.execute(
                """
                INSERT INTO characters (
                    id, job_id, entity_key, canonical_name, gender, age_bracket,
                    accent, vocal_traits, speaks_audible_dialogue, voices_chapter_narration,
                    is_narrator, notes, merged_into_id, is_user_locked
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, NULL, 0)
                """,
                (
                    char_id,
                    job_id,
                    entity_key,
                    c["canonical_name"],
                    c.get("inferred_gender") or "unknown",
                    c.get("age_bracket") or "unknown",
                    accent,
                    vocal,
                    1 if c.get("speaks_audible_dialogue") else 0,
                    1 if c.get("voices_chapter_narration") else 0,
                ),
            )
            key_to_id[entity_key] = char_id
        else:
            existing = conn.execute(
                "SELECT * FROM characters WHERE id = ?", (char_id,)
            ).fetchone()
            assert existing is not None
            if not existing["is_user_locked"]:
                updates: dict[str, Any] = {}
                if existing["canonical_name"] in (None, "", "unknown"):
                    updates["canonical_name"] = c["canonical_name"]
                for col, val in (
                    ("gender", c.get("inferred_gender") or "unknown"),
                    ("age_bracket", c.get("age_bracket") or "unknown"),
                ):
                    if existing[col] in (None, "", "unknown", "unspecified"):
                        updates[col] = val
                if not existing["accent"] and accent:
                    updates["accent"] = accent
                if existing["vocal_traits"] in (None, "", "[]") and c.get("vocal_traits"):
                    updates["vocal_traits"] = vocal
                if c.get("speaks_audible_dialogue"):
                    updates["speaks_audible_dialogue"] = 1
                if c.get("voices_chapter_narration"):
                    updates["voices_chapter_narration"] = 1
                _set_unlocked(conn, char_id, updates)
            else:
                logger.emit(
                    entity_type="character",
                    entity_id=char_id,
                    to_status="locked_skip",
                    detail={"event": "pass2_evidence_skipped", "entity_key": entity_key},
                )

        for alias in c.get("aliases") or []:
            _upsert_alias(conn, logger, job_id, char_id, alias)

        # Also register canonical name as alias.
        _upsert_alias(conn, logger, job_id, char_id, c["canonical_name"])

    # Ensure narrator key maps.
    narr = conn.execute(
        "SELECT id FROM characters WHERE job_id = ? AND entity_key = 'narrator'",
        (job_id,),
    ).fetchone()
    if narr:
        key_to_id["narrator"] = narr["id"]
    return key_to_id


def _upsert_alias(
    conn: sqlite3.Connection,
    logger: EventLogger,
    job_id: str,
    character_id: str,
    alias: str,
) -> None:
    norm = normalize_alias(alias)
    if not norm:
        return
    existing = conn.execute(
        """
        SELECT id, character_id, is_user_locked FROM character_aliases
        WHERE job_id = ? AND alias_normalized = ?
        """,
        (job_id, norm),
    ).fetchone()
    if existing:
        if existing["character_id"] != character_id:
            logger.emit(
                entity_type="alias",
                entity_id=existing["id"],
                to_status="alias_conflict",
                detail={
                    "event": "alias_conflict",
                    "alias": alias,
                    "existing_character_id": existing["character_id"],
                    "incoming_character_id": character_id,
                },
            )
        return
    conn.execute(
        """
        INSERT INTO character_aliases (
            id, job_id, character_id, alias, alias_normalized, kind, is_user_locked
        ) VALUES (?, ?, ?, ?, ?, 'name', 0)
        """,
        (new_id(), job_id, character_id, alias, norm),
    )


def upsert_relationships(
    conn: sqlite3.Connection,
    job_id: str,
    relationships: list[dict[str, Any]],
    key_to_id: dict[str, str],
) -> None:
    for rel in relationships:
        from_id = key_to_id.get(rel["from_key"])
        to_id = key_to_id.get(rel["to_key"])
        if not from_id or not to_id:
            continue
        existing = conn.execute(
            """
            SELECT id, is_user_locked FROM relationships
            WHERE job_id = ? AND from_character_id = ? AND to_character_id = ? AND relation = ?
            """,
            (job_id, from_id, to_id, rel["relation"]),
        ).fetchone()
        if existing:
            continue
        conn.execute(
            """
            INSERT INTO relationships (
                id, job_id, from_character_id, to_character_id, relation, evidence, is_user_locked
            ) VALUES (?, ?, ?, ?, ?, ?, 0)
            """,
            (new_id(), job_id, from_id, to_id, rel["relation"], rel.get("evidence") or ""),
        )


def replace_unlocked_beats(
    conn: sqlite3.Connection,
    *,
    job_id: str,
    chapter_id: str,
    chunk_id: str,
    chunk_start: int,
    chunk_text: str,
    beats: list[dict[str, Any]],
    key_to_id: dict[str, str],
    max_beat_words: int = MAX_BEAT_WORDS,
) -> None:
    """Delete unlocked beats for the chunk and insert Pass 2 beats (exact slices)."""
    conn.execute(
        "DELETE FROM audio_beats WHERE chunk_id = ? AND is_user_locked = 0",
        (chunk_id,),
    )
    locked = conn.execute(
        """
        SELECT start_offset, end_offset, beat_type FROM audio_beats
        WHERE chunk_id = ? AND is_user_locked = 1
        """,
        (chunk_id,),
    ).fetchall()
    locked_ranges = [(r["start_offset"], r["end_offset"]) for r in locked]

    for b in beats:
        abs_start = chunk_start + b["start"]
        abs_end = chunk_start + b["end"]
        beat_type = b["beat_type"]
        if any(abs_start < l1 and l0 < abs_end for l0, l1 in locked_ranges):
            continue
        speaker_key = b["speaker_key"]
        speaker_id = None if speaker_key == "unknown" else key_to_id.get(speaker_key)
        # Beats never begin or end on whitespace or quotation marks; the marks stay in the
        # manuscript, but not in the beat's span or text.
        t_start, t_end = trim_span(chunk_text, b["start"], b["end"])
        if not is_speakable_text(chunk_text[t_start:t_end]):
            continue  # nothing left to say once the marks and whitespace are gone
        # Long beats are split into ~MAX_BEAT_WORDS-word pieces of whole sentences; only the
        # last piece keeps the beat's pause.
        pieces = [
            (t_start + a, t_start + z)
            for a, z in split_spans(chunk_text[t_start:t_end], max_beat_words)
        ]
        for n, (p_start, p_end) in enumerate(pieces):
            raw_text = chunk_text[p_start:p_end]
            conn.execute(
                """
                INSERT INTO audio_beats (
                    id, job_id, chapter_id, chunk_id, beat_order, beat_type,
                    speaker_id, speaker_label, start_offset, end_offset, raw_text,
                    tts_ready_text, tenor_mood_tone, delivery_notes, pause_after_ms,
                    status, content_hash, retry_count, last_error, is_user_locked
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, 'PENDING', NULL, 0, NULL, 0)
                """,
                (
                    new_id(),
                    job_id,
                    chapter_id,
                    chunk_id,
                    b["beat_order"],
                    beat_type,
                    speaker_id,
                    speaker_key,
                    chunk_start + p_start,
                    chunk_start + p_end,
                    raw_text,
                    b.get("tenor_mood_tone") or "",
                    json.dumps(b.get("delivery_notes") or {}, ensure_ascii=False, sort_keys=True),
                    int(b.get("pause_after_ms") or 0) if n == len(pieces) - 1 else 0,
                ),
            )
    ordered = conn.execute(
        "SELECT id FROM audio_beats WHERE chunk_id = ? ORDER BY start_offset, end_offset",
        (chunk_id,),
    ).fetchall()
    for order, row in enumerate(ordered):
        conn.execute("UPDATE audio_beats SET beat_order = ? WHERE id = ?", (order, row["id"]))


def update_chapter_pov(
    conn: sqlite3.Connection,
    chapter_id: str,
    pov: str,
    focal_key: str | None,
    key_to_id: dict[str, str],
) -> None:
    chapter = conn.execute("SELECT * FROM chapters WHERE id = ?", (chapter_id,)).fetchone()
    if chapter is None:
        return
    if chapter["is_user_locked"]:
        return
    narrator_id = key_to_id.get(focal_key) if focal_key else key_to_id.get("narrator")
    current_pov = chapter["pov"]
    new_pov = pov if pov in {
        "first", "second", "third_limited", "third_omniscient", "unknown"
    } else "unknown"
    if current_pov not in ("unknown", new_pov) and current_pov != "mixed":
        new_pov = "mixed"
    elif current_pov == "unknown":
        new_pov = new_pov
    else:
        new_pov = current_pov if current_pov == new_pov else "mixed"
    conn.execute(
        """
        UPDATE chapters
        SET pov = ?, narrator_character_id = COALESCE(?, narrator_character_id)
        WHERE id = ?
        """,
        (new_pov, narrator_id, chapter_id),
    )
