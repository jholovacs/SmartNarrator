"""SmartNarrator MCP server (stdio) for live monitoring and correction."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

from smartnarrator import ops
from smartnarrator.pipeline.runner import run_job

REPO_ROOT = Path(__file__).resolve().parent.parent.parent

mcp = MCPServer(
    name="smartnarrator",
    instructions=(
        "Monitor and control the local SmartNarrator audiobook pipeline. "
        "Prefer get_status / list_chunks / get_chunk_detail / get_events while a "
        "resume is running. Use resume_job with max_chunks=1 to step carefully. "
        "Use request_stop then requeue_chunks when correcting failures. "
        "Paths are relative to the SmartNarrator repo; default work_dir is work/."
    ),
)


def _json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2, default=str)


@mcp.tool(description="List pipeline jobs under work_dir with status rollups.")
def list_jobs(work_dir: str | None = None) -> str:
    return _json(ops.list_jobs(work_dir=work_dir))


@mcp.tool(description="Get job status: chapters, chunk status counts, characters, beats.")
def get_status(job_id: str, work_dir: str | None = None) -> str:
    return _json(ops.get_status(job_id, work_dir=work_dir))


@mcp.tool(
    description="List chunks for a job. Optional status filter e.g. FAILED, PASS1_RUNNING."
)
def list_chunks(
    job_id: str,
    status: str | None = None,
    work_dir: str | None = None,
) -> str:
    return _json(ops.list_chunks(job_id, status=status, work_dir=work_dir))


@mcp.tool(
    description=(
        "Inspect one chunk: text preview, last_error, recent llm_calls "
        "(including response_preview), and beats."
    )
)
def get_chunk_detail(
    job_id: str,
    chunk_index: int,
    preview_chars: int = 800,
    work_dir: str | None = None,
) -> str:
    return _json(
        ops.get_chunk_detail(
            job_id,
            chunk_index,
            preview_chars=preview_chars,
            work_dir=work_dir,
        )
    )


@mcp.tool(description="Tail recent stage events from events.jsonl.")
def get_events(job_id: str, limit: int = 40, work_dir: str | None = None) -> str:
    return _json(ops.get_events(job_id, limit=limit, work_dir=work_dir))


@mcp.tool(description="List characters currently in the job registry.")
def list_characters(job_id: str, work_dir: str | None = None) -> str:
    return _json(ops.list_characters(job_id, work_dir=work_dir))


@mcp.tool(description="Ask a running resume loop to stop after the current LLM call.")
def request_stop(job_id: str, work_dir: str | None = None) -> str:
    return _json(ops.request_stop(job_id, work_dir=work_dir))


@mcp.tool(
    description=(
        "Rewind chunks for retry. Default statuses: FAILED, PASS1_RUNNING, PASS2_RUNNING. "
        "Or pass chunk_indexes to force specific chunks back toward PENDING."
    )
)
def requeue_chunks(
    job_id: str,
    statuses: list[str] | None = None,
    chunk_indexes: list[int] | None = None,
    work_dir: str | None = None,
) -> str:
    return _json(
        ops.requeue_chunks(
            job_id,
            statuses=statuses,
            chunk_indexes=chunk_indexes,
            work_dir=work_dir,
        )
    )


@mcp.tool(
    description=(
        "Run analysis resume. Defaults to max_chunks=1 for safe agent stepping "
        "(Pass1+Pass2 for one chunk). Increase max_chunks for longer runs. "
        "Blocks until those chunks finish."
    )
)
def resume_job(
    job_id: str,
    max_chunks: int = 1,
    work_dir: str | None = None,
) -> str:
    # Ensure cwd-sensitive config/prompts resolve from the repo.
    import os

    os.chdir(REPO_ROOT)
    summary = run_job(
        job_id,
        work_dir=work_dir,
        max_chunks=max_chunks if max_chunks > 0 else None,
    )
    return _json(summary)


@mcp.tool(description="Show active LLM / ingest / pipeline config summary.")
def get_config() -> str:
    return _json(ops.get_config_summary())


@mcp.tool(description="Update llm.model_name in config.yaml (e.g. qwen3:14b).")
def set_llm_model(model_name: str) -> str:
    import os

    os.chdir(REPO_ROOT)
    return _json(ops.set_llm_model(model_name))


@mcp.tool(
    description=(
        "Export the YAML review bundle to work/<job_id>/review/ "
        "(characters, relationships, voices, pronunciation, chapter beats)."
    )
)
def export_review(job_id: str, work_dir: str | None = None) -> str:
    return _json(ops.export_review(job_id, work_dir=work_dir))


@mcp.tool(
    description=(
        "Import an edited review bundle. Fails on stale manifests unless force=true. "
        "Sets is_user_locked on touched rows; supports merge/split ops in characters.yaml."
    )
)
def import_review(
    job_id: str,
    work_dir: str | None = None,
    review_dir: str | None = None,
    force: bool = False,
) -> str:
    return _json(
        ops.import_review(
            job_id,
            work_dir=work_dir,
            review_dir=review_dir,
            force=force,
        )
    )


@mcp.tool(
    description=(
        "Approve reviewed chunks/beats for the next stage. Blocks when dialogue "
        "still has speaker_label=unknown unless allow_unknown_speakers is true."
    )
)
def approve(
    job_id: str,
    chapter_index: int | None = None,
    allow_unknown_speakers: bool | None = None,
    work_dir: str | None = None,
) -> str:
    return _json(
        ops.approve(
            job_id,
            work_dir=work_dir,
            chapter_index=chapter_index,
            allow_unknown_speakers=allow_unknown_speakers,
        )
    )


@mcp.tool(
    description=(
        "Normalize pronunciation for beats (lexicon → number/abbrev rules → "
        "heteronym LLM). Use force=true to re-run. Defaults to all pending beats."
    )
)
def normalize(
    job_id: str,
    max_beats: int | None = None,
    chapter_index: int | None = None,
    force: bool = False,
    work_dir: str | None = None,
) -> str:
    import os

    os.chdir(REPO_ROOT)
    return _json(
        ops.normalize(
            job_id,
            work_dir=work_dir,
            max_beats=max_beats,
            chapter_index=chapter_index,
            force=force,
        )
    )


@mcp.tool(
    description=(
        "Synthesize APPROVED beats via the TTS adapter (default: stub). "
        "Skips beats with no voice assignment (does not call TTS). "
        "Uses content-hash WAV cache; force re-checks cache after edits."
    )
)
def synth(
    job_id: str,
    max_beats: int | None = None,
    chapter_index: int | None = None,
    force: bool = False,
    work_dir: str | None = None,
) -> str:
    import os

    os.chdir(REPO_ROOT)
    return _json(
        ops.synth(
            job_id,
            work_dir=work_dir,
            max_beats=max_beats,
            chapter_index=chapter_index,
            force=force,
        )
    )


@mcp.tool(
    description=(
        "Master chapter WAVs: concat synthesized beats with gaps, loudnorm to "
        "target LUFS / true peak. Unchanged mix_hash skips ffmpeg. "
        "Requires proofed status unless skip_proof=true. "
        "Set build_book=true for M4B when ffmpeg is available."
    )
)
def master(
    job_id: str,
    chapter_index: int | None = None,
    force: bool = False,
    build_book: bool | None = None,
    skip_proof: bool = False,
    work_dir: str | None = None,
) -> str:
    import os

    os.chdir(REPO_ROOT)
    return _json(
        ops.master(
            job_id,
            work_dir=work_dir,
            chapter_index=chapter_index,
            force=force,
            build_book=build_book,
            skip_proof=skip_proof,
        )
    )


@mcp.tool(description="List proof beats in manuscript order with proof_ok flags.")
def list_proof_beats(job_id: str, work_dir: str | None = None) -> str:
    import os

    from smartnarrator.proof import service as proof_service

    os.chdir(REPO_ROOT)
    return _json(proof_service.list_beats(job_id, work_dir=work_dir))


@mcp.tool(description="Get one proof beat with audio path metadata.")
def get_proof_beat(job_id: str, beat_id: str, work_dir: str | None = None) -> str:
    import os

    from smartnarrator.proof import service as proof_service

    os.chdir(REPO_ROOT)
    return _json({"beat": proof_service.get_beat(job_id, beat_id, work_dir=work_dir)})


@mcp.tool(
    description=(
        "Agentic proof fix: natural-language instruction to reassign speaker / "
        "retune mood / optionally rewrite TTS text, then re-synth that beat."
    )
)
def agentic_fix_beat(
    job_id: str,
    beat_id: str,
    instruction: str,
    apply: bool = True,
    resynth: bool = True,
    work_dir: str | None = None,
) -> str:
    import os

    from smartnarrator.proof import agent as proof_agent

    os.chdir(REPO_ROOT)
    return _json(
        proof_agent.agentic_fix(
            job_id,
            beat_id,
            instruction,
            apply=apply,
            resynth=resynth,
            work_dir=work_dir,
        )
    )


@mcp.tool(description="Mark a beat proof_ok true/false.")
def mark_proof_ok(
    job_id: str,
    beat_id: str,
    ok: bool = True,
    work_dir: str | None = None,
) -> str:
    import os

    from smartnarrator.proof import service as proof_service

    os.chdir(REPO_ROOT)
    return _json(
        proof_service.mark_proof_ok(job_id, beat_id, ok=ok, work_dir=work_dir)
    )


@mcp.tool(
    description=(
        "List cast voice assignments plus discoverable reference WAV clips "
        "(voices/ and IndexTTS examples)."
    )
)
def list_voice_library(job_id: str, work_dir: str | None = None) -> str:
    import os

    from smartnarrator.proof import service as proof_service

    os.chdir(REPO_ROOT)
    return _json(proof_service.list_voice_library(job_id, work_dir=work_dir))


@mcp.tool(
    description=(
        "Set a character's voice reference WAV (or reassign voice_profile_id). "
        "Persists to the job DB and review/voice_*.yaml; bumps that profile's version only. "
        "Jenny dialogue (jenny) and Jenny narration (narrator) are separate profiles — "
        "do not pass also_entity_keys unless you intentionally want to copy settings."
    )
)
def set_character_voice(
    job_id: str,
    entity_key: str,
    reference_audio_path: str | None = None,
    voice_profile_id: str | None = None,
    also_entity_keys: list[str] | None = None,
    profile_name: str | None = None,
    speed: float | None = None,
    pitch: float | None = None,
    emotion_baseline: str | None = None,
    engine_params: dict | None = None,
    work_dir: str | None = None,
) -> str:
    import os

    from smartnarrator.proof import service as proof_service

    os.chdir(REPO_ROOT)
    return _json(
        proof_service.set_character_voice(
            job_id,
            entity_key,
            reference_audio_path=reference_audio_path,
            voice_profile_id=voice_profile_id,
            also_entity_keys=also_entity_keys,
            profile_name=profile_name,
            speed=speed,
            pitch=pitch,
            emotion_baseline=emotion_baseline,
            engine_params=engine_params,
            work_dir=work_dir,
        )
    )


@mcp.tool(
    description=(
        "Force re-synthesize all beats for a character (and optional also_entity_keys)."
    )
)
def resynth_character_voice(
    job_id: str,
    entity_key: str,
    also_entity_keys: list[str] | None = None,
    work_dir: str | None = None,
) -> str:
    import os

    from smartnarrator.proof import service as proof_service

    os.chdir(REPO_ROOT)
    return _json(
        proof_service.resynth_character(
            job_id,
            entity_key,
            also_entity_keys=also_entity_keys,
            work_dir=work_dir,
        )
    )


@mcp.tool(
    description=(
        "Split a proof beat at character index 'at' in its TTS/ready text "
        "(cursor position). Optional right_beat_type / right_speaker_entity_key "
        "for the new right-hand beat."
    )
)
def split_proof_beat(
    job_id: str,
    beat_id: str,
    at: int,
    right_beat_type: str | None = None,
    right_speaker_entity_key: str | None = None,
    work_dir: str | None = None,
) -> str:
    import os

    from smartnarrator.proof import service as proof_service

    os.chdir(REPO_ROOT)
    return _json(
        proof_service.split_beat(
            job_id,
            beat_id,
            at,
            right_beat_type=right_beat_type,
            right_speaker_entity_key=right_speaker_entity_key,
            work_dir=work_dir,
        )
    )


@mcp.tool(
    description=(
        "Merge a proof beat with the next manuscript beat (or with_beat_id). "
        "Beats must be contiguous in the source."
    )
)
def merge_proof_beats(
    job_id: str,
    beat_id: str,
    with_beat_id: str | None = None,
    work_dir: str | None = None,
) -> str:
    import os

    from smartnarrator.proof import service as proof_service

    os.chdir(REPO_ROOT)
    return _json(
        proof_service.merge_beats(
            job_id, beat_id, with_beat_id=with_beat_id, work_dir=work_dir
        )
    )


@mcp.tool(description="Complete proofing when every non-empty beat is proof_ok.")
def complete_proof(job_id: str, work_dir: str | None = None) -> str:
    import os

    from smartnarrator.proof import service as proof_service

    os.chdir(REPO_ROOT)
    return _json(proof_service.complete_proof(job_id, work_dir=work_dir))


def main() -> None:
    import os

    os.chdir(REPO_ROOT)
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
