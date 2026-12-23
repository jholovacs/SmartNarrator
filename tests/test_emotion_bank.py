"""Tests for multi-mood reference clip banks, slot isolation, and ffmpeg loudnorm."""

from __future__ import annotations

import json
import os
import time
import wave
import zipfile
from pathlib import Path
from typing import Any

import pytest

from smartnarrator.audio.cache import (
    BEAT_NORM_VERSION,
    is_render_stale,
    lookup_valid_render,
)
from smartnarrator.audio.ffmpeg_util import (
    build_beat_norm_command,
    build_loudnorm_apply_command,
    build_loudnorm_measure_command,
    find_ffmpeg,
    normalize_beat_wav,
)
from smartnarrator.audio.master import master_job
from smartnarrator.audio.synth import synth_job
from smartnarrator.audio.wavutil import write_tone_wav, write_wav_pcm
from smartnarrator.config import AppConfig, load_config
from smartnarrator.db import repos
from smartnarrator.db.connection import connect, migrate_db
from smartnarrator.ids import new_id
from smartnarrator.ingest.pipeline import ingest_manuscript
from smartnarrator.pipeline.machine import BeatStatus, ChunkStatus
from smartnarrator.proof.service import (
    export_voices,
    import_voices,
    list_cast,
    list_voice_library,
    preview_voice_sample,
    resynth_character,
    set_character_voice,
)
from smartnarrator.tts.base import SynthRequest, SynthResult, Synthesizer, VoiceParams
from smartnarrator.tts.emotion import (
    CANONICAL_MOOD_BUCKETS,
    build_emotion_controls,
    classify_mood_bucket,
    discover_slot_reference_bank,
    resolve_reference_clip,
)
from smartnarrator.tts.indextts2 import IndexTTS2Synthesizer
from smartnarrator.tts.stub import write_silent_wav


_REPO_ROOT = Path(__file__).resolve().parents[1]


def _cfg() -> AppConfig:
    return load_config(_REPO_ROOT / "config.example.yaml")


class MockIndexSynthesizer(Synthesizer):
    """Test synthesizer that mimics raw 22,050 Hz IndexTTS tone output and records calls."""

    engine_name = "indextts2"

    def __init__(self, *, raw_rate: int = 22050) -> None:
        self.raw_rate = raw_rate
        self.calls: list[dict[str, Any]] = []

    def synthesize(self, request: SynthRequest, dest: Path) -> SynthResult:
        resolved = resolve_reference_clip(
            reference_audio_path=request.voice.reference_audio_path,
            reference_bank=request.voice.reference_bank,
            tenor_mood_tone=request.tenor_mood_tone,
            delivery_notes=request.delivery_notes,
            is_narrator=request.voice.is_narrator,
            emotion_baseline=request.voice.emotion_baseline,
        )
        self.calls.append(
            {
                "text": request.text,
                "bucket": resolved.bucket,
                "ref_path": str(resolved.path) if resolved.path else None,
                "ref_source": resolved.source,
                "is_narrator": request.voice.is_narrator,
            }
        )
        write_tone_wav(
            dest,
            duration_ms=350,
            freq_hz=330.0,
            sample_rate=self.raw_rate,
            amplitude=0.18,
            sampwidth=2,
        )
        return SynthResult(wav_path=dest, duration_ms=350, sample_rate=self.raw_rate)


