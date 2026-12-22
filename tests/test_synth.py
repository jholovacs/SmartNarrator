"""Phase 5 synthesis: stub TTS, content-hash cache, missing voice skip."""

from __future__ import annotations

import wave
from pathlib import Path

from smartnarrator.audio.cache import synthesis_content_hash
from smartnarrator.audio.synth import synth_job
from smartnarrator.config import AppConfig, load_config
from smartnarrator.db.connection import connect
from smartnarrator.db import repos
from smartnarrator.ids import new_id
from smartnarrator.ingest.pipeline import ingest_manuscript
from smartnarrator.pipeline.machine import BeatStatus, ChunkStatus
from smartnarrator.tts.stub import StubSynthesizer, read_wav_duration_ms


def _cfg() -> AppConfig:
    return load_config(Path("config.example.yaml"))


def _seed_approved_job(
    tmp_path: Path,
    *,
    with_voice: bool = True,
    text: str = "Hello from the narrator.",
) -> tuple[str, Path, str, str]:
    """Ingest a tiny book and insert one APPROVED narration beat (+ optional voice)."""
    src = tmp_path / "tiny.txt"
    src.write_text(f"Chapter 1\n\n{text}\n", encoding="utf-8")
    work = tmp_path / "work"
    summary = ingest_manuscript(src, config=_cfg(), work_dir=work)
    job_id = summary["job_id"]
    conn = connect(summary["db_path"])
    chunk = repos.list_chunks(conn, job_id)[0]
    source = Path(summary["canonical_text_path"]).read_text(encoding="utf-8")
    start = source.index(text)
    end = start + len(text)
    narr = conn.execute(
        "SELECT id FROM characters WHERE job_id = ? AND entity_key = 'narrator'",
        (job_id,),
    ).fetchone()
    beat_id = new_id()
    conn.execute(
        """
        INSERT INTO audio_beats (
            id, job_id, chapter_id, chunk_id, beat_order, beat_type,
            speaker_id, speaker_label, start_offset, end_offset, raw_text,
            tts_ready_text, delivery_notes, status, is_user_locked
        ) VALUES (?, ?, ?, ?, 0, 'narration', ?, 'narrator', ?, ?, ?, ?, '{}', 'APPROVED', 0)
        """,
        (
            beat_id,
            job_id,
            chunk["chapter_id"],
            chunk["id"],
            narr["id"],
            start,
            end,
            text,
            text,
        ),
    )
    conn.execute(
        "UPDATE chunks SET status = ? WHERE id = ?",
        (ChunkStatus.APPROVED, chunk["id"]),
    )
    profile_id = new_id()
    if with_voice:
        conn.execute(
            """
            INSERT INTO voice_profiles (
                id, name, engine, speed, pitch, engine_params, version, is_user_locked
            ) VALUES (?, 'Narrator Stub', 'stub', 1.0, 0.0, '{}', 1, 1)
            """,
            (profile_id,),
        )
        conn.execute(
            """
            INSERT INTO voice_assignments (
                id, job_id, character_id, voice_profile_id, is_user_locked
            ) VALUES (?, ?, ?, ?, 1)
            """,
            (new_id(), job_id, narr["id"], profile_id),
        )
    conn.commit()
    conn.close()
    return job_id, work, beat_id, profile_id


def test_missing_voice_does_not_call_tts(tmp_path: Path) -> None:
    job_id, work, beat_id, _ = _seed_approved_job(tmp_path, with_voice=False)
    calls = {"n": 0}

    class CountingStub(StubSynthesizer):
        def synthesize(self, request, dest):  # type: ignore[no-untyped-def]
            calls["n"] += 1
            return super().synthesize(request, dest)

    result = synth_job(
        job_id,
        config=_cfg(),
        work_dir=work,
        synthesizer=CountingStub(),
    )
    assert result["skipped_missing_voice"] == 1
    assert result["processed"] == 0
    assert result["tts_calls"] == 0
    assert calls["n"] == 0

    conn = connect(repos.job_db_path(work, job_id))
    try:
        beat = conn.execute(
            "SELECT status, last_error FROM audio_beats WHERE id = ?", (beat_id,)
        ).fetchone()
        assert beat["status"] == BeatStatus.APPROVED
        assert "missing voice" in (beat["last_error"] or "")
        assert conn.execute("SELECT COUNT(*) AS n FROM audio_renders").fetchone()["n"] == 0
    finally:
        conn.close()


