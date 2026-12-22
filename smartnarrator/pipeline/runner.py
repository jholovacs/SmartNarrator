"""Per-job analysis runner: claim chunks, Pass 1/2, respect stop_requested."""

from __future__ import annotations

import signal
import sqlite3
import sys
from pathlib import Path
from typing import Any

from smartnarrator.analysis.pass1 import run_pass1
from smartnarrator.analysis.pass2 import load_pass1_result, run_pass2
from smartnarrator.config import AppConfig, load_config
from smartnarrator.db.connection import connect
from smartnarrator.db import repos
from smartnarrator.ids import new_id
from smartnarrator.llm.client import HttpLlmClient, LlmClient
from smartnarrator.llm.schema_call import SchemaCallError
from smartnarrator.log import EventLogger, utc_now
from smartnarrator.pipeline.machine import ChunkStatus, transition
from smartnarrator.pipeline.resume import recover_orphan_claims


class StopRequested(Exception):
    """Raised when the user interrupts or stop_requested is set."""


def _progress(msg: str) -> None:
    """Live progress on stderr so the shell doesn't look frozen during LLM waits."""
    print(msg, file=sys.stderr, flush=True)


def _install_sigint(conn: sqlite3.Connection, job_id: str) -> None:
    def _handler(signum: int, frame: Any) -> None:  # noqa: ARG001
        try:
            conn.execute(
                "UPDATE pipeline_jobs SET stop_requested = 1, updated_at = ? WHERE id = ?",
                (utc_now(), job_id),
            )
        except Exception:
            pass
        raise StopRequested("SIGINT")

    signal.signal(signal.SIGINT, _handler)


def _stop_requested(conn: sqlite3.Connection, job_id: str) -> bool:
    row = conn.execute(
        "SELECT stop_requested FROM pipeline_jobs WHERE id = ?", (job_id,)
    ).fetchone()
    return bool(row and row["stop_requested"])