def test_canonical_mood_bucket_mapping() -> None:
    assert set(CANONICAL_MOOD_BUCKETS) == {
        "neutral",
        "calm",
        "tense",
        "angry",
        "whisper",
        "amused",
        "urgent",
        "sad",
    }

    # Whisper flag overrides tenor text.
    assert (
        classify_mood_bucket(
            tenor_mood_tone="angry confrontation",
            delivery_notes={"whisper": True, "intensity": "high"},
        )
        == "whisper"
    )
    # High intensity + confrontation -> angry; medium confrontation -> tense.
    assert (
        classify_mood_bucket(
            tenor_mood_tone="confrontational",
            delivery_notes={"intensity": "high"},
        )
        == "angry"
    )
    assert (
        classify_mood_bucket(
            tenor_mood_tone="confrontational",
            delivery_notes={"intensity": "medium"},
        )
        == "tense"
    )
    assert (
        classify_mood_bucket(
            tenor_mood_tone="wry smirk",
            delivery_notes={"intensity": "medium"},
        )
        == "amused"
    )
    assert (
        classify_mood_bucket(
            tenor_mood_tone="frantic plea",
            delivery_notes={"pace": "fast", "intensity": "high"},
        )
        == "urgent"
    )
    assert (
        classify_mood_bucket(
            tenor_mood_tone="bittersweet grief",
            delivery_notes={"pace": "slow"},
        )
        == "sad"
    )
    assert (
        classify_mood_bucket(
            tenor_mood_tone="",
            delivery_notes={"hesitation": True},
        )
        == "tense"
    )
    assert classify_mood_bucket(tenor_mood_tone="", delivery_notes={}) == "neutral"


def test_narrator_calm_baseline_and_explicit_override(tmp_path: Path) -> None:
    calm_clip = tmp_path / "calm.wav"
    whisper_clip = tmp_path / "whisper.wav"
    tense_clip = tmp_path / "tense.wav"
    for p in (calm_clip, whisper_clip, tense_clip):
        write_silent_wav(p, duration_ms=150)

    bank = {
        "calm": str(calm_clip),
        "whisper": str(whisper_clip),
        "tense": str(tense_clip),
    }

    # Default / plain narration stays anchored on calm.
    r_default = resolve_reference_clip(
        reference_audio_path=str(calm_clip),
        reference_bank=bank,
        tenor_mood_tone="neutral",
        delivery_notes={"intensity": "medium"},
        is_narrator=True,
    )
    assert r_default.bucket == "calm"
    assert r_default.path == calm_clip.resolve()
    assert r_default.matched_mood_clip is True

    emo_default = build_emotion_controls(
        tenor_mood_tone="",
        delivery_notes={},
        emotion_baseline="calm",
        is_narrator=True,
        matched_mood_clip=True,
    )
    assert emo_default["emo_vector"] == [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.85]
    assert emo_default["emo_alpha"] <= 0.5

    # Explicit beat overrides on narrator route to the overridden mood clip.
    r_whisper = resolve_reference_clip(
        reference_audio_path=str(calm_clip),
        reference_bank=bank,
        tenor_mood_tone="calm",
        delivery_notes={"whisper": True},
        is_narrator=True,
    )
    assert r_whisper.bucket == "whisper"
    assert r_whisper.path == whisper_clip.resolve()

    r_tense = resolve_reference_clip(
        reference_audio_path=str(calm_clip),
        reference_bank=bank,
        tenor_mood_tone="tense dread",
        delivery_notes={"intensity": "high"},
        is_narrator=True,
    )
    assert r_tense.bucket == "tense"
    assert r_tense.path == tense_clip.resolve()


