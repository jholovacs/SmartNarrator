"""Import edited review manifests back into SQLite (transactional, lock-aware)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import yaml

from smartnarrator.analysis.registry import normalize_alias
from smartnarrator.db.connection import connect
from smartnarrator.db import repos
from smartnarrator.ids import new_id
from smartnarrator.log import EventLogger, utc_now
from smartnarrator.pipeline.machine import BeatStatus, ChunkStatus, transition
from smartnarrator.review.export_bundle import (
    _beat_versions,
    _pron_versions,
    _row_versions,
)


class StaleManifestError(ValueError):
    """Raised when the on-disk review bundle no longer matches DB row versions."""


class ReviewImportError(ValueError):
    """Raised for invalid review edits."""


def _load_yaml(path: Path) -> Any:
    if not path.is_file():
        raise FileNotFoundError(f"missing review file: {path}")
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def import_review_bundle(
    job_id: str,
    *,
    work_dir: Path | str | None = None,
    config_path: Path | str | None = None,
    review_dir: Path | str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    from smartnarrator.ops import resolve_work_dir

    root = resolve_work_dir(config_path=config_path, work_dir=work_dir)
    db_path = repos.job_db_path(root, job_id)
    if not db_path.is_file():
        raise FileNotFoundError(f"job not found: {job_id}")

    bundle = Path(review_dir) if review_dir else root / job_id / "review"
    manifest_path = bundle / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"manifest not found: {manifest_path}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("job_id") != job_id:
        raise ReviewImportError(
            f"manifest job_id {manifest.get('job_id')!r} != {job_id!r}"
        )

    conn = connect(db_path)
    logger = EventLogger(conn, job_id, root / job_id / "events.jsonl")
    stats: dict[str, Any] = {
        "job_id": job_id,
        "characters_updated": 0,
        "aliases_updated": 0,
        "relationships_updated": 0,
        "beats_updated": 0,
        "voice_profiles_upserted": 0,
        "voice_assignments_upserted": 0,
        "pronunciation_upserted": 0,
        "merges": 0,
        "splits": 0,
        "force": force,
    }

    try:
        conn.execute("BEGIN")
        if not force:
            _assert_fresh(conn, job_id, manifest.get("row_versions") or {})

        files = manifest.get("files") or {}
        chars_path = bundle / (files.get("characters") or "characters.yaml")
        rels_path = bundle / (files.get("relationships") or "relationships.yaml")
        voices_path = bundle / (files.get("voice_profiles") or "voice_profiles.yaml")
        assigns_path = bundle / (files.get("voice_assignments") or "voice_assignments.yaml")
        pron_path = bundle / (files.get("pronunciation") or "pronunciation.yaml")

        chars_doc = _load_yaml(chars_path)
        key_to_id = _char_key_map(conn, job_id)

        # Operations first (merge/split) so subsequent edits see final keys.
        for op in chars_doc.get("operations") or []:
            kind = (op.get("op") or "").casefold()
            if kind == "merge":
                _op_merge(conn, logger, job_id, op, key_to_id, stats)
            elif kind == "split":
                _op_split(conn, logger, job_id, op, key_to_id, stats)
            else:
                raise ReviewImportError(f"unknown operation: {op.get('op')!r}")
            key_to_id = _char_key_map(conn, job_id)

        stats["characters_updated"] += _import_characters(
            conn, logger, job_id, chars_doc.get("characters") or [], key_to_id
        )
        key_to_id = _char_key_map(conn, job_id)

        stats["relationships_updated"] += _import_relationships(
            conn, job_id, _load_yaml(rels_path).get("relationships") or [], key_to_id
        )
        stats["voice_profiles_upserted"] += _import_voice_profiles(
            conn, _load_yaml(voices_path).get("voice_profiles") or []
        )
        stats["voice_assignments_upserted"] += _import_voice_assignments(
            conn, job_id, _load_yaml(assigns_path).get("voice_assignments") or [], key_to_id
        )
        stats["pronunciation_upserted"] += _import_pronunciation(
            conn, job_id, _load_yaml(pron_path).get("pronunciation_rules") or []
        )

        chapter_files = files.get("chapters") or []
        for rel in chapter_files:
            path = bundle / rel
            doc = _load_yaml(path)
            stats["beats_updated"] += _import_chapter_beats(
                conn, logger, job_id, doc, key_to_id
            )

        conn.execute(
            "UPDATE pipeline_jobs SET updated_at = ? WHERE id = ?",
            (utc_now(), job_id),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()

    return stats


def _assert_fresh(
    conn: sqlite3.Connection, job_id: str, expected: dict[str, Any]
) -> None:
    current = {
        "characters": _row_versions(conn, "characters", job_id),
        "relationships": _row_versions(conn, "relationships", job_id),
        "audio_beats": _beat_versions(conn, job_id),
        "voice_assignments": _row_versions(conn, "voice_assignments", job_id),
        "pronunciation_rules": _pron_versions(conn, job_id),
    }
    for table, exp_map in expected.items():
        if table not in current:
            continue
        cur_map = current[table]
        if set(exp_map.keys()) != set(cur_map.keys()):
            raise StaleManifestError(
                f"stale manifest: {table} row set changed since export "
                f"(re-export or pass force=true)"
            )
        for row_id, ver in exp_map.items():
            if cur_map.get(row_id) != ver:
                raise StaleManifestError(
                    f"stale manifest: {table}/{row_id} changed since export "
                    f"(re-export or pass force=true)"
                )


def _char_key_map(conn: sqlite3.Connection, job_id: str) -> dict[str, str]:
    return {
        r["entity_key"]: r["id"]
        for r in conn.execute(
            """
            SELECT entity_key, id FROM characters
            WHERE job_id = ? AND merged_into_id IS NULL
            """,
            (job_id,),
        )
    }


def _resolve_character_id(conn: sqlite3.Connection, character_id: str | None) -> str | None:
    """Follow merged_into_id chains to the surviving character row."""
    seen: set[str] = set()
    current = character_id
    while current and current not in seen:
        seen.add(current)
        row = conn.execute(
            "SELECT id, merged_into_id FROM characters WHERE id = ?",
            (current,),
        ).fetchone()
        if row is None:
            return None
        if not row["merged_into_id"]:
            return row["id"]
        current = row["merged_into_id"]
    return current


def _op_merge(
    conn: sqlite3.Connection,
    logger: EventLogger,
    job_id: str,
    op: dict[str, Any],
    key_to_id: dict[str, str],
    stats: dict[str, Any],
) -> None:
    from_key = op.get("from_key")
    into_key = op.get("into_key")
    force = bool(op.get("force"))
    if not from_key or not into_key:
        raise ReviewImportError("merge requires from_key and into_key")
    if from_key == into_key:
        raise ReviewImportError("merge from_key and into_key must differ")
    if from_key == "narrator" or into_key == "narrator":
        raise ReviewImportError("cannot merge narrator")
    from_id = key_to_id.get(from_key)
    into_id = key_to_id.get(into_key)
    if not from_id or not into_id:
        raise ReviewImportError(f"merge keys not found: {from_key!r} -> {into_key!r}")

    aliases = list(
        conn.execute(
            "SELECT * FROM character_aliases WHERE character_id = ?",
            (from_id,),
        )
    )
    for a in aliases:
        if a["is_user_locked"] and not force:
            raise ReviewImportError(
                f"locked alias {a['alias']!r} on {from_key}; set force: true to move"
            )
        # Unique (job_id, alias_normalized): drop if into already has same norm.
        clash = conn.execute(
            """
            SELECT id FROM character_aliases
            WHERE job_id = ? AND alias_normalized = ? AND character_id = ?
            """,
            (job_id, a["alias_normalized"], into_id),
        ).fetchone()
        if clash:
            conn.execute("DELETE FROM character_aliases WHERE id = ?", (a["id"],))
        else:
            conn.execute(
                """
                UPDATE character_aliases
                SET character_id = ?, is_user_locked = 1
                WHERE id = ?
                """,
                (into_id, a["id"]),
            )

    conn.execute(
        "UPDATE audio_beats SET speaker_id = ? WHERE speaker_id = ?",
        (into_id, from_id),
    )
    conn.execute(
        """
        UPDATE chapters SET narrator_character_id = ?
        WHERE narrator_character_id = ?
        """,
        (into_id, from_id),
    )
    # Drop relationships that would violate unique after repoint.
    for rel in conn.execute(
        "SELECT * FROM relationships WHERE from_character_id = ? OR to_character_id = ?",
        (from_id, from_id),
    ):
        new_from = into_id if rel["from_character_id"] == from_id else rel["from_character_id"]
        new_to = into_id if rel["to_character_id"] == from_id else rel["to_character_id"]
        if new_from == new_to:
            conn.execute("DELETE FROM relationships WHERE id = ?", (rel["id"],))
            continue
        clash = conn.execute(
            """
            SELECT id FROM relationships
            WHERE job_id = ? AND from_character_id = ? AND to_character_id = ?
              AND relation = ?
            """,
            (job_id, new_from, new_to, rel["relation"]),
        ).fetchone()
        if clash:
            conn.execute("DELETE FROM relationships WHERE id = ?", (rel["id"],))
        else:
            conn.execute(
                """
                UPDATE relationships
                SET from_character_id = ?, to_character_id = ?, is_user_locked = 1
                WHERE id = ?
                """,
                (new_from, new_to, rel["id"]),
            )

    conn.execute(
        "DELETE FROM voice_assignments WHERE character_id = ?",
        (from_id,),
    )
    conn.execute(
        """
        UPDATE characters
        SET merged_into_id = ?, is_user_locked = 1
        WHERE id = ?
        """,
        (into_id, from_id),
    )
    conn.execute(
        "UPDATE characters SET is_user_locked = 1 WHERE id = ?",
        (into_id,),
    )
    logger.emit(
        entity_type="character",
        entity_id=from_id,
        to_status="merged",
        detail={"event": "merge", "into_id": into_id, "from_key": from_key, "into_key": into_key},
    )
    stats["merges"] += 1


def _op_split(
    conn: sqlite3.Connection,
    logger: EventLogger,
    job_id: str,
    op: dict[str, Any],
    key_to_id: dict[str, str],
    stats: dict[str, Any],
) -> None:
    from_key = op.get("from_key")
    new_key = op.get("new_key")
    new_name = op.get("new_name") or new_key
    alias_ids = list(op.get("alias_ids") or [])
    if not from_key or not new_key:
        raise ReviewImportError("split requires from_key and new_key")
    if new_key in key_to_id:
        raise ReviewImportError(f"new_key already exists: {new_key}")
    from_id = key_to_id.get(from_key)
    if not from_id:
        raise ReviewImportError(f"split from_key not found: {from_key}")

    src = conn.execute("SELECT * FROM characters WHERE id = ?", (from_id,)).fetchone()
    assert src is not None
    new_char_id = new_id()
    conn.execute(
        """
        INSERT INTO characters (
            id, job_id, entity_key, canonical_name, gender, age_bracket, accent,
            vocal_traits, speaks_audible_dialogue, voices_chapter_narration,
            is_narrator, notes, merged_into_id, is_user_locked
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, NULL, 1)
        """,
        (
            new_char_id,
            job_id,
            new_key,
            new_name,
            src["gender"],
            src["age_bracket"],
            src["accent"],
            src["vocal_traits"],
            src["speaks_audible_dialogue"],
            src["voices_chapter_narration"],
            op.get("notes") or f"split from {from_key}",
        ),
    )
    for aid in alias_ids:
        row = conn.execute(
            "SELECT * FROM character_aliases WHERE id = ? AND character_id = ?",
            (aid, from_id),
        ).fetchone()
        if row is None:
            raise ReviewImportError(f"alias {aid} not on {from_key}")
        if row["is_user_locked"] and not op.get("force"):
            raise ReviewImportError(
                f"locked alias {row['alias']!r}; set force: true to move on split"
            )
        conn.execute(
            """
            UPDATE character_aliases
            SET character_id = ?, is_user_locked = 1
            WHERE id = ?
            """,
            (new_char_id, aid),
        )
    conn.execute(
        "UPDATE characters SET is_user_locked = 1 WHERE id = ?",
        (from_id,),
    )
    logger.emit(
        entity_type="character",
        entity_id=new_char_id,
        to_status="split",
        detail={"event": "split", "from_id": from_id, "from_key": from_key, "new_key": new_key},
    )
    stats["splits"] += 1


def _import_characters(
    conn: sqlite3.Connection,
    logger: EventLogger,
    job_id: str,
    characters: list[dict[str, Any]],
    key_to_id: dict[str, str],
) -> int:
    updated = 0
    for c in characters:
        entity_key = c.get("entity_key")
        if not entity_key:
            continue
        char_id = c.get("id") or key_to_id.get(entity_key)
        if not char_id:
            # Allow creating a new locked character from review.
            char_id = new_id()
            conn.execute(
                """
                INSERT INTO characters (
                    id, job_id, entity_key, canonical_name, gender, age_bracket, accent,
                    vocal_traits, speaks_audible_dialogue, voices_chapter_narration,
                    is_narrator, notes, merged_into_id, is_user_locked
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 1)
                """,
                (
                    char_id,
                    job_id,
                    entity_key,
                    c.get("canonical_name") or entity_key,
                    c.get("gender") or "unknown",
                    c.get("age_bracket") or "unknown",
                    c.get("accent"),
                    json.dumps(c.get("vocal_traits") or [], ensure_ascii=False),
                    1 if c.get("speaks_audible_dialogue") else 0,
                    1 if c.get("voices_chapter_narration") else 0,
                    1 if c.get("is_narrator") else 0,
                    c.get("notes"),
                ),
            )
            key_to_id[entity_key] = char_id
            updated += 1
        else:
            row = conn.execute(
                "SELECT * FROM characters WHERE id = ?", (char_id,)
            ).fetchone()
            if row is None or row["merged_into_id"]:
                continue
            vocal = c.get("vocal_traits")
            if not isinstance(vocal, list):
                vocal = json.loads(row["vocal_traits"] or "[]")
            conn.execute(
                """
                UPDATE characters SET
                    canonical_name = ?,
                    gender = ?,
                    age_bracket = ?,
                    accent = ?,
                    vocal_traits = ?,
                    speaks_audible_dialogue = ?,
                    voices_chapter_narration = ?,
                    is_narrator = ?,
                    notes = ?,
                    is_user_locked = 1
                WHERE id = ?
                """,
                (
                    c.get("canonical_name") or row["canonical_name"],
                    c.get("gender") or row["gender"],
                    c.get("age_bracket") or row["age_bracket"],
                    c.get("accent") if "accent" in c else row["accent"],
                    json.dumps(vocal, ensure_ascii=False),
                    1 if c.get("speaks_audible_dialogue", row["speaks_audible_dialogue"]) else 0,
                    1
                    if c.get("voices_chapter_narration", row["voices_chapter_narration"])
                    else 0,
                    1 if c.get("is_narrator", row["is_narrator"]) else 0,
                    c.get("notes") if "notes" in c else row["notes"],
                    char_id,
                ),
            )
            updated += 1

        for alias in c.get("aliases") or []:
            if isinstance(alias, str):
                alias = {"alias": alias, "kind": "name"}
            text = alias.get("alias")
            if not text:
                continue
            norm = normalize_alias(text)
            if not norm:
                continue
            existing = conn.execute(
                """
                SELECT id, character_id FROM character_aliases
                WHERE job_id = ? AND alias_normalized = ?
                """,
                (job_id, norm),
            ).fetchone()
            if existing:
                if existing["character_id"] != char_id:
                    logger.emit(
                        entity_type="alias",
                        entity_id=existing["id"],
                        to_status="alias_conflict",
                        detail={
                            "event": "alias_conflict_on_import",
                            "alias": text,
                            "existing_character_id": existing["character_id"],
                            "incoming_character_id": char_id,
                        },
                    )
                    continue
                conn.execute(
                    """
                    UPDATE character_aliases
                    SET alias = ?, kind = ?, is_user_locked = 1
                    WHERE id = ?
                    """,
                    (text, alias.get("kind") or "name", existing["id"]),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO character_aliases (
                        id, job_id, character_id, alias, alias_normalized, kind, is_user_locked
                    ) VALUES (?, ?, ?, ?, ?, ?, 1)
                    """,
                    (
                        alias.get("id") or new_id(),
                        job_id,
                        char_id,
                        text,
                        norm,
                        alias.get("kind") or "name",
                    ),
                )
    return updated


