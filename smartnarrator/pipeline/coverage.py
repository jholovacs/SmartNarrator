"""Source↔beat coverage checks — every manuscript span must be claimed."""

from __future__ import annotations

import sqlite3
from typing import Any

from smartnarrator.textutil import is_speakable_text


def find_coverage_gaps(
    source: str,
    beats: list[sqlite3.Row] | list[dict[str, Any]],
    *,
    start: int = 0,
    end: int | None = None,
) -> list[dict[str, Any]]:
    """
    Return speakable source spans not covered by any beat.

    Whitespace-only and punctuation-only gaps are ignored (those beats are
    purged at synth time). Beats are half-open [start_offset, end_offset).
    """
    if end is None:
        end = len(source)
    end = min(end, len(source))
    start = max(0, start)
    if end <= start:
        return []

    intervals: list[tuple[int, int]] = []
    for b in beats:
        s = int(b["start_offset"])
        e = int(b["end_offset"])
        if e <= start or s >= end:
            continue
        intervals.append((max(s, start), min(e, end)))
    intervals.sort()

    gaps: list[dict[str, Any]] = []
    cursor = start
    for s, e in intervals:
        if s > cursor:
            text = source[cursor:s]
            if is_speakable_text(text):
                gaps.append(
                    {
                        "start_offset": cursor,
                        "end_offset": s,
                        "chars": s - cursor,
                        "preview": text[:120].replace("\n", "\\n"),
                    }
                )
        cursor = max(cursor, e)
    if cursor < end:
        text = source[cursor:end]
        if is_speakable_text(text):
            gaps.append(
                {
                    "start_offset": cursor,
                    "end_offset": end,
                    "chars": end - cursor,
                    "preview": text[:120].replace("\n", "\\n"),
                }
            )
    return gaps


def find_beats_missing_voice(
    conn: sqlite3.Connection,
    *,
    job_id: str,
    beats: list[sqlite3.Row] | None = None,
) -> list[dict[str, Any]]:
    """
    Dialogue / internal / narration beats that cannot resolve a voice profile.

    Narration uses the chapter narrator character; dialogue needs speaker_id
    with a voice_assignments row.
    """
    if beats is None:
        beats = list(
            conn.execute(
                """
                SELECT id, beat_type, speaker_id, speaker_label, start_offset
                FROM audio_beats WHERE job_id = ?
                ORDER BY start_offset
                """,
                (job_id,),
            )
        )

    narr = conn.execute(
        """
        SELECT id FROM characters
        WHERE job_id = ? AND is_narrator = 1 AND merged_into_id IS NULL
        LIMIT 1
        """,
        (job_id,),
    ).fetchone()
    narr_id = narr["id"] if narr else None

    assigned: set[str] = {
        r["character_id"]
        for r in conn.execute(
            "SELECT character_id FROM voice_assignments WHERE job_id = ?",
            (job_id,),
        )
    }

    missing: list[dict[str, Any]] = []
    for b in beats:
        btype = (b["beat_type"] or "").casefold()
        if btype in {"dialogue", "internal_monologue"}:
            sid = b["speaker_id"]
            label = (b["speaker_label"] or "").casefold()
            if not sid or label == "unknown":
                missing.append(
                    {
                        "beat_id": b["id"],
                        "reason": "unknown_or_null_speaker",
                        "start_offset": b["start_offset"],
                        "speaker_label": b["speaker_label"],
                    }
                )
            elif sid not in assigned:
                missing.append(
                    {
                        "beat_id": b["id"],
                        "reason": "no_voice_assignment",
                        "start_offset": b["start_offset"],
                        "speaker_id": sid,
                        "speaker_label": b["speaker_label"],
                    }
                )
        elif btype == "narration":
            if not narr_id:
                missing.append(
                    {
                        "beat_id": b["id"],
                        "reason": "no_narrator_character",
                        "start_offset": b["start_offset"],
                    }
                )
            elif narr_id not in assigned:
                missing.append(
                    {
                        "beat_id": b["id"],
                        "reason": "narrator_unassigned",
                        "start_offset": b["start_offset"],
                    }
                )
    return missing


def chapter_coverage_report(
    conn: sqlite3.Connection,
    *,
    job_id: str,
    source: str,
    chapter: sqlite3.Row,
) -> dict[str, Any]:
    """Coverage + voice readiness for one chapter."""
    beats = list(
        conn.execute(
            """
            SELECT * FROM audio_beats
            WHERE chapter_id = ?
            ORDER BY start_offset, beat_order
            """,
            (chapter["id"],),
        )
    )
    gaps = find_coverage_gaps(
        source,
        beats,
        start=int(chapter["start_offset"]),
        end=int(chapter["end_offset"]),
    )
    unvoiced = find_beats_missing_voice(conn, job_id=job_id, beats=beats)
    return {
        "chapter_id": chapter["id"],
        "chapter_index": chapter["chapter_index"],
        "beat_count": len(beats),
        "gaps": gaps,
        "unvoiced": unvoiced,
        "ok": not gaps and not unvoiced,
    }
