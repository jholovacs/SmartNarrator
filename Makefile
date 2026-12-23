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

# Where speech synthesis (IndexTTS) and VoiceDesign run. Blank = keep config.yaml.
# Point them at another machine (e.g. a Mac Studio) to keep this GPU free:
#   make config FORCE_CONFIG=1 TTS_ENDPOINT=http://mac-studio.local:9880 VOICEDESIGN_ENDPOINT=http://mac-studio.local:9881
# VOICEDESIGN_ENDPOINT=local switches back to vendor/qwen-tts on this machine.
TTS_ENDPOINT ?=
TTS_TRANSFER ?=
VOICEDESIGN_ENDPOINT ?=
# serve-tts / serve-voicedesign bind here; 0.0.0.0 accepts other machines on the LAN.
SERVE_HOST ?= 127.0.0.1
TTS_PORT ?= 9880
VOICEDESIGN_PORT ?= 9881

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
	"--tts-transfer=$(TTS_TRANSFER)" "--voicedesign-endpoint=$(VOICEDESIGN_ENDPOINT)"
SYNC_ARGS := $(if $(call truthy,$(WITH_SPACY)),--extra nlp,)
FORCE_ARGS := $(if $(call truthy,$(FORCE_CONFIG)),--force,)
OPEN_ARGS := $(if $(call truthy,$(OPEN)),,--no-open)

.DEFAULT_GOAL := help
.PHONY: help check setup sync config setup-indextts setup-qwen-tts serve-tts serve-voicedesign test run venv-check

help:
	$(info SmartNarrator make targets)
	$(info make check           verify python, uv, ffmpeg, the LLM endpoint and TTS servers)
	$(info make setup           uv sync + create config.yaml if missing)
	$(info make config          only create/update config.yaml)
	$(info make setup-indextts  optional GPU: IndexTTS-2.5 under vendor/index-tts)
	$(info make setup-qwen-tts  optional GPU: Qwen3-TTS VoiceDesign under vendor/qwen-tts)
	$(info make serve-tts       run the IndexTTS server (SERVE_HOST=0.0.0.0 for LAN clients))
	$(info make serve-voicedesign  run the VoiceDesign server (port $(VOICEDESIGN_PORT)))
	$(info make test            run the pytest suite)
	$(info make run             Proof Studio at http://$(HOST):$(PORT)/)
	$(info )
	$(info LLM vars:  LLM_BASE_URL LLM_API_KEY LLM_MODEL DIRECTOR_MODEL DIRECTOR_BASE_URL CASTING_MODEL CASTING_BASE_URL)
	$(info TTS vars:  TTS_ENDPOINT TTS_TRANSFER=auto|path|upload VOICEDESIGN_ENDPOINT=url|local)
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

setup-indextts: venv-check
	$(SN) indextts-setup $(INDEXTTS_ARGS)

setup-qwen-tts: venv-check
	$(SN) qwen-tts-setup $(QWEN_TTS_ARGS)

serve-tts: venv-check
	$(SN) indextts-serve --host $(SERVE_HOST) --port $(TTS_PORT)

serve-voicedesign: venv-check
	$(SN) voicedesign-serve --host $(SERVE_HOST) --port $(VOICEDESIGN_PORT)

test: venv-check
	$(PY) -m pytest -q

run: venv-check
	@echo Starting Proof Studio - open http://$(HOST):$(PORT)/ in your browser
	$(SN) proof $(JOB) --host $(HOST) --port $(PORT) $(OPEN_ARGS)

venv-check:
	$(if $(wildcard $(PY)),,$(error $(PY) not found - run "make setup" first))
