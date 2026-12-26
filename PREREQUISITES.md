# Prerequisites

Everything SmartNarrator needs before `make setup`. Run `make check` at any time to verify.

## Required

| Tool | Version | Install |
|------|---------|---------|
| Python | 3.11+ | `uv` downloads a matching interpreter during `make setup` (pinned in `.python-version`) |
| [uv](https://docs.astral.sh/uv/getting-started/installation/) | recent | `pip install uv`, `winget install astral-sh.uv`, or `curl -LsSf https://astral.sh/uv/install.sh \| sh` |
| ffmpeg | any recent build | `winget install Gyan.FFmpeg`, `brew install ffmpeg`, `apt install ffmpeg` |
| git | any | `winget install Git.Git`, `xcode-select --install`, `apt install git` (needed by `make setup-engines`) |
| make | GNU make | Windows: `winget install GnuWin32.Make` (add `C:\Program Files (x86)\GnuWin32\bin` to `PATH`), `choco install make`, or `scoop install make`. macOS/Linux: preinstalled or via the package manager |
| LLM endpoint | OpenAI-compatible `/v1` | [Ollama](https://ollama.com) locally (`ollama pull qwen3:14b`), or any hosted/self-hosted OpenAI-compatible server |

`ffmpeg` should be on `PATH`. If it is not, set `SMARTNARRATOR_FFMPEG=/path/to/ffmpeg`; on Windows the usual winget and `C:\ffmpeg\bin` locations are found automatically.

The LLM endpoint is used for manuscript analysis (attribution, director/emotion tagging), heteronym normalization, Proof Studio's assistant, and AI voice casting. Any model the server lists under `GET /v1/models` works; 14B-class instruct models are a good baseline. Hosted endpoints that need a key use `llm.api_key` (sent as a Bearer token).

When the server is Ollama, SmartNarrator detects it (`GET /api/version`) and asks it not to spend tokens on hidden reasoning. Other OpenAI-compatible servers are unchanged. On an Apple Silicon Mac, an Ollama model whose tag ends in `-mlx` runs on the MLX engine; a GGUF tag (`q4_K_M` and similar) stays on llama.cpp. Either works. Put the tag you pulled in `llm.model_name`. On Ollama 0.40 the MLX runner rejects grammar-constrained JSON (`json_object` and `schema` return HTTP 501), so set `llm.json_mode: prompt_only` for an MLX model. SmartNarrator still validates the reply against the schema. [OPTIMIZATION.md](OPTIMIZATION.md) collects these choices by machine: GPU size, Apple Silicon, a remote engine host, and CPU-only.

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

## Speech engines (real voices)

SmartNarrator speaks through two open models. Each is installed in its own environment under `vendor/`, so their heavy GPU dependencies never touch the main one.

| Engine | What it does | Needed for |
|--------|--------------|------------|
| IndexTTS-2.5 (`vendor/index-tts`) | Speaks every line in the character's cloned voice. Also converts acted lines into that voice, transcribes spoken directions (Whisper), and measures your recorded reads | Any real audio |
| Qwen3-TTS VoiceDesign 1.7B (`vendor/qwen-tts`) | Designs a voice from a written description, and acts out lines that have acting direction | AI voice casting, acting, voice commands |

Without them the pipeline still runs end to end with the silent `stub` engine, which is useful for checking analysis and proofing before you install anything heavy.

### Choose a setup

| Setup | What you need | Notes |
|-------|---------------|-------|
| **One computer with an NVIDIA GPU** (Windows or Linux) | 12 GB of video memory runs both engines at once. With 8 GB, run one engine at a time (see *Smaller GPUs*) | The usual setup. Tested on an RTX 4070 (12 GB): both engines plus speech-to-text used about 8.6 GB |
| **One Apple Silicon Mac** (M1 or later) | 32 GB or more of unified memory recommended for both engines | The Apple GPU (Metal) is used automatically |
| **No GPU** | Nothing extra | Use the `stub` engine, or run the engines on the CPU (`TTS_DEVICE=cpu VOICEDESIGN_DEVICE=cpu`). The CPU is much slower: expect tens of seconds or more per line |
| **Engines on another machine** (advanced) | A second computer with a GPU on your network | Keeps this computer's GPU free. See [Running the engines on another machine](#running-the-engines-on-another-machine) |

Disk space: about 31 GB in total. That is roughly 13 GB for the two engine environments, 12 GB of IndexTTS models (including Whisper), 4.3 GB for the Qwen model in the Hugging Face cache (`~/.cache/huggingface`), and 1.2 GB for the word aligner in the PyTorch cache (`~/.cache/torch`).

### One computer, step by step

1. **GPU driver.** NVIDIA: a recent driver (R570 or newer, which supports CUDA 12.8); `nvidia-smi` should list your card. You do not need to install the CUDA toolkit, because the engine environments bring their own CUDA libraries. Apple Silicon: nothing to install. Both engines are fetched with `git`, so it must be on `PATH` (`winget install Git.Git`, `xcode-select --install`, `apt install git`).
2. **Base setup**, if not done yet: `make setup`, then `make check`.
3. **Install the engines** (one time; about 20 GB of downloads, so allow 15 to 60 minutes):
   ```
   make setup-engines
   ```
   This clones IndexTTS into `vendor/index-tts`, builds its environment, and downloads the IndexTTS-2.5 weights, the Whisper speech-to-text model and the word aligner. It then builds `vendor/qwen-tts` and downloads the VoiceDesign model. Re-running it is safe: finished steps are quick.
4. **Start the engines** in a second terminal and leave it open:
   ```
   make serve-engines
   ```
   Both servers start together; **Ctrl+C** stops both. Loading takes about 30 seconds (the very first start can take several minutes while helper models download). The engines are ready when the log shows both `IndexTTS-2.5 ready` and `VoiceDesign ready`.
5. **Point SmartNarrator at them**:
   ```
   make config FORCE_CONFIG=1 TTS_ENGINE=indextts2 TTS_ENDPOINT=local VOICEDESIGN_ENDPOINT=http://127.0.0.1:9881 ACTING=1
   ```
   - `TTS_ENDPOINT=local` is the IndexTTS server on this machine (`http://127.0.0.1:9880`).
   - Pointing `VOICEDESIGN_ENDPOINT` at the running server makes voice casting reuse the model `serve-engines` already loaded. `VOICEDESIGN_ENDPOINT=local` instead starts a separate copy for each casting run, which only makes sense when no VoiceDesign server is running.
   - `ACTING=1` turns on acted dialogue and voice commands (see WORKFLOW.md). Leave it out, or use `ACTING=0`, for plain IndexTTS.
6. **Verify**: `make check` should show, among the other checks:
   ```
   [ ok ] tts server      indextts25 ready on cuda:0 at http://127.0.0.1:9880
   [ ok ] acting routes   IndexTTS has /perform, /transcribe and /analyze
   [ ok ] acting server   qwen3-tts-voicedesign ready on cuda:0 at http://127.0.0.1:9881
   [ ok ] voicedesign     qwen3-tts-voicedesign ready on cuda:0 at http://127.0.0.1:9881
   ```
   On a Mac the device is `mps`.
7. `make run` and open Proof Studio. The Voices tab shows where each engine runs.

Each time you work on audio, start `make serve-engines` before `make run`. Proofing and editing text do not need the engines.

### Choosing the GPU, precision and models

Pass these to `make serve-engines` (or `serve-tts` / `serve-voicedesign`):

| Variable | Default | Use |
|----------|---------|-----|
| `TTS_DEVICE` | `auto` | Device for IndexTTS and speech-to-text: `auto` picks CUDA, then Apple `mps`, then `cpu`. Or name one: `cuda:0`, `cuda:1`, `mps`, `cpu` |
| `VOICEDESIGN_DEVICE` | `auto` | The same for Qwen3-TTS VoiceDesign |
| `FULL_PRECISION` | `0` | `1` runs IndexTTS in float32. Half precision (bf16) is faster and uses less memory; only switch if a GPU produces noise or errors in half precision |
| `WHISPER_MODEL` | `openai/whisper-large-v3-turbo` | Speech-to-text for spoken directions. `openai/whisper-small` is lighter for CPU-only machines. Pass the same value to `make setup-engines` to download it ahead of time |
| `TTS_PORT`, `VOICEDESIGN_PORT` | `9880`, `9881` | Change if those ports are taken (then set `TTS_ENDPOINT` / `VOICEDESIGN_ENDPOINT` to match) |

Examples:

```
make serve-engines TTS_DEVICE=cuda:0 VOICEDESIGN_DEVICE=cuda:1   # two GPUs: one engine each
make serve-engines VOICEDESIGN_DEVICE=cpu                         # IndexTTS on the GPU, VoiceDesign on the CPU
make serve-engines TTS_DEVICE=cpu VOICEDESIGN_DEVICE=cpu WHISPER_MODEL=openai/whisper-small   # no GPU
```

Precision is chosen per device: half precision on CUDA, and float32 for anything that misbehaves in half precision on Apple GPUs (speech-to-text and VoiceDesign).

### Smaller GPUs

With less than 12 GB, run one engine at a time instead of `serve-engines`:

- For synthesis, run `make serve-tts`, and set `ACTING=0` (acting needs both engines for every line).
- For AI voice casting, stop it, run `make serve-voicedesign`, cast your voices on the Voices tab, then switch back to `make serve-tts`.
- Or keep both running with VoiceDesign on the CPU: `make serve-engines VOICEDESIGN_DEVICE=cpu`. Casting and acting get slower, but synthesis keeps the full GPU.

Signs you are out of memory: a server log shows `CUDA out of memory` (or the process stops), and `make check` reports the server as unreachable.

### Troubleshooting

- **`make check`: "the IndexTTS server ... is older than this repo"**: the server was started before you updated SmartNarrator. Stop `serve-engines` and start it again. For a server on another machine, update the repo there too.
- **"cannot reach http://127.0.0.1:9880"**: `make serve-engines` is not running, or is still loading; wait for the ready lines.
- **"Port already in use"** when starting: an old server is still running (close its terminal or end the `python` process), or pick other ports with `TTS_PORT=` / `VOICEDESIGN_PORT=`.
- **Speech-to-text returns nonsense on a Mac**: make sure the IndexTTS server is current; Whisper must run in float32 on Apple GPUs, which the current version does.
- **Firewall prompt** on start: only expected with `SERVE_HOST=0.0.0.0`. Allow it on private networks only.

### Running the engines on another machine

This is an advanced setup: both engines run on another computer on your network, for example a Mac Studio that also hosts Ollama. This computer's GPU stays free, or this computer needs no GPU at all.

On the **engine machine** (clone this repo there too, and install the required tools above plus `ffmpeg`):

```
make setup
make setup-engines
make serve-engines SERVE_HOST=0.0.0.0     # IndexTTS on port 9880, VoiceDesign on 9881
```

To keep the servers running across reboots, use a LaunchAgent on a Mac where someone stays logged in to the desktop. On a headless Mac (nobody logged in), LaunchAgents never start: use a LaunchDaemon with `UserName` set, or a cron `@reboot` entry. On Linux, use a systemd service. Whichever you use, have it restart the server when it exits: on a Mac, the IndexTTS server deliberately exits once Metal memory passes `--max-mps-gb` (40 GB by default), and relies on being restarted.

On the **SmartNarrator machine**:

```
make config FORCE_CONFIG=1 TTS_ENGINE=indextts2 TTS_ENDPOINT=http://192.168.1.50:9880 VOICEDESIGN_ENDPOINT=http://192.168.1.50:9881 ACTING=1
make check    # shows whether both servers are reachable, ready and current
```

Prefer the engine machine's IP address: Windows often cannot resolve `.local` (mDNS) hostnames from Python.

Reference clips and finished audio travel over HTTP (`tts.transfer: auto` uploads whenever the endpoint is not localhost), so no shared folders are needed. `TTS_ENDPOINT=local` and `VOICEDESIGN_ENDPOINT=http://127.0.0.1:9881` switch back to this machine. Acting uses the VoiceDesign server unless `tts.acting_endpoint` names a different Qwen3-TTS server.

After updating SmartNarrator, update the repo on the engine machine as well (`git pull`) and restart its servers: the IndexTTS server runs code from this repo (`tools/indextts2_server.py`, `tools/performance.py`).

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

# 3. Optional, for real voices (needs a GPU; see "Speech engines" above)
make setup-engines                      # one time
make serve-engines                      # in a second terminal, leave it running
make config FORCE_CONFIG=1 TTS_ENGINE=indextts2 TTS_ENDPOINT=local VOICEDESIGN_ENDPOINT=http://127.0.0.1:9881 ACTING=1
make check

# 4. Open Proof Studio and ingest a manuscript from the Projects tab
make run            # http://127.0.0.1:8765/
```

Then follow [WORKFLOW.md](WORKFLOW.md) for the full process from manuscript to finished audiobook.
