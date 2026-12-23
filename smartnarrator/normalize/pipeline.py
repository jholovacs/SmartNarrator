"""Job-level normalization runner."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from typing import Any

from smartnarrator.config import AppConfig, load_config
from smartnarrator.db.connection import connect
from smartnarrator.db import repos
from smartnarrator.llm.client import HttpLlmClient, LlmClient
from smartnarrator.llm.schema_call import SchemaCallError
from smartnarrator.log import EventLogger, utc_now
from smartnarrator.normalize.apply import maybe_advance_chunk, normalize_beat
from smartnarrator.pipeline.machine import BeatStatus, ChunkStatus, transition


def _progress(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def _rewind_for_normalize(
    conn: sqlite3.Connection,
    logger: EventLogger,
    beat: sqlite3.Row,
) -> sqlite3.Row:
    """Bring beat (and chunk if needed) back to PENDING / PASS2_DONE for normalize."""
    status = beat["status"]
    if status in (BeatStatus.PENDING, BeatStatus.FAILED):
        return beat

    conn.execute("BEGIN IMMEDIATE")
    try:
        if status == BeatStatus.APPROVED:
            transition(
                conn,
                logger,
                entity_type="beat",
                entity_id=beat["id"],
                to_status=BeatStatus.AWAITING_REVIEW,
                detail={"event": "normalize_rewind"},
            )
            status = BeatStatus.AWAITING_REVIEW
        if status == BeatStatus.AWAITING_REVIEW:
            transition(
                conn,
                logger,
                entity_type="beat",
                entity_id=beat["id"],
                to_status=BeatStatus.PENDING,
                detail={"event": "normalize_rewind"},
            )
        elif status == BeatStatus.NORMALIZED:
            transition(
                conn,
                logger,
                entity_type="beat",
                entity_id=beat["id"],
                to_status=BeatStatus.AWAITING_REVIEW,
                detail={"event": "normalize_rewind"},
            )
            transition(
                conn,
                logger,
                entity_type="beat",
                entity_id=beat["id"],
                to_status=BeatStatus.PENDING,
                detail={"event": "normalize_rewind"},
            )

        chunk = conn.execute(
            "SELECT id, status FROM chunks WHERE id = ?", (beat["chunk_id"],)
        ).fetchone()
        if chunk:
            cs = chunk["status"]
            if cs == ChunkStatus.APPROVED:
                transition(
                    conn,
                    logger,
                    entity_type="chunk",
                    entity_id=chunk["id"],
                    to_status=ChunkStatus.AWAITING_REVIEW,
                    detail={"event": "normalize_rewind"},
                )
                cs = ChunkStatus.AWAITING_REVIEW
            if cs == ChunkStatus.AWAITING_REVIEW:
                transition(
                    conn,
                    logger,
                    entity_type="chunk",
                    entity_id=chunk["id"],
                    to_status=ChunkStatus.PASS2_DONE,
                    detail={"event": "normalize_rewind"},
                )
            elif cs == ChunkStatus.NORMALIZED:
                transition(
                    conn,
                    logger,
                    entity_type="chunk",
                    entity_id=chunk["id"],
                    to_status=ChunkStatus.AWAITING_REVIEW,
                    detail={"event": "normalize_rewind"},
                )
                transition(
                    conn,
                    logger,
                    entity_type="chunk",
                    entity_id=chunk["id"],
                    to_status=ChunkStatus.PASS2_DONE,
                    detail={"event": "normalize_rewind"},
                )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    row = conn.execute("SELECT * FROM audio_beats WHERE id = ?", (beat["id"],)).fetchone()
    assert row is not None
    return row


def normalize_job(
    job_id: str,
    *,
    config: AppConfig | None = None,
    config_path: Path | str | None = None,
    work_dir: Path | str | None = None,
    client: LlmClient | None = None,
    max_beats: int | None = None,
    chapter_index: int | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """
    Normalize PENDING beats (lexicon → rules → heteronym LLM).

    If force=True, rewind NORMALIZED/AWAITING_REVIEW/APPROVED beats and re-run.
    Beats that already have tts_ready_text and are NORMALIZED+ are skipped unless force.
    """
    cfg = config or load_config(config_path)
    root = Path(work_dir) if work_dir is not None else Path(cfg.paths.work_dir)
    db_path = repos.job_db_path(root, job_id)
    if not db_path.is_file():
        raise FileNotFoundError(f"job database not found: {db_path}")

    conn = connect(db_path)
    job = repos.get_job(conn, job_id)
    if job is None:
        conn.close()
        raise FileNotFoundError(f"job not found: {job_id}")

    source_text = Path(job["canonical_text_path"]).read_text(encoding="utf-8")
    logger = EventLogger(conn, job_id, root / job_id / "events.jsonl")
    # Rules-only path works without a client; LLM only if candidates exist.
    llm: LlmClient | None = client
    if llm is None and cfg.normalize.heteronyms:
        llm = HttpLlmClient(cfg.llm_for("normalize"))

    sql = """
        SELECT b.* FROM audio_beats b
        JOIN chapters ch ON ch.id = b.chapter_id
        WHERE b.job_id = ?
    """
    params: list[Any] = [job_id]
    if chapter_index is not None:
        sql += " AND ch.chapter_index = ?"
        params.append(chapter_index)
    sql += " ORDER BY ch.chapter_index, b.beat_order, b.start_offset"

    beats = list(conn.execute(sql, params))
    processed = 0
    failed = 0
    skipped = 0
    touched_chunks: set[str] = set()
    job_status = "running"

    conn.execute(
        "UPDATE pipeline_jobs SET status = 'running', updated_at = ? WHERE id = ?",
        (utc_now(), job_id),
    )

    try:
        for beat in beats:
            if max_beats is not None and processed >= max_beats:
                break

            needs = (
                beat["status"] in (BeatStatus.PENDING, BeatStatus.FAILED)
                or beat["tts_ready_text"] is None
                or force
            )
            if not needs:
                skipped += 1
                continue

            if beat["status"] not in (BeatStatus.PENDING, BeatStatus.FAILED):
                if not force and beat["tts_ready_text"] is not None:
                    skipped += 1
                    continue
                beat = _rewind_for_normalize(conn, logger, beat)

            label = f"beat {beat['id'][:8]}… ({len(beat['raw_text'])} chars)"
            _progress(f"[smartnarrator] normalize — {label}")
            try:
                normalize_beat(
                    conn,
                    logger,
                    job_id=job_id,
                    beat=beat,
                    source_text=source_text,
                    client=llm,
                    config=cfg,
                )
                processed += 1
                touched_chunks.add(beat["chunk_id"])
            except SchemaCallError as exc:
                failed += 1
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        """
                        UPDATE audio_beats
                        SET last_error = ?, retry_count = retry_count + 1
                        WHERE id = ?
                        """,
                        (str(exc)[:2000], beat["id"]),
                    )
                    if beat["status"] == BeatStatus.PENDING:
                        transition(
                            conn,
                            logger,
                            entity_type="beat",
                            entity_id=beat["id"],
                            to_status=BeatStatus.FAILED,
                            detail={"event": "normalize_failed"},
                        )
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
                _progress(f"[smartnarrator] normalize FAILED — {label}: {exc}")
                if not cfg.pipeline.continue_on_chunk_failure:
                    break

        for chunk_id in sorted(touched_chunks):
            maybe_advance_chunk(conn, logger, chunk_id)

        # Also advance any PASS2_DONE chunk whose beats are already all done
        # (e.g. all skipped because already normalized).
        for row in conn.execute(
            """
            SELECT id FROM chunks
            WHERE job_id = ? AND status IN ('PASS2_DONE', 'NORMALIZED')
            """,
            (job_id,),
        ):
            maybe_advance_chunk(conn, logger, row["id"])

        statuses = [
            r["status"]
            for r in conn.execute(
                "SELECT status FROM chunks WHERE job_id = ?", (job_id,)
            )
        ]
        if statuses and all(
            s in {"AWAITING_REVIEW", "APPROVED", "SYNTHESIZED", "MASTERED"} for s in statuses
        ):
            job_status = "awaiting_review"
        elif any(s == "FAILED" for s in statuses):
            job_status = "partial"
        elif any(s == "PASS2_DONE" for s in statuses):
            job_status = "running"
        else:
            job_status = "running"

        conn.execute(
            "UPDATE pipeline_jobs SET status = ?, updated_at = ? WHERE id = ?",
            (job_status, utc_now(), job_id),
        )
    finally:
        conn.close()

    return {
        "job_id": job_id,
        "processed": processed,
        "failed": failed,
        "skipped": skipped,
        "status": job_status,
    }