def test_stub_synth_and_cache_hit(tmp_path: Path) -> None:
    job_id, work, beat_id, profile_id = _seed_approved_job(tmp_path)
    calls = {"n": 0}

    class CountingStub(StubSynthesizer):
        def synthesize(self, request, dest):  # type: ignore[no-untyped-def]
            calls["n"] += 1
            return super().synthesize(request, dest)

    stub = CountingStub()
    r1 = synth_job(job_id, config=_cfg(), work_dir=work, synthesizer=stub)
    assert r1["processed"] == 1
    assert r1["tts_calls"] == 1
    assert r1["cache_hits"] == 0
    assert calls["n"] == 1

    conn = connect(repos.job_db_path(work, job_id))
    try:
        beat = conn.execute(
            "SELECT * FROM audio_beats WHERE id = ?", (beat_id,)
        ).fetchone()
        assert beat["status"] == BeatStatus.SYNTHESIZED
        assert beat["content_hash"]
        render = conn.execute(
            "SELECT * FROM audio_renders WHERE content_hash = ?",
            (beat["content_hash"],),
        ).fetchone()
        assert render is not None
        wav = Path(render["wav_path"])
        assert wav.is_file()
        with wave.open(str(wav), "rb") as wf:
            assert wf.getnchannels() == 1
            assert wf.getframerate() == 48000
            assert wf.getsampwidth() == 3
        assert read_wav_duration_ms(wav) == render["duration_ms"]
        chunk = conn.execute(
            "SELECT status FROM chunks WHERE id = ?", (beat["chunk_id"],)
        ).fetchone()
        assert chunk["status"] == ChunkStatus.SYNTHESIZED
        first_hash = beat["content_hash"]
    finally:
        conn.close()

    # Force re-synth with same inputs → cache hit, no new TTS call.
    r2 = synth_job(
        job_id, config=_cfg(), work_dir=work, synthesizer=stub, force=True
    )
    assert r2["processed"] == 1
    assert r2["cache_hits"] == 1
    assert r2["tts_calls"] == 0
    assert calls["n"] == 1

    # Edit tts_ready_text → new hash → one new TTS call.
    conn = connect(repos.job_db_path(work, job_id))
    try:
        conn.execute(
            """
            UPDATE audio_beats
            SET tts_ready_text = ?, status = 'APPROVED'
            WHERE id = ?
            """,
            ("Hello from the narrator — edited.", beat_id),
        )
        # Chunk back to APPROVED for re-advance.
        conn.execute(
            """
            UPDATE chunks SET status = 'APPROVED'
            WHERE id = (SELECT chunk_id FROM audio_beats WHERE id = ?)
            """,
            (beat_id,),
        )
        conn.commit()
    finally:
        conn.close()

    r3 = synth_job(job_id, config=_cfg(), work_dir=work, synthesizer=stub)
    assert r3["processed"] == 1
    assert r3["tts_calls"] == 1
    assert calls["n"] == 2

    conn = connect(repos.job_db_path(work, job_id))
    try:
        beat = conn.execute(
            "SELECT content_hash FROM audio_beats WHERE id = ?", (beat_id,)
        ).fetchone()
        assert beat["content_hash"] != first_hash
        n_renders = conn.execute("SELECT COUNT(*) AS n FROM audio_renders").fetchone()["n"]
        assert n_renders == 2
    finally:
        conn.close()


def test_synth_deletes_punctuation_only_beats(tmp_path: Path) -> None:
    job_id, work, keep_id, _ = _seed_approved_job(tmp_path, text="Hello speakable line.")
    conn = connect(repos.job_db_path(work, job_id))
    try:
        keep = conn.execute(
            "SELECT * FROM audio_beats WHERE id = ?", (keep_id,)
        ).fetchone()
        junk_id = new_id()
        conn.execute(
            """
            INSERT INTO audio_beats (
                id, job_id, chapter_id, chunk_id, beat_order, beat_type,
                speaker_id, speaker_label, start_offset, end_offset, raw_text,
                tts_ready_text, delivery_notes, status, is_user_locked
            ) VALUES (?, ?, ?, ?, 1, 'narration', ?, 'narrator', ?, ?, ?, ?, '{}', 'APPROVED', 0)
            """,
            (
                junk_id,
                job_id,
                keep["chapter_id"],
                keep["chunk_id"],
                keep["speaker_id"],
                keep["end_offset"],
                keep["end_offset"] + 3,
                "”\n\n“",
                "”\n\n“",
            ),
        )
        conn.commit()
    finally:
        conn.close()

    result = synth_job(
        job_id, config=_cfg(), work_dir=work, synthesizer=StubSynthesizer()
    )
    assert result["deleted_nonspeech"] == 1
    assert result["processed"] == 1

    conn = connect(repos.job_db_path(work, job_id))
    try:
        ids = {
            r["id"]
            for r in conn.execute(
                "SELECT id FROM audio_beats WHERE job_id = ?", (job_id,)
            )
        }
        assert keep_id in ids
        assert junk_id not in ids
    finally:
        conn.close()


def test_content_hash_stable() -> None:
    a = synthesis_content_hash(
        speaker_id="s1",
        voice_profile_id="vp1",
        voice_profile_version=1,
        tts_ready_text="hi",
        delivery_notes={"pace": "moderate"},
        speed=1.0,
        pitch=0.0,
        engine="stub",
    )
    b = synthesis_content_hash(
        speaker_id="s1",
        voice_profile_id="vp1",
        voice_profile_version=1,
        tts_ready_text="hi",
        delivery_notes='{"pace": "moderate"}',
        speed=1.0,
        pitch=0.0,
        engine="stub",
    )
    c = synthesis_content_hash(
        speaker_id="s1",
        voice_profile_id="vp1",
        voice_profile_version=2,
        tts_ready_text="hi",
        delivery_notes={"pace": "moderate"},
        speed=1.0,
        pitch=0.0,
        engine="stub",
    )
    assert a == b
    assert a != c
