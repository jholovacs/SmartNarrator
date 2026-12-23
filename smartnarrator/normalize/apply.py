"""Apply lexicon + rules + LLM transforms; persist normalization_edits."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from typing import Any

from smartnarrator.analysis.registry import normalize_alias
from smartnarrator.config import AppConfig
from smartnarrator.ids import new_id
from smartnarrator.llm.client import LlmClient
from smartnarrator.log import EventLogger
from smartnarrator.normalize.heteronyms import (
    collect_llm_candidates,
    neighbor_context,
    run_heteronym_llm,
)
from smartnarrator.normalize.rules import Transform, find_rule_transforms
from smartnarrator.pipeline.machine import BeatStatus, ChunkStatus, transition
from smartnarrator.textutil import trim_edges


def load_lexicon(
    conn: sqlite3.Connection, job_id: str
) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            """
            SELECT * FROM pronunciation_rules
            WHERE job_id = ? OR job_id IS NULL
            ORDER BY LENGTH(grapheme) DESC, grapheme
            """,
            (job_id,),
        )
    )


def find_lexicon_transforms(
    text: str,
    rules: list[sqlite3.Row],
    *,
    reserved: list[tuple[int, int]] | None = None,
) -> list[Transform]:
    taken = list(reserved or [])
    out: list[Transform] = []
    for rule in rules:
        grapheme = rule["grapheme"]
        if not grapheme:
            continue
        # Word-boundary, case-insensitive.
        pattern = re.compile(r"(?i)(?<!\w)" + re.escape(grapheme) + r"(?!\w)")
        for m in pattern.finditer(text):
            start, end = m.start(), m.end()
            if any(start < b and end > a for a, b in taken):
                continue
            out.append(
                Transform(
                    kind="lexicon",
                    start=start,
                    end=end,
                    original=m.group(0),
                    replacement=rule["spoken_form"],
                    ipa=rule["ipa"],
                    confidence=1.0,
                    source="lexicon",
                )
            )
            taken.append((start, end))
    out.sort(key=lambda t: t.start)
    return out


def load_locked_edits(conn: sqlite3.Connection, beat_id: str) -> list[Transform]:
    rows = conn.execute(
        """
        SELECT * FROM normalization_edits
        WHERE beat_id = ? AND is_user_locked = 1
        ORDER BY edit_order, span_start
        """,
        (beat_id,),
    ).fetchall()
    return [
        Transform(
            kind=r["kind"],
            start=r["span_start"],
            end=r["span_end"],
            original=r["original"],
            replacement=r["replacement"],
            ipa=r["ipa"],
            confidence=float(r["confidence"] or 1.0),
            source=r["source"],
        )
        for r in rows
    ]


def merge_transforms(
    *groups: list[Transform],
) -> list[Transform]:
    """Merge transform groups in priority order; earlier groups win on overlap."""
    taken: list[tuple[int, int]] = []
    merged: list[Transform] = []
    for group in groups:
        for t in sorted(group, key=lambda x: x.start):
            if t.start >= t.end:
                continue
            if any(t.start < b and t.end > a for a, b in taken):
                continue
            merged.append(t)
            taken.append((t.start, t.end))
    merged.sort(key=lambda t: t.start)
    return merged


def apply_transforms(raw_text: str, transforms: list[Transform]) -> str:
    """Apply non-overlapping transforms; validates originals."""
    for t in transforms:
        if raw_text[t.start : t.end] != t.original:
            raise ValueError(
                f"transform original mismatch at {t.start}:{t.end}: "
                f"{t.original!r} != {raw_text[t.start:t.end]!r}"
            )
    pieces: list[str] = []
    cursor = 0
    for t in sorted(transforms, key=lambda x: x.start):
        pieces.append(raw_text[cursor : t.start])
        pieces.append(t.replacement)
        cursor = t.end
    pieces.append(raw_text[cursor:])
    return "".join(pieces)


def content_hash_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalize_beat(
    conn: sqlite3.Connection,
    logger: EventLogger,
    *,
    job_id: str,
    beat: sqlite3.Row,
    source_text: str,
    client: LlmClient | None,
    config: AppConfig,
) -> dict[str, Any]:
    """
    Normalize one beat: lexicon → rules → LLM candidates → persist.

    Caller should hold no open transaction.
    """
    raw = beat["raw_text"]
    locked = load_locked_edits(conn, beat["id"])
    # Drop locked edits that no longer match (raw_text changed).
    locked = [t for t in locked if raw[t.start : t.end] == t.original]
    reserved = [(t.start, t.end) for t in locked]

    lexicon_rules = load_lexicon(conn, job_id)
    lexicon_tx = find_lexicon_transforms(raw, lexicon_rules, reserved=reserved)
    reserved = reserved + [(t.start, t.end) for t in lexicon_tx]

    rule_tx: list[Transform] = []
    if config.normalize.numbers or config.normalize.abbreviations:
        rule_tx = find_rule_transforms(
            raw,
            numbers=config.normalize.numbers,
            abbreviations=config.normalize.abbreviations,
            reserved=reserved,
        )
    reserved = reserved + [(t.start, t.end) for t in rule_tx]

    llm_tx: list[Transform] = []
    candidates = collect_llm_candidates(
        raw,
        heteronym_words=config.normalize.heteronym_words,
        heteronyms_enabled=config.normalize.heteronyms,
        reserved=reserved,
    )
    if candidates and client is not None:
        ctx = neighbor_context(source_text, beat["start_offset"], beat["end_offset"])
        llm_tx = run_heteronym_llm(
            conn,
            job_id=job_id,
            chunk_id=beat["chunk_id"],
            beat_id=beat["id"],
            raw_text=raw,
            context=ctx,
            candidates=candidates,
            client=client,
            config=config,
        )

    final = merge_transforms(locked, lexicon_tx, rule_tx, llm_tx)
    # Spoken text never starts or ends on whitespace or a quotation mark.
    tts = apply_transforms(raw, final)
    tts = trim_edges(tts) or tts
    chash = content_hash_text(tts)

    conn.execute("BEGIN IMMEDIATE")
    try:
        # Replace unlocked edits; keep locked rows.
        conn.execute(
            """
            DELETE FROM normalization_edits
            WHERE beat_id = ? AND is_user_locked = 0
            """,
            (beat["id"],),
        )
        # Re-insert locked with stable edit_order, then new unlocked.
        # Locked rows already exist — only insert non-locked from final that aren't locked spans.
        locked_spans = {(t.start, t.end) for t in locked}
        edit_order = 0
        for t in final:
            if (t.start, t.end) in locked_spans:
                # Ensure locked row still present with updated edit_order.
                conn.execute(
                    """
                    UPDATE normalization_edits
                    SET edit_order = ?, replacement = ?, ipa = ?
                    WHERE beat_id = ? AND span_start = ? AND span_end = ?
                      AND is_user_locked = 1
                    """,
                    (edit_order, t.replacement, t.ipa, beat["id"], t.start, t.end),
                )
                edit_order += 1
                continue
            conn.execute(
                """
                INSERT INTO normalization_edits (
                    id, beat_id, edit_order, kind, span_start, span_end,
                    original, replacement, ipa, confidence, source, is_user_locked
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    new_id(),
                    beat["id"],
                    edit_order,
                    t.kind,
                    t.start,
                    t.end,
                    t.original,
                    t.replacement,
                    t.ipa,
                    t.confidence,
                    t.source,
                ),
            )
            edit_order += 1

        conn.execute(
            """
            UPDATE audio_beats
            SET tts_ready_text = ?, content_hash = ?, last_error = NULL
            WHERE id = ?
            """,
            (tts, chash, beat["id"],),
        )

        status = beat["status"]
        if status == BeatStatus.FAILED:
            transition(
                conn,
                logger,
                entity_type="beat",
                entity_id=beat["id"],
                to_status=BeatStatus.PENDING,
                detail={"event": "normalize_retry"},
            )
            status = BeatStatus.PENDING
        if status == BeatStatus.PENDING:
            transition(
                conn,
                logger,
                entity_type="beat",
                entity_id=beat["id"],
                to_status=BeatStatus.NORMALIZED,
                detail={
                    "event": "normalize",
                    "n_transforms": len(final),
                    "n_llm": len(llm_tx),
                },
            )
        elif status not in (BeatStatus.NORMALIZED, BeatStatus.AWAITING_REVIEW, BeatStatus.APPROVED):
            # Already past normalize; still refreshed text.
            pass

        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    return {
        "beat_id": beat["id"],
        "tts_ready_text": tts,
        "transform_count": len(final),
        "lexicon": len(lexicon_tx),
        "rules": len(rule_tx),
        "llm": len(llm_tx),
        "locked": len(locked),
    }