def test_reference_bank_fallbacks_and_indextts2_prompt_routing(tmp_path: Path) -> None:
    legacy_ref = tmp_path / "legacy.wav"
    neutral_ref = tmp_path / "neutral.wav"
    angry_ref = tmp_path / "angry.wav"
    for p in (legacy_ref, neutral_ref, angry_ref):
        write_silent_wav(p, duration_ms=200)

    # 1. Exact mood match -> uses bank["angry"].
    r1 = resolve_reference_clip(
        reference_audio_path=str(legacy_ref),
        reference_bank={"neutral": str(neutral_ref), "angry": str(angry_ref)},
        tenor_mood_tone="furious",
        delivery_notes={"intensity": "high"},
    )
    assert r1.path == angry_ref.resolve()
    assert r1.source == "bank:angry"
    assert r1.matched_mood_clip is True

    # 2. Missing mood bucket ("sad") -> falls back to bank["neutral"].
    r2 = resolve_reference_clip(
        reference_audio_path=str(legacy_ref),
        reference_bank={
            "neutral": str(neutral_ref),
            "sad": str(tmp_path / "does_not_exist.wav"),
        },
        tenor_mood_tone="heartbroken sorrow",
        delivery_notes={},
    )
    assert r2.bucket == "sad"
    assert r2.path == neutral_ref.resolve()
    assert r2.source == "bank:neutral"
    assert r2.matched_mood_clip is False

    # 3. No bank -> falls back to legacy single reference_audio_path.
    r3 = resolve_reference_clip(
        reference_audio_path=str(legacy_ref),
        reference_bank=None,
        tenor_mood_tone="amused",
        delivery_notes={},
    )
    assert r3.bucket == "amused"
    assert r3.path == legacy_ref.resolve()
    assert r3.source == "legacy"

    # 4. IndexTTS2Synthesizer passes resolved mood clip as spk_audio_prompt.
    captured: list[dict[str, Any]] = []

    def fake_infer(**kwargs: Any) -> None:
        captured.append(kwargs)
        write_silent_wav(Path(kwargs["output_path"]), duration_ms=220, sample_rate=48000)

    syn = IndexTTS2Synthesizer(
        infer_fn=fake_infer, sample_rate=48000, resample_output=False
    )
    voice = VoiceParams(
        profile_id="vp_jenny",
        name="Jenny (dialogue)",
        engine="indextts2",
        version=1,
        speed=1.0,
        pitch=0.0,
        reference_audio_path=str(legacy_ref),
        emotion_baseline="calm",
        engine_params={},
        reference_bank={"neutral": str(neutral_ref), "angry": str(angry_ref)},
        is_narrator=False,
    )
    syn.synthesize(
        SynthRequest(
            text="Stop right there!",
            voice=voice,
            delivery_notes={"intensity": "high", "shout": True},
            tenor_mood_tone="furious",
            sample_rate=48000,
        ),
        tmp_path / "out_angry.wav",
    )
    syn.synthesize(
        SynthRequest(
            text="I suppose that makes sense.",
            voice=voice,
            delivery_notes={"intensity": "low"},
            tenor_mood_tone="sad",
            sample_rate=48000,
        ),
        tmp_path / "out_sad_fallback.wav",
    )
    assert Path(captured[0]["spk_audio_prompt"]) == angry_ref.resolve()
    # Matched mood clip moderates synthetic emo_alpha so the clip's prosody leads.
    assert captured[0]["emo_alpha"] <= 0.45
    assert Path(captured[1]["spk_audio_prompt"]) == neutral_ref.resolve()


