"""Director diagnostics: chunks that fell back and low-confidence dialogue beats."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from smartnarrator.analysis.attribution import FALLBACK_REASONS

_EXCERPT_CHARS = 90


def _excerpt(text: str) -> str:
    flat = " ".join((text or "").split())
    return flat if len(flat) <= _EXCERPT_CHARS else flat[: _EXCERPT_CHARS - 3] + "..."


def _fallback_reason(error: str) -> str:
    # "director_fallback: <reason>: <errors>"; older rows have no reason segment.
    parts = (error or "").split(":", 2)
    if len(parts) >= 2 and parts[1].strip() in FALLBACK_REASONS:
        return parts[1].strip()
    return "unclassified"


def _latest_director_calls(conn: sqlite3.Connection, job_id: str) -> dict[str, sqlite3.Row]:
    latest: dict[str, sqlite3.Row] = {}
    for row in conn.execute(
        """
        SELECT * FROM llm_calls
        WHERE job_id = ? AND stage = 'pass2' AND chunk_id IS NOT NULL
        ORDER BY created_at, rowid
        """,
        (job_id,),
    ):
        latest[row["chunk_id"]] = row
    out: dict[str, sqlite3.Row] = {}
    for chunk_id, row in latest.items():
        try:
            request = json.loads(row["request_json"] or "{}")
        except json.JSONDecodeError:
            continue
        if isinstance(request, dict) and request.get("engine") == "director":
            out[chunk_id] = row
    return out


def director_report(conn: sqlite3.Connection, job_id: str) -> dict[str, Any]:
    """
    Fallback chunks (from each chunk's latest director call) and beats holding a
    span the director pass left at `confidence == "low"`.
    """
    chunks = {
        r["id"]: r
        for r in conn.execute(
            """
            SELECT c.id, c.chunk_index, c.start_offset, ch.chapter_index
            FROM chunks c JOIN chapters ch ON ch.id = c.chapter_id
            WHERE c.job_id = ?
            """,
            (job_id,),
        )
    }
    fallbacks: list[dict[str, Any]] = []
    low_beats: list[dict[str, Any]] = []
    calls = _latest_director_calls(conn, job_id)

    for chunk_id, call in calls.items():
        chunk = chunks.get(chunk_id)
        if chunk is None:
            continue
        request = json.loads(call["request_json"] or "{}").get("user") or {}
        if call["status"] == "error" and str(call["error"] or "").startswith("director_fallback"):
            fallbacks.append(
                {
                    "chapter_index": chunk["chapter_index"],
                    "chunk_index": chunk["chunk_index"],
                    "chunk_id": chunk_id,
                    "reason": _fallback_reason(call["error"]),
                    "target_count": len(request.get("targets") or []),
                    "error": _excerpt(call["error"]),
                    "at": call["created_at"],
                }
            )

        try:
            data = json.loads(call["response_json"] or "{}")
        except json.JSONDecodeError:
            continue
        span_meta = data.get("spans") or {}
        seen_beats: set[str] = set()
        for beat in data.get("beats") or []:
            low = [
                (sid, span_meta[sid])
                for sid in beat.get("span_ids") or []
                if isinstance(span_meta.get(sid), dict)
                and span_meta[sid].get("confidence") == "low"
            ]
            if not low or beat.get("beat_type") == "narration":
                continue
            abs_start = chunk["start_offset"] + int(beat["start"])
            abs_end = chunk["start_offset"] + int(beat["end"])
            row = conn.execute(
                """
                SELECT id, beat_order, speaker_label, raw_text, is_user_locked
                FROM audio_beats
                WHERE chunk_id = ? AND start_offset < ? AND end_offset > ?
                ORDER BY ABS(start_offset - ?) LIMIT 1
                """,
                (chunk_id, abs_end, abs_start, abs_start),
            ).fetchone()
            if row is None or row["id"] in seen_beats:
                continue
            seen_beats.add(row["id"])
            sid, meta = low[0]
            low_beats.append(
                {
                    "chapter_index": chunk["chapter_index"],
                    "chunk_index": chunk["chunk_index"],
                    "beat_order": row["beat_order"],
                    "beat_id": row["id"],
                    "span_id": sid,
                    "speaker_label": row["speaker_label"],
                    "director_speaker": meta.get("speaker"),
                    "evidence": meta.get("evidence") or "",
                    "user_locked": bool(row["is_user_locked"]),
                    "text": _excerpt(row["raw_text"]),
                }
            )

    order = lambda d: (d["chapter_index"], d["chunk_index"], d.get("beat_order", 0))  # noqa: E731
    fallbacks.sort(key=order)
    low_beats.sort(key=order)
    reasons: dict[str, int] = {}
    for f in fallbacks:
        reasons[f["reason"]] = reasons.get(f["reason"], 0) + 1
    return {
        "job_id": job_id,
        "director_chunks": len(calls),
        "fallback_count": len(fallbacks),
        "fallback_reasons": reasons,
        "fallbacks": fallbacks,
        "low_confidence_count": len(low_beats),
        "low_confidence_beats": low_beats,
    }


def format_director_report(report: dict[str, Any]) -> str:
    lines = [
        f"director report for job {report['job_id']}: {report['director_chunks']} director "
        f"chunk(s), {report['fallback_count']} fallback(s), "
        f"{report['low_confidence_count']} low-confidence beat(s)"
    ]
    if report["fallbacks"]:
        reasons = ", ".join(f"{k}={v}" for k, v in sorted(report["fallback_reasons"].items()))
        lines += ["", f"Fallback chunks ({reasons}):"]
        for f in report["fallbacks"]:
            lines.append(
                f"  ch{f['chapter_index']} chunk {f['chunk_index']}  {f['reason']:<12} "
                f"targets={f['target_count']}  {f['chunk_id']}"
            )
            lines.append(f"      {f['error']}")
    if report["low_confidence_beats"]:
        lines += ["", "Low-confidence beats (chapter / beat order / beat id):"]
        for b in report["low_confidence_beats"]:
            lock = " [locked]" if b["user_locked"] else ""
            lines.append(
                f"  ch{b['chapter_index']} #{b['beat_order']:<4} {b['beat_id']}  "
                f"speaker={b['speaker_label']}{lock}  ({b['evidence'] or 'no evidence'})"
            )
            lines.append(f"      {b['text']}")
    return "\n".join(lines)