def _claim(
    conn: sqlite3.Connection,
    logger: EventLogger,
    chunk_id: str,
    from_status: str,
    to_status: str,
) -> str | None:
    token = new_id()
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(
            """
            UPDATE chunks
            SET claim_token = ?
            WHERE id = ? AND status = ? AND IFNULL(is_user_locked, 0) = 0
            """,
            (token, chunk_id, from_status),
        )
        if cur.rowcount != 1:
            conn.execute("ROLLBACK")
            return None
        transition(
            conn,
            logger,
            entity_type="chunk",
            entity_id=chunk_id,
            to_status=to_status,
            detail={"event": "claim", "claim_token": token},
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return token


def _next_chunk(conn: sqlite3.Connection, job_id: str) -> sqlite3.Row | None:
    row = conn.execute(
        """
        SELECT * FROM chunks
        WHERE job_id = ? AND status = 'PENDING' AND IFNULL(is_user_locked, 0) = 0
        ORDER BY chapter_id, chunk_index
        LIMIT 1
        """,
        (job_id,),
    ).fetchone()
    if row:
        return row
    return conn.execute(
        """
        SELECT * FROM chunks
        WHERE job_id = ? AND status = 'PASS1_DONE' AND IFNULL(is_user_locked, 0) = 0
        ORDER BY chapter_id, chunk_index
        LIMIT 1
        """,
        (job_id,),
    ).fetchone()


def _set_job_status(conn: sqlite3.Connection, job_id: str, status: str) -> None:
    conn.execute(
        "UPDATE pipeline_jobs SET status = ?, updated_at = ? WHERE id = ?",
        (status, utc_now(), job_id),
    )


def _derive_job_status(conn: sqlite3.Connection, job_id: str) -> str:
    rows = conn.execute(
        "SELECT status FROM chunks WHERE job_id = ?", (job_id,)
    ).fetchall()
    statuses = [r["status"] for r in rows]
    if not statuses:
        return "pending"
    active = {"PENDING", "PASS1_RUNNING", "PASS1_DONE", "PASS2_RUNNING"}
    if any(s in active for s in statuses):
        return "running"
    if any(s == "FAILED" for s in statuses):
        return "partial"
    if all(s == "PASS2_DONE" for s in statuses):
        # Analysis complete; ready for normalize (or legacy pre-normalize review).
        return "awaiting_review"
    if all(
        s in {"NORMALIZED", "AWAITING_REVIEW", "APPROVED", "SYNTHESIZED", "MASTERED"}
        for s in statuses
    ):
        return "awaiting_review"
    return "running"


def run_job(
    job_id: str,
    *,
    config: AppConfig | None = None,
    config_path: Path | str | None = None,
    work_dir: Path | str | None = None,
    client: LlmClient | None = None,
    max_chunks: int | None = None,
) -> dict[str, Any]:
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

    source_path = Path(job["canonical_text_path"])
    source_text = source_path.read_text(encoding="utf-8")
    logger = EventLogger(conn, job_id, root / job_id / "events.jsonl")
    llm = client or HttpLlmClient(cfg.llm)

    conn.execute(
        "UPDATE pipeline_jobs SET stop_requested = 0, status = 'running', updated_at = ? WHERE id = ?",
        (utc_now(), job_id),
    )

    _install_sigint(conn, job_id)
    processed = 0
    failed = 0
    stopped = False
    status = "running"

    total_chunks = conn.execute(
        "SELECT COUNT(*) AS n FROM chunks WHERE job_id = ?", (job_id,)
    ).fetchone()["n"]
    model_name = cfg.llm.model_name
    legacy = cfg.pipeline.analysis_mode == "legacy"
    _progress(
        f"[smartnarrator] resume job={job_id} model={model_name!r} "
        f"analysis={cfg.pipeline.analysis_mode} "
        f"chunks={total_chunks} (progress on stderr; Ctrl+C to pause)"
    )

    try:
        recover_orphan_claims(conn, logger, job_id, source_text, cfg)

        while True:
            if _stop_requested(conn, job_id):
                stopped = True
                _progress("[smartnarrator] stop requested — finishing current unit")
                break
            if max_chunks is not None and processed >= max_chunks:
                break

            chunk = _next_chunk(conn, job_id)
            if chunk is None:
                break

            chunk_text = source_text[chunk["start_offset"] : chunk["end_offset"]]
            label = f"chunk {chunk['chunk_index'] + 1}/{total_chunks} ({len(chunk_text)} chars)"

            if chunk["status"] == ChunkStatus.PENDING:
                token = _claim(
                    conn, logger, chunk["id"], ChunkStatus.PENDING, ChunkStatus.PASS1_RUNNING
                )
                if not token:
                    continue
                chunk = conn.execute(
                    "SELECT * FROM chunks WHERE id = ?", (chunk["id"],)
                ).fetchone()
                assert chunk is not None
                _progress(
                    f"[smartnarrator] Pass 1 starting — {label}"
                    + (" (waiting on LLM…)" if legacy else " (preparse)")
                )
                try:
                    run_pass1(
                        conn,
                        logger,
                        job_id=job_id,
                        chunk=chunk,
                        chunk_text=chunk_text,
                        client=llm,
                        config=cfg,
                        source_text=source_text,
                    )
                    _progress(f"[smartnarrator] Pass 1 done — {label}")
                except SchemaCallError as exc:
                    failed += 1
                    processed += 1
                    _progress(
                        f"[smartnarrator] Pass 1 FAILED — {label}: "
                        f"{'; '.join(exc.errors) or exc}"
                    )
                    if not cfg.pipeline.continue_on_chunk_failure:
                        break
                    continue
                chunk = conn.execute(
                    "SELECT * FROM chunks WHERE id = ?", (chunk["id"],)
                ).fetchone()
                assert chunk is not None

            if chunk["status"] == ChunkStatus.PASS1_DONE:
                token = _claim(
                    conn,
                    logger,
                    chunk["id"],
                    ChunkStatus.PASS1_DONE,
                    ChunkStatus.PASS2_RUNNING,
                )
                if not token:
                    continue
                chunk = conn.execute(
                    "SELECT * FROM chunks WHERE id = ?", (chunk["id"],)
                ).fetchone()
                assert chunk is not None
                pass1 = load_pass1_result(
                    conn, chunk["id"], cfg.pipeline.prompt_version, chunk_text
                )
                if pass1 is None:
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        transition(
                            conn,
                            logger,
                            entity_type="chunk",
                            entity_id=chunk["id"],
                            to_status=ChunkStatus.FAILED,
                            detail={"event": "missing_pass1"},
                        )
                        conn.execute(
                            "UPDATE chunks SET claim_token = NULL, last_error = ? WHERE id = ?",
                            ("missing pass1 result", chunk["id"]),
                        )
                        conn.execute("COMMIT")
                    except Exception:
                        conn.execute("ROLLBACK")
                        raise
                    failed += 1
                    processed += 1
                    _progress(f"[smartnarrator] Pass 2 FAILED — {label}: missing Pass 1")
                    continue
                _progress(
                    f"[smartnarrator] Pass 2 starting — {label}"
                    + (" (waiting on LLM…)" if legacy else " (director)")
                )
                try:
                    run_pass2(
                        conn,
                        logger,
                        job_id=job_id,
                        chunk=chunk,
                        chunk_text=chunk_text,
                        pass1=pass1,
                        client=llm,
                        config=cfg,
                        source_text=source_text,
                    )
                    _progress(f"[smartnarrator] Pass 2 done — {label}")
                except SchemaCallError as exc:
                    failed += 1
                    processed += 1
                    _progress(
                        f"[smartnarrator] Pass 2 FAILED — {label}: "
                        f"{'; '.join(exc.errors) or exc}"
                    )
                    if not cfg.pipeline.continue_on_chunk_failure:
                        break
                    continue
                processed += 1

    except StopRequested:
        stopped = True
        _progress("[smartnarrator] interrupted — safe to resume later")
    finally:
        status = _derive_job_status(conn, job_id)
        if stopped and status == "running":
            status = "partial"
        _set_job_status(conn, job_id, status)
        _progress(
            f"[smartnarrator] finished status={status} "
            f"processed={processed} failed={failed}"
        )
        conn.close()

    return {
        "job_id": job_id,
        "processed": processed,
        "failed": failed,
        "stopped": stopped,
        "status": status,
    }
