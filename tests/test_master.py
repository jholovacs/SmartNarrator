"""Phase 6 mastering: mix_hash cache, concat, loudnorm target, statuses."""

from __future__ import annotations

from pathlib import Path

from smartnarrator.audio.ffmpeg_util import LoudnormMeasurement, PassthroughLoudnorm
from smartnarrator.audio.master import compute_mix_hash, master_job
from smartnarrator.audio.wavutil import concat_wavs, read_wav_pcm, write_tone_wav
from smartnarrator.config import AppConfig, load_config
from smartnarrator.db.connection import connect
from smartnarrator.db import repos
from smartnarrator.ids import new_id
from smartnarrator.ingest.pipeline import ingest_manuscript
from smartnarrator.pipeline.machine import BeatStatus, ChunkStatus
from smartnarrator.tts.stub import write_silent_wav


def _cfg() -> AppConfig:
    return load_config(Path("config.example.yaml"))


class CountingLoudnorm(PassthroughLoudnorm):
    def __init__(self) -> None:
        self.calls = 0

    def measure_and_normalize(self, src, dest, *, target_lufs, true_peak_dbfs):  # type: ignore[no-untyped-def]
        self.calls += 1
        return super().measure_and_normalize(
            src, dest, target_lufs=target_lufs, true_peak_dbfs=true_peak_dbfs
        )


