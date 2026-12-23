"""LLM agentic proof fixes for a single beat."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from smartnarrator.analysis.hashutil import input_hash
from smartnarrator.ids import new_id
from smartnarrator.llm.client import HttpLlmClient
from smartnarrator.llm.schema_call import SchemaCallError, schema_call
from smartnarrator.log import utc_now
from smartnarrator.proof.schemas import PROOF_FIX_SCHEMA
from smartnarrator.proof.service import (
    ProofError,
    get_beat,
    list_cast,
    patch_beat,
    resynth_beat,
    _open_job,
)

PROMPT_PATH = Path(__file__).resolve().parent.parent.parent / "prompts" / "proof_fix_system.md"


def _system_prompt() -> str:
    if PROMPT_PATH.is_file():
        return PROMPT_PATH.read_text(encoding="utf-8")
    return "Return a JSON patch for one audiobook beat."


def propose_fix(
    job_id: str,
    beat_id: str,
    instruction: str,
    **kwargs: Any,
) -> dict[str, Any]:
    """Ask the LLM for a constrained patch; do not apply yet."""
    instruction = (instruction or "").strip()
    if not instruction:
        raise ProofError("instruction is required")

    cfg, root, conn, logger = _open_job(job_id, **kwargs)
    try:
        work = kwargs.get("work_dir") or str(root)
        cfg_path = kwargs.get("config_path")
        beat = get_beat(job_id, beat_id, config_path=cfg_path, work_dir=work)
        cast = list_cast(job_id, config_path=cfg_path, work_dir=work)
        keys = {c["entity_key"] for c in cast}

        # Neighbors by start_offset
        neighbors = conn.execute(
            """
            SELECT id, start_offset, beat_type, speaker_label,
                   substr(coalesce(tts_ready_text, raw_text), 1, 120) AS preview
            FROM audio_beats WHERE job_id = ?
            ORDER BY start_offset, beat_order
            """,
            (job_id,),
        ).fetchall()
        prev_b = next_b = None
        for i, row in enumerate(neighbors):
            if row["id"] == beat_id:
                if i > 0:
                    prev_b = dict(neighbors[i - 1])
                if i + 1 < len(neighbors):
                    next_b = dict(neighbors[i + 1])
                break

        user_payload = {
            "instruction": instruction,
            "beat": {
                "id": beat["id"],
                "beat_type": beat["beat_type"],
                "speaker_label": beat["speaker_label"],
                "speaker": beat["speaker"],
                "tts_ready_text": beat["tts_ready_text"] or beat["raw_text"],
                "tenor_mood_tone": beat["tenor_mood_tone"],
                "delivery_notes": beat["delivery_notes"],
                "pause_after_ms": beat["pause_after_ms"],
            },
            "previous_beat": prev_b,
            "next_beat": next_b,
            "cast": [
                {
                    "entity_key": c["entity_key"],
                    "canonical_name": c["canonical_name"],
                    "gender": c["gender"],
                    "vocal_traits": c["vocal_traits"],
                    "is_narrator": c["is_narrator"],
                }
                for c in cast
            ],
        }

        def guard(data: Any) -> list[str]:
            errs: list[str] = []
            if not isinstance(data, dict):
                return ["response must be an object"]
            key = data.get("speaker_entity_key")
            if key is not None and key not in keys:
                errs.append(
                    f"speaker_entity_key {key!r} not in cast {sorted(keys)}"
                )
            return errs

        pcfg = cfg.llm_for("proof")
        client = HttpLlmClient(pcfg)
        try:
            parsed, raw = schema_call(
                client,
                system=_system_prompt(),
                user=json.dumps(user_payload, ensure_ascii=False, indent=2),
                schema=PROOF_FIX_SCHEMA,
                json_mode=pcfg.json_mode,
                max_retries=pcfg.max_retries,
                guard=guard,
            )
            status = "valid"
            err = None
        except SchemaCallError as exc:
            conn.execute(
                """
                INSERT INTO llm_calls (
                    id, job_id, chunk_id, beat_id, stage, prompt_version, input_hash,
                    request_json, response_raw, response_json, status, error, created_at
                ) VALUES (?, ?, ?, ?, 'proof', 'v1', ?, ?, ?, NULL, 'error', ?, ?)
                """,
                (
                    new_id(),
                    job_id,
                    beat.get("chunk_id"),
                    beat_id,
                    input_hash("proof", {"instruction": instruction, "beat": beat_id}),
                    json.dumps({"instruction": instruction}, ensure_ascii=False),
                    exc.raw,
                    str(exc),
                    utc_now(),
                ),
            )
            raise ProofError(str(exc)) from exc

        conn.execute(
            """
            INSERT INTO llm_calls (
                id, job_id, chunk_id, beat_id, stage, prompt_version, input_hash,
                request_json, response_raw, response_json, status, error, created_at
            ) VALUES (?, ?, ?, ?, 'proof', 'v1', ?, ?, ?, ?, ?, NULL, ?)
            """,
            (
                new_id(),
                job_id,
                beat.get("chunk_id"),
                beat_id,
                input_hash("proof", {"instruction": instruction, "beat": beat_id}),
                json.dumps({"instruction": instruction}, ensure_ascii=False),
                raw,
                json.dumps(parsed, ensure_ascii=False),
                status,
                utc_now(),
            ),
        )
        logger.emit(
            entity_type="beat",
            entity_id=beat_id,
            to_status=beat["status"],
            detail={"event": "proof_agent_propose", "rationale": parsed.get("rationale")},
        )
        return {"job_id": job_id, "beat_id": beat_id, "patch": parsed, "raw": raw}
    finally:
        conn.close()


def agentic_fix(
    job_id: str,
    beat_id: str,
    instruction: str,
    *,
    apply: bool = True,
    resynth: bool = True,
    **kwargs: Any,
) -> dict[str, Any]:
    """Propose (and optionally apply + re-synth) an agentic beat fix."""
    proposal = propose_fix(job_id, beat_id, instruction, **kwargs)
    patch = proposal["patch"]
    if not apply:
        return proposal

    kwargs_pass = {
        k: kwargs[k] for k in ("config_path", "work_dir") if k in kwargs
    }
    updated = patch_beat(
        job_id,
        beat_id,
        speaker_entity_key=patch.get("speaker_entity_key"),
        tts_ready_text=patch.get("tts_ready_text"),
        tenor_mood_tone=patch.get("tenor_mood_tone"),
        delivery_notes=patch.get("delivery_notes"),
        pause_after_ms=patch.get("pause_after_ms"),
        **kwargs_pass,
    )
    result: dict[str, Any] = {
        "job_id": job_id,
        "beat_id": beat_id,
        "patch": patch,
        "beat": updated,
        "applied": True,
    }
    if resynth:
        result["beat"] = resynth_beat(job_id, beat_id, **kwargs_pass)
        result["resynthed"] = True
    return result
