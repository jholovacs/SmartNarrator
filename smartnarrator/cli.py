"""SmartNarrator CLI."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from smartnarrator.config import load_config
from smartnarrator.db.connection import connect
from smartnarrator.db import repos
from smartnarrator.ingest.pipeline import ingest_manuscript
from smartnarrator.pipeline.runner import run_job


def _cmd_ingest(args: argparse.Namespace) -> int:
    try:
        summary = ingest_manuscript(
            args.source,
            config_path=args.config,
            work_dir=args.work_dir,
            title=args.title,
            force_new=args.force_new,
        )
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2))
    return 0


def _cmd_resume(args: argparse.Namespace) -> int:
    try:
        summary = run_job(
            args.job_id,
            config_path=args.config,
            work_dir=args.work_dir,
            max_chunks=args.max_chunks,
        )
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    print(json.dumps(summary, indent=2))
    return 0 if summary.get("failed", 0) == 0 else 2


def _cmd_mcp(_args: argparse.Namespace) -> int:
    from smartnarrator.mcp.server import main as mcp_main

    mcp_main()
    return 0


def _cmd_export_review(args: argparse.Namespace) -> int:
    from smartnarrator.ops import export_review

    try:
        summary = export_review(
            args.job_id,
            config_path=args.config,
            work_dir=args.work_dir,
        )
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2))
    return 0


def _cmd_import_review(args: argparse.Namespace) -> int:
    from smartnarrator.ops import import_review
    from smartnarrator.review.import_bundle import ReviewImportError, StaleManifestError

    try:
        summary = import_review(
            args.job_id,
            config_path=args.config,
            work_dir=args.work_dir,
            review_dir=args.review_dir,
            force=args.force,
        )
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (StaleManifestError, ReviewImportError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(summary, indent=2))
    return 0


def _cmd_approve(args: argparse.Namespace) -> int:
    from smartnarrator.ops import approve
    from smartnarrator.review.approve import ApproveBlocked

    try:
        summary = approve(
            args.job_id,
            config_path=args.config,
            work_dir=args.work_dir,
            chapter_index=args.chapter,
            allow_unknown_speakers=args.allow_unknown_speakers,
        )
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except ApproveBlocked as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(summary, indent=2))
    return 0 if not summary.get("skipped") else 2


def _cmd_normalize(args: argparse.Namespace) -> int:
    from smartnarrator.ops import normalize

    try:
        summary = normalize(
            args.job_id,
            config_path=args.config,
            work_dir=args.work_dir,
            max_beats=args.max_beats,
            chapter_index=args.chapter,
            force=args.force,
        )
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2))
    return 0 if summary.get("failed", 0) == 0 else 2


def _cmd_synth(args: argparse.Namespace) -> int:
    from smartnarrator.ops import synth

    try:
        summary = synth(
            args.job_id,
            config_path=args.config,
            work_dir=args.work_dir,
            max_beats=args.max_beats,
            chapter_index=args.chapter,
            beat_ids=args.beat or None,
            entity_keys=args.character or None,
            force=args.force,
            target_lufs=args.target_lufs,
        )
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2))
    return 0


def _cmd_master(args: argparse.Namespace) -> int:
    from smartnarrator.ops import master

    try:
        summary = master(
            args.job_id,
            config_path=args.config,
            work_dir=args.work_dir,
            chapter_index=args.chapter,
            force=args.force,
            build_book=args.m4b,
            encode_mp3_output=args.mp3,
            keep_chapter_wavs=args.keep_chapter_wavs,
            target_lufs=args.target_lufs,
            true_peak_dbfs=args.true_peak,
            skip_proof=args.skip_proof,
        )
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(summary, indent=2))
    return 0 if summary.get("skipped", 0) == 0 or summary.get("mastered", 0) > 0 else 2


def _print_casting_preview(summary: dict) -> None:
    for slot in summary.get("slots", []):
        print(
            f"\n== {slot['slot_slug']} ({slot['slot_type']}) — {slot['status']}",
            file=sys.stderr,
        )
        if slot.get("error"):
            print(f"   error: {slot['error']}", file=sys.stderr)
        for err in slot.get("validation_errors") or []:
            print(f"   invalid: {err}", file=sys.stderr)
        if slot.get("voice_design_prompt"):
            print(f"   prompt: {slot['voice_design_prompt']}", file=sys.stderr)
            print(f"   line:   {slot['sample_line']}", file=sys.stderr)
        for warn in slot.get("warnings") or []:
            print(f"   warning: {warn}", file=sys.stderr)
        print(f"   file:   {slot['casting_path']}", file=sys.stderr)
    sys.stderr.flush()


def _cmd_cast_voices(args: argparse.Namespace) -> int:
    from smartnarrator.ops import cast_voices

    try:
        summary = cast_voices(
            args.job,
            config_path=args.config,
            work_dir=args.work_dir,
            voices_dir=args.voices_dir,
            slots=args.slot or None,
            takes=args.takes,
            dry_run=args.dry_run,
            recompile=args.recompile,
            base_seed=args.seed,
            language=args.language,
            model=args.model,
            temperature=args.temperature,
            assign_promoted=not args.no_assign,
        )
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    _print_casting_preview(summary)
    print(json.dumps(summary, indent=2))
    failed = summary.get("forge_error") or any(
        s["status"] in ("error", "invalid", "forge_failed") for s in summary.get("slots", [])
    )
    return 2 if failed else 0


def _cmd_qwen_tts_setup(args: argparse.Namespace) -> int:
    import subprocess

    cmd = [sys.executable, str(Path(__file__).resolve().parent.parent / "tools" / "setup_qwen_tts.py")]
    if args.skip_sync:
        cmd.append("--skip-sync")
    if args.download_model:
        cmd.append("--download-model")
    if args.overwrite_pyproject:
        cmd.append("--overwrite-pyproject")
    return subprocess.call(cmd)


def _cmd_director_audit(args: argparse.Namespace) -> int:
    from smartnarrator.proof.director import audit_job_director

    summary = audit_job_director(
        args.job_id,
        workers=args.workers,
        redo=args.redo,
        limit=args.limit,
        config_path=args.config,
        work_dir=args.work_dir,
    )
    print(json.dumps(summary, indent=2), flush=True)
    return 0


def _cmd_trim_beats(args: argparse.Namespace) -> int:
    from smartnarrator.proof.service import trim_beats

    summary = trim_beats(
        args.job_id,
        dry_run=args.dry_run,
        config_path=args.config,
        work_dir=args.work_dir,
    )
    print(json.dumps(summary, indent=2, ensure_ascii=False), flush=True)
    return 0


def _cmd_split_long_beats(args: argparse.Namespace) -> int:
    from smartnarrator.proof.service import split_long_beats

    summary = split_long_beats(
        args.job_id,
        max_words=args.max_words,
        dry_run=args.dry_run,
        config_path=args.config,
        work_dir=args.work_dir,
    )
    print(json.dumps(summary, indent=2, ensure_ascii=False), flush=True)
    return 0


def _cmd_voicedesign_serve(args: argparse.Namespace) -> int:
    import os
    import shutil
    import subprocess

    from smartnarrator.voices.forge import VENDOR_QWEN_TTS, is_qwen_tts_installed

    if not is_qwen_tts_installed():
        print(
            f"qwen-tts venv not found at {VENDOR_QWEN_TTS}. "
            "Run: uv run smartnarrator qwen-tts-setup --download-model",
            file=sys.stderr,
        )
        return 1
    uv = shutil.which("uv")
    if not uv:
        print("uv not found on PATH", file=sys.stderr)
        return 1
    server = Path(__file__).resolve().parent.parent / "tools" / "qwen_voicedesign_server.py"
    cmd = [
        uv, "run", "python", str(server),
        "--host", args.host, "--port", str(args.port), "--device", args.device,
    ]
    print(
        f"[smartnarrator] starting VoiceDesign server via vendor venv (http://{args.host}:{args.port})…",
        file=sys.stderr,
        flush=True,
    )
    env = os.environ.copy()
    env.pop("VIRTUAL_ENV", None)
    return subprocess.call(cmd, cwd=str(VENDOR_QWEN_TTS.resolve()), env=env)


def _cmd_proof(args: argparse.Namespace) -> int:
    from smartnarrator.proof.server import serve_proof

    serve_proof(
        args.job_id,
        host=args.host,
        port=args.port,
        open_browser=not args.no_open,
        config_path=str(args.config) if args.config else None,
        work_dir=str(args.work_dir) if args.work_dir else None,
    )
    return 0


def _cmd_indextts_setup(args: argparse.Namespace) -> int:
    import subprocess

    cmd = [sys.executable, str(Path(__file__).resolve().parent.parent / "tools" / "setup_indextts.py")]
    if args.skip_clone:
        cmd.append("--skip-clone")
    if args.skip_sync:
        cmd.append("--skip-sync")
    if args.download_model:
        cmd.extend(["--download-model", args.download_model])
    if args.no_extras:
        cmd.append("--no-extras")
    return subprocess.call(cmd)


def _cmd_indextts_serve(args: argparse.Namespace) -> int:
    import os
    import shutil
    import subprocess

    from smartnarrator.tts.paths import (
        DEFAULT_SERVER_SCRIPT,
        indextts_root,
        is_vendored,
    )

    root = Path(args.root) if args.root else indextts_root()
    if args.root is None and not is_vendored():
        print(
            f"IndexTTS not found at {root}. Run: uv run smartnarrator indextts-setup",
            file=sys.stderr,
        )
        return 1
    if not root.is_dir():
        print(f"IndexTTS root not found: {root}", file=sys.stderr)
        return 1

    uv = shutil.which("uv")
    if not uv:
        print("uv not found on PATH", file=sys.stderr)
        return 1

    server = DEFAULT_SERVER_SCRIPT
    cmd = [
        uv,
        "run",
        "python",
        str(server.resolve()),
        "--root",
        str(root.resolve()),
        "--host",
        args.host,
        "--port",
        str(args.port),
        "--version",
        args.version,
    ]
    if args.allow_paths:
        cmd.append("--allow-paths")
    print(
        f"[smartnarrator] starting IndexTTS server via vendor venv "
        f"(http://{args.host}:{args.port})…",
        file=sys.stderr,
        flush=True,
    )
    env = os.environ.copy()
    return subprocess.call(cmd, cwd=str(root.resolve()), env=env)


def _cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    work_dir = Path(args.work_dir) if args.work_dir else Path(cfg.paths.work_dir)
    db_path = repos.job_db_path(work_dir, args.job_id)
    if not db_path.is_file():
        print(f"job not found: {args.job_id}", file=sys.stderr)
        return 1
    conn = connect(db_path)
    try:
        job = repos.get_job(conn, args.job_id)
        if job is None:
            print(f"job not found: {args.job_id}", file=sys.stderr)
            return 1
        chapters = repos.list_chapters(conn, args.job_id)
        chunks = repos.list_chunks(conn, args.job_id)
        status_counts: dict[str, int] = {}
        for c in chunks:
            status_counts[c["status"]] = status_counts.get(c["status"], 0) + 1
        n_chars = conn.execute(
            "SELECT COUNT(*) AS n FROM characters WHERE job_id = ?",
            (args.job_id,),
        ).fetchone()["n"]
        n_beats = conn.execute(
            "SELECT COUNT(*) AS n FROM audio_beats WHERE job_id = ?",
            (args.job_id,),
        ).fetchone()["n"]
        payload = {
            "job_id": job["id"],
            "title": job["title"],
            "status": job["status"],
            "chapters": [
                {
                    "index": ch["chapter_index"],
                    "title": ch["title"],
                    "kind": ch["kind"],
                    "pov": ch["pov"],
                    "start_offset": ch["start_offset"],
                    "end_offset": ch["end_offset"],
                    "source_anchor": ch["source_anchor"],
                }
                for ch in chapters
            ],
            "chunk_count": len(chunks),
            "chunk_status_counts": status_counts,
            "character_count": n_chars,
            "beat_count": n_beats,
        }
        print(json.dumps(payload, indent=2))
    finally:
        conn.close()
    return 0


def _cmd_director_report(args: argparse.Namespace) -> int:
    from smartnarrator.analysis.director_report import director_report, format_director_report

    cfg = load_config(args.config)
    work_dir = Path(args.work_dir) if args.work_dir else Path(cfg.paths.work_dir)
    db_path = repos.job_db_path(work_dir, args.job)
    if not db_path.is_file():
        print(f"job not found: {args.job}", file=sys.stderr)
        return 1
    conn = connect(db_path)
    try:
        report = director_report(conn, args.job)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(format_director_report(report))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="smartnarrator",
        description="Local offline-first agentic audiobook production pipeline",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to config.yaml (defaults to ./config.yaml or config.example.yaml)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    ingest_p = sub.add_parser(
        "ingest",
        help="Ingest a manuscript (reuses existing job for the same source bytes)",
    )
    ingest_p.add_argument("source", type=Path, help="Path to .txt, .md, or .epub")
    ingest_p.add_argument("--title", type=str, default=None, help="Override job title")
    ingest_p.add_argument(
        "--work-dir",
        type=Path,
        default=None,
        help="Override paths.work_dir",
    )
    ingest_p.add_argument(
        "--force-new",
        action="store_true",
        help="Always create a new job even if this manuscript was ingested before",
    )
    ingest_p.set_defaults(func=_cmd_ingest)

    status_p = sub.add_parser("status", help="Show job ingest / pipeline status")
    status_p.add_argument("job_id", type=str)
    status_p.add_argument("--work-dir", type=Path, default=None)
    status_p.set_defaults(func=_cmd_status)

    dreport_p = sub.add_parser(
        "director-report",
        help="List director fallback chunks and low-confidence dialogue beats",
    )
    dreport_p.add_argument("--job", required=True, help="Job id")
    dreport_p.add_argument("--work-dir", type=Path, default=None)
    dreport_p.add_argument("--json", action="store_true", help="Machine-readable output")
    dreport_p.set_defaults(func=_cmd_director_report)

    resume_p = sub.add_parser(
        "resume",
        help="Resume analysis (Pass 1/2) from the next pending chunk",
    )
    resume_p.add_argument("job_id", type=str)
    resume_p.add_argument("--work-dir", type=Path, default=None)
    resume_p.add_argument(
        "--max-chunks",
        type=int,
        default=None,
        help="Process at most N chunks this run (for testing)",
    )
    resume_p.set_defaults(func=_cmd_resume)

    mcp_p = sub.add_parser(
        "mcp",
        help="Run the SmartNarrator MCP server on stdio (for Cursor)",
    )
    mcp_p.set_defaults(func=_cmd_mcp)

    export_p = sub.add_parser(
        "export-review",
        help="Export YAML review bundle under work/<job_id>/review/",
    )
    export_p.add_argument("job_id", type=str)
    export_p.add_argument("--work-dir", type=Path, default=None)
    export_p.set_defaults(func=_cmd_export_review)

    import_p = sub.add_parser(
        "import-review",
        help="Import edited review YAML back into the job database",
    )
    import_p.add_argument("job_id", type=str)
    import_p.add_argument("--work-dir", type=Path, default=None)
    import_p.add_argument(
        "--review-dir",
        type=Path,
        default=None,
        help="Override review directory (default work/<job_id>/review)",
    )
    import_p.add_argument(
        "--force",
        action="store_true",
        help="Skip stale-manifest check",
    )
    import_p.set_defaults(func=_cmd_import_review)

    approve_p = sub.add_parser(
        "approve",
        help="Approve reviewed chunks/beats (blocks on unknown speakers)",
    )
    approve_p.add_argument("job_id", type=str)
    approve_p.add_argument("--work-dir", type=Path, default=None)
    approve_p.add_argument(
        "--chapter",
        type=int,
        default=None,
        help="Only approve this chapter_index",
    )
    approve_p.add_argument(
        "--allow-unknown-speakers",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Override pipeline.allow_unknown_speakers",
    )
    approve_p.set_defaults(func=_cmd_approve)

    norm_p = sub.add_parser(
        "normalize",
        help="Normalize beat pronunciation (lexicon, rules, heteronym LLM)",
    )
    norm_p.add_argument("job_id", type=str)
    norm_p.add_argument("--work-dir", type=Path, default=None)
    norm_p.add_argument(
        "--max-beats",
        type=int,
        default=None,
        help="Process at most N beats this run",
    )
    norm_p.add_argument(
        "--chapter",
        type=int,
        default=None,
        help="Only normalize this chapter_index",
    )
    norm_p.add_argument(
        "--force",
        action="store_true",
        help="Rewind and re-normalize beats that already have tts_ready_text",
    )
    norm_p.set_defaults(func=_cmd_normalize)

    synth_p = sub.add_parser(
        "synth",
        help="Synthesize beats (per-beat WAV cache under work/<job>/audio/cache/)",
    )
    synth_p.add_argument("job_id", type=str)
    synth_p.add_argument("--work-dir", type=Path, default=None)
    synth_p.add_argument("--max-beats", type=int, default=None)
    synth_p.add_argument("--chapter", type=int, default=None)
    synth_p.add_argument(
        "--beat",
        action="append",
        default=[],
        metavar="BEAT_ID",
        help="Only this beat id (repeatable); keeps other cached parts",
    )
    synth_p.add_argument(
        "--character",
        action="append",
        default=[],
        metavar="ENTITY_KEY",
        help="Only beats for this character/narrator entity_key (repeatable)",
    )
    synth_p.add_argument(
        "--force",
        action="store_true",
        help="Rewind selected beats and re-synthesize (old cache WAVs kept on disk)",
    )
    synth_p.add_argument(
        "--target-lufs",
        type=float,
        default=None,
        help="Override per-beat loudness target in LUFS (default: mastering.target_lufs = -23.0)",
    )
    synth_p.set_defaults(func=_cmd_synth)

    master_p = sub.add_parser(
        "master",
        help="Master chapter WAVs (concat + two-pass loudnorm); optional MP3/M4B",
    )
    master_p.add_argument("job_id", type=str)
    master_p.add_argument("--work-dir", type=Path, default=None)
    master_p.add_argument("--chapter", type=int, default=None)
    master_p.add_argument(
        "--force",
        action="store_true",
        help="Rebuild even when mix_hash is unchanged",
    )
    master_p.add_argument(
        "--m4b",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Override mastering.output_format for book M4B packaging",
    )
    master_p.add_argument(
        "--mp3",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Encode normalized chapter/book MP3 output after two-pass loudnorm",
    )
    master_p.add_argument(
        "--keep-chapter-wavs",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Keep normalized chapter master WAVs on disk after MP3 encoding",
    )
    master_p.add_argument(
        "--target-lufs",
        type=float,
        default=None,
        help="Override target integrated loudness in LUFS (default: -23.0)",
    )
    master_p.add_argument(
        "--true-peak",
        type=float,
        default=None,
        help="Override true-peak ceiling in dBTP (default: -3.0)",
    )
    master_p.add_argument(
        "--skip-proof",
        action="store_true",
        help="Assemble even if the proof walkthrough is not finished",
    )
    master_p.set_defaults(func=_cmd_master)

    cast_p = sub.add_parser(
        "cast-voices",
        help="AI voice casting: compile VoiceDesign prompts and render seed reference clips",
    )
    cast_p.add_argument("--job", required=True, metavar="JOB_ID")
    cast_p.add_argument("--work-dir", type=Path, default=None)
    cast_p.add_argument(
        "--slot",
        action="append",
        default=[],
        metavar="SLUG",
        help="Only this cast slot (slot slug or entity_key; repeatable)",
    )
    cast_p.add_argument("--takes", type=int, default=3, help="VoiceDesign takes per slot")
    cast_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Collect evidence + compile prompts into casting.json only; no GPU audio",
    )
    cast_p.add_argument(
        "--recompile",
        action="store_true",
        help="Ask the LLM again even when casting.json exists (discards hand edits)",
    )
    cast_p.add_argument(
        "--voices-dir",
        type=Path,
        default=None,
        help="Voice bank root (default: ./voices)",
    )
    cast_p.add_argument("--seed", type=int, default=None, help="Base seed (default: random)")
    cast_p.add_argument("--language", default="English")
    cast_p.add_argument(
        "--model", default=None, help="Casting LLM model (default: casting.model_name)"
    )
    cast_p.add_argument(
        "--temperature",
        type=float,
        default=None,
        help="Casting temperature (default: casting.temperature)",
    )
    cast_p.add_argument(
        "--no-assign",
        action="store_true",
        help="Do not assign a promoted neutral.wav to slots that have no voice yet",
    )
    cast_p.set_defaults(func=_cmd_cast_voices)

    qsetup_p = sub.add_parser(
        "qwen-tts-setup",
        help="Create the isolated Qwen3-TTS VoiceDesign venv under vendor/qwen-tts",
    )
    qsetup_p.add_argument("--skip-sync", action="store_true")
    qsetup_p.add_argument("--download-model", action="store_true")
    qsetup_p.add_argument("--overwrite-pyproject", action="store_true")
    qsetup_p.set_defaults(func=_cmd_qwen_tts_setup)

    proof_p = sub.add_parser(
        "proof",
        help="Open the proof studio (listen / fix / Ask AI) before mastering",
    )
    proof_p.add_argument(
        "job_id",
        type=str,
        nargs="?",
        default=None,
        help="Project to open (default: most recently active job under work/)",
    )
    proof_p.add_argument("--work-dir", type=Path, default=None)
    proof_p.add_argument("--host", default="127.0.0.1")
    proof_p.add_argument("--port", type=int, default=8787)
    proof_p.add_argument(
        "--no-open",
        action="store_true",
        help="Do not open a browser tab automatically",
    )
    proof_p.set_defaults(func=_cmd_proof)

    setup_p = sub.add_parser(
        "indextts-setup",
        help="Clone/sync IndexTTS into vendor/index-tts (optional model download)",
    )
    setup_p.add_argument("--skip-clone", action="store_true")
    setup_p.add_argument("--skip-sync", action="store_true")
    setup_p.add_argument(
        "--download-model",
        choices=["2", "2.5", "auto", "none"],
        default="none",
    )
    setup_p.add_argument("--no-extras", action="store_true")
    setup_p.set_defaults(func=_cmd_indextts_setup)

    serve_p = sub.add_parser(
        "indextts-serve",
        help="Start the vendored IndexTTS HTTP server (GPU venv under vendor/)",
    )
    serve_p.add_argument("--host", default="127.0.0.1")
    serve_p.add_argument("--port", type=int, default=9880)
    serve_p.add_argument(
        "--version",
        default="auto",
        choices=["auto", "2", "2.5"],
    )
    serve_p.add_argument(
        "--root",
        type=Path,
        default=None,
        help="Override IndexTTS root (default: vendor/index-tts)",
    )
    serve_p.add_argument(
        "--allow-paths",
        action="store_true",
        help="Accept file paths from clients when bound to a network address "
        "(only with a filesystem shared between trusted machines)",
    )
    serve_p.set_defaults(func=_cmd_indextts_serve)

    vserve_p = sub.add_parser(
        "voicedesign-serve",
        help="Serve Qwen3-TTS VoiceDesign over HTTP so cast-voices can render takes on this machine",
    )
    vserve_p.add_argument("--host", default="127.0.0.1", help="0.0.0.0 to accept LAN clients")
    vserve_p.add_argument("--port", type=int, default=9881)
    vserve_p.add_argument("--device", default="auto", help="auto | cuda:0 | mps | cpu")
    vserve_p.set_defaults(func=_cmd_voicedesign_serve)

    audit_p = sub.add_parser(
        "director-audit",
        help="Re-run the AI Director across every dialogue beat and record disagreements",
    )
    audit_p.add_argument("job_id", help="Project job_id")
    audit_p.add_argument("--workers", type=int, default=2, help="Concurrent LLM requests")
    audit_p.add_argument("--redo", action="store_true", help="Ignore existing audit entries")
    audit_p.add_argument("--limit", type=int, default=0, help="Stop after N dialogue beats")
    audit_p.add_argument("--work-dir", type=Path, default=None)
    audit_p.set_defaults(func=_cmd_director_audit)

    trim_p = sub.add_parser(
        "trim-beats",
        help="Trim whitespace and quotation marks from the start/end of every beat "
        "(beats that change are queued for re-synthesis)",
    )
    trim_p.add_argument("job_id", help="Project job_id")
    trim_p.add_argument("--dry-run", action="store_true", help="Report what would change only")
    trim_p.add_argument("--work-dir", type=Path, default=None)
    trim_p.set_defaults(func=_cmd_trim_beats)

    long_p = sub.add_parser(
        "split-long-beats",
        help="Split beats longer than about --max-words words into consecutive beats of whole "
        "sentences (long beats can exhaust the speech model's memory)",
    )
    long_p.add_argument("job_id", help="Project job_id")
    long_p.add_argument("--max-words", type=int, default=None, help="Target words per beat (20)")
    long_p.add_argument("--dry-run", action="store_true", help="Report what would change only")
    long_p.add_argument("--work-dir", type=Path, default=None)
    long_p.set_defaults(func=_cmd_split_long_beats)

    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    code = args.func(args)
    raise SystemExit(code)


if __name__ == "__main__":
    main()