def _import_relationships(
    conn: sqlite3.Connection,
    job_id: str,
    relationships: list[dict[str, Any]],
    key_to_id: dict[str, str],
) -> int:
    updated = 0
    for rel in relationships:
        from_id = key_to_id.get(rel.get("from_key") or "")
        to_id = key_to_id.get(rel.get("to_key") or "")
        relation = rel.get("relation")
        if not from_id or not to_id or not relation:
            continue
        rid = rel.get("id")
        existing = None
        if rid:
            existing = conn.execute(
                "SELECT id FROM relationships WHERE id = ?", (rid,)
            ).fetchone()
        if not existing:
            existing = conn.execute(
                """
                SELECT id FROM relationships
                WHERE job_id = ? AND from_character_id = ? AND to_character_id = ?
                  AND relation = ?
                """,
                (job_id, from_id, to_id, relation),
            ).fetchone()
        if existing:
            conn.execute(
                """
                UPDATE relationships
                SET evidence = ?, is_user_locked = 1
                WHERE id = ?
                """,
                (rel.get("evidence") or "", existing["id"]),
            )
        else:
            conn.execute(
                """
                INSERT INTO relationships (
                    id, job_id, from_character_id, to_character_id, relation, evidence, is_user_locked
                ) VALUES (?, ?, ?, ?, ?, ?, 1)
                """,
                (rid or new_id(), job_id, from_id, to_id, relation, rel.get("evidence") or ""),
            )
        updated += 1
    return updated


