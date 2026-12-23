# SmartNarrator - environment setup, configuration and launch.
# Run `make help` for targets; see PREREQUISITES.md for what to install first.
# Recipes avoid shell-specific syntax so they work under sh and Windows cmd alike.

PORT ?= 8765
HOST ?= 127.0.0.1
OPEN ?= 1
JOB ?=
WITH_SPACY ?= 1
FORCE_CONFIG ?= 0

# LLM settings written into config.yaml by `make setup` / `make config`.
# Blank = keep the value already in config.yaml (or the example default).
# check/config recipes are silent (@) so LLM_API_KEY is never echoed.
LLM_BASE_URL ?=
LLM_API_KEY ?=
LLM_MODEL ?=
DIRECTOR_MODEL ?=
DIRECTOR_BASE_URL ?=
DIRECTOR_API_KEY ?=
CASTING_MODEL ?=
CASTING_BASE_URL ?=
CASTING_API_KEY ?=

# Speech engines. Blank = keep config.yaml. By default both run on this machine
# (make setup-engines, then make serve-engines). Advanced: point them at another machine
# (e.g. a Mac Studio) to keep this GPU free, see PREREQUISITES.md:
#   make config FORCE_CONFIG=1 TTS_ENDPOINT=http://192.168.1.50:9880 VOICEDESIGN_ENDPOINT=http://192.168.1.50:9881
# TTS_ENDPOINT=local / VOICEDESIGN_ENDPOINT=local switch back to this machine.
TTS_ENGINE ?=
TTS_ENDPOINT ?=
TTS_TRANSFER ?=
VOICEDESIGN_ENDPOINT ?=
# ACTING=1 turns on acted dialogue (Qwen3-TTS acts, IndexTTS converts); needs both engines.
ACTING ?=
# serve-* bind here; 0.0.0.0 accepts other machines on the LAN.
SERVE_HOST ?= 127.0.0.1
TTS_PORT ?= 9880
VOICEDESIGN_PORT ?= 9881
# GPU selection for serve-*: auto picks CUDA, else Apple Silicon (MPS), else CPU.
# Or name one: cuda:0, cuda:1, mps, cpu.
TTS_DEVICE ?= auto
VOICEDESIGN_DEVICE ?= auto
# FULL_PRECISION=1 runs IndexTTS in float32 (only for GPUs that misbehave in half precision).
FULL_PRECISION ?= 0
# Speech-to-text for voice commands; blank = openai/whisper-large-v3-turbo.
WHISPER_MODEL ?=

# Extra flags for the GPU TTS setup commands, e.g. INDEXTTS_ARGS="--download-model 2.5".
INDEXTTS_ARGS ?=
QWEN_TTS_ARGS ?=

ifeq ($(OS),Windows_NT)
  PY := .venv/Scripts/python.exe
else
  PY := .venv/bin/python
endif

truthy = $(filter 1 yes true YES TRUE,$(1))
SN := $(PY) -m smartnarrator.cli
HELPER := uv run --no-project --quiet python tools/make_helper.py
LLM_ARGS := "--llm-base-url=$(LLM_BASE_URL)" "--llm-api-key=$(LLM_API_KEY)" \
	"--llm-model=$(LLM_MODEL)" "--director-model=$(DIRECTOR_MODEL)" \
	"--director-base-url=$(DIRECTOR_BASE_URL)" "--director-api-key=$(DIRECTOR_API_KEY)" \
	"--casting-model=$(CASTING_MODEL)" "--casting-base-url=$(CASTING_BASE_URL)" \
	"--casting-api-key=$(CASTING_API_KEY)" "--tts-endpoint=$(TTS_ENDPOINT)" \
	"--tts-transfer=$(TTS_TRANSFER)" "--voicedesign-endpoint=$(VOICEDESIGN_ENDPOINT)" \
	"--tts-engine=$(TTS_ENGINE)" "--acting=$(ACTING)"
ENGINE_ARGS := --device $(TTS_DEVICE) $(if $(call truthy,$(FULL_PRECISION)),--full-precision,) \
	$(if $(WHISPER_MODEL),--whisper-model $(WHISPER_MODEL),)
