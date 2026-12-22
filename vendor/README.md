# Vendored engines

## IndexTTS (`vendor/index-tts`)

IndexTTS-2 / 2.5 is cloned here by setup (not committed — checkpoints are large).

```bash
# Clone + install GPU deps into vendor/index-tts/.venv
uv run smartnarrator indextts-setup

# Download model weights (~several GB)
uv run smartnarrator indextts-setup --skip-clone --skip-sync --download-model 2.5

# Serve (from vendor venv)
uv run smartnarrator indextts-serve
```

Then in `config.yaml`:

```yaml
tts:
  engine: indextts2
  endpoint: "http://127.0.0.1:9880"
```
