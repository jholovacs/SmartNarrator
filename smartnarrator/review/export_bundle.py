"""Export editable review manifests for a job."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

import yaml

from smartnarrator.db.connection import connect
from smartnarrator.db import repos
from smartnarrator.log import utc_now


def _dump_yaml(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )


def export_review_bundle(
    job_id: str,
    *,
    work_dir: Path | str | None = None,
    config_path: Path | str | None = None,
) -> dict[str, Any]:
    from smartnarrator.ops import resolve_work_dir

    root = resolve_work_dir(config_path=config_path, work_dir=work_dir)
    db_path = repos.job_db_path(root, job_id)
    if not db_path.is_file():
        raise FileNotFoundError(f"job not found: {job_id}")

    review_dir = root / job_id / "review"
    chapters_dir = review_dir / "chapters"
    review_dir.mkdir(parents=True, exist_ok=True)
    chapters_dir.mkdir(parents=True, exist_ok=True)

    conn = connect(db_path)
    try:
        job = repos.get_job(conn, job_id)
        if job is None:
            raise FileNotFoundError(f"job not found: {job_id}")

        characters = _export_characters(conn, job_id)
        relationships = _export_relationships(conn, job_id)
        voice_profiles, voice_assignments = _export_voices(conn, job_id)
        pronunciation = _export_pronunciation(conn, job_id)
        chapter_files = _export_chapters(conn, job_id, chapters_dir)

        versions = {
            "characters": _row_versions(conn, "characters", job_id),
            "relationships": _row_versions(conn, "relationships", job_id),
            "audio_beats": _beat_versions(conn, job_id),
            "voice_assignments": _row_versions(conn, "voice_assignments", job_id),
            "pronunciation_rules": _pron_versions(conn, job_id),
        }
        manifest = {
            "job_id": job_id,
            "title": job["title"],
            "exported_at": utc_now(),
            "format_version": 1,
            "row_versions": versions,
            "files": {
                "characters": "characters.yaml",
                "relationships": "relationships.yaml",
                "voice_profiles": "voice_profiles.yaml",
                "voice_assignments": "voice_assignments.yaml",
                "pronunciation": "pronunciation.yaml",
                "chapters": chapter_files,
            },
        }

        _dump_yaml(review_dir / "characters.yaml", characters)
        _dump_yaml(review_dir / "relationships.yaml", relationships)
        _dump_yaml(review_dir / "voice_profiles.yaml", voice_profiles)
        _dump_yaml(review_dir / "voice_assignments.yaml", voice_assignments)
        _dump_yaml(review_dir / "pronunciation.yaml", pronunciation)
        (review_dir / "manifest.json").write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    finally:
        conn.close()

    return {
        "job_id": job_id,
        "review_dir": str(review_dir.resolve()),
        "manifest": str((review_dir / "manifest.json").resolve()),
        "chapter_files": chapter_files,
    }


def _fingerprint(*parts: Any) -> str:
    payload = json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _row_versions(conn: sqlite3.Connection, table: str, job_id: str) -> dict[str, str]:
    if table == "characters":
        rows = conn.execute(
            """
            SELECT id, entity_key, canonical_name, gender, age_bracket, accent,
                   vocal_traits, speaks_audible_dialogue, voices_chapter_narration,
                   is_narrator, notes, merged_into_id, is_user_locked
            FROM characters WHERE job_id = ?
            """,
            (job_id,),
        ).fetchall()
        return {
            r["id"]: _fingerprint(
                r["entity_key"],
                r["canonical_name"],
                r["gender"],
                r["age_bracket"],
                r["accent"],
                r["vocal_traits"],
                r["speaks_audible_dialogue"],
                r["voices_chapter_narration"],
                r["is_narrator"],
                r["notes"],
                r["merged_into_id"],
                r["is_user_locked"],
            )
            for r in rows
        }
    if table == "relationships":
        rows = conn.execute(
            """
            SELECT id, from_character_id, to_character_id, relation, evidence, is_user_locked
            FROM relationships WHERE job_id = ?
            """,
            (job_id,),
        ).fetchall()
        return {
            r["id"]: _fingerprint(
                r["from_character_id"],
                r["to_character_id"],
                r["relation"],
                r["evidence"],
                r["is_user_locked"],
            )
            for r in rows
        }
    if table == "voice_assignments":
        rows = conn.execute(
            """
            SELECT id, character_id, voice_profile_id, speed_override, pitch_override,
                   is_user_locked
            FROM voice_assignments WHERE job_id = ?
            """,
            (job_id,),
        ).fetchall()
        return {
            r["id"]: _fingerprint(
                r["character_id"],
                r["voice_profile_id"],
                r["speed_override"],
                r["pitch_override"],
                r["is_user_locked"],
            )
            for r in rows
        }
    rows = conn.execute(
        f"SELECT id, is_user_locked FROM {table} WHERE job_id = ?",
        (job_id,),
    ).fetchall()
    return {r["id"]: _fingerprint(r["is_user_locked"]) for r in rows}


def _beat_versions(conn: sqlite3.Connection, job_id: str) -> dict[str, str]:
    rows = conn.execute(
        """
        SELECT id, beat_type, speaker_id, speaker_label, start_offset, end_offset,
               raw_text, tts_ready_text, tenor_mood_tone, delivery_notes,
               pause_after_ms, status, is_user_locked
        FROM audio_beats WHERE job_id = ?
        """,
        (job_id,),
    ).fetchall()
    return {
        r["id"]: _fingerprint(
            r["beat_type"],
            r["speaker_id"],
            r["speaker_label"],
            r["start_offset"],
            r["end_offset"],
            r["raw_text"],
            r["tts_ready_text"],
            r["tenor_mood_tone"],
            r["delivery_notes"],
            r["pause_after_ms"],
            r["status"],
            r["is_user_locked"],
        )
        for r in rows
    }


def _pron_versions(conn: sqlite3.Connection, job_id: str) -> dict[str, str]:
    rows = conn.execute(
        """
        SELECT id, job_id, grapheme, spoken_form, ipa, scope, context_note, is_user_locked
        FROM pronunciation_rules
        WHERE job_id = ? OR job_id IS NULL
        """,
        (job_id,),
    ).fetchall()
    return {
        r["id"]: _fingerprint(
            r["job_id"],
            r["grapheme"],
            r["spoken_form"],
            r["ipa"],
            r["scope"],
            r["context_note"],
            r["is_user_locked"],
        )
        for r in rows
    }


def _export_characters(conn: sqlite3.Connection, job_id: str) -> dict[str, Any]:
    rows = conn.execute(
        """
        SELECT * FROM characters
        WHERE job_id = ? AND merged_into_id IS NULL
        ORDER BY entity_key
        """,
        (job_id,),
    ).fetchall()
    characters = []
    for r in rows:
        aliases = [
            {
                "id": a["id"],
                "alias": a["alias"],
                "kind": a["kind"],
                "is_user_locked": bool(a["is_user_locked"]),
            }
            for a in conn.execute(
                """
                SELECT * FROM character_aliases
                WHERE character_id = ?
                ORDER BY alias
                """,
                (r["id"],),
            )
        ]
        vocal = []
        try:
            vocal = json.loads(r["vocal_traits"] or "[]")
        except json.JSONDecodeError:
            vocal = []
        characters.append(
            {
                "id": r["id"],
                "entity_key": r["entity_key"],
                "canonical_name": r["canonical_name"],
                "gender": r["gender"],
                "age_bracket": r["age_bracket"],
                "accent": r["accent"],
                "vocal_traits": vocal,
                "speaks_audible_dialogue": bool(r["speaks_audible_dialogue"]),
                "voices_chapter_narration": bool(r["voices_chapter_narration"]),
                "is_narrator": bool(r["is_narrator"]),
                "notes": r["notes"],
                "is_user_locked": bool(r["is_user_locked"]),
                "aliases": aliases,
            }
        )
    return {
        "characters": characters,
        "operations": [],  # merge/split ops go here on import
    }


def _export_relationships(conn: sqlite3.Connection, job_id: str) -> dict[str, Any]:
    rows = conn.execute(
        """
        SELECT r.*, fc.entity_key AS from_key, tc.entity_key AS to_key
        FROM relationships r
        JOIN characters fc ON fc.id = r.from_character_id
        JOIN characters tc ON tc.id = r.to_character_id
        WHERE r.job_id = ?
        ORDER BY from_key, to_key, relation
        """,
        (job_id,),
    ).fetchall()
    return {
        "relationships": [
            {
                "id": r["id"],
                "from_key": r["from_key"],
                "to_key": r["to_key"],
                "relation": r["relation"],
                "evidence": r["evidence"],
                "is_user_locked": bool(r["is_user_locked"]),
            }
            for r in rows
        ]
    }


def _export_voices(
    conn: sqlite3.Connection, job_id: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    profiles = [
        {
            "id": r["id"],
            "name": r["name"],
            "engine": r["engine"],
            "reference_audio_path": r["reference_audio_path"],
            "speed": r["speed"],
            "pitch": r["pitch"],
            "emotion_baseline": r["emotion_baseline"],
            "engine_params": json.loads(r["engine_params"] or "{}"),
            "version": r["version"],
            "is_user_locked": bool(r["is_user_locked"]),
        }
        for r in conn.execute("SELECT * FROM voice_profiles ORDER BY name")
    ]
    assignments = []
    for r in conn.execute(
        """
        SELECT va.*, c.entity_key
        FROM voice_assignments va
        JOIN characters c ON c.id = va.character_id
        WHERE va.job_id = ?
        ORDER BY c.entity_key
        """,
        (job_id,),
    ):
        assignments.append(
            {
                "id": r["id"],
                "entity_key": r["entity_key"],
                "voice_profile_id": r["voice_profile_id"],
                "speed_override": r["speed_override"],
                "pitch_override": r["pitch_override"],
                "is_user_locked": bool(r["is_user_locked"]),
            }
        )
    return {"voice_profiles": profiles}, {"voice_assignments": assignments}


def _export_pronunciation(conn: sqlite3.Connection, job_id: str) -> dict[str, Any]:
    rows = conn.execute(
        """
        SELECT * FROM pronunciation_rules
        WHERE job_id = ? OR job_id IS NULL
        ORDER BY grapheme
        """,
        (job_id,),
    ).fetchall()
    return {
        "pronunciation_rules": [
            {
                "id": r["id"],
                "job_scoped": r["job_id"] is not None,
                "grapheme": r["grapheme"],
                "spoken_form": r["spoken_form"],
                "ipa": r["ipa"],
                "scope": r["scope"],
                "context_note": r["context_note"],
                "is_user_locked": bool(r["is_user_locked"]),
            }
            for r in rows
        ]
    }


def _export_chapters(
    conn: sqlite3.Connection, job_id: str, chapters_dir: Path
) -> list[str]:
    chapters = repos.list_chapters(conn, job_id)
    files: list[str] = []
    for ch in chapters:
        beats = [
            {
                "id": b["id"],
                "chunk_id": b["chunk_id"],
                "beat_order": b["beat_order"],
                "beat_type": b["beat_type"],
                "speaker_id": b["speaker_id"],
                "speaker_label": b["speaker_label"],
                "start_offset": b["start_offset"],
                "end_offset": b["end_offset"],
                "raw_text": b["raw_text"],
                "tts_ready_text": b["tts_ready_text"],
                "tenor_mood_tone": b["tenor_mood_tone"],
                "delivery_notes": json.loads(b["delivery_notes"] or "{}"),
                "pause_after_ms": b["pause_after_ms"],
                "status": b["status"],
                "is_user_locked": bool(b["is_user_locked"]),
            }
            for b in conn.execute(
                """
                SELECT * FROM audio_beats
                WHERE chapter_id = ?
                ORDER BY start_offset, beat_order
                """,
                (ch["id"],),
            )
        ]
        payload = {
            "chapter_index": ch["chapter_index"],
            "title": ch["title"],
            "kind": ch["kind"],
            "pov": ch["pov"],
            "narrator_character_id": ch["narrator_character_id"],
            "is_user_locked": bool(ch["is_user_locked"]),
            "beats": beats,
        }
        name = f"{ch['chapter_index']:04d}.yaml"
        _dump_yaml(chapters_dir / name, payload)
        files.append(f"chapters/{name}")
    return files