def _seed_synthesized_chapter(
    tmp_path: Path,
    *,
    texts: tuple[str, ...] = ("Hello one.", "Hello two."),
    use_tone: bool = False,
) -> tuple[str, Path, CountingLoudnorm]:
    src = tmp_path / "book.txt"
    body = "Chapter 1\n\n" + "\n\n".join(texts) + "\n"
    src.write_text(body, encoding="utf-8")
    work = tmp_path / "work"
    summary = ingest_manuscript(src, config=_cfg(), work_dir=work)
    job_id = summary["job_id"]
    conn = connect(summary["db_path"])
    chunk = repos.list_chunks(conn, job_id)[0]
    chapter_id = chunk["chapter_id"]
    source = Path(summary["canonical_text_path"]).read_text(encoding="utf-8")
    narr = conn.execute(
        "SELECT id FROM characters WHERE job_id = ? AND entity_key = 'narrator'",
        (job_id,),
    ).fetchone()

    profile_id = new_id()
    conn.execute(
        """
        INSERT INTO voice_profiles (
            id, name, engine, speed, pitch, engine_params, version, is_user_locked
        ) VALUES (?, 'Stub', 'stub', 1.0, 0.0, '{}', 1, 1)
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

    audio_dir = work / job_id / "audio" / "cache"
    audio_dir.mkdir(parents=True, exist_ok=True)

    chapter = conn.execute(
        "SELECT * FROM chapters WHERE id = ?", (chapter_id,)
    ).fetchone()
    # Cover the full chapter span so master coverage gates pass.
    spans: list[tuple[str, int, int]] = []
    cursor = int(chapter["start_offset"])
    for text in texts:
        start = source.index(text)
        end = start + len(text)
        if start > cursor:
            spans.append((source[cursor:start], cursor, start))
        spans.append((text, start, end))
        cursor = end
    ch_end = int(chapter["end_offset"])
    if cursor < ch_end:
        spans.append((source[cursor:ch_end], cursor, ch_end))

    for i, (text, start, end) in enumerate(spans):
        beat_id = new_id()
        chash = f"hash_{i}_{len(text)}_{start}"
        wav = audio_dir / f"{chash}.wav"
        if use_tone and text in texts:
            write_tone_wav(wav, duration_ms=400, freq_hz=440.0, amplitude=0.2)
        else:
            write_silent_wav(wav, duration_ms=80 if not text.strip() else 200)
        conn.execute(
            """
            INSERT INTO audio_beats (
                id, job_id, chapter_id, chunk_id, beat_order, beat_type,
                speaker_id, speaker_label, start_offset, end_offset, raw_text,
                tts_ready_text, delivery_notes, pause_after_ms, status,
                content_hash, is_user_locked
            ) VALUES (?, ?, ?, ?, ?, 'narration', ?, 'narrator', ?, ?, ?, ?, '{}', 100, 'SYNTHESIZED', ?, 0)
            """,
            (
                beat_id,
                job_id,
                chapter_id,
                chunk["id"],
                i,
                narr["id"],
                start,
                end,
                text,
                text,
                chash,
            ),
        )
        conn.execute(
            """
            INSERT INTO audio_renders (
                id, beat_id, content_hash, wav_path, duration_ms,
                voice_profile_id, voice_profile_version, created_at
            ) VALUES (?, ?, ?, ?, 200, ?, 1, '2020-01-01T00:00:00Z')
            """,
            (new_id(), beat_id, chash, str(wav.resolve()), profile_id),
        )

    conn.execute(
        "UPDATE chunks SET status = ? WHERE id = ?",
        (ChunkStatus.SYNTHESIZED, chunk["id"]),
    )
    conn.commit()
    conn.close()
    return job_id, work, CountingLoudnorm()


def test_concat_inserts_gaps(tmp_path: Path) -> None:
    a = tmp_path / "a.wav"
    b = tmp_path / "b.wav"
    write_silent_wav(a, duration_ms=100, sample_rate=48000)
    write_silent_wav(b, duration_ms=100, sample_rate=48000)
    out = tmp_path / "out.wav"
    info = concat_wavs([a, b], out, gap_ms_after=[250, 0])
    assert info["duration_ms"] == 100 + 250 + 100
    frames, nch, width, rate = read_wav_pcm(out)
    assert nch == 1 and width == 3 and rate == 48000
    assert len(frames) == info["frames"] * width


def test_mix_hash_skip_and_loudness_target(tmp_path: Path) -> None:
    job_id, work, loudnorm = _seed_synthesized_chapter(tmp_path, use_tone=True)
    cfg = _cfg()

    r1 = master_job(
        job_id, config=cfg, work_dir=work, loudnorm=loudnorm, skip_proof=True
    )
    assert r1["mastered"] == 1
    assert r1["cache_hits"] == 0
    assert loudnorm.calls == 1
    assert r1["status"] == "completed"
    ch = r1["chapters"][0]
    assert ch["status"] == "mastered"
    assert abs(ch["integrated_lufs"] - cfg.mastering.target_lufs) <= 0.5
    assert Path(ch["wav_path"]).is_file()

    conn = connect(repos.job_db_path(work, job_id))
    try:
        beats = conn.execute(
            "SELECT status FROM audio_beats WHERE job_id = ?", (job_id,)
        ).fetchall()
        assert all(b["status"] == BeatStatus.MASTERED for b in beats)
        chunk = conn.execute(
            "SELECT status FROM chunks WHERE job_id = ?", (job_id,)
        ).fetchone()
        assert chunk["status"] == ChunkStatus.MASTERED
        master_row = conn.execute("SELECT * FROM chapter_masters").fetchone()
        assert master_row["mix_hash"]
        assert master_row["status"] == "MASTERED"
    finally:
        conn.close()

    # Unchanged mix_hash → skip loudnorm
    r2 = master_job(
        job_id, config=cfg, work_dir=work, loudnorm=loudnorm, skip_proof=True
    )
    assert r2["cache_hits"] == 1
    assert r2["mastered"] == 0
    assert loudnorm.calls == 1
    assert r2["chapters"][0]["status"] == "cache_hit"

    # Force rebuild
    r3 = master_job(
        job_id,
        config=cfg,
        work_dir=work,
        loudnorm=loudnorm,
        force=True,
        skip_proof=True,
    )
    assert r3["mastered"] == 1
    assert loudnorm.calls == 2


def test_mix_hash_changes_when_gap_changes() -> None:
    a = compute_mix_hash(
        beat_hashes=["h1", "h2"],
        pause_after_ms=[100, 100],
        gap_ms=250,
        target_lufs=-23.0,
        true_peak_dbfs=-1.0,
        sample_rate=48000,
    )
    b = compute_mix_hash(
        beat_hashes=["h1", "h2"],
        pause_after_ms=[100, 100],
        gap_ms=500,
        target_lufs=-23.0,
        true_peak_dbfs=-1.0,
        sample_rate=48000,
    )
    assert a != b


def test_skips_when_beats_not_ready(tmp_path: Path) -> None:
    job_id, work, loudnorm = _seed_synthesized_chapter(tmp_path)
    conn = connect(repos.job_db_path(work, job_id))
    try:
        conn.execute(
            "UPDATE audio_beats SET status = 'APPROVED' WHERE beat_order = 0"
        )
        conn.commit()
    finally:
        conn.close()

    result = master_job(
        job_id, config=_cfg(), work_dir=work, loudnorm=loudnorm, skip_proof=True
    )
    assert result["skipped"] == 1
    assert result["mastered"] == 0
    assert loudnorm.calls == 0
    assert result["chapters"][0]["reason"] == "beats_not_ready"


def test_passthrough_measurement_dataclass() -> None:
    m = LoudnormMeasurement(-23.0, -1.0, 11.0, -33.0)
    assert m.integrated_lufs == -23.0