def maybe_advance_chunk(
    conn: sqlite3.Connection,
    logger: EventLogger,
    chunk_id: str,
) -> str | None:
    """If every beat is at least NORMALIZED, advance chunk toward AWAITING_REVIEW."""
    rows = conn.execute(
        "SELECT status FROM audio_beats WHERE chunk_id = ?",
        (chunk_id,),
    ).fetchall()
    if not rows:
        return None
    ok = {"NORMALIZED", "AWAITING_REVIEW", "APPROVED", "SYNTHESIZED", "MASTERED"}
    if not all(r["status"] in ok for r in rows):
        return None

    chunk = conn.execute("SELECT status FROM chunks WHERE id = ?", (chunk_id,)).fetchone()
    if chunk is None:
        return None
    status = chunk["status"]

    conn.execute("BEGIN IMMEDIATE")
    try:
        if status == ChunkStatus.PASS2_DONE:
            transition(
                conn,
                logger,
                entity_type="chunk",
                entity_id=chunk_id,
                to_status=ChunkStatus.NORMALIZED,
                detail={"event": "all_beats_normalized"},
            )
            status = ChunkStatus.NORMALIZED
        if status == ChunkStatus.NORMALIZED:
            transition(
                conn,
                logger,
                entity_type="chunk",
                entity_id=chunk_id,
                to_status=ChunkStatus.AWAITING_REVIEW,
                detail={"event": "normalize_complete"},
            )
            status = ChunkStatus.AWAITING_REVIEW
            # Advance beats NORMALIZED → AWAITING_REVIEW together.
            for beat in conn.execute(
                "SELECT id, status FROM audio_beats WHERE chunk_id = ?",
                (chunk_id,),
            ):
                if beat["status"] == BeatStatus.NORMALIZED:
                    transition(
                        conn,
                        logger,
                        entity_type="beat",
                        entity_id=beat["id"],
                        to_status=BeatStatus.AWAITING_REVIEW,
                        detail={"event": "normalize_complete"},
                    )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return status


