"""Split existing beats that are too long for the speech model into sentence-sized pieces."""

from __future__ import annotations

import sqlite3
from typing import Any

from smartnarrator.audio.synth import rewind_beats_for_resynth
from smartnarrator.ids import new_id
from smartnarrator.log import EventLogger
from smartnarrator.normalize.apply import apply_transforms
from smartnarrator.normalize.rules import Transform
from smartnarrator.textutil import MAX_BEAT_WORDS, split_spans, trim_edges, word_count

_RENDERED = frozenset({"SYNTHESIZED", "MASTERED", "FAILED", "APPROVED"})

_COPY_COLUMNS = (
    "job_id",
    "chapter_id",
    "chunk_id",
    "beat_type",
    "speaker_id",
    "speaker_label",
    "tenor_mood_tone",
    "delivery_notes",
    "acting_json",
    "status",
    "is_user_locked",
    "proof_ok",
)


def _edits(conn: sqlite3.Connection, beat_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM normalization_edits WHERE beat_id = ? ORDER BY span_start",
        (beat_id,),
    ).fetchall()


def _as_transform(e: sqlite3.Row, shift: int = 0) -> Transform:
    return Transform(
        kind=e["kind"],
        start=e["span_start"] - shift,
        end=e["span_end"] - shift,
        original=e["original"],
        replacement=e["replacement"],
        ipa=e["ipa"],
        confidence=float(e["confidence"] or 1.0),
        source=e["source"],
    )


def _spoken_pieces(
    raw: str,
    tts: str | None,
    spans: list[tuple[int, int]],
    edits: list[sqlite3.Row],
) -> list[str | None] | None:
    """
    Spoken text for each raw piece, or None when the beat can't be split safely.

    Normalized text is rebuilt per piece from the beat's normalization edits. If the spoken
    text was hand-edited (it no longer equals raw + edits), it is split on its own sentence
    boundaries and paired with the raw pieces only when the piece counts agree.
    """
    if tts is None:
        return [None] * len(spans)
    if any(not any(a <= e["span_start"] and e["span_end"] <= z for a, z in spans) for e in edits):
        return None  # an edit straddles a split point
    try:
        rebuilt = apply_transforms(raw, [_as_transform(e) for e in edits])
    except ValueError:
        rebuilt = None
    if rebuilt is not None and (trim_edges(rebuilt) or rebuilt) == tts:
        out: list[str | None] = []
        for a, z in spans:
            piece = raw[a:z]
            inside = [_as_transform(e, a) for e in edits if a <= e["span_start"] and e["span_end"] <= z]
            spoken = apply_transforms(piece, inside)
            out.append(trim_edges(spoken) or spoken)
        return out
    tts_spans = split_spans(tts, max(1, round(word_count(tts) / len(spans))))
    if len(tts_spans) != len(spans):
        return None
    return [tts[a:z] for a, z in tts_spans]


def split_long_job_beats(
    conn: sqlite3.Connection,
    logger: EventLogger,
    job_id: str,
    *,
    max_words: int = MAX_BEAT_WORDS,
    dry_run: bool = False,
) -> dict[str, Any]:
    """
    Split every beat longer than about ``max_words`` words into consecutive beats of whole
    sentences (see ``split_spans``).

    The first piece keeps the beat's id; the rest are new beats with the same type, speaker,
    mood, delivery, lock and review flags. Only the last piece keeps the beat's pause.
    Normalization edits move with the text they cover. Every piece is queued for re-synthesis.
    """
    rows = conn.execute(
        "SELECT * FROM audio_beats WHERE job_id = ? ORDER BY start_offset, beat_order",
        (job_id,),
    ).fetchall()

    split: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    respeak: list[str] = []
    chunks: set[str] = set()
    created = 0

    for b in rows:
        raw = b["raw_text"] or ""
        spans = split_spans(raw, max_words)
        if len(spans) <= 1:
            continue
        edits = _edits(conn, b["id"])
        spoken = _spoken_pieces(raw, b["tts_ready_text"], spans, edits)
        if spoken is None:
            skipped.append({"beat_id": b["id"], "words": word_count(raw), "text": raw[:80]})
            continue
        split.append(
            {
                "beat_id": b["id"],
                "words": word_count(raw),
                "pieces": [word_count(raw[a:z]) for a, z in spans],
            }
        )
        created += len(spans) - 1
        if dry_run:
            continue

        base = int(b["start_offset"])
        ids = [b["id"]] + [new_id() for _ in spans[1:]]
        last = len(spans) - 1
        for n, ((a, z), bid, tts) in enumerate(zip(spans, ids, spoken)):
            pause = int(b["pause_after_ms"] or 0) if n == last else 0
            if n == 0:
                conn.execute(
                    """
                    UPDATE audio_beats
                    SET start_offset = ?, end_offset = ?, raw_text = ?, tts_ready_text = ?,
                        pause_after_ms = ?, content_hash = NULL
                    WHERE id = ?
                    """,
                    (base + a, base + z, raw[a:z], tts, pause, bid),
                )
            else:
                cols = ", ".join(_COPY_COLUMNS)
                conn.execute(
                    f"""
                    INSERT INTO audio_beats (
                        id, {cols}, beat_order, start_offset, end_offset, raw_text,
                        tts_ready_text, pause_after_ms, content_hash, retry_count
                    ) VALUES (?, {", ".join("?" for _ in _COPY_COLUMNS)}, ?, ?, ?, ?, ?, ?, NULL, 0)
                    """,
                    (
                        bid,
                        *(b[c] for c in _COPY_COLUMNS),
                        int(b["beat_order"]) + n,
                        base + a,
                        base + z,
                        raw[a:z],
                        tts,
                        pause,
                    ),
                )
            for e in edits:
                if a <= e["span_start"] and e["span_end"] <= z:
                    conn.execute(
                        """
                        UPDATE normalization_edits SET beat_id = ?, span_start = ?, span_end = ?
                        WHERE id = ?
                        """,
                        (bid, e["span_start"] - a, e["span_end"] - a, e["id"]),
                    )
        logger.emit(
            entity_type="beat",
            entity_id=b["id"],
            to_status=b["status"],
            detail={"event": "split_long_beat", "into": ids, "max_words": max_words},
        )
        # Beats that already had audio go back to APPROVED; earlier stages keep their status.
        if b["status"] in _RENDERED:
            respeak.extend(ids)
        chunks.add(b["chunk_id"])

    if not dry_run:
        for chunk_id in chunks:
            ordered = conn.execute(
                "SELECT id FROM audio_beats WHERE chunk_id = ? ORDER BY start_offset, end_offset",
                (chunk_id,),
            ).fetchall()
            for order, row in enumerate(ordered):
                conn.execute("UPDATE audio_beats SET beat_order = ? WHERE id = ?", (order, row["id"]))
        if respeak:
            rewind_beats_for_resynth(conn, logger, respeak)
        conn.commit()

    return {
        "beats": len(rows),
        "max_words": max_words,
        "split": len(split),
        "new_beats": created,
        "skipped": skipped,
        "dry_run": dry_run,
        "examples": split[:5],
    }