def _seed_multivoice_job(tmp_path: Path) -> tuple[str, Path, Path, dict[str, str]]:
    """
    Create a job with:
      - `narrator` ("Jenny (narration)", is_narrator=1)
      - `jenny` ("Jenny (dialogue)", is_narrator=0)
    and 3 beats: 1 narration beat, 1 neutral Jenny beat, 1 angry Jenny beat.
    """
    voices_dir = tmp_path / "voices"
    (voices_dir / "jenny_narration").mkdir(parents=True)
    (voices_dir / "jenny_dialogue").mkdir(parents=True)
    write_tone_wav(voices_dir / "flat_default.wav", duration_ms=250, freq_hz=220.0, sampwidth=2)
    write_tone_wav(
        voices_dir / "jenny_narration" / "calm.wav",
        duration_ms=250,
        freq_hz=240.0,
        sampwidth=2,
    )
    write_tone_wav(
        voices_dir / "jenny_dialogue" / "neutral.wav",
        duration_ms=250,
        freq_hz=300.0,
        sampwidth=2,
    )
    write_tone_wav(
        voices_dir / "jenny_dialogue" / "angry.wav",
        duration_ms=250,
        freq_hz=440.0,
        sampwidth=2,
    )

    lines = (
        "The hallway was quiet.",
        "I am fine, really.",
        "Get out of my office!",
    )
    manuscript = tmp_path / "scene.txt"
    manuscript.write_text("Chapter 1\n\n" + "\n\n".join(lines) + "\n", encoding="utf-8")
    work = tmp_path / "work"
    summary = ingest_manuscript(manuscript, config=_cfg(), work_dir=work)
    job_id = summary["job_id"]

    conn = connect(summary["db_path"])
    migrate_db(conn)
    chunk = repos.list_chunks(conn, job_id)[0]
    source = Path(summary["canonical_text_path"]).read_text(encoding="utf-8")

    conn.execute(
        "UPDATE characters SET canonical_name = 'Jenny (narration)', is_user_locked = 1 "
        "WHERE job_id = ? AND entity_key = 'narrator'",
        (job_id,),
    )
    narr_id = conn.execute(
        "SELECT id FROM characters WHERE job_id = ? AND entity_key = 'narrator'",
        (job_id,),
    ).fetchone()["id"]

    jenny_id = new_id()
    conn.execute(
        """
        INSERT INTO characters (
            id, job_id, entity_key, canonical_name, gender, is_narrator, is_user_locked
        ) VALUES (?, ?, 'jenny', 'Jenny (dialogue)', 'female', 0, 1)
        """,
        (jenny_id, job_id),
    )

    vp_narr = new_id()
    vp_jenny = new_id()
    conn.execute(
        """
        INSERT INTO voice_profiles (
            id, name, engine, reference_audio_path, speed, pitch,
            emotion_baseline, engine_params, version, is_user_locked
        ) VALUES (?, 'Jenny Narration', 'indextts2', ?, 1.0, 0.0, 'calm', '{}', 1, 1)
        """,
        (vp_narr, str((voices_dir / "flat_default.wav").resolve())),
    )
    conn.execute(
        """
        INSERT INTO voice_profiles (
            id, name, engine, reference_audio_path, speed, pitch,
            emotion_baseline, engine_params, version, is_user_locked
        ) VALUES (?, 'Jenny Dialogue', 'indextts2', ?, 1.0, 0.0, 'calm', ?, 1, 1)
        """,
        (
            vp_jenny,
            str((voices_dir / "jenny_dialogue" / "neutral.wav").resolve()),
            json.dumps(
                {
                    "reference_bank": {
                        "neutral": str((voices_dir / "jenny_dialogue" / "neutral.wav").resolve()),
                        "angry": str((voices_dir / "jenny_dialogue" / "angry.wav").resolve()),
                    }
                }
            ),
        ),
    )
    conn.execute(
        "INSERT INTO voice_assignments (id, job_id, character_id, voice_profile_id, is_user_locked) "
        "VALUES (?, ?, ?, ?, 1)",
        (new_id(), job_id, narr_id, vp_narr),
    )
    conn.execute(
        "INSERT INTO voice_assignments (id, job_id, character_id, voice_profile_id, is_user_locked) "
        "VALUES (?, ?, ?, ?, 1)",
        (new_id(), job_id, jenny_id, vp_jenny),
    )

    beat_specs = [
        ("narration", narr_id, "narrator", lines[0], "calm", {}, 1),
        ("dialogue", jenny_id, "jenny", lines[1], "neutral", {"intensity": "low"}, 1),
        (
            "dialogue",
            jenny_id,
            "jenny",
            lines[2],
            "furious",
            {"intensity": "high", "shout": True},
            0,
        ),
    ]
    beat_ids: dict[str, str] = {}
    for idx, (btype, spk_id, spk_lbl, text, mood, notes, locked) in enumerate(beat_specs):
        start = source.index(text)
        end = start + len(text)
        bid = new_id()
        beat_ids[["narr", "jenny_neutral", "jenny_angry"][idx]] = bid
        conn.execute(
            """
            INSERT INTO audio_beats (
                id, job_id, chapter_id, chunk_id, beat_order, beat_type,
                speaker_id, speaker_label, start_offset, end_offset, raw_text,
                tts_ready_text, delivery_notes, tenor_mood_tone, status, is_user_locked
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'APPROVED', ?)
            """,
            (
                bid,
                job_id,
                chunk["chapter_id"],
                chunk["id"],
                idx,
                btype,
                spk_id,
                spk_lbl,
                start,
                end,
                text,
                text,
                json.dumps(notes),
                mood,
                locked,
            ),
        )
    conn.execute("UPDATE chunks SET status = ? WHERE id = ?", (ChunkStatus.APPROVED, chunk["id"]))
    conn.commit()
    conn.close()
    return job_id, work, voices_dir, beat_ids