def _import_voice_profiles(conn: sqlite3.Connection, profiles: list[dict[str, Any]]) -> int:
    n = 0
    for p in profiles:
        pid = p.get("id") or new_id()
        existing = conn.execute(
            "SELECT id FROM voice_profiles WHERE id = ?", (pid,)
        ).fetchone()
        params = p.get("engine_params") or {}
        if not isinstance(params, str):
            params = json.dumps(params, ensure_ascii=False, sort_keys=True)
        if existing:
            conn.execute(
                """
                UPDATE voice_profiles SET
                    name = ?, engine = ?, reference_audio_path = ?,
                    speed = ?, pitch = ?, emotion_baseline = ?,
                    engine_params = ?, version = ?, is_user_locked = 1
                WHERE id = ?
                """,
                (
                    p.get("name") or "unnamed",
                    p.get("engine") or "stub",
                    p.get("reference_audio_path"),
                    float(p.get("speed") if p.get("speed") is not None else 1.0),
                    float(p.get("pitch") if p.get("pitch") is not None else 0.0),
                    p.get("emotion_baseline"),
                    params,
                    int(p.get("version") or 1),
                    pid,
                ),
            )
        else:
            conn.execute(
                """
                INSERT INTO voice_profiles (
                    id, name, engine, reference_audio_path, speed, pitch,
                    emotion_baseline, engine_params, version, is_user_locked
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                """,
                (
                    pid,
                    p.get("name") or "unnamed",
                    p.get("engine") or "stub",
                    p.get("reference_audio_path"),
                    float(p.get("speed") if p.get("speed") is not None else 1.0),
                    float(p.get("pitch") if p.get("pitch") is not None else 0.0),
                    p.get("emotion_baseline"),
                    params,
                    int(p.get("version") or 1),
                ),
            )
        n += 1
    return n


