# Optimization options

SmartNarrator runs on Windows, macOS, and Linux, with an NVIDIA GPU, an Apple Silicon GPU, the CPU, or the speech engines on another machine. Nothing below is required. Each section is a common setup and the settings that help it. Start from [PREREQUISITES.md](PREREQUISITES.md); these notes only change speed and memory.

Check the result with `make check`. After changing `config.yaml`, restart Proof Studio and any command that is already running.

## One computer with an NVIDIA GPU

12 GB of video memory runs IndexTTS and VoiceDesign together. Leave the defaults:

```bash
make serve-engines
make config FORCE_CONFIG=1 TTS_ENGINE=indextts2 TTS_ENDPOINT=local VOICEDESIGN_ENDPOINT=http://127.0.0.1:9881 ACTING=1
```

`TTS_DEVICE=auto` picks CUDA. Half precision is the fast path; use `FULL_PRECISION=1` only if a card produces noise or errors in half precision.

With two NVIDIA cards, give each engine its own card:

```bash
make serve-engines TTS_DEVICE=cuda:0 VOICEDESIGN_DEVICE=cuda:1
```

## A smaller NVIDIA GPU

Under 12 GB, run one engine at a time. For synthesis, `make serve-tts` and `ACTING=0`. For casting, stop that server, run `make serve-voicedesign`, cast the voices, then switch back. The other option is to keep both servers up with VoiceDesign on the CPU:

```bash
make serve-engines VOICEDESIGN_DEVICE=cpu
```

Synthesis keeps the full GPU. Casting and acting are slower.

## One Apple Silicon Mac

The engines use the Apple GPU automatically (`mps`). 32 GB of unified memory is the practical minimum for both engines; more memory lets a large language model stay loaded beside them.

```bash
make serve-engines
make config FORCE_CONFIG=1 TTS_ENGINE=indextts2 TTS_ENDPOINT=local VOICEDESIGN_ENDPOINT=http://127.0.0.1:9881 ACTING=1
```

On a Mac the IndexTTS server exits and expects a restart once Metal memory passes `--max-mps-gb` (40 GB by default). Leave that limit in place on a 32–64 GB machine. On a machine with much more memory you can raise it when starting the server, but the engines and the language model share the same memory.

`tts.max_chunk_chars` (default 260) splits a long line into sentence-sized requests. A single request of a few hundred characters can exhaust memory on a Mac server. Lower it if the server dies on long beats. `0` disables the split.

Whisper runs in float32 on Apple GPUs. That is intentional: float16 garbles short clips on `mps`.

## Ollama on an Apple Silicon Mac

Ollama can serve a model in two ways. A GGUF tag, such as `qwen3:14b` or anything ending in `q4_K_M`, runs on llama.cpp. An MLX tag, such as `qwen3.8:27b-mlx`, runs on Apple's MLX engine and can use the matrix units in recent Apple GPUs. Confirm which one is loaded:

```bash
ollama ps
```

The `RUNNER` column says `mlx` or `llamacpp`. Pulling a tag that names a GGUF quantization keeps the llama.cpp build. A bare tag pulls the MLX build only when the library publishes one for that model.

On Ollama 0.40 the MLX runner rejects grammar-constrained JSON. `json_object` and `schema` return HTTP 501. For an MLX model set:

```yaml
llm:
  model_name: "qwen3.8:27b-mlx"
  json_mode: "prompt_only"
casting:
  model_name: "qwen3.8:27b-mlx"
  json_mode: "prompt_only"
acting:
  model_name: "your-strongest-mlx-model"
  json_mode: "prompt_only"
```

SmartNarrator still validates every reply against the schema and retries when the JSON is wrong. GGUF models can keep `json_mode: json_object`. Casting uses schema mode unless `casting.json_mode` is set.

SmartNarrator detects Ollama and asks it not to spend tokens on hidden reasoning. That applies to GGUF and MLX models. Other OpenAI-compatible servers are left unchanged.