def test_selective_cache_invalidation_when_mood_clip_swapped(tmp_path: Path) -> None:
    job_id, work, voices_dir, beat_ids = _seed_multivoice_job(tmp_path)
    syn = MockIndexSynthesizer()

    r1 = synth_job(job_id, config=_cfg(), work_dir=work, synthesizer=syn)
    assert r1["processed"] == 3
    assert r1["tts_calls"] == 3
    by_text = {c["text"]: c for c in syn.calls}
    assert Path(by_text["The hallway was quiet."]["ref_path"]) == (
        voices_dir / "jenny_narration" / "calm.wav"
    ).resolve()
    assert Path(by_text["I am fine, really."]["ref_path"]) == (
        voices_dir / "jenny_dialogue" / "neutral.wav"
    ).resolve()
    assert Path(by_text["Get out of my office!"]["ref_path"]) == (
        voices_dir / "jenny_dialogue" / "angry.wav"
    ).resolve()

    # Overwrite ONLY jenny_dialogue/angry.wav on disk (new audio content + mtime).
    syn.calls.clear()
    angry_wav = voices_dir / "jenny_dialogue" / "angry.wav"
    time.sleep(0.02)
    write_tone_wav(angry_wav, duration_ms=320, freq_hz=520.0, sampwidth=2)

    # Without --force, synth_job detects the changed fingerprint ONLY on the angry beat!
    r2 = synth_job(job_id, config=_cfg(), work_dir=work, synthesizer=syn)
    assert r2["tts_calls"] == 1
    assert r2["stale_rewound"] == 1
    assert len(syn.calls) == 1
    assert syn.calls[0]["text"] == "Get out of my office!"

    # Even with --force on character 'jenny', neutral beat hits cache while narr is untouched.
    syn.calls.clear()
    r3 = synth_job(
        job_id,
        config=_cfg(),
        work_dir=work,
        synthesizer=syn,
        entity_keys=["jenny"],
        force=True,
    )
    assert r3["processed"] == 2
    assert r3["cache_hits"] == 2
    assert r3["tts_calls"] == 0
    assert len(syn.calls) == 0

    # Verify `is_user_locked` on beats was preserved untouched.
    conn = connect(repos.job_db_path(work, job_id))
    try:
        locked = conn.execute(
            "SELECT is_user_locked FROM audio_beats WHERE id = ?",
            (beat_ids["jenny_neutral"],),
        ).fetchone()["is_user_locked"]
        assert locked == 1
    finally:
        conn.close()