def _import_voice_assignments(
    conn: sqlite3.Connection,
    job_id: str,
    assignments: list[dict[str, Any]],
    key_to_id: dict[str, str],
) -> int:
    n = 0
    for a in assignments:
        char_id = key_to_id.get(a.get("entity_key") or "")
        profile_id = a.get("voice_profile_id")
        if not char_id or not profile_id:
            continue
        existing = conn.execute(
            """
            SELECT id FROM voice_assignments
            WHERE job_id = ? AND character_id = ?
            """,
            (job_id, char_id),
        ).fetchone()
        if existing:
            conn.execute(
                """
                UPDATE voice_assignments SET
                    voice_profile_id = ?, speed_override = ?, pitch_override = ?,
                    is_user_locked = 1
                WHERE id = ?
                """,
                (
                    profile_id,
                    a.get("speed_override"),
                    a.get("pitch_override"),
                    existing["id"],
                ),
            )
        else:
            conn.execute(
                """
                INSERT INTO voice_assignments (
                    id, job_id, character_id, voice_profile_id,
                    speed_override, pitch_override, is_user_locked
                ) VALUES (?, ?, ?, ?, ?, ?, 1)
                """,
                (
                    a.get("id") or new_id(),
                    job_id,
                    char_id,
                    profile_id,
                    a.get("speed_override"),
                    a.get("pitch_override"),
                ),
            )
        n += 1
    return n


