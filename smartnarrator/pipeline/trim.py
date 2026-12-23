"""Trim whitespace and quotation marks from the edges of existing beats."""

from __future__ import annotations

import sqlite3
from typing import Any

from smartnarrator.audio.synth import purge_nonspeech_beats, rewind_beats_for_resynth
from smartnarrator.log import EventLogger
from smartnarrator.textutil import is_speakable_text, trim_edges, trim_span


def trim_job_beats(
    conn: sqlite3.Connection,
    logger: EventLogger,
    job_id: str,
    source: str,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """
    Narrow every beat so it neither begins nor ends on whitespace or a quotation mark.

    Both the manuscript span (offsets + ``raw_text``) and any normalized ``tts_ready_text``
    are trimmed. The manuscript itself is untouched. Beats whose spoken text changed are
    rewound so the next ``synth`` renders them again. Normalization edits are re-anchored
    to the new ``raw_text``; any that no longer fit are dropped.
    """
    rows = conn.execute(
        "SELECT * FROM audio_beats WHERE job_id = ? ORDER BY start_offset, beat_order",
        (job_id,),
    ).fetchall()

    changed: list[str] = []
    respeak: list[str] = []
    samples: list[dict[str, str]] = []
    dropped_edits = 0

    empty: list[sqlite3.Row] = []

    for b in rows:
        start, end = int(b["start_offset"]), int(b["end_offset"])
        new_start, new_end = trim_span(source, start, end)
        new_raw = source[new_start:new_end]
        old_tts = b["tts_ready_text"]
        new_tts = old_tts
        if old_tts is not None:
            new_tts = trim_edges(old_tts) or old_tts

        # A beat with nothing speakable left (only quotes, punctuation or whitespace) is deleted.
        if not is_speakable_text(new_tts if new_tts is not None else new_raw):
            empty.append(b)
            continue

        span_changed = (new_start, new_end) != (start, end)
        spoken_changed = (new_tts if new_tts is not None else new_raw) != (
            old_tts if old_tts is not None else b["raw_text"]
        )
        if not span_changed and new_tts == old_tts:
            continue

        changed.append(b["id"])
        if spoken_changed:
            respeak.append(b["id"])
        if len(samples) < 3:
            samples.append({"before": (b["raw_text"] or "")[:60], "after": new_raw[:60]})
        if dry_run:
            continue

        conn.execute(
            """
            UPDATE audio_beats
            SET start_offset = ?, end_offset = ?, raw_text = ?, tts_ready_text = ?
            WHERE id = ?
            """,
            (new_start, new_end, new_raw, new_tts, b["id"]),
        )
        shift = new_start - start
        if span_changed:
            for e in conn.execute(
                "SELECT id, span_start, span_end FROM normalization_edits WHERE beat_id = ?",
                (b["id"],),
            ).fetchall():
                s, t = e["span_start"] - shift, e["span_end"] - shift
                if s < 0 or t > len(new_raw) or t <= s:
                    conn.execute("DELETE FROM normalization_edits WHERE id = ?", (e["id"],))
                    dropped_edits += 1
                else:
                    conn.execute(
                        "UPDATE normalization_edits SET span_start = ?, span_end = ? WHERE id = ?",
                        (s, t, e["id"]),
                    )

    removed = 0
    if not dry_run:
        if respeak:
            rewind_beats_for_resynth(conn, logger, respeak)
        if empty:
            removed = len(purge_nonspeech_beats(conn, logger, empty))
        conn.commit()
    else:
        removed = len(empty)

    return {
        "beats": len(rows),
        "deleted_empty": removed,
        "trimmed": len(changed),
        "needs_resynth": len(respeak),
        "dropped_normalization_edits": dropped_edits,
        "dry_run": dry_run,
        "examples": samples,
    }