def test_voices_subdir_discovery_slot_isolation_and_zip_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id, work, voices_dir, _ = _seed_multivoice_job(tmp_path)
    whisper_clip = voices_dir / "jenny_dialogue" / "whisper.wav"
    write_tone_wav(whisper_clip, duration_ms=200, freq_hz=280.0, sampwidth=2)
    monkeypatch.chdir(tmp_path)

    # Separate narration vs dialogue bank discovery never cross-bleeds.
    narr_bank = discover_slot_reference_bank(
        "narrator",
        canonical_name="Jenny (narration)",
        is_narrator=True,
        search_roots=[voices_dir],
    )
    jenny_bank = discover_slot_reference_bank(
        "jenny",
        canonical_name="Jenny (dialogue)",
        is_narrator=False,
        search_roots=[voices_dir],
    )
    assert "calm" in narr_bank and "angry" not in narr_bank
    assert "angry" in jenny_bank and "calm" not in jenny_bank

    lib = list_voice_library(job_id, work_dir=work)
    labels = {r["label"] for r in lib["references"]}
    assert "flat_default.wav" in labels
    assert "jenny_dialogue/angry.wav" in labels
    assert "jenny_narration/calm.wav" in labels

    # Assign whisper mood clip on Jenny (dialogue) and verify Jenny (narration) is untouched.
    before_cast = {c["entity_key"]: c for c in list_cast(job_id, work_dir=work)}
    narr_pid_before = before_cast["narrator"]["voice_profile_id"]
    narr_ref_before = before_cast["narrator"]["reference_audio_path"]

    res = set_character_voice(
        job_id,
        "jenny",
        reference_bank={"whisper": str(whisper_clip.resolve())},
        work_dir=work,
    )
    after_cast = {c["entity_key"]: c for c in res["cast"]}
    assert after_cast["narrator"]["voice_profile_id"] == narr_pid_before
    assert after_cast["narrator"]["reference_audio_path"] == narr_ref_before
    assert after_cast["jenny"]["reference_bank"]["whisper"].endswith("jenny_dialogue/whisper.wav")

    # Preview Jenny's whisper mood using a mock synthesizer.
    prev = preview_voice_sample(
        job_id,
        reference_audio_path=after_cast["jenny"]["reference_audio_path"],
        reference_bank=after_cast["jenny"]["reference_bank"],
        tenor_mood_tone="whisper",
        delivery_notes={"whisper": True},
        synthesizer=MockIndexSynthesizer(),
        work_dir=work,
    )
    assert prev["mood_bucket"] == "whisper"
    assert prev["ref_source"] == "bank:whisper"
    assert prev["reference_audio_path"].endswith("jenny_dialogue/whisper.wav")

    # Voice export/import roundtrip preserves multi-mood bank AND stays backward-compatible
    # with legacy single-clip entries.
    zpath = export_voices(job_id, work_dir=work)
    assert zpath.is_file()

    job2_id, work2, _, _ = _seed_multivoice_job(tmp_path / "dest_env")
    imp = import_voices(job2_id, zpath, work_dir=work2)
    assert set(imp["applied"]) == {"narrator", "jenny"}
    imported_cast = {c["entity_key"]: c for c in list_cast(job2_id, work_dir=work2)}
    assert "whisper" in imported_cast["jenny"]["explicit_reference_bank"]
    assert Path(imported_cast["jenny"]["explicit_reference_bank"]["whisper"]).is_file()

    # Legacy single-clip voices.zip (no `reference_bank` / `bundled_bank` keys) still imports cleanly.
    legacy_zip = tmp_path / "legacy_voices.zip"
    with zipfile.ZipFile(legacy_zip, "w") as zf:
        zf.writestr(
            "voices.json",
            json.dumps(
                {
                    "format": "smartnarrator.voices",
                    "version": 1,
                    "job_id": "old_job",
                    "characters": [
                        {
                            "entity_key": "narrator",
                            "profile_name": "Legacy Single Clip",
                            "speed": 1.0,
                            "pitch": 0.0,
                            "emotion_baseline": "calm",
                            "engine_params": {},
                            "reference_audio_path": str(
                                (voices_dir / "flat_default.wav").resolve()
                            ),
                            "bundled_ref": None,
                        }
                    ],
                }
            ),
        )
    imp_legacy = import_voices(job2_id, legacy_zip, work_dir=work2)
    assert imp_legacy["applied"] == ["narrator"]