Ollama's library does not publish an MLX build of every model. An abliterated or otherwise custom GGUF model stays on llama.cpp until you import a safetensors MLX copy with `ollama create`. Give that import the model's chat template and stop tokens; a bare `FROM` folder imports the weights with a plain prompt template, and chat replies then ignore the conversation format. After import, `ollama show <name>` should report the real parameter count and a quantization such as `int4`, and a short chat should return an answer rather than an error from the MLX runner.

The Apple Neural Engine is a separate chip from the GPU. Ollama, MLX, and the speech engines run on the GPU. There is no SmartNarrator setting that sends this work to the Neural Engine, and on recent high-end Apple GPUs the GPU is the faster of the two.

## Engines and the language model on another machine

This keeps the computer you work on free, or lets a machine with no GPU use a machine that has one. On the engine machine:

```bash
make serve-engines SERVE_HOST=0.0.0.0
```

On the machine running SmartNarrator, point at that host's IP address. Windows often cannot resolve `.local` names from Python.

```bash
make config FORCE_CONFIG=1 TTS_ENGINE=indextts2 TTS_ENDPOINT=http://192.168.1.50:9880 VOICEDESIGN_ENDPOINT=http://192.168.1.50:9881 ACTING=1 LLM_BASE_URL=http://192.168.1.50:11434/v1
```

Audio travels over HTTP. After updating SmartNarrator, update the repo on the engine machine and restart its servers.

If the language model and the speech engines share one GPU or one pool of unified memory, a large model loaded at a very long context can crowd the engines out. `llm.num_ctx: 8192` is enough for the pipeline's prompts. A custom Ollama model whose Modelfile sets `num_ctx` to 65536 keeps that larger context unless you create a copy with a smaller one. Check the loaded size with `ollama ps`.

## No GPU

The pipeline still runs. Use the silent stub engine to proof text, or run the speech engines on the CPU:

```bash
make serve-engines TTS_DEVICE=cpu VOICEDESIGN_DEVICE=cpu WHISPER_MODEL=openai/whisper-small
```

CPU synthesis is much slower, often tens of seconds or more per line. `openai/whisper-small` is the lighter speech-to-text model for spoken directions.

## Language-model throughput

Analysis, the director, normalization, Proof Studio's assistant, casting, and the acting coach can use different models and servers. A 14B-class instruct model is a reasonable baseline for attribution. The acting coach reads subtext, so give it the strongest model you can keep loaded. Set `acting.model_name` for that; `null` uses `llm.model_name`.

`director-audit` and `direct-acting` send two requests at a time (`--workers`, default 2). Extra workers help only when the server handles more than one request at once. Ollama does that when it was started with `OLLAMA_NUM_PARALLEL` greater than 1. Each parallel slot keeps its own context, so raise the setting only when the memory is free. On a server that handles one request at a time, leave `--workers` at 1 or 2.

Several servers that host the same model can share one role. Put the URLs in `base_url` as a comma-separated list, or in `base_urls`. Concurrent calls go to the least busy server and fail over when one is down.

`pipeline.analysis_mode: preparse` is the default. Quote and narration spans are found without the language model, and the model only resolves uncertain speakers and tags mood. `legacy` sends the whole chunk to the model and is slower. `pipeline.llm_mood_tagging: false` skips the mood call when you only need speakers.

## What to leave alone

- Keep `tts.transfer: auto`. It uploads audio when the engine is on another machine and uses local paths when the engine is on this one.
- Keep VoiceDesign pointed at the running server (`VOICEDESIGN_ENDPOINT=http://127.0.0.1:9881` or the remote URL). `local` loads a fresh copy of the model for every casting run.
- Keep spaCy installed. `WITH_SPACY=0` falls back to regex speaker tags and is a compatibility choice, not a speed choice.
- Do not raise `llm.timeout_s` to hide a slow model. A thinking model that ignores the reasoning switch, or a server that is swapping, needs the model or the memory fixed.