def _import_pronunciation(
    conn: sqlite3.Connection,
    job_id: str,
    rules: list[dict[str, Any]],
) -> int:
    n = 0
    for r in rules:
        grapheme = r.get("grapheme")
        spoken = r.get("spoken_form")
        if not grapheme or not spoken:
            continue
        norm = normalize_alias(grapheme) or grapheme.casefold()
        scope = r.get("scope") or "any"
        job_scoped = bool(r.get("job_scoped", True))
        scoped_job = job_id if job_scoped else None
        existing = None
        if r.get("id"):
            existing = conn.execute(
                "SELECT id FROM pronunciation_rules WHERE id = ?", (r["id"],)
            ).fetchone()
        if not existing:
            existing = conn.execute(
                """
                SELECT id FROM pronunciation_rules
                WHERE IFNULL(job_id, '') = IFNULL(?, '')
                  AND grapheme_normalized = ? AND scope = ?
                """,
                (scoped_job, norm, scope),
            ).fetchone()
        if existing:
            conn.execute(
                """
                UPDATE pronunciation_rules SET
                    grapheme = ?, grapheme_normalized = ?, spoken_form = ?,
                    ipa = ?, scope = ?, context_note = ?, is_user_locked = 1
                WHERE id = ?
                """,
                (
                    grapheme,
                    norm,
                    spoken,
                    r.get("ipa"),
                    scope,
                    r.get("context_note"),
                    existing["id"],
                ),
            )
        else:
            conn.execute(
                """
                INSERT INTO pronunciation_rules (
                    id, job_id, grapheme, grapheme_normalized, spoken_form,
                    ipa, scope, context_note, is_user_locked
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)
                """,
                (
                    r.get("id") or new_id(),
                    scoped_job,
                    grapheme,
                    norm,
                    spoken,
                    r.get("ipa"),
                    scope,
                    r.get("context_note"),
                ),
            )
        n += 1
    return n


