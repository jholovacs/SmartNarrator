"""Pass 1 mechanical extraction (deterministic preparse, or legacy LLM parse)."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from smartnarrator.analysis.attribution import build_pass1_artifact
from smartnarrator.analysis.hashutil import input_hash
from smartnarrator.analysis.llm_calls import begin_llm_call, find_valid_call
from smartnarrator.analysis.sanitize import sanitize_pass1
from smartnarrator.analysis.validate import guard_pass1
from smartnarrator.config import AppConfig
from smartnarrator.llm.client import LlmClient
from smartnarrator.llm.schema_call import SchemaCallError, schema_call
from smartnarrator.log import EventLogger
from smartnarrator.paths import load_prompt, load_schema
from smartnarrator.pipeline.machine import ChunkStatus, transition


def run_pass1(
    conn: sqlite3.Connection,
    logger: EventLogger,
    *,
    job_id: str,
    chunk: sqlite3.Row,
    chunk_text: str,
    client: LlmClient,
    config: AppConfig,
    source_text: str | None = None,
) -> dict[str, Any]:
    if config.pipeline.analysis_mode != "legacy":
        if source_text is None:
            raise ValueError("preparse analysis needs the full source text")
        return run_preparse_pass1(
            conn, logger, job_id=job_id, chunk=chunk, source_text=source_text, config=config
        )
    schema = load_schema("pass1.schema.json")
    system = load_prompt("pass1_system.md")
    prompt_version = config.pipeline.prompt_version
    ihash = input_hash("pass1", prompt_version, chunk_text)

    existing = find_valid_call(
        conn,
        chunk_id=chunk["id"],
        stage="pass1",
        input_hash=ihash,
        prompt_version=prompt_version,
    )
    if existing and existing["response_json"]:
        data = json.loads(existing["response_json"])
        conn.execute("BEGIN IMMEDIATE")
        try:
            transition(
                conn,
                logger,
                entity_type="chunk",
                entity_id=chunk["id"],
                to_status=ChunkStatus.PASS1_DONE,
                detail={"event": "pass1_cache_hit", "input_hash": ihash},
            )
            conn.execute(
                "UPDATE chunks SET claim_token = NULL, last_error = NULL WHERE id = ?",
                (chunk["id"],),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return data

    user = f"Extract Pass 1 JSON for this chunk.\n\nCHUNK_TEXT:\n{chunk_text}\n"

    conn.execute("BEGIN IMMEDIATE")
    try:
        call_id = begin_llm_call(
            conn,
            job_id=job_id,
            chunk_id=chunk["id"],
            stage="pass1",
            prompt_version=prompt_version,
            input_hash=ihash,
            request={"system": system, "user": user},
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    try:
        data, raw = schema_call(
            client,
            system=system,
            user=user,
            schema=schema,
            json_mode=config.llm.json_mode,
            max_retries=config.llm.max_retries,
            sanitize=lambda d: sanitize_pass1(d, chunk_text),
            guard=lambda d: guard_pass1(chunk_text, d),
        )
    except SchemaCallError as exc:
        _fail_pass1(conn, logger, chunk, call_id, exc)
        raise

    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            """
            UPDATE llm_calls
            SET response_raw = ?, response_json = ?, status = 'valid', error = NULL
            WHERE id = ?
            """,
            (raw, json.dumps(data, ensure_ascii=False, sort_keys=True), call_id),
        )
        transition(
            conn,
            logger,
            entity_type="chunk",
            entity_id=chunk["id"],
            to_status=ChunkStatus.PASS1_DONE,
            detail={"event": "pass1_done", "input_hash": ihash},
        )
        conn.execute(
            "UPDATE chunks SET claim_token = NULL, last_error = NULL, retry_count = 0 WHERE id = ?",
            (chunk["id"],),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return data


def run_preparse_pass1(
    conn: sqlite3.Connection,
    logger: EventLogger,
    *,
    job_id: str,
    chunk: sqlite3.Row,
    source_text: str,
    config: AppConfig,
) -> dict[str, Any]:
    """No LLM: record the span artifact under stage 'pass1' for resume/caching."""
    artifact = build_pass1_artifact(
        conn, job_id=job_id, chunk=chunk, source_text=source_text, config=config
    )
    prompt_version = config.pipeline.prompt_version
    ihash = input_hash("pass1", prompt_version, artifact)
    payload = json.dumps(artifact, ensure_ascii=False, sort_keys=True)
    quotes = [s for s in artifact["spans"] if s["kind"] == "QUOTE_SPAN"]
    conn.execute("BEGIN IMMEDIATE")
    try:
        call_id = begin_llm_call(
            conn,
            job_id=job_id,
            chunk_id=chunk["id"],
            stage="pass1",
            prompt_version=prompt_version,
            input_hash=ihash,
            request={"engine": "preparse", "version": artifact["version"]},
        )
        conn.execute(
            """
            UPDATE llm_calls
            SET response_raw = NULL, response_json = ?, status = 'valid', error = NULL
            WHERE id = ?
            """,
            (payload, call_id),
        )
        transition(
            conn,
            logger,
            entity_type="chunk",
            entity_id=chunk["id"],
            to_status=ChunkStatus.PASS1_DONE,
            detail={
                "event": "preparse_done",
                "spans": len(artifact["spans"]),
                "quotes": len(quotes),
                "high": sum(1 for s in quotes if s["confidence"] == "high"),
                "new_characters": [c["entity_key"] for c in artifact["new_characters"]],
            },
        )
        conn.execute(
            "UPDATE chunks SET claim_token = NULL, last_error = NULL, retry_count = 0 WHERE id = ?",
            (chunk["id"],),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return artifact


def _fail_pass1(
    conn: sqlite3.Connection,
    logger: EventLogger,
    chunk: sqlite3.Row,
    call_id: str,
    exc: SchemaCallError,
) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            """
            UPDATE llm_calls
            SET response_raw = ?, status = 'invalid', error = ?
            WHERE id = ?
            """,
            (exc.raw, "; ".join(exc.errors) or str(exc), call_id),
        )
        current = conn.execute(
            "SELECT status, retry_count FROM chunks WHERE id = ?", (chunk["id"],)
        ).fetchone()
        retry = int((current["retry_count"] if current else chunk["retry_count"]) or 0) + 1
        conn.execute(
            "UPDATE chunks SET retry_count = ?, last_error = ?, claim_token = NULL WHERE id = ?",
            (retry, "; ".join(exc.errors) or str(exc), chunk["id"]),
        )
        if current and current["status"] != ChunkStatus.FAILED:
            transition(
                conn,
                logger,
                entity_type="chunk",
                entity_id=chunk["id"],
                to_status=ChunkStatus.FAILED,
                detail={"event": "pass1_failed", "errors": exc.errors},
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
