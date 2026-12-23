"""Pass 2: speaker tie-breaking + delivery (preparse) or full LLM assembly (legacy)."""

from __future__ import annotations

import json
import sqlite3
import sys
from typing import Any

from smartnarrator.analysis import attribution as attr
from smartnarrator.analysis.hashutil import input_hash
from smartnarrator.analysis.llm_calls import begin_llm_call, find_valid_call
from smartnarrator.analysis import registry as reg
from smartnarrator.analysis.sanitize import reject_unknown_refs, sanitize_pass2
from smartnarrator.analysis.validate import guard_pass2
from smartnarrator.config import AppConfig
from smartnarrator.llm.client import HttpLlmClient, LlmClient
from smartnarrator.llm.schema_call import SchemaCallError, schema_call
from smartnarrator.log import EventLogger
from smartnarrator.paths import load_prompt, load_schema
from smartnarrator.pipeline.machine import ChunkStatus, transition


def run_pass2(
    conn: sqlite3.Connection,
    logger: EventLogger,
    *,
    job_id: str,
    chunk: sqlite3.Row,
    chunk_text: str,
    pass1: dict[str, Any],
    client: LlmClient,
    config: AppConfig,
    source_text: str | None = None,
) -> dict[str, Any]:
    if config.pipeline.analysis_mode != "legacy":
        artifact = pass1
        if not attr.is_preparse_artifact(artifact):
            if source_text is None:
                raise ValueError("preparse analysis needs the full source text")
            artifact = attr.build_pass1_artifact(
                conn, job_id=job_id, chunk=chunk, source_text=source_text, config=config
            )
        return run_director_pass2(
            conn,
            logger,
            job_id=job_id,
            chunk=chunk,
            chunk_text=chunk_text,
            artifact=artifact,
            client=client,
            config=config,
        )
    schema = load_schema("pass2.schema.json")
    system = load_prompt("pass2_system.md")
    prompt_version = config.pipeline.prompt_version
    prior = reg.load_prior_registry(conn, job_id)
    prior_keys, prior_ids, prior_names = reg.prior_index(prior)
    ihash = input_hash("pass2", prompt_version, chunk_text, pass1, prior)

    existing = find_valid_call(
        conn,
        chunk_id=chunk["id"],
        stage="pass2",
        input_hash=ihash,
        prompt_version=prompt_version,
    )
    if existing and existing["response_json"]:
        data = json.loads(existing["response_json"])
        _commit_pass2(conn, logger, job_id, chunk, chunk_text, data, cache_hit=True)
        return data

    user = (
        "Assemble Pass 2 JSON for this chunk.\n\n"
        f"CHUNK_TEXT:\n{chunk_text}\n\n"
        f"PASS1_JSON:\n{json.dumps(pass1, ensure_ascii=False, indent=2)}\n\n"
        f"PRIOR_REGISTRY:\n{json.dumps(prior, ensure_ascii=False, indent=2)}\n"
    )

    conn.execute("BEGIN IMMEDIATE")
    try:
        call_id = begin_llm_call(
            conn,
            job_id=job_id,
            chunk_id=chunk["id"],
            stage="pass2",
            prompt_version=prompt_version,
            input_hash=ihash,
            request={"system": system, "user_len": len(user)},
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    def _guard(data: dict[str, Any]) -> list[str]:
        return guard_pass2(chunk_text, pass1, data, prior_keys, prior_ids, prior_names)

    def _sanitize(data: dict[str, Any]) -> dict[str, Any]:
        return sanitize_pass2(data, chunk_text, pass1)

    try:
        data, raw = schema_call(
            client,
            system=system,
            user=user,
            schema=schema,
            json_mode=config.llm.json_mode,
            max_retries=config.llm.max_retries,
            sanitize=_sanitize,
            guard=_guard,
        )
    except SchemaCallError as exc:
        _fail_pass2(conn, logger, chunk, call_id, exc)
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
        apply_pass2(conn, logger, job_id, chunk, chunk_text, data)
        transition(
            conn,
            logger,
            entity_type="chunk",
            entity_id=chunk["id"],
            to_status=ChunkStatus.PASS2_DONE,
            detail={"event": "pass2_done", "input_hash": ihash, "beats": len(data["beats"])},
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


def _locked_ranges(conn: sqlite3.Connection, chunk_id: str) -> list[tuple[int, int]]:
    return [
        (r["start_offset"], r["end_offset"])
        for r in conn.execute(
            "SELECT start_offset, end_offset FROM audio_beats WHERE chunk_id = ? AND is_user_locked = 1",
            (chunk_id,),
        )
    ]


def director_client(client: LlmClient, config: AppConfig) -> LlmClient:
    """The director's client: `director` server/model (or `pipeline.director_model`) at temp 0."""
    temp = config.director_temperature()
    if isinstance(client, HttpLlmClient) and config.director.has_server_override():
        return HttpLlmClient(config.llm_for("director"), temperature=temp)
    with_overrides = getattr(client, "with_overrides", None)
    if with_overrides is None:
        return client
    model = config.director.model_name or config.pipeline.director_model
    return with_overrides(model_name=model, temperature=temp)


def run_director_pass2(
    conn: sqlite3.Connection,
    logger: EventLogger,
    *,
    job_id: str,
    chunk: sqlite3.Row,
    chunk_text: str,
    artifact: dict[str, Any],
    client: LlmClient,
    config: AppConfig,
) -> dict[str, Any]:
    """
    The LLM only sees uncertain quote spans (plus read-only neighbors and a
    closed cast) and returns speaker ids + delivery; spans are never edited.
    """
    prompt_version = config.pipeline.prompt_version
    before = attr.overlay_db_speakers(conn, chunk, artifact.get("context_before") or [])
    after = attr.overlay_db_speakers(conn, chunk, artifact.get("context_after") or [])
    cast = attr.build_cast(conn, job_id, artifact)
    request = attr.plan_director(
        artifact,
        chunk_text=chunk_text,
        context_before=before,
        context_after=after,
        cast=cast,
        mood_tagging=config.pipeline.llm_mood_tagging,
    )
    locked = _locked_ranges(conn, chunk["id"])
    hash_parts: list[Any] = ["pass2", prompt_version, "director", artifact, request, locked]
    effective_director_model = config.director.model_name or config.pipeline.director_model
    if effective_director_model:
        hash_parts.append({"director_model": effective_director_model})
    ihash = input_hash(*hash_parts)

    existing = find_valid_call(
        conn,
        chunk_id=chunk["id"],
        stage="pass2",
        input_hash=ihash,
        prompt_version=prompt_version,
    )
    if existing and existing["response_json"]:
        data = json.loads(existing["response_json"])
        _commit_pass2(conn, logger, job_id, chunk, chunk_text, data, cache_hit=True)
        return data

    system = load_prompt("director_system.md")
    user = (
        json.dumps(request, ensure_ascii=False, separators=(",", ":"))
        if request is not None
        else ""
    )
    conn.execute("BEGIN IMMEDIATE")
    try:
        call_id = begin_llm_call(
            conn,
            job_id=job_id,
            chunk_id=chunk["id"],
            stage="pass2",
            prompt_version=prompt_version,
            input_hash=ihash,
            request={"engine": "director", "llm": request is not None, "user": request},
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    resolutions: dict[str, dict[str, Any]] = {}
    moods: dict[str, dict[str, Any]] = {}
    raw: str | None = None
    call_status, call_error = "valid", None
    fallback_reason: str | None = None
    fallback_errors: list[str] = []
    if request is not None:
        target_ids = {t["span_id"] for t in request["targets"]}
        mood_ids = set(request["mood_only"])
        cast_ids = {c["id"] for c in request["cast"]}
        dcfg = config.llm_for("director")
        from smartnarrator.proof.director import DIRECTOR_RETRY_HINT, normalize_director_output

        try:
            out, raw = schema_call(
                director_client(client, config),
                system=system,
                user=user,
                schema=attr.director_schema(load_schema("director.schema.json"), request),
                json_mode=dcfg.json_mode,
                max_retries=dcfg.max_retries,
                sanitize=normalize_director_output,
                retry_hint=DIRECTOR_RETRY_HINT,
                guard=lambda d: reject_unknown_refs(
                    d, target_ids=target_ids, mood_ids=mood_ids, cast_ids=cast_ids
                ),
            )
            resolutions = {r["span_id"]: r for r in out.get("resolutions") or []}
            moods = {m["span_id"]: m for m in out.get("moods") or []}
        except SchemaCallError as exc:
            if not config.pipeline.director_fallback:
                _fail_pass2(conn, logger, chunk, call_id, exc)
                raise
            raw = exc.raw
            fallback_errors = list(exc.errors) or [str(exc)]
            fallback_reason = attr.classify_director_failure(
                fallback_errors, raw, id_sets=(target_ids, mood_ids, cast_ids)
            )
            call_status = "error"
            call_error = f"director_fallback: {fallback_reason}: " + "; ".join(fallback_errors)
            print(
                f"[smartnarrator] WARNING director fallback ({fallback_reason}) on chunk "
                f"{chunk['id']}: keeping deterministic tags for "
                f"{len(target_ids)} target(s) ({'; '.join(fallback_errors)[:160]})",
                file=sys.stderr,
                flush=True,
            )

    data = attr.assemble_payload(
        artifact,
        chunk_text=chunk_text,
        resolutions=resolutions,
        moods=moods,
        locked_ranges=locked,
    )

    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            """
            UPDATE llm_calls
            SET response_raw = ?, response_json = ?, status = ?, error = ?
            WHERE id = ?
            """,
            (
                raw,
                json.dumps(data, ensure_ascii=False, sort_keys=True),
                call_status,
                call_error,
                call_id,
            ),
        )
        apply_pass2(conn, logger, job_id, chunk, chunk_text, data)
        transition(
            conn,
            logger,
            entity_type="chunk",
            entity_id=chunk["id"],
            to_status=ChunkStatus.PASS2_DONE,
            detail={
                "event": "director_done" if fallback_reason is None else "director_fallback",
                "llm": request is not None,
                "targets": len(request["targets"]) if request else 0,
                "beats": len(data["beats"]),
                **(
                    {
                        "level": "warning",
                        "chunk_id": chunk["id"],
                        "reason": fallback_reason,
                        "target_count": len(request["targets"]) if request else 0,
                        "errors": [e[:200] for e in fallback_errors[:3]],
                    }
                    if fallback_reason is not None
                    else {}
                ),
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
    return data


def _commit_pass2(
    conn: sqlite3.Connection,
    logger: EventLogger,
    job_id: str,
    chunk: sqlite3.Row,
    chunk_text: str,
    data: dict[str, Any],
    *,
    cache_hit: bool,
) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        apply_pass2(conn, logger, job_id, chunk, chunk_text, data)
        current = conn.execute(
            "SELECT status FROM chunks WHERE id = ?", (chunk["id"],)
        ).fetchone()
        if current and current["status"] != ChunkStatus.PASS2_DONE:
            transition(
                conn,
                logger,
                entity_type="chunk",
                entity_id=chunk["id"],
                to_status=ChunkStatus.PASS2_DONE,
                detail={"event": "pass2_cache_hit" if cache_hit else "pass2_done"},
            )
        conn.execute(
            "UPDATE chunks SET claim_token = NULL, last_error = NULL WHERE id = ?",
            (chunk["id"],),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def apply_pass2(
    conn: sqlite3.Connection,
    logger: EventLogger,
    job_id: str,
    chunk: sqlite3.Row,
    chunk_text: str,
    data: dict[str, Any],
) -> None:
    key_to_id = reg.upsert_characters(conn, logger, job_id, data.get("characters") or [])
    reg.upsert_relationships(conn, job_id, data.get("relationships") or [], key_to_id)
    reg.replace_unlocked_beats(
        conn,
        job_id=job_id,
        chapter_id=chunk["chapter_id"],
        chunk_id=chunk["id"],
        chunk_start=chunk["start_offset"],
        chunk_text=chunk_text,
        beats=data.get("beats") or [],
        key_to_id=key_to_id,
    )
    narrator = data.get("narrator") or {}
    reg.update_chapter_pov(
        conn,
        chunk["chapter_id"],
        narrator.get("pov") or "unknown",
        narrator.get("focal_character_key"),
        key_to_id,
    )


def _fail_pass2(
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
                detail={"event": "pass2_failed", "errors": exc.errors},
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def load_pass1_result(
    conn: sqlite3.Connection,
    chunk_id: str,
    prompt_version: str,
    chunk_text: str,
) -> dict[str, Any] | None:
    ihash = input_hash("pass1", prompt_version, chunk_text)
    row = conn.execute(
        """
        SELECT response_json FROM llm_calls
        WHERE chunk_id = ? AND stage = 'pass1' AND status = 'valid'
          AND input_hash = ? AND prompt_version = ?
        ORDER BY created_at DESC LIMIT 1
        """,
        (chunk_id, ihash, prompt_version),
    ).fetchone()
    if not row:
        row = conn.execute(
            """
            SELECT response_json FROM llm_calls
            WHERE chunk_id = ? AND stage = 'pass1' AND status = 'valid'
            ORDER BY created_at DESC LIMIT 1
            """,
            (chunk_id,),
        ).fetchone()
    if not row or not row["response_json"]:
        return None
    return json.loads(row["response_json"])
