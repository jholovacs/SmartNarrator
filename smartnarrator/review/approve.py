"""Approve reviewed chunks/beats for the next pipeline stage."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from smartnarrator.config import load_config
from smartnarrator.db.connection import connect
from smartnarrator.db import repos
from smartnarrator.log import EventLogger, utc_now
from smartnarrator.pipeline.machine import BeatStatus, ChunkStatus, transition


class ApproveBlocked(ValueError):
    """Raised when approve cannot proceed (e.g. unknown speakers)."""


def approve_job(
    job_id: str,
    *,
    work_dir: Path | str | None = None,
    config_path: Path | str | None = None,
    chapter_index: int | None = None,
    allow_unknown_speakers: bool | None = None,
) -> dict[str, Any]:
    """
    Move eligible chunks and their beats to APPROVED.

    Blocks when dialogue/internal beats still have speaker_label=unknown unless
    allow_unknown_speakers is true (config or override).
    """
    from smartnarrator.ops import resolve_work_dir

    cfg = load_config(config_path)
    root = resolve_work_dir(config=cfg, config_path=config_path, work_dir=work_dir)
    db_path = repos.job_db_path(root, job_id)
    if not db_path.is_file():
        raise FileNotFoundError(f"job not found: {job_id}")

    allow_unknown = (
        cfg.pipeline.allow_unknown_speakers
        if allow_unknown_speakers is None
        else allow_unknown_speakers
    )

    conn = connect(db_path)
    logger = EventLogger(conn, job_id, root / job_id / "events.jsonl")
    approved_chunks: list[int] = []
    approved_beats = 0
    skipped: list[dict[str, Any]] = []

    try:
        # Gate: manuscript must be fully claimed by beats, and every speaking
        # beat must resolve to a voice assignment.
        from smartnarrator.pipeline.coverage import chapter_coverage_report

        source_path = root / job_id / "source.txt"
        if source_path.is_file():
            source = source_path.read_text(encoding="utf-8")
            chapters = list(repos.list_chapters(conn, job_id))
            if chapter_index is not None:
                chapters = [c for c in chapters if c["chapter_index"] == chapter_index]
            coverage_problems: list[dict[str, Any]] = []
            for ch in chapters:
                report = chapter_coverage_report(
                    conn, job_id=job_id, source=source, chapter=ch
                )
                if not report["ok"]:
                    coverage_problems.append(report)
            if coverage_problems:
                raise ApproveBlocked(
                    "approve blocked: source coverage or voice assignment gaps; "
                    f"chapters={[(p['chapter_index'], len(p['gaps']), len(p['unvoiced'])) for p in coverage_problems]}"
                )

        conn.execute("BEGIN")
        chunk_sql = """
            SELECT c.* FROM chunks c
            JOIN chapters ch ON ch.id = c.chapter_id
            WHERE c.job_id = ?
              AND c.status IN ('PASS2_DONE', 'NORMALIZED', 'AWAITING_REVIEW')
        """
        params: list[Any] = [job_id]
        if chapter_index is not None:
            chunk_sql += " AND ch.chapter_index = ?"
            params.append(chapter_index)
        chunk_sql += " ORDER BY ch.chapter_index, c.chunk_index"
        chunks = conn.execute(chunk_sql, params).fetchall()

        for chunk in chunks:
            unknown = conn.execute(
                """
                SELECT id, speaker_label, beat_type FROM audio_beats
                WHERE chunk_id = ?
                  AND beat_type IN ('dialogue', 'internal_monologue')
                  AND speaker_label = 'unknown'
                """,
                (chunk["id"],),
            ).fetchall()
            if unknown and not allow_unknown:
                skipped.append(
                    {
                        "chunk_index": chunk["chunk_index"],
                        "reason": "unknown_speakers",
                        "unknown_beat_ids": [u["id"] for u in unknown],
                    }
                )
                continue

            beats = conn.execute(
                "SELECT id, status FROM audio_beats WHERE chunk_id = ? ORDER BY start_offset, beat_order",
                (chunk["id"],),
            ).fetchall()

            for beat in beats:
                _advance_beat_to_approved(conn, logger, beat["id"], beat["status"])
                approved_beats += 1

            _advance_chunk_to_approved(conn, logger, chunk["id"], chunk["status"])
            approved_chunks.append(chunk["chunk_index"])

        if skipped and not approved_chunks:
            raise ApproveBlocked(
                "approve blocked: unknown speakers remain; "
                "fix them in review or set allow_unknown_speakers"
            )

        # Job stays awaiting_review until synthesis; if everything approved, note it.
        remaining = conn.execute(
            """
            SELECT COUNT(*) AS n FROM chunks
            WHERE job_id = ?
              AND status NOT IN ('APPROVED', 'SYNTHESIZED', 'MASTERED')
            """,
            (job_id,),
        ).fetchone()["n"]
        if remaining == 0:
            conn.execute(
                """
                UPDATE pipeline_jobs
                SET status = 'awaiting_review', updated_at = ?
                WHERE id = ?
                """,
                (utc_now(), job_id),
            )
        else:
            conn.execute(
                "UPDATE pipeline_jobs SET updated_at = ? WHERE id = ?",
                (utc_now(), job_id),
            )

        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()

    return {
        "job_id": job_id,
        "approved_chunk_indexes": approved_chunks,
        "approved_beats": approved_beats,
        "skipped": skipped,
        "allow_unknown_speakers": allow_unknown,
    }


def _advance_chunk_to_approved(
    conn: Any, logger: EventLogger, chunk_id: str, status: str
) -> None:
    if status == ChunkStatus.APPROVED:
        return
    if status == ChunkStatus.PASS2_DONE:
        transition(
            conn,
            logger,
            entity_type="chunk",
            entity_id=chunk_id,
            to_status=ChunkStatus.AWAITING_REVIEW,
            detail={"event": "approve"},
        )
        status = ChunkStatus.AWAITING_REVIEW
    if status == ChunkStatus.NORMALIZED:
        transition(
            conn,
            logger,
            entity_type="chunk",
            entity_id=chunk_id,
            to_status=ChunkStatus.AWAITING_REVIEW,
            detail={"event": "approve"},
        )
        status = ChunkStatus.AWAITING_REVIEW
    if status == ChunkStatus.AWAITING_REVIEW:
        transition(
            conn,
            logger,
            entity_type="chunk",
            entity_id=chunk_id,
            to_status=ChunkStatus.APPROVED,
            detail={"event": "approve"},
        )


def _advance_beat_to_approved(
    conn: Any, logger: EventLogger, beat_id: str, status: str
) -> None:
    if status == BeatStatus.APPROVED:
        return
    if status == BeatStatus.PENDING:
        transition(
            conn,
            logger,
            entity_type="beat",
            entity_id=beat_id,
            to_status=BeatStatus.AWAITING_REVIEW,
            detail={"event": "approve"},
        )
        status = BeatStatus.AWAITING_REVIEW
    if status == BeatStatus.NORMALIZED:
        transition(
            conn,
            logger,
            entity_type="beat",
            entity_id=beat_id,
            to_status=BeatStatus.AWAITING_REVIEW,
            detail={"event": "approve"},
        )
        status = BeatStatus.AWAITING_REVIEW
    if status == BeatStatus.AWAITING_REVIEW:
        transition(
            conn,
            logger,
            entity_type="beat",
            entity_id=beat_id,
            to_status=BeatStatus.APPROVED,
            detail={"event": "approve"},
        )
