"""Project and voice-settings export / import packages."""

from __future__ import annotations

import json
import shutil
import zipfile
from pathlib import Path
from typing import Any

from smartnarrator.db.connection import connect, migrate_db
from smartnarrator.db import repos
from smartnarrator.ids import new_id
from smartnarrator.log import utc_now

MANIFEST_NAME = "smartnarrator.json"
VOICE_PKG_NAME = "voices.json"


def _copy_tree(src: Path, dest: Path, *, ignore_names: set[str] | None = None) -> None:
    ignore = ignore_names or set()
    for path in src.rglob("*"):
        if any(part in ignore for part in path.relative_to(src).parts):
            continue
        rel = path.relative_to(src)
        out = dest / rel
        if path.is_dir():
            out.mkdir(parents=True, exist_ok=True)
        else:
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, out)


def export_project_zip(job_id: str, root: Path, dest_zip: Path) -> Path:
    """Zip a job folder into a portable project archive."""
    job_dir = root / job_id
    if not job_dir.is_dir():
        raise FileNotFoundError(f"job directory missing: {job_dir}")
    db_path = repos.job_db_path(root, job_id)
    conn = connect(db_path)
    try:
        job = repos.get_job(conn, job_id)
        title = job["title"] if job else job_id
        refs_set: list[str] = []
        for r in conn.execute(
            """
            SELECT vp.reference_audio_path, vp.engine_params
            FROM voice_profiles vp
            JOIN voice_assignments va ON va.voice_profile_id = vp.id
            WHERE va.job_id = ?
            """,
            (job_id,),
        ):
            if r["reference_audio_path"] and r["reference_audio_path"] not in refs_set:
                refs_set.append(r["reference_audio_path"])
            try:
                ep = json.loads(r["engine_params"] or "{}")
            except json.JSONDecodeError:
                ep = {}
            if isinstance(ep, dict) and isinstance(ep.get("reference_bank"), dict):
                for bpath in ep["reference_bank"].values():
                    if bpath and str(bpath) not in refs_set:
                        refs_set.append(str(bpath))
        refs = refs_set
    finally:
        conn.close()

    staging = dest_zip.parent / f"_export_{job_id}"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)

    _copy_tree(
        job_dir,
        staging / "job",
        ignore_names={"_m4b_build", "_mp3_build", "__pycache__", "exports"},
    )

    bundled_refs: list[dict[str, str]] = []
    voices_dir = staging / "voices"
    voices_dir.mkdir(exist_ok=True)
    for i, ref in enumerate(refs):
        if not ref:
            continue
        src = Path(ref)
        if not src.is_file():
            continue
        name = f"{i:02d}_{src.name}"
        shutil.copy2(src, voices_dir / name)
        bundled_refs.append(
            {"original": str(src).replace("\\", "/"), "bundled": f"voices/{name}"}
        )

    manifest = {
        "format": "smartnarrator.project",
        "version": 1,
        "job_id": job_id,
        "title": title,
        "exported_at": utc_now(),
        "voice_refs": bundled_refs,
    }
    (staging / MANIFEST_NAME).write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    dest_zip.parent.mkdir(parents=True, exist_ok=True)
    if dest_zip.exists():
        dest_zip.unlink()
    with zipfile.ZipFile(dest_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in staging.rglob("*"):
            if path.is_file():
                zf.write(path, path.relative_to(staging).as_posix())
    shutil.rmtree(staging, ignore_errors=True)
    return dest_zip


def import_project_zip(
    zip_path: Path,
    root: Path,
    *,
    preferred_job_id: str | None = None,
) -> dict[str, Any]:
    """Unpack a project zip under work/; returns new job_id and title."""
    if not zip_path.is_file():
        raise FileNotFoundError(f"import zip not found: {zip_path}")

    extract = root / f"_import_{new_id()}"
    if extract.exists():
        shutil.rmtree(extract)
    extract.mkdir(parents=True)
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(extract)
        manifest_path = extract / MANIFEST_NAME
        if not manifest_path.is_file():
            raise ValueError("not a SmartNarrator project package (missing manifest)")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        job_src = extract / "job"
        if not job_src.is_dir():
            raise ValueError("project package missing job/ directory")

        # Read archive job id from DB inside package
        pkg_db = job_src / "pipeline.db"
        if not pkg_db.is_file():
            raise ValueError("project package missing pipeline.db")
        pkg_conn = connect(pkg_db)
        try:
            migrate_db(pkg_conn)
            row = pkg_conn.execute(
                "SELECT id, title FROM pipeline_jobs LIMIT 1"
            ).fetchone()
            archive_id = row["id"] if row else (manifest.get("job_id") or new_id())
            title = (row["title"] if row else None) or manifest.get("title") or archive_id
        finally:
            pkg_conn.close()

        job_id = preferred_job_id or archive_id
        if (root / job_id).exists():
            job_id = new_id()

        dest = root / job_id
        shutil.copytree(job_src, dest)

        # If folder id differs from DB id, rewrite job_id foreign keys
        db_path = repos.job_db_path(root, job_id)
        conn = connect(db_path)
        try:
            migrate_db(conn)
            row = conn.execute("SELECT id, title FROM pipeline_jobs LIMIT 1").fetchone()
            db_id = row["id"] if row else archive_id
            if db_id != job_id:
                conn.execute("PRAGMA foreign_keys = OFF")
                for table in (
                    "chapters",
                    "chunks",
                    "audio_beats",
                    "characters",
                    "voice_assignments",
                    "events",
                    "llm_calls",
                ):
                    try:
                        conn.execute(
                            f"UPDATE {table} SET job_id = ? WHERE job_id = ?",
                            (job_id, db_id),
                        )
                    except Exception:
                        pass
                conn.execute(
                    "UPDATE pipeline_jobs SET id = ?, updated_at = ? WHERE id = ?",
                    (job_id, utc_now(), db_id),
                )
                conn.execute("PRAGMA foreign_keys = ON")
                title = row["title"] if row else title

            imported_voices = dest / "voices_import"
            bundled = extract / "voices"
            if bundled.is_dir():
                shutil.copytree(bundled, imported_voices, dirs_exist_ok=True)

            ref_map = {
                item["original"]: item["bundled"]
                for item in manifest.get("voice_refs") or []
                if item.get("original") and item.get("bundled")
            }
            for original, bundled_rel in ref_map.items():
                local = imported_voices / Path(bundled_rel).name
                if not local.is_file():
                    continue
                local_s = str(local.resolve()).replace("\\", "/")
                conn.execute(
                    """
                    UPDATE voice_profiles
                    SET reference_audio_path = ?
                    WHERE reference_audio_path = ?
                       OR replace(reference_audio_path, '\\', '/') = ?
                    """,
                    (local_s, original, original.replace("\\", "/")),
                )

            # Also remap any mood clips inside voice_profiles.engine_params.reference_bank
            norm_ref_map: dict[str, str] = {}
            for original, bundled_rel in ref_map.items():
                local = imported_voices / Path(bundled_rel).name
                if local.is_file():
                    norm_ref_map[original.replace("\\", "/")] = str(
                        local.resolve()
                    ).replace("\\", "/")
            if norm_ref_map:
                for vp_row in conn.execute(
                    "SELECT id, engine_params FROM voice_profiles"
                ).fetchall():
                    try:
                        ep = json.loads(vp_row["engine_params"] or "{}")
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(ep, dict) or not isinstance(
                        ep.get("reference_bank"), dict
                    ):
                        continue
                    changed = False
                    remapped_bank = dict(ep["reference_bank"])
                    for mood, bpath in list(remapped_bank.items()):
                        key_norm = str(bpath or "").replace("\\", "/")
                        if key_norm in norm_ref_map:
                            remapped_bank[mood] = norm_ref_map[key_norm]
                            changed = True
                    if changed:
                        ep["reference_bank"] = remapped_bank
                        conn.execute(
                            "UPDATE voice_profiles SET engine_params = ? WHERE id = ?",
                            (json.dumps(ep, ensure_ascii=False), vp_row["id"]),
                        )

            # Point audio_renders at local cache files when present
            for r in conn.execute("SELECT id, wav_path FROM audio_renders").fetchall():
                p = (r["wav_path"] or "").replace("\\", "/")
                if "/audio/cache/" not in p:
                    continue
                name = Path(p).name
                new_p = dest / "audio" / "cache" / name
                if new_p.is_file():
                    conn.execute(
                        "UPDATE audio_renders SET wav_path = ? WHERE id = ?",
                        (str(new_p.resolve()), r["id"]),
                    )
            conn.commit()
        finally:
            conn.close()

        return {
            "job_id": job_id,
            "title": title,
            "previous_job_id": manifest.get("job_id"),
        }
    finally:
        shutil.rmtree(extract, ignore_errors=True)


def export_voices_package(
    job_id: str,
    root: Path,
    cast: list[dict[str, Any]],
    dest_zip: Path,
) -> Path:
    """Zip cast voice settings + reference WAVs."""
    staging = dest_zip.parent / f"_voices_{job_id}"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    voices_dir = staging / "refs"
    voices_dir.mkdir()
    entries: list[dict[str, Any]] = []
    for c in cast:
        ref = c.get("reference_audio_path")
        bundled = None
        if ref and Path(ref).is_file():
            name = f"{c['entity_key']}_{Path(ref).name}"
            shutil.copy2(ref, voices_dir / name)
            bundled = f"refs/{name}"

        raw_params = dict(c.get("engine_params") or {})
        raw_bank = c.get("explicit_reference_bank") or raw_params.get("reference_bank") or {}
        bundled_bank: dict[str, str] = {}
        clean_bank: dict[str, str] = {}
        if isinstance(raw_bank, dict):
            for mood, mpath in raw_bank.items():
                if not mpath:
                    continue
                clean_bank[str(mood)] = str(mpath)
                mp = Path(str(mpath))
                if mp.is_file():
                    bname = f"{c['entity_key']}__{mood}__{mp.name}"
                    shutil.copy2(mp, voices_dir / bname)
                    bundled_bank[str(mood)] = f"refs/{bname}"

        entry: dict[str, Any] = {
            "entity_key": c["entity_key"],
            "canonical_name": c.get("canonical_name"),
            "profile_name": c.get("voice_name"),
            "speed": c.get("speed"),
            "pitch": c.get("pitch"),
            "emotion_baseline": c.get("emotion_baseline"),
            "engine_params": raw_params,
            "reference_audio_path": ref,
            "bundled_ref": bundled,
        }
        if clean_bank:
            entry["reference_bank"] = clean_bank
        if bundled_bank:
            entry["bundled_bank"] = bundled_bank
        entries.append(entry)
    payload = {
        "format": "smartnarrator.voices",
        "version": 1,
        "job_id": job_id,
        "exported_at": utc_now(),
        "characters": entries,
    }
    (staging / VOICE_PKG_NAME).write_text(
        json.dumps(payload, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    dest_zip.parent.mkdir(parents=True, exist_ok=True)
    if dest_zip.exists():
        dest_zip.unlink()
    with zipfile.ZipFile(dest_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in staging.rglob("*"):
            if path.is_file():
                zf.write(path, path.relative_to(staging).as_posix())
    shutil.rmtree(staging, ignore_errors=True)
    return dest_zip


def load_voices_package(zip_path: Path) -> dict[str, Any]:
    """Read a voices zip; returns parsed JSON plus extract dir for refs (caller cleans)."""
    extract = zip_path.parent / f"_voices_in_{new_id()}"
    extract.mkdir(parents=True)
    with zipfile.ZipFile(zip_path, "r") as zf:
        zf.extractall(extract)
    meta = extract / VOICE_PKG_NAME
    if not meta.is_file():
        shutil.rmtree(extract, ignore_errors=True)
        raise ValueError("not a SmartNarrator voices package")
    data = json.loads(meta.read_text(encoding="utf-8"))
    data["_extract_dir"] = str(extract)
    return data