def test_ffmpeg_command_construction_and_whisper_safe_trim(tmp_path: Path) -> None:
    src = tmp_path / "in.wav"
    dst = tmp_path / "out.wav"

    beat_cmd = build_beat_norm_command(
        "ffmpeg",
        src,
        dst,
        sample_rate=48000,
        target_lufs=-23.0,
        true_peak_dbfs=-1.5,
        lra=11.0,
        trim_silence=True,
        silence_threshold_db=-55.0,
    )
    af_idx = beat_cmd.index("-af") + 1
    af_val = beat_cmd[af_idx]
    assert "silenceremove=start_periods=1:start_duration=0:start_threshold=-55.0dB" in af_val
    assert "loudnorm=I=-23.0:TP=-1.5:LRA=11.0" in af_val
    assert beat_cmd[beat_cmd.index("-ar") + 1] == "48000"
    assert beat_cmd[beat_cmd.index("-c:a") + 1] == "pcm_s16le"

    m_cmd = build_loudnorm_measure_command(
        "ffmpeg", src, target_lufs=-21.5, true_peak_dbfs=-1.5, lra=11.0
    )
    assert "loudnorm=I=-21.5:TP=-1.5:LRA=11.0:print_format=json" in m_cmd

    a_cmd = build_loudnorm_apply_command(
        "ffmpeg",
        src,
        dst,
        target_lufs=-23.0,
        true_peak_dbfs=-1.5,
        lra=11.0,
        measured_I=-27.4,
        measured_TP=-4.2,
        measured_LRA=8.5,
        measured_thresh=-38.1,
        offset=0.3,
        sample_rate=48000,
    )
    a_af = a_cmd[a_cmd.index("-af") + 1]
    assert "loudnorm=I=-23.0:TP=-1.5:LRA=11.0:" in a_af
    assert "measured_I=-27.4" in a_af
    assert a_cmd[a_cmd.index("-ar") + 1] == "48000"

    ffmpeg_bin = find_ffmpeg()
    if ffmpeg_bin:
        # Build a 22,050 Hz WAV with 400ms dead air + 600ms quiet -36 dB whisper + 400ms dead air.
        sr = 22050
        lead = b"\x00\x00" * int(sr * 0.4)
        tail = b"\x00\x00" * int(sr * 0.4)
        whisper_wav = tmp_path / "whisper_raw_22k.wav"
        tone_tmp = tmp_path / "tone_only.wav"
        write_tone_wav(
            tone_tmp,
            duration_ms=600,
            freq_hz=350.0,
            sample_rate=sr,
            amplitude=0.016,  # ~ -36 dBFS whisper
            sampwidth=2,
        )
        with wave.open(str(tone_tmp), "rb") as wf:
            tone_pcm = wf.readframes(wf.getnframes())
        write_wav_pcm(whisper_wav, lead + tone_pcm + tail, nchannels=1, sampwidth=2, framerate=sr)

        dur_ms, out_sr = normalize_beat_wav(
            whisper_wav,
            dst,
            sample_rate=48000,
            target_lufs=-23.0,
            true_peak_dbfs=-1.5,
            lra=11.0,
            ffmpeg_path=ffmpeg_bin,
        )
        assert out_sr == 48000
        # Excessive 800ms dead air was trimmed down to ~40ms+60ms pad, while the 600ms whisper stayed intact!
        assert 620 <= dur_ms <= 780


