"""Crash recovery for mid-flight chunk claims."""

from __future__ import annotations

import json
import sqlite3

from smartnarrator.analysis.hashutil import input_hash
from smartnarrator.analysis.pass2 import apply_pass2
from smartnarrator.config import AppConfig
from smartnarrator.log import EventLogger
from smartnarrator.pipeline.machine import ChunkStatus, transition


def requeue_failed_chunks(
    conn: sqlite3.Connection,
    logger: EventLogger,
    job_id: str,
    max_retries: int,
) -> None:
    """Move FAILED chunks with retry_count < max_retries back to PENDING."""
    rows = conn.execute(
        """
        SELECT * FROM chunks
        WHERE job_id = ? AND status = 'FAILED' AND retry_count < ?
        """,
        (job_id, max_retries),
    ).fetchall()
    for chunk in rows:
        conn.execute("BEGIN IMMEDIATE")
        try:
            transition(
                conn,
                logger,
                entity_type="chunk",
                entity_id=chunk["id"],
                to_status=ChunkStatus.PENDING,
                detail={"event": "requeue_failed", "retry_count": chunk["retry_count"]},
            )
            conn.execute(
                "UPDATE chunks SET claim_token = NULL, last_error = NULL WHERE id = ?",
                (chunk["id"],),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise


def recover_orphan_claims(
    conn: sqlite3.Connection,
    logger: EventLogger,
    job_id: str,
    source_text: str,
    config: AppConfig,
) -> None:
    """
    Rewind or complete chunks left in PASS1_RUNNING / PASS2_RUNNING after a crash.
    """
    requeue_failed_chunks(conn, logger, job_id, config.llm.max_retries)

    orphans = conn.execute(
        """
        SELECT * FROM chunks
        WHERE job_id = ? AND status IN ('PASS1_RUNNING', 'PASS2_RUNNING')
        ORDER BY chapter_id, chunk_index
        """,
        (job_id,),
    ).fetchall()

    for chunk in orphans:
        stage = "pass1" if chunk["status"] == "PASS1_RUNNING" else "pass2"
        chunk_text = source_text[chunk["start_offset"] : chunk["end_offset"]]
        if stage == "pass1":
            ihash = input_hash("pass1", config.pipeline.prompt_version, chunk_text)
        else:
            # Pass2 hash needs pass1 + prior; use latest started/valid call for this stage.
            call = conn.execute(
                """
                SELECT * FROM llm_calls
                WHERE chunk_id = ? AND stage = 'pass2'
                ORDER BY created_at DESC LIMIT 1
                """,
                (chunk["id"],),
            ).fetchone()
            ihash = call["input_hash"] if call else None

        call = None
        if ihash:
            call = conn.execute(
                """
                SELECT * FROM llm_calls
                WHERE chunk_id = ? AND stage = ? AND input_hash = ?
                  AND prompt_version = ?
                ORDER BY created_at DESC LIMIT 1
                """,
                (chunk["id"], stage, ihash, config.pipeline.prompt_version),
            ).fetchone()
        if call is None:
            call = conn.execute(
                """
                SELECT * FROM llm_calls
                WHERE chunk_id = ? AND stage = ?
                ORDER BY created_at DESC LIMIT 1
                """,
                (chunk["id"], stage),
            ).fetchone()

        conn.execute("BEGIN IMMEDIATE")
        try:
            if call and call["status"] == "valid" and call["response_json"]:
                data = json.loads(call["response_json"])
                if stage == "pass1":
                    transition(
                        conn,
                        logger,
                        entity_type="chunk",
                        entity_id=chunk["id"],
                        to_status=ChunkStatus.PASS1_DONE,
                        detail={"event": "recover_pass1_valid"},
                    )
                else:
                    apply_pass2(conn, logger, job_id, chunk, chunk_text, data)
                    transition(
                        conn,
                        logger,
                        entity_type="chunk",
                        entity_id=chunk["id"],
                        to_status=ChunkStatus.PASS2_DONE,
                        detail={"event": "recover_pass2_valid"},
                    )
                conn.execute(
                    "UPDATE chunks SET claim_token = NULL, last_error = NULL WHERE id = ?",
                    (chunk["id"],),
                )
            else:
                # Incomplete or invalid — rewind to prior stable state.
                target = (
                    ChunkStatus.PENDING
                    if stage == "pass1"
                    else ChunkStatus.PASS1_DONE
                )
                max_retries = config.llm.max_retries
                if (
                    call
                    and call["status"] in {"invalid", "error"}
                    and int(chunk["retry_count"]) >= max_retries
                ):
                    transition(
                        conn,
                        logger,
                        entity_type="chunk",
                        entity_id=chunk["id"],
                        to_status=ChunkStatus.FAILED,
                        detail={"event": "recover_quarantine", "stage": stage},
                    )
                    conn.execute(
                        "UPDATE chunks SET claim_token = NULL WHERE id = ?",
                        (chunk["id"],),
                    )
                else:
                    transition(
                        conn,
                        logger,
                        entity_type="chunk",
                        entity_id=chunk["id"],
                        to_status=target,
                        detail={"event": "recover_rewind", "stage": stage},
                    )
                    conn.execute(
                        "UPDATE chunks SET claim_token = NULL WHERE id = ?",
                        (chunk["id"],),
                    )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
