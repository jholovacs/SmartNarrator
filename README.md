# SmartNarrator

Local, offline-first, resumable agentic audiobook production pipeline.

## Status

Phases 0–6 and MCP are implemented. TTS defaults to a silent stub; set `tts.engine: indextts2` and run the companion IndexTTS server for real cloned voices with per-beat emotion.

## Setup

**New here?** [WORKFLOW.md](WORKFLOW.md) walks one story from manuscript to finished audiobook in Proof Studio: ingest, analysis, characters, beat editing, attribution, voices, preview, sign-off and building the book.

See [PREREQUISITES.md](PREREQUISITES.md) for required tools (Python 3.11+, uv, ffmpeg, make, an OpenAI-compatible LLM) and optional GPU TTS.

```bash
make setup                     # uv sync + config.yaml from config.example.yaml (kept if present)
make config FORCE_CONFIG=1 LLM_BASE_URL=http://localhost:11434/v1 LLM_MODEL=qwen3:14b
make check                     # python / uv / ffmpeg / LLM endpoint + models
make run                       # Proof Studio at http://127.0.0.1:8765/
```

`make run` opens on the **Projects** page: every job under `work/` with its stage, progress bars, last activity and last run, plus a form to ingest a new manuscript (`.txt`/`.md`/`.epub`). Each row's **⋯** menu renames, archives (hidden from the list and from the startup default; nothing moves on disk) or deletes a project (removes `work/<job_id>/` after you type its title to confirm). **Open** loads a project into the Proof/Voices/Finishing tabs (the header picker switches too; `JOB=<job_id>` preselects one). The **Pipeline** tab runs `resume`, `cast-voices`, `synth` and `master` through the CLI with live logs, and keeps a run history per project (command, duration, exit code, a one-line failure reason, and the full log) in `work/<job_id>/runs.jsonl`. Run `make help` for every target and variable.

## Usage

```bash
# Git Bash: use forward slashes in Windows paths
# Same manuscript bytes reuse the existing job (pass --force-new only if you mean it)
uv run smartnarrator ingest 'D:/path/to/story.txt'
uv run smartnarrator resume <job_id>
uv run smartnarrator status <job_id>
uv run smartnarrator normalize <job_id>
uv run smartnarrator export-review <job_id>
# edit work/<job_id>/review/*.yaml (assign voices in voice_*.yaml)
uv run smartnarrator import-review <job_id>
uv run smartnarrator approve <job_id>
uv run smartnarrator synth <job_id>
uv run smartnarrator master <job_id>
# optional: uv run smartnarrator master <job_id> --m4b

# Fix one line / one character without rebuilding everything:
# per-beat WAVs live in work/<job_id>/audio/cache/; assembly list in masters/*.parts.json
uv run smartnarrator synth <job_id> --character jenny --force
uv run smartnarrator synth <job_id> --beat <beat_id> --force
uv run smartnarrator master <job_id> --force

# Older projects: trim quote marks from beat edges; split beats over ~20 words
uv run smartnarrator trim-beats <job_id>
uv run smartnarrator split-long-beats <job_id>
uv run smartnarrator director-audit <job_id>   # Director pass over every dialogue beat
```

Mastering needs `ffmpeg` on PATH (or `SMARTNARRATOR_FFMPEG`) for loudnorm and M4B. Without it, chapter WAVs are still written via a passthrough backend for local smoke tests.

## IndexTTS-2 voices (vendored)

IndexTTS lives under `vendor/index-tts` (cloned by setup; weights not committed).

```bash
# One-time: clone + install GPU deps into vendor/index-tts/.venv
uv run smartnarrator indextts-setup

# One-time: download IndexTTS-2.5 weights into vendor/index-tts/checkpoints
uv run smartnarrator indextts-setup --skip-clone --skip-sync --download-model 2.5

# Start the TTS server (separate terminal)
uv run smartnarrator indextts-serve
```

`config.yaml` already points at `engine: indextts2` / `http://127.0.0.1:9880`.

The IndexTTS and VoiceDesign servers can also run on another machine (for example an Apple Silicon Mac): `make serve-tts SERVE_HOST=0.0.0.0` and `make serve-voicedesign SERVE_HOST=0.0.0.0` there, then `make config FORCE_CONFIG=1 TTS_ENDPOINT=http://<host>:9880 VOICEDESIGN_ENDPOINT=http://<host>:9881` here. Audio is sent over HTTP, so no shared folders are needed. LLM roles (`llm`, `director`, `casting`, `normalize`, `proof`) can likewise point at separate OpenAI-compatible servers (`DIRECTOR_BASE_URL=...`, `CASTING_BASE_URL=...`) or a `base_urls` pool of servers for horizontal scaling. See [PREREQUISITES.md](PREREQUISITES.md#running-the-tts-engines-on-another-machine).

Characters need a short reference WAV on each `voice_profiles.reference_audio_path`. Beat `tenor_mood_tone` / `delivery_notes` drive emotion. Assign in review → `import-review` → `approve` → `synth`.

Supported inputs: `.txt`, `.md`, `.epub`.

Jobs live under `work/<job_id>/` (`source.txt`, `pipeline.db`, `events.jsonl`, `review/`). After analysis, chunks are `PASS2_DONE` and the job is `awaiting_review`.

Watch progress:

```bash
uv run smartnarrator status <job_id>
tail -f work/<job_id>/events.jsonl
```

## MCP (Cursor)

Project MCP config is in [`.cursor/mcp.json`](.cursor/mcp.json). After reload, the `smartnarrator` server exposes tools like `get_status`, `list_chunks`, `get_chunk_detail`, `get_events`, `resume_job` (defaults to 1 chunk), `request_stop`, `requeue_chunks`, `normalize`, `export_review`, `import_review`, `approve`, `synth`, `master`, and `set_llm_model`.

```bash
uv run smartnarrator mcp
```

## Tests

```bash
make test
```