def seed_lexicon_rule(
    conn: sqlite3.Connection,
    *,
    job_id: str | None,
    grapheme: str,
    spoken_form: str,
    ipa: str | None = None,
    scope: str = "any",
    context_note: str | None = None,
    locked: bool = True,
) -> str:
    """Insert or update a pronunciation lexicon row. Returns rule id."""
    norm = normalize_alias(grapheme) or grapheme.casefold()
    existing = conn.execute(
        """
        SELECT id FROM pronunciation_rules
        WHERE IFNULL(job_id, '') = IFNULL(?, '')
          AND grapheme_normalized = ? AND scope = ?
        """,
        (job_id, norm, scope),
    ).fetchone()
    if existing:
        conn.execute(
            """
            UPDATE pronunciation_rules SET
                grapheme = ?, spoken_form = ?, ipa = ?,
                context_note = ?, is_user_locked = ?
            WHERE id = ?
            """,
            (
                grapheme,
                spoken_form,
                ipa,
                context_note,
                1 if locked else 0,
                existing["id"],
            ),
        )
        return existing["id"]
    rid = new_id()
    conn.execute(
        """
        INSERT INTO pronunciation_rules (
            id, job_id, grapheme, grapheme_normalized, spoken_form,
            ipa, scope, context_note, is_user_locked
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            rid,
            job_id,
            grapheme,
            norm,
            spoken_form,
            ipa,
            scope,
            context_note,
            1 if locked else 0,
        ),
    )
    return rid
