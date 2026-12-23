PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS pipeline_jobs (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    source_path TEXT NOT NULL,
    source_sha256 TEXT NOT NULL,
    canonical_text_path TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN (
            'pending', 'running', 'awaiting_review', 'partial',
            'synthesizing', 'awaiting_proof', 'proofed',
            'mastering', 'completed', 'failed'
        )
    ),
    config_snapshot TEXT NOT NULL,
    stop_requested INTEGER NOT NULL DEFAULT 0 CHECK (stop_requested IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS characters (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES pipeline_jobs(id) ON DELETE CASCADE,
    entity_key TEXT NOT NULL,
    canonical_name TEXT NOT NULL,
    gender TEXT NOT NULL DEFAULT 'unknown' CHECK (
        gender IN ('female', 'male', 'nonbinary', 'unknown', 'unspecified')
    ),
    age_bracket TEXT NOT NULL DEFAULT 'unknown' CHECK (
        age_bracket IN ('child', 'teen', 'adult', 'elder', 'unknown')
    ),
    accent TEXT,
    vocal_traits TEXT NOT NULL DEFAULT '[]',
    speaks_audible_dialogue INTEGER NOT NULL DEFAULT 0 CHECK (speaks_audible_dialogue IN (0, 1)),
    voices_chapter_narration INTEGER NOT NULL DEFAULT 0 CHECK (voices_chapter_narration IN (0, 1)),
    is_narrator INTEGER NOT NULL DEFAULT 0 CHECK (is_narrator IN (0, 1)),
    notes TEXT,
    merged_into_id TEXT REFERENCES characters(id),
    is_user_locked INTEGER NOT NULL DEFAULT 0 CHECK (is_user_locked IN (0, 1)),
    UNIQUE (job_id, entity_key)
);

CREATE TABLE IF NOT EXISTS chapters (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES pipeline_jobs(id) ON DELETE CASCADE,
    chapter_index INTEGER NOT NULL,
    title TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (
        kind IN ('frontmatter', 'copyright', 'dedication', 'epigraph', 'chapter', 'backmatter')
    ),
    start_offset INTEGER NOT NULL,
    end_offset INTEGER NOT NULL,
    source_anchor TEXT,
    narrator_character_id TEXT REFERENCES characters(id),
    pov TEXT NOT NULL DEFAULT 'unknown' CHECK (
        pov IN ('first', 'second', 'third_limited', 'third_omniscient', 'mixed', 'unknown')
    ),
    status TEXT NOT NULL DEFAULT 'PENDING',
    is_user_locked INTEGER NOT NULL DEFAULT 0 CHECK (is_user_locked IN (0, 1)),
    UNIQUE (job_id, chapter_index),
    CHECK (start_offset >= 0 AND end_offset >= start_offset)
);

CREATE TABLE IF NOT EXISTS chunks (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES pipeline_jobs(id) ON DELETE CASCADE,
    chapter_id TEXT NOT NULL REFERENCES chapters(id) ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL,
    start_offset INTEGER NOT NULL,
    end_offset INTEGER NOT NULL,
    text_sha256 TEXT NOT NULL,
    scene_break_before INTEGER NOT NULL DEFAULT 0 CHECK (scene_break_before IN (0, 1)),
    status TEXT NOT NULL DEFAULT 'PENDING',
    retry_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    claim_token TEXT,
    is_user_locked INTEGER NOT NULL DEFAULT 0 CHECK (is_user_locked IN (0, 1)),
    UNIQUE (chapter_id, chunk_index),
    UNIQUE (job_id, start_offset, end_offset),
    CHECK (start_offset >= 0 AND end_offset >= start_offset)
);

CREATE TABLE IF NOT EXISTS character_aliases (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES pipeline_jobs(id) ON DELETE CASCADE,
    character_id TEXT NOT NULL REFERENCES characters(id) ON DELETE CASCADE,
    alias TEXT NOT NULL,
    alias_normalized TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'name' CHECK (
        kind IN ('name', 'nickname', 'title', 'form_of_address')
    ),
    is_user_locked INTEGER NOT NULL DEFAULT 0 CHECK (is_user_locked IN (0, 1)),
    UNIQUE (job_id, alias_normalized)
);

CREATE TABLE IF NOT EXISTS relationships (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES pipeline_jobs(id) ON DELETE CASCADE,
    from_character_id TEXT NOT NULL REFERENCES characters(id) ON DELETE CASCADE,
    to_character_id TEXT NOT NULL REFERENCES characters(id) ON DELETE CASCADE,
    relation TEXT NOT NULL,
    evidence TEXT NOT NULL DEFAULT '',
    is_user_locked INTEGER NOT NULL DEFAULT 0 CHECK (is_user_locked IN (0, 1)),
    UNIQUE (job_id, from_character_id, to_character_id, relation)
);

CREATE TABLE IF NOT EXISTS audio_beats (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES pipeline_jobs(id) ON DELETE CASCADE,
    chapter_id TEXT NOT NULL REFERENCES chapters(id) ON DELETE CASCADE,
    chunk_id TEXT NOT NULL REFERENCES chunks(id) ON DELETE CASCADE,
    beat_order INTEGER NOT NULL,
    beat_type TEXT NOT NULL CHECK (
        beat_type IN ('narration', 'dialogue', 'internal_monologue', 'sfx_cue')
    ),
    speaker_id TEXT REFERENCES characters(id),
    speaker_label TEXT NOT NULL,
    start_offset INTEGER NOT NULL,
    end_offset INTEGER NOT NULL,
    raw_text TEXT NOT NULL,
    tts_ready_text TEXT,
    tenor_mood_tone TEXT NOT NULL DEFAULT '',
    delivery_notes TEXT NOT NULL DEFAULT '{}',
    acting_json TEXT NOT NULL DEFAULT '',
    pause_after_ms INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'PENDING',
    content_hash TEXT,
    retry_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    proof_ok INTEGER NOT NULL DEFAULT 0 CHECK (proof_ok IN (0, 1)),
    is_user_locked INTEGER NOT NULL DEFAULT 0 CHECK (is_user_locked IN (0, 1)),
    UNIQUE (chunk_id, start_offset, end_offset, beat_type),
    CHECK (start_offset >= 0 AND end_offset >= start_offset),
    CHECK (pause_after_ms >= 0)
);

CREATE TABLE IF NOT EXISTS normalization_edits (
    id TEXT PRIMARY KEY,
    beat_id TEXT NOT NULL REFERENCES audio_beats(id) ON DELETE CASCADE,
    edit_order INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (
        kind IN ('heteronym', 'number', 'date', 'currency', 'unit', 'abbreviation', 'lexicon')
    ),
    span_start INTEGER NOT NULL,
    span_end INTEGER NOT NULL,
    original TEXT NOT NULL,
    replacement TEXT NOT NULL,
    ipa TEXT,
    confidence REAL NOT NULL DEFAULT 1.0,
    source TEXT NOT NULL CHECK (source IN ('rule', 'lexicon', 'llm')),
    is_user_locked INTEGER NOT NULL DEFAULT 0 CHECK (is_user_locked IN (0, 1)),
    CHECK (span_start >= 0 AND span_end > span_start)
);

CREATE TABLE IF NOT EXISTS pronunciation_rules (
    id TEXT PRIMARY KEY,
    job_id TEXT REFERENCES pipeline_jobs(id) ON DELETE CASCADE,
    grapheme TEXT NOT NULL,
    grapheme_normalized TEXT NOT NULL,
    spoken_form TEXT NOT NULL,
    ipa TEXT,
    scope TEXT NOT NULL DEFAULT 'any' CHECK (
        scope IN ('any', 'name', 'abbrev', 'heteronym')
    ),
    context_note TEXT,
    is_user_locked INTEGER NOT NULL DEFAULT 0 CHECK (is_user_locked IN (0, 1))
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_pronunciation_rules_unique
ON pronunciation_rules (IFNULL(job_id, ''), grapheme_normalized, scope);

CREATE TABLE IF NOT EXISTS voice_profiles (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    engine TEXT NOT NULL,
    reference_audio_path TEXT,
    speed REAL NOT NULL DEFAULT 1.0,
    pitch REAL NOT NULL DEFAULT 0.0,
    emotion_baseline TEXT,
    engine_params TEXT NOT NULL DEFAULT '{}',
    version INTEGER NOT NULL DEFAULT 1,
    is_user_locked INTEGER NOT NULL DEFAULT 1 CHECK (is_user_locked IN (0, 1))
);

CREATE TABLE IF NOT EXISTS voice_assignments (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES pipeline_jobs(id) ON DELETE CASCADE,
    character_id TEXT NOT NULL REFERENCES characters(id) ON DELETE CASCADE,
    voice_profile_id TEXT NOT NULL REFERENCES voice_profiles(id),
    speed_override REAL,
    pitch_override REAL,
    is_user_locked INTEGER NOT NULL DEFAULT 1 CHECK (is_user_locked IN (0, 1)),
    UNIQUE (job_id, character_id)
);

CREATE TABLE IF NOT EXISTS llm_calls (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES pipeline_jobs(id) ON DELETE CASCADE,
    chunk_id TEXT REFERENCES chunks(id) ON DELETE CASCADE,
    beat_id TEXT REFERENCES audio_beats(id) ON DELETE CASCADE,
    stage TEXT NOT NULL CHECK (stage IN ('pass1', 'pass2', 'normalize', 'proof')),
    prompt_version TEXT NOT NULL,
    input_hash TEXT NOT NULL,
    request_json TEXT,
    response_raw TEXT,
    response_json TEXT,
    status TEXT NOT NULL CHECK (status IN ('started', 'valid', 'invalid', 'error')),
    error TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (chunk_id, beat_id, stage, input_hash, prompt_version)
);

CREATE TABLE IF NOT EXISTS audio_renders (
    id TEXT PRIMARY KEY,
    beat_id TEXT NOT NULL REFERENCES audio_beats(id) ON DELETE CASCADE,
    content_hash TEXT NOT NULL UNIQUE,
    wav_path TEXT NOT NULL,
    duration_ms INTEGER NOT NULL,
    voice_profile_id TEXT REFERENCES voice_profiles(id),
    voice_profile_version INTEGER,
    sample_rate INTEGER,
    norm_version TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chapter_masters (
    chapter_id TEXT PRIMARY KEY REFERENCES chapters(id) ON DELETE CASCADE,
    wav_path TEXT NOT NULL,
    integrated_lufs REAL,
    true_peak_db REAL,
    mix_hash TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING'
);

CREATE TABLE IF NOT EXISTS stage_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL REFERENCES pipeline_jobs(id) ON DELETE CASCADE,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    from_status TEXT,
    to_status TEXT NOT NULL,
    detail TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_chunks_job_status ON chunks(job_id, status);
CREATE INDEX IF NOT EXISTS idx_chunks_chapter_index ON chunks(chapter_id, chunk_index);
CREATE INDEX IF NOT EXISTS idx_beats_chunk_order ON audio_beats(chunk_id, beat_order);
CREATE INDEX IF NOT EXISTS idx_beats_job_status ON audio_beats(job_id, status);
CREATE INDEX IF NOT EXISTS idx_beats_content_hash ON audio_beats(content_hash);
CREATE INDEX IF NOT EXISTS idx_aliases_job_norm ON character_aliases(job_id, alias_normalized);
CREATE INDEX IF NOT EXISTS idx_llm_calls_chunk_stage ON llm_calls(chunk_id, stage);
CREATE INDEX IF NOT EXISTS idx_audio_renders_hash ON audio_renders(content_hash);
CREATE INDEX IF NOT EXISTS idx_stage_events_job_created ON stage_events(job_id, created_at);
CREATE INDEX IF NOT EXISTS idx_chapters_job_index ON chapters(job_id, chapter_index);
