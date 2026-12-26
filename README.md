# SmartNarrator

Local, offline-first, resumable agentic audiobook production pipeline.

## Status

Phases 0–6 and MCP are implemented. TTS defaults to a silent stub; set `tts.engine: indextts2` and run the companion IndexTTS server for real cloned voices with per-beat emotion.

## Setup

**New here?** [WORKFLOW.md](WORKFLOW.md) walks one story from manuscript to finished audiobook in Proof Studio: ingest, analysis, characters, beat editing, attribution, voices, preview, sign-off and building the book.

See [PREREQUISITES.md](PREREQUISITES.md) for required tools (Python 3.11+, uv, ffmpeg, make, an OpenAI-compatible LLM) and optional GPU TTS. [OPTIMIZATION.md](OPTIMIZATION.md) lists optional speed and memory settings for common machines: one NVIDIA GPU, a smaller GPU, an Apple Silicon Mac, Ollama with MLX models, engines on another machine, and CPU-only.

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
uv run smartnarrator direct-acting <job_id>    # Acting coach: performance note + stress marks per dialogue beat (see WORKFLOW)
```

Mastering needs `ffmpeg` on PATH (or `SMARTNARRATOR_FFMPEG`) for loudnorm and M4B. Without it, chapter WAVs are still written via a passthrough backend for local smoke tests.

## Speech engines (IndexTTS-2.5 and Qwen3-TTS, vendored)

Real voices come from two open models installed under `vendor/` (cloned by setup; weights not committed). Everything can run on one computer with an NVIDIA GPU (12 GB runs both engines) or an Apple Silicon Mac:

```bash
make setup-engines        # one time: both engines + models (~20 GB download)
make serve-engines        # second terminal: both servers; Ctrl+C stops them
make config FORCE_CONFIG=1 TTS_ENGINE=indextts2 TTS_ENDPOINT=local VOICEDESIGN_ENDPOINT=http://127.0.0.1:9881 ACTING=1
make check
```

`make serve-engines` picks CUDA, then Apple Metal, then the CPU; choose explicitly with `TTS_DEVICE=cuda:1` / `VOICEDESIGN_DEVICE=cpu`, and `FULL_PRECISION=1` for float32. [PREREQUISITES.md](PREREQUISITES.md#speech-engines-real-voices) has the step-by-step guide, hardware sizes and options for smaller GPUs. Optional tuning for each of those setups is in [OPTIMIZATION.md](OPTIMIZATION.md).

As an advanced setup the engines can run on another machine (for example a Mac Studio): `make serve-engines SERVE_HOST=0.0.0.0` there, then `make config FORCE_CONFIG=1 TTS_ENDPOINT=http://<host>:9880 VOICEDESIGN_ENDPOINT=http://<host>:9881` here. Audio is sent over HTTP, so no shared folders are needed. LLM roles (`llm`, `director`, `casting`, `normalize`, `proof`) can likewise point at separate OpenAI-compatible servers (`DIRECTOR_BASE_URL=...`, `CASTING_BASE_URL=...`) or a `base_urls` pool of servers for horizontal scaling. See [PREREQUISITES.md](PREREQUISITES.md#running-the-engines-on-another-machine).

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