SYNC_ARGS := $(if $(call truthy,$(WITH_SPACY)),--extra nlp,)
FORCE_ARGS := $(if $(call truthy,$(FORCE_CONFIG)),--force,)
OPEN_ARGS := $(if $(call truthy,$(OPEN)),,--no-open)

.DEFAULT_GOAL := help
.PHONY: help check setup sync config setup-engines setup-indextts setup-qwen-tts serve-engines serve-tts serve-voicedesign test run venv-check

help:
	$(info SmartNarrator make targets)
	$(info make check           verify python, uv, ffmpeg, the LLM endpoint and TTS servers)
	$(info make setup           uv sync + create config.yaml if missing)
	$(info make config          only create/update config.yaml)
	$(info make setup-engines   speech engines + models (IndexTTS-2.5 and Qwen3-TTS), one time)
	$(info make setup-indextts  only IndexTTS-2.5 under vendor/index-tts)
	$(info make setup-qwen-tts  only Qwen3-TTS VoiceDesign under vendor/qwen-tts)
	$(info make serve-engines   run both engine servers on this machine (Ctrl+C stops both))
	$(info make serve-tts       only the IndexTTS server (port $(TTS_PORT)))
	$(info make serve-voicedesign  only the VoiceDesign server (port $(VOICEDESIGN_PORT)))
	$(info make test            run the pytest suite)
	$(info make run             Proof Studio at http://$(HOST):$(PORT)/)
	$(info )
	$(info LLM vars:  LLM_BASE_URL LLM_API_KEY LLM_MODEL DIRECTOR_MODEL DIRECTOR_BASE_URL CASTING_MODEL CASTING_BASE_URL)
	$(info TTS vars:  TTS_ENGINE=indextts2|stub ACTING=1|0 TTS_ENDPOINT=url|local VOICEDESIGN_ENDPOINT=url|local TTS_TRANSFER=auto|path|upload)
	$(info GPU vars:  TTS_DEVICE=auto|cuda:0|mps|cpu VOICEDESIGN_DEVICE=... FULL_PRECISION=1 WHISPER_MODEL=id SERVE_HOST=0.0.0.0)
	$(info Options:   FORCE_CONFIG=1 WITH_SPACY=0 PORT=8765 HOST=127.0.0.1 OPEN=0 JOB=id)
	$(info Example:   make setup FORCE_CONFIG=1 LLM_MODEL=qwen3:14b)

check:
	@$(HELPER) check $(LLM_ARGS)

setup: sync config
	@echo Setup complete. Next: make check, then make run

sync:
	uv sync $(SYNC_ARGS)

config:
	@$(HELPER) config $(FORCE_ARGS) $(LLM_ARGS)

setup-engines: venv-check
	$(SN) indextts-setup --download-model 2.5 $(if $(WHISPER_MODEL),--whisper-model $(WHISPER_MODEL),) $(INDEXTTS_ARGS)
	$(SN) qwen-tts-setup --download-model $(QWEN_TTS_ARGS)
	@echo Engines installed. Next: make serve-engines (keep it running), then make check

setup-indextts: venv-check
	$(SN) indextts-setup $(INDEXTTS_ARGS)

setup-qwen-tts: venv-check
	$(SN) qwen-tts-setup $(QWEN_TTS_ARGS)

serve-engines: venv-check
	$(SN) engines-serve --host $(SERVE_HOST) --tts-port $(TTS_PORT) --voicedesign-port $(VOICEDESIGN_PORT) \
		--voicedesign-device $(VOICEDESIGN_DEVICE) $(ENGINE_ARGS)

serve-tts: venv-check
	$(SN) indextts-serve --host $(SERVE_HOST) --port $(TTS_PORT) $(ENGINE_ARGS)

serve-voicedesign: venv-check
	$(SN) voicedesign-serve --host $(SERVE_HOST) --port $(VOICEDESIGN_PORT) --device $(VOICEDESIGN_DEVICE)

test: venv-check
	$(PY) -m pytest -q

run: venv-check
	@echo Starting Proof Studio - open http://$(HOST):$(PORT)/ in your browser
	$(SN) proof $(JOB) --host $(HOST) --port $(PORT) $(OPEN_ARGS)

venv-check:
	$(if $(wildcard $(PY)),,$(error $(PY) not found - run "make setup" first))