def _import_chapter_beats(
    conn: sqlite3.Connection,
    logger: EventLogger,
    job_id: str,
    doc: dict[str, Any],
    key_to_id: dict[str, str],
) -> int:
    chapter_index = doc.get("chapter_index")
    if chapter_index is None:
        return 0
    chapter = conn.execute(
        """
        SELECT * FROM chapters WHERE job_id = ? AND chapter_index = ?
        """,
        (job_id, chapter_index),
    ).fetchone()
    if chapter is None:
        raise ReviewImportError(f"chapter_index not found: {chapter_index}")

    # Chapter-level locks / POV / narrator.
    if any(
        k in doc
        for k in ("title", "pov", "narrator_character_id", "kind", "is_user_locked")
    ):
        narr = doc.get("narrator_character_id")
        conn.execute(
            """
            UPDATE chapters SET
                title = COALESCE(?, title),
                kind = COALESCE(?, kind),
                pov = COALESCE(?, pov),
                narrator_character_id = COALESCE(?, narrator_character_id),
                is_user_locked = 1
            WHERE id = ?
            """,
            (
                doc.get("title"),
                doc.get("kind"),
                doc.get("pov"),
                narr,
                chapter["id"],
            ),
        )

    updated = 0
    for b in doc.get("beats") or []:
        beat_id = b.get("id")
        if not beat_id:
            continue
        row = conn.execute(
            "SELECT * FROM audio_beats WHERE id = ? AND job_id = ?",
            (beat_id, job_id),
        ).fetchone()
        if row is None:
            continue

        speaker_label = b.get("speaker_label", row["speaker_label"])
        speaker_id = b.get("speaker_id", row["speaker_id"])
        # Prefer label → active entity_key; follow merged_into_id if YAML still
        # points at a character removed by a merge op in this same import.
        if speaker_label == "unknown":
            speaker_id = None
        elif speaker_label == "narrator":
            speaker_id = key_to_id.get("narrator")
        elif speaker_label in key_to_id:
            speaker_id = key_to_id[speaker_label]
        else:
            speaker_id = _resolve_character_id(conn, speaker_id)
            if speaker_id:
                live = conn.execute(
                    """
                    SELECT entity_key FROM characters
                    WHERE id = ? AND merged_into_id IS NULL
                    """,
                    (speaker_id,),
                ).fetchone()
                if live:
                    speaker_label = live["entity_key"]

        raw_text = b.get("raw_text", row["raw_text"])
        raw_changed = raw_text != row["raw_text"]
        delivery = b.get("delivery_notes")
        if delivery is None:
            delivery_json = row["delivery_notes"]
        elif isinstance(delivery, str):
            delivery_json = delivery
        else:
            delivery_json = json.dumps(delivery, ensure_ascii=False, sort_keys=True)

        conn.execute(
            """
            UPDATE audio_beats SET
                beat_type = ?,
                speaker_id = ?,
                speaker_label = ?,
                raw_text = ?,
                tenor_mood_tone = ?,
                delivery_notes = ?,
                pause_after_ms = ?,
                is_user_locked = 1
            WHERE id = ?
            """,
            (
                b.get("beat_type") or row["beat_type"],
                speaker_id,
                speaker_label,
                raw_text,
                b.get("tenor_mood_tone")
                if "tenor_mood_tone" in b
                else row["tenor_mood_tone"],
                delivery_json,
                int(
                    b.get("pause_after_ms")
                    if b.get("pause_after_ms") is not None
                    else row["pause_after_ms"]
                ),
                beat_id,
            ),
        )

        if raw_changed:
            conn.execute(
                """
                UPDATE audio_beats
                SET tts_ready_text = NULL, content_hash = NULL
                WHERE id = ?
                """,
                (beat_id,),
            )
            conn.execute(
                """
                DELETE FROM normalization_edits
                WHERE beat_id = ? AND is_user_locked = 0
                """,
                (beat_id,),
            )
            # Rewind beat toward PENDING for renormalize; chunk back to PASS2_DONE.
            if row["status"] not in (BeatStatus.PENDING, BeatStatus.FAILED):
                # Walk back legally: APPROVED/AWAITING_REVIEW/NORMALIZED -> PENDING via allowed edges.
                _rewind_beat_for_raw_edit(conn, logger, beat_id, row["status"])
            chunk = conn.execute(
                "SELECT status FROM chunks WHERE id = ?", (row["chunk_id"],)
            ).fetchone()
            if chunk and chunk["status"] in (
                ChunkStatus.AWAITING_REVIEW,
                ChunkStatus.APPROVED,
                ChunkStatus.NORMALIZED,
            ):
                if chunk["status"] == ChunkStatus.APPROVED:
                    transition(
                        conn,
                        logger,
                        entity_type="chunk",
                        entity_id=row["chunk_id"],
                        to_status=ChunkStatus.AWAITING_REVIEW,
                        detail={"event": "raw_text_edit_rewind"},
                    )
                    chunk_status = ChunkStatus.AWAITING_REVIEW
                else:
                    chunk_status = chunk["status"]
                if chunk_status == ChunkStatus.AWAITING_REVIEW:
                    transition(
                        conn,
                        logger,
                        entity_type="chunk",
                        entity_id=row["chunk_id"],
                        to_status=ChunkStatus.PASS2_DONE,
                        detail={"event": "raw_text_edit_rewind"},
                    )
                elif chunk_status == ChunkStatus.NORMALIZED:
                    # NORMALIZED cannot go directly to PASS2_DONE; go via AWAITING_REVIEW.
                    transition(
                        conn,
                        logger,
                        entity_type="chunk",
                        entity_id=row["chunk_id"],
                        to_status=ChunkStatus.AWAITING_REVIEW,
                        detail={"event": "raw_text_edit_rewind"},
                    )
                    transition(
                        conn,
                        logger,
                        entity_type="chunk",
                        entity_id=row["chunk_id"],
                        to_status=ChunkStatus.PASS2_DONE,
                        detail={"event": "raw_text_edit_rewind"},
                    )

        updated += 1
    return updated