@pytest.mark.skipif(not find_ffmpeg(), reason="ffmpeg required for normalization integration test")
def test_stale_22050_render_invalidated_and_keep_chapter_wavs(tmp_path: Path) -> None:
    job_id, work, _, beat_ids = _seed_multivoice_job(tmp_path)
    syn = MockIndexSynthesizer(raw_rate=22050)

    # Synthesize all 3 beats (normalized to 48,000 Hz with norm_version='loudnorm-v1').
    r1 = synth_job(job_id, config=_cfg(), work_dir=work, synthesizer=syn)
    assert r1["tts_calls"] == 3

    # Corrupt beat 1's cached render to look like a legacy pre-ffmpeg 22,050 Hz WAV!
    conn = connect(repos.job_db_path(work, job_id))
    try:
        b_row = conn.execute(
            "SELECT content_hash FROM audio_beats WHERE id = ?",
            (beat_ids["narr"],),
        ).fetchone()
        stale_hash = b_row["content_hash"]
        r_row = conn.execute(
            "SELECT * FROM audio_renders WHERE content_hash = ?",
            (stale_hash,),
        ).fetchone()
        stale_wav = Path(r_row["wav_path"])
        write_tone_wav(stale_wav, duration_ms=300, sample_rate=22050, sampwidth=2)
        conn.execute(
            "UPDATE audio_renders SET sample_rate = NULL, norm_version = NULL WHERE content_hash = ?",
            (stale_hash,),
        )
        conn.commit()

        refreshed = conn.execute(
            "SELECT * FROM audio_renders WHERE content_hash = ?",
            (stale_hash,),
        ).fetchone()
        assert is_render_stale(
            refreshed,
            expected_sample_rate=48000,
            expected_norm_version=BEAT_NORM_VERSION,
        )
        assert (
            lookup_valid_render(
                conn,
                stale_hash,
                expected_sample_rate=48000,
                expected_norm_version=BEAT_NORM_VERSION,
            )
            is None
        )
    finally:
        conn.close()

    # Running synth_job (even with force=False!) invalidates ONLY the stale 22,050 Hz beat
    # and re-normalizes it to 48,000 Hz!
    syn.calls.clear()
    r2 = synth_job(job_id, config=_cfg(), work_dir=work, synthesizer=syn)
    assert r2["stale_rewound"] == 1
    assert r2["tts_calls"] == 1

    conn = connect(repos.job_db_path(work, job_id))
    try:
        fixed = conn.execute(
            """
            SELECT ar.* FROM audio_renders ar
            JOIN audio_beats ab ON ab.content_hash = ar.content_hash
            WHERE ab.id = ?
            """,
            (beat_ids["narr"],),
        ).fetchone()
        assert fixed["sample_rate"] == 48000
        assert fixed["norm_version"] == BEAT_NORM_VERSION
        with wave.open(fixed["wav_path"], "rb") as wf:
            assert wf.getframerate() == 48000
    finally:
        conn.close()

    # Remove source.txt so this partial-span test exercises chapter mastering + MP3 + keep_chapter_wavs.
    (work / job_id / "source.txt").unlink(missing_ok=True)

    m_keep = master_job(
        job_id,
        config=_cfg(),
        work_dir=work,
        encode_mp3_output=True,
        keep_chapter_wavs=True,
        skip_proof=True,
        force=True,
    )
    ch_wav = work / job_id / "masters" / "0000.wav"
    parts_json = work / job_id / "masters" / "0000.parts.json"
    book_mp3 = work / job_id / "masters" / "book.mp3"
    assert m_keep["status"] == "completed"
    assert book_mp3.is_file()
    assert ch_wav.is_file()
    assert parts_json.is_file()

    # Without keep_chapter_wavs, chapter WAV is cleaned up after MP3 encoding.
    m_clean = master_job(
        job_id,
        config=_cfg(),
        work_dir=work,
        encode_mp3_output=True,
        keep_chapter_wavs=False,
        skip_proof=True,
        force=True,
    )
    assert m_clean["removed_wavs"] == 1
    assert book_mp3.is_file()
    assert not ch_wav.is_file()
    assert parts_json.is_file()


def test_refprep_compacts_pauses_and_derives_unvoiced_whisper(tmp_path: Path) -> None:
    import numpy as np
    from smartnarrator.audio.refprep import prepare_slot_reference_clips

    sr = 24000
    t = np.arange(int(sr * 0.5), dtype=np.float32) / sr
    # Voiced harmonic signal + 700ms dramatic silence + voiced signal (1.7s total).
    voiced = 0.25 * (np.sin(2 * np.pi * 180 * t) + 0.5 * np.sin(2 * np.pi * 360 * t))
    gap = np.zeros(int(sr * 0.7), dtype=np.float32)
    full = np.concatenate([voiced, gap, voiced])
    take = tmp_path / "take_1.wav"
    pcm = (np.clip(full, -1, 1) * 32767).astype(np.int16).tobytes()
    write_wav_pcm(take, pcm, nchannels=1, sampwidth=2, framerate=sr)

    slot_dir = tmp_path / "slot"
    out = prepare_slot_reference_clips(take, slot_dir)
    assert "neutral" in out and "whisper" in out
    with wave.open(out["neutral"], "rb") as wf:
        neutral_dur = wf.getnframes() / wf.getframerate()
    # 700ms internal pause compacted down to ~150ms.
    assert 1.1 <= neutral_dur <= 1.25

    # Whisper routing uses the derived whisper clip with no voiced emo_vector mixed in.
    res = resolve_reference_clip(
        reference_audio_path=out["neutral"],
        tenor_mood_tone="whisper",
        delivery_notes={"whisper": True},
    )
    assert res.bucket == "whisper" and res.matched_mood_clip is True
    assert Path(res.path) == (slot_dir / "whisper.wav").resolve()
    emo = build_emotion_controls(
        tenor_mood_tone="whisper",
        delivery_notes={"whisper": True, "pace": "slow"},
        matched_mood_clip=True,
    )
    assert "emo_vector" not in emo
    assert emo["emo_alpha"] == 0.0
