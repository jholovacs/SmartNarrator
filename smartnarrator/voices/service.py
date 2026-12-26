"""`cast-voices` orchestration: evidence -> casting.json -> VoiceDesign seed takes."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Sequence

from smartnarrator.config import load_config
from smartnarrator.db import repos
from smartnarrator.db.connection import connect, migrate_db
from smartnarrator.llm.client import HttpLlmClient, LlmClient
from smartnarrator.voices.casting import (
    CastingError,
    CastSlot,
    build_casting_doc,
    casting_path,
    collect_all_evidence,
    compile_acoustic_spec,
    is_casting_locked,
    list_cast_slots,
    load_casting,
    save_casting,
    slot_dir,
    validate_spec,
)
from smartnarrator.voices.forge import (
    DEFAULT_TAKES,
    QWEN_VOICEDESIGN_MODEL,
    ForgeError,
    ForgePlan,
    runner_for_config,
    VoiceDesignRunner,
    finalize_slot_takes,
    forge_record,
    norm_clip_path,
    pick_seeds,
    plan_slot_takes,
    promote_first_take,
)

DEFAULT_VOICES_DIR = Path("voices")


def _log(msg: str) -> None:
    print(f"[smartnarrator] {msg}", file=sys.stderr, flush=True)


def _protected_clip_paths(conn: Any) -> set[str]:
    """Every clip any voice profile currently references (never overwritten)."""
    out: set[str] = set()
    for r in conn.execute("SELECT reference_audio_path, engine_params FROM voice_profiles"):
        if r["reference_audio_path"]:
            out.add(norm_clip_path(r["reference_audio_path"]))
        try:
            params = json.loads(r["engine_params"] or "{}")
        except json.JSONDecodeError:
            continue
        bank = params.get("reference_bank") if isinstance(params, dict) else None
        if isinstance(bank, dict):
            out.update(norm_clip_path(v) for v in bank.values() if v)
    return out


def _assign_promoted_clip(
    job_id: str,
    slot: CastSlot,
    neutral_path: str,
    *,
    config_path: Path | str | None,
    work_dir: Path | str | None,
) -> dict[str, Any]:
    from smartnarrator.proof.service import ProofError, set_character_voice

    try:
        set_character_voice(
            job_id,
            slot.entity_key,
            reference_audio_path=neutral_path,
            emotion_baseline="calm" if slot.is_narrator else None,
            config_path=config_path,
            work_dir=work_dir,
        )
    except (ProofError, FileNotFoundError) as exc:
        return {"assigned": False, "error": str(exc)}
    return {"assigned": True}


def cast_voices(
    job_id: str,
    *,
    config_path: Path | str | None = None,
    work_dir: Path | str | None = None,
    voices_dir: Path | str | None = None,
    slots: Sequence[str] | None = None,
    takes: int = DEFAULT_TAKES,
    dry_run: bool = False,
    recompile: bool = False,
    base_seed: int | None = None,
    language: str = "English",
    model: str | None = None,
    temperature: float | None = None,
    assign_promoted: bool = True,
    client: LlmClient | None = None,
    runner: VoiceDesignRunner | None = None,
) -> dict[str, Any]:
    """
    Steps 1-2 (evidence + LLM acoustic spec -> `casting.json`) for every slot,
    then, unless `dry_run`, Step 3 (VoiceDesign takes + safe neutral promotion).

    Only `casting.json` with `"is_user_locked": true` skips a slot; the
    character row's `is_user_locked` (identity/attribution edits) does not.
    Model, temperature and retries default to the `casting:` config section.
    An existing `casting.json` is reused (keeping hand edits) unless `recompile`.
    """
    cfg = load_config(config_path)
    model = model or cfg.casting.model_name
    temperature = cfg.casting.temperature if temperature is None else float(temperature)
    root = Path(work_dir) if work_dir is not None else Path(cfg.paths.work_dir)
    vdir = Path(voices_dir) if voices_dir is not None else DEFAULT_VOICES_DIR
    db_path = repos.job_db_path(root, job_id)
    if not db_path.is_file():
        raise FileNotFoundError(f"job not found: {job_id}")
    if takes < 1:
        raise ValueError("--takes must be >= 1")

    conn = connect(db_path)
    try:
        migrate_db(conn)
        all_slots = list_cast_slots(conn, job_id)
        selected = all_slots
        if slots:
            selected = [s for s in all_slots if any(s.matches(sel) for sel in slots)]
            unknown = [
                sel for sel in slots if not any(s.matches(sel) for s in all_slots)
            ]
            if unknown:
                known = ", ".join(s.slot_slug for s in all_slots)
                raise ValueError(f"unknown slot(s): {', '.join(unknown)} (known: {known})")
        evidence = collect_all_evidence(conn, job_id, all_slots)
        protected = _protected_clip_paths(conn)
    finally:
        conn.close()

    llm = client
    report: list[dict[str, Any]] = []
    docs: dict[str, tuple[CastSlot, Path, dict[str, Any]]] = {}

    total_slots = len(selected)
    for slot_idx, slot in enumerate(selected, start=1):
        _log(f"casting — slot {slot_idx}/{total_slots} ({slot.slot_slug})")
        path = casting_path(vdir, slot.slot_slug)
        entry: dict[str, Any] = {
            "slot_slug": slot.slot_slug,
            "entity_key": slot.entity_key,
            "canonical_name": slot.canonical_name,
            "slot_type": slot.slot_type,
            "casting_path": str(path.resolve()).replace("\\", "/"),
        }
        report.append(entry)
        try:
            previous = load_casting(path)
        except CastingError as exc:
            entry.update(status="error", error=str(exc))
            continue
        if is_casting_locked(previous):
            entry["status"] = "skipped_locked"
            continue
        if previous is not None and not recompile and isinstance(previous.get("spec"), dict):
            check = validate_spec(previous["spec"], slot_type=slot.slot_type)
            if check.errors:
                entry.update(
                    status="invalid",
                    error="casting.json spec failed validation (fix it or pass --recompile)",
                    validation_errors=check.errors,
                )
                continue
            entry["status"] = "reused"
            if check.warnings:
                entry["warnings"] = check.warnings
            doc = previous
        else:
            if llm is None:
                llm = HttpLlmClient(
                    cfg.llm_for("casting"), model_name=model, temperature=temperature
                )
            _log(f"casting {slot.slot_slug} ({slot.slot_type}) with {model}…")
            try:
                spec, _raw = compile_acoustic_spec(
                    llm,
                    evidence[slot.slot_slug],
                    json_mode=cfg.casting.json_mode or "schema",
                    max_retries=cfg.casting.max_retries + 1,
                )
            except CastingError as exc:
                entry.update(status="error", error=str(exc))
                continue
            doc = build_casting_doc(
                job_id=job_id,
                slot=slot,
                evidence=evidence[slot.slot_slug],
                spec=spec,
                model=model,
                temperature=temperature,
                previous=previous,
            )
            check = validate_spec(spec, slot_type=slot.slot_type)
            doc["validation"] = {"errors": check.errors, "warnings": check.warnings}
            save_casting(path, doc)
            entry["status"] = "compiled"
            if check.warnings:
                entry["warnings"] = check.warnings
        spec = doc["spec"]
        entry["voice_design_prompt"] = spec.get("voice_design_prompt")
        entry["sample_line"] = spec.get("sample_line")
        entry["emotional_baseline"] = spec.get("emotional_baseline")
        docs[slot.slot_slug] = (slot, path, doc)

    summary: dict[str, Any] = {
        "job_id": job_id,
        "dry_run": dry_run,
        "voices_dir": str(vdir.resolve()).replace("\\", "/"),
        "slots": report,
    }
    if dry_run or not docs:
        return summary

    plans: dict[str, ForgePlan] = {}
    for slug, (slot, _path, doc) in docs.items():
        spec = doc["spec"]
        # Last gate before VoiceDesign: nothing invalid is ever rendered.
        check = validate_spec(spec, slot_type=slot.slot_type)
        if check.errors:
            _entry(report, slug).update(
                status="invalid",
                error="spec failed validation; not rendered",
                validation_errors=check.errors,
            )
            continue
        try:
            plans[slug] = plan_slot_takes(
                slot_slug=slug,
                slot_dir=slot_dir(vdir, slug),
                instruct=str(spec.get("voice_design_prompt") or ""),
                text=str(spec.get("sample_line") or ""),
                takes=takes,
                seeds=pick_seeds(takes, base_seed=base_seed),
                language=language,
                protected_paths=protected,
            )
        except ForgeError as exc:
            _entry(report, slug).update(status="error", error=str(exc))

    voice_runner = runner or runner_for_config(cfg)
    requests = [r for p in plans.values() for r in p.requests]
    try:
        results = voice_runner.generate(requests)
    except ForgeError as exc:
        summary["forge_error"] = str(exc)
        return summary

    m = cfg.mastering
    for slug, plan in plans.items():
        slot, path, doc = docs[slug]
        take_results = finalize_slot_takes(
            plan,
            results,
            target_lufs=m.target_lufs,
            true_peak_dbfs=m.true_peak_dbfs,
            lra=m.lra,
            silence_threshold_db=m.silence_threshold_db,
        )
        promotion = promote_first_take(
            slot_dir=plan.slot_dir,
            takes=take_results,
            has_assigned_clip=slot.has_assigned_clip,
            locked=is_casting_locked(doc),
        )
        if promotion.get("promoted") and assign_promoted:
            promotion.update(
                _assign_promoted_clip(
                    job_id,
                    slot,
                    promotion["path"],
                    config_path=config_path,
                    work_dir=work_dir,
                )
            )
        # Re-read so hand edits made while the GPU ran are not clobbered.
        latest = load_casting(path) or doc
        latest["forge"] = forge_record(plan, take_results, promotion, model=QWEN_VOICEDESIGN_MODEL)
        save_casting(path, latest)
        entry = _entry(report, slug)
        entry["takes"] = take_results
        entry["promotion"] = promotion
        if any(t.get("ok") for t in take_results):
            entry["status"] = f"{entry.get('status', 'ok')}+forged"
        else:
            entry["status"] = "forge_failed"
    return summary


def _entry(report: list[dict[str, Any]], slug: str) -> dict[str, Any]:
    return next(e for e in report if e["slot_slug"] == slug)