def _rewind_beat_for_raw_edit(
    conn: sqlite3.Connection,
    logger: EventLogger,
    beat_id: str,
    status: str,
) -> None:
    """Bring beat status back to PENDING for renormalization."""
    if status == BeatStatus.PENDING:
        return
    if status == BeatStatus.APPROVED:
        transition(
            conn,
            logger,
            entity_type="beat",
            entity_id=beat_id,
            to_status=BeatStatus.AWAITING_REVIEW,
            detail={"event": "raw_text_edit_rewind"},
        )
        status = BeatStatus.AWAITING_REVIEW
    if status == BeatStatus.AWAITING_REVIEW:
        transition(
            conn,
            logger,
            entity_type="beat",
            entity_id=beat_id,
            to_status=BeatStatus.PENDING,
            detail={"event": "raw_text_edit_rewind"},
        )
        return
    if status == BeatStatus.NORMALIZED:
        transition(
            conn,
            logger,
            entity_type="beat",
            entity_id=beat_id,
            to_status=BeatStatus.AWAITING_REVIEW,
            detail={"event": "raw_text_edit_rewind"},
        )
        transition(
            conn,
            logger,
            entity_type="beat",
            entity_id=beat_id,
            to_status=BeatStatus.PENDING,
            detail={"event": "raw_text_edit_rewind"},
        )
        return
    # SYNTHESIZED/MASTERED/FAILED: leave status; lock + cleared text still applied.
