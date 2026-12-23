# Prerequisites

Everything SmartNarrator needs before `make setup`. Run `make check` at any time to verify.

## Required

| Tool | Version | Install |
|------|---------|---------|
| Python | 3.11+ | `uv` downloads a matching interpreter during `make setup` (pinned in `.python-version`) |
| [uv](https://docs.astral.sh/uv/getting-started/installation/) | recent | `pip install uv`, `winget install astral-sh.uv`, or `curl -LsSf https://astral.sh/uv/install.sh \| sh` |
| ffmpeg | any recent build | `winget install Gyan.FFmpeg`, `brew install ffmpeg`, `apt install ffmpeg` |
| make | GNU make | Windows: `winget install GnuWin32.Make` (add `C:\Program Files (x86)\GnuWin32\bin` to `PATH`), `choco install make`, or `scoop install make`. macOS/Linux: preinstalled or via the package manager |
| LLM endpoint | OpenAI-compatible `/v1` | [Ollama](https://ollama.com) locally (`ollama pull qwen3:14b`), or any hosted/self-hosted OpenAI-compatible server |

`ffmpeg` should be on `PATH`. If it is not, set `SMARTNARRATOR_FFMPEG=/path/to/ffmpeg`; on Windows the usual winget and `C:\ffmpeg\bin` locations are found automatically.

The LLM endpoint is used for manuscript analysis (attribution, director/emotion tagging), heteronym normalization, Proof Studio's assistant, and AI voice casting. Any model the server lists under `GET /v1/models` works; 14B-class instruct models are a good baseline. Hosted endpoints that need a key use `llm.api_key` (sent as a Bearer token).

To scale horizontally across machines:

- **Different LLM roles on different servers**: set `director.base_url`, `casting.base_url`, `proof.base_url`, or `normalize.llm_base_url` (and optional `api_key` / `model_name`). Any `null` field inherits from `llm`:
  ```
  make config FORCE_CONFIG=1 LLM_BASE_URL=http://10.10.26.10:11434/v1 DIRECTOR_BASE_URL=http://10.10.26.11:11434/v1 CASTING_BASE_URL=http://10.10.26.12:11434/v1
  make check
  ```
  Pass `DIRECTOR_BASE_URL=default` (or `CASTING_BASE_URL=default`) to switch a role back to inheriting `llm.base_url`.
- **Multiple servers for the same role**: pass comma-separated URLs (or a `base_urls:` list in `config.yaml`) when two or more servers host the same model; concurrent calls automatically spread across the least-busy server and fail over on connection errors.

**No `make`?** Each target is one or two commands you can run in PowerShell directly:

```powershell
uv sync --extra nlp                                    # make setup (dependencies)
uv run --no-project python tools/make_helper.py config # make setup (config.yaml)
uv run --no-project python tools/make_helper.py check  # make check
.venv/Scripts/python.exe -m pytest -q                  # make test
.venv/Scripts/python.exe -m smartnarrator.cli proof --port 8765   # make run
```

## Optional: GPU text-to-speech

Real voices need a GPU: an NVIDIA card with a working CUDA driver, or an Apple Silicon Mac (Metal/MPS). That GPU can be on this computer or on another machine on your network (see below). Each engine lives in its own isolated venv under `vendor/` so its heavy dependencies never touch the main environment.

| Engine | Used for | Setup |
|--------|----------|-------|
| IndexTTS-2.5 (`vendor/index-tts`) | Narration with cloned voices and per-beat emotion | `make setup-indextts`, then `make setup-indextts INDEXTTS_ARGS="--skip-clone --skip-sync --download-model 2.5"` for weights |
| Qwen3-TTS-12Hz-1.7B-VoiceDesign (`vendor/qwen-tts`) | AI voice casting (designing reference voices from text) | `make setup-qwen-tts QWEN_TTS_ARGS=--download-model` |

With ~12 GB of VRAM, run **one TTS server at a time**: cast voices with Qwen first, stop it, then start IndexTTS (`uv run smartnarrator indextts-serve`) for synthesis. Without a GPU, the pipeline still runs end to end with the silent `stub` engine, which is useful for checking analysis and proofing.

### Running the TTS engines on another machine

Both engines can run on a different computer, for example a Mac Studio that also hosts Ollama, so this machine's GPU stays free (or you need no GPU here at all). It is optional; by default everything runs locally.

On the **TTS machine** (clone this repo there too):

```
make setup
make setup-indextts INDEXTTS_ARGS="--download-model 2.5"
make setup-qwen-tts QWEN_TTS_ARGS=--download-model
make serve-tts SERVE_HOST=0.0.0.0           # IndexTTS on port 9880
make serve-voicedesign SERVE_HOST=0.0.0.0   # VoiceDesign on port 9881 (separate terminal)
```

On a Mac both pick the Apple GPU (MPS) automatically; on Linux/Windows they use CUDA. Install `ffmpeg` there too (`brew install ffmpeg`). The first IndexTTS start downloads a few helper models and can take several minutes.

To keep the servers running across reboots, use a LaunchAgent if someone stays logged in to the Mac's desktop. On a headless Mac (nobody logged in) LaunchAgents never start: use a LaunchDaemon with `UserName` set, or a cron `@reboot` entry.

On the **SmartNarrator machine**:

```
make config FORCE_CONFIG=1 TTS_ENDPOINT=http://192.168.1.50:9880 VOICEDESIGN_ENDPOINT=http://192.168.1.50:9881
make check    # shows whether both servers are reachable and ready
```

Prefer the TTS machine's IP address: Windows often cannot resolve `.local` (mDNS) hostnames from Python.

Reference clips and finished audio travel over HTTP (`tts.transfer: auto` uploads whenever the endpoint is not localhost), so no shared folders are needed. `VOICEDESIGN_ENDPOINT=local` switches casting back to this machine. The Voices tab shows where each engine runs.

The servers have no authentication: bind them to your LAN only, never to the internet. A server bound to a network address also refuses raw file paths unless started with `--allow-paths` (only for a filesystem shared between trusted machines).

## Optional: spaCy

`use_spacy: true` (the default) improves speaker attribution with spaCy's `en_core_web_sm`. `make setup` installs it through the `nlp` extra; use `make setup WITH_SPACY=0` to skip it, and SmartNarrator falls back to its regex heuristics.

## Quickstart

```bash
# 1. Install dependencies and create config.yaml (never overwrites an existing one)
make setup

# 2. Point it at your LLM endpoint and models (FORCE_CONFIG=1 edits an existing config.yaml)
make config FORCE_CONFIG=1 LLM_BASE_URL=http://localhost:11434/v1 LLM_MODEL=qwen3:14b
make check

# 3. Open Proof Studio and ingest a manuscript from the Projects tab
make run            # http://127.0.0.1:8765/
```

Then follow [WORKFLOW.md](WORKFLOW.md) for the full process from manuscript to finished audiobook.
