# Krita AI Diffusion — Experimental HTTP API Fork

> **Experimental fork** of [Acly/krita-ai-diffusion](https://github.com/Acly/krita-ai-diffusion) with an opt-in HTTP API for external script control.
> NOT intended for upstream merge in its current form. Use at your own risk.

## What This Adds

A minimal HTTP API server (`http.server`, stdlib only) that runs inside the Krita plugin process. When enabled, external Python scripts (or any HTTP client) can:

- Query plugin status, styles, and jobs
- Read the current canvas as PNG
- Fetch generation results as PNG
- Set parameters (prompt, seed, style, strength) via `/api/prepare`
- Trigger generation via `/api/trigger`

### Demo

See the working proof-of-concept: [X post (narrativenavi)](https://x.com/narrativenavi/status/2059350192999350379)

## API Reference

Base URL: `http://127.0.0.1:8900`

All endpoints return JSON unless noted. CORS headers are included.

### GET Endpoints

| Endpoint | Description |
|----------|-------------|
| `GET /api/status` | Connection state, current document info, active style, workspace, strength, seed, job counts |
| `GET /api/styles` | List available style presets (name, architecture, checkpoints, sampler, cfg) |
| `GET /api/canvas` | Current canvas image as PNG (`image/png`) |
| `GET /api/result?index=N&job_id=ID` | Generation result image as PNG. `index` defaults to 0 (first result). |
| `GET /api/jobs` | Job queue status: queued/executing counts, progress, recent finished jobs |
| `GET /api/capabilities` | API version, allowed fields, list of implemented/planned/removed endpoints |
| `GET /api/snapshot` | Combined snapshot of external store + Qt model state |
| `GET /api/mode` | Current API mode (`manual` / `watch` / `auto`) |

### POST Endpoints

| Endpoint | Description |
|----------|-------------|
| `POST /api/prepare` | Set generation parameters as a pending request (see below) |
| `POST /api/trigger` | Fire generation (requires `mode=auto` and a pending request) |
| `POST /api/mode` | Set API mode. Body: `{"mode": "auto"}` |
| `POST /api/generate` | **Removed** (410 Gone). Use `prepare` + `trigger`. |

### `POST /api/prepare` — Set Parameters

```json
{
  "fields": {
    "positive": "a cat sitting on a windowsill",
    "negative": "blurry, low quality",
    "seed": 42,
    "style": "Anime - High Quality (NoobAI XL)",
    "strength": 0.7
  },
  "replace": false,
  "ttl_seconds": 30
}
```

**Allowed fields** (whitelisted):

| Field | Type | Notes |
|-------|------|-------|
| `positive` | string | Positive prompt |
| `negative` | string | Negative prompt |
| `seed` | int | Generation seed |
| `style` | string | Must match an existing style name (check `GET /api/styles`) |
| `strength` | float | 0.0–1.0 |

**Response** (200):

```json
{
  "status": "ok",
  "data": {
    "request_id": "abc123...",
    "document_id": "...",
    "fields": {...},
    "replace": false,
    "expires_at": 0
  }
}
```

Returns **409** if a pending request already exists (set `replace: true` to overwrite), or **400** for invalid fields.

### `POST /api/trigger` — Start Generation

```json
{}
```

Requires `mode=auto` and a valid pending request from `/api/prepare`.

**Response** (202):

```json
{
  "status": "ok",
  "data": {
    "request_id": "abc123...",
    "state": "scheduled"
  }
}
```

### Typical Workflow

```
1. GET  /api/status          → Confirm connection and active document
2. GET  /api/styles          → Find available style names
3. POST /api/mode            → {"mode": "auto"}
4. POST /api/prepare         → {"fields": {"positive": "...", "style": "..."}}
5. POST /api/trigger         → {}  (starts generation)
6. GET  /api/jobs            → Poll until finished > 0
7. GET  /api/result          → Fetch the generated image PNG
```

## Enabling the API

The API is **disabled by default**. It starts only when the environment variable `KRITA_AI_PI_API=1` is set at Krita launch time.

There is intentionally no settings toggle — persisting the API across restarts would let it stay open silently.

### Method 1: Environment Variable

```powershell
$env:KRITA_AI_PI_API = "1"
krita
```

### Method 2: PowerShell Launcher Script

```powershell
# From the scripts/ directory:
./krita_runtime.ps1 -Action launch -PiApi
```

This script also handles plugin deployment (copying modified files to the Krita pykrita directory) with the `-Action deploy` action.

### Runtime Script Actions

```powershell
./krita_runtime.ps1 -Action check         # Verify prerequisites
./krita_runtime.ps1 -Action deploy        # Deploy plugin files to pykrita
./krita_runtime.ps1 -Action deploy -PiApi # Deploy with API enabled
./krita_runtime.ps1 -Action launch        # Launch Krita with a new image
./krita_runtime.ps1 -Action launch -PiApi # Launch Krita with API enabled
./krita_runtime.ps1 -Action restore       # Restore original plugin from backup
./krita_runtime.ps1 -Action smoke         # Smoke test the API
./krita_runtime.ps1 -Action collect-logs  # Collect Krita + ComfyUI logs
```

## Architecture

```
External HTTP Client (krita-tools, curl, etc.)
        │
        ▼
┌─────────────────────────────────┐
│  pi_api.py  (HTTP server)       │  ← daemon thread, stdlib http.server
│  Port 8900, localhost only      │
└──────────────┬──────────────────┘
               │ PyQT signal (QueuedConnection)
               ▼
┌─────────────────────────────────┐
│  pi_api_bridge.py               │  ← thread-safe bridge
│  snapshot / image / prepare /   │
│  trigger requests               │
└──────────────┬──────────────────┘
               │ Runs on Qt main thread
               ▼
┌─────────────────────────────────┐
│  extension.py (collectors)      │  ← reads Krita/Qt state
│  model.py (generate hook)       │  ← injects pending params
└─────────────────────────────────┘
```

### Key Files

| File | Purpose |
|------|---------|
| `ai_diffusion/pi_api.py` | HTTP server, route handlers, audit log |
| `ai_diffusion/pi_api_bridge.py` | Qt signal bridge (HTTP thread ↔ main thread) |
| `ai_diffusion/pi_external.py` | Thread-safe data store (pending requests, mode, snapshots) |
| `ai_diffusion/extension.py` | Bridge construction, model/image collectors, prepare/trigger handlers |
| `ai_diffusion/model.py` | Hook in `_generate()` to consume pending API requests |
| `scripts/krita_runtime.ps1` | Windows deployment/launch script |

### Thread Safety

The HTTP server runs on a daemon thread. All Krita/Qt access goes through `PiApiBridge` via `Qt.QueuedConnection` signals, ensuring model reads and writes happen exclusively on the main thread. The external store (`pi_external.py`) uses a `threading.RLock` for its own state.

## Differences from Upstream

This fork is based on [Acly/krita-ai-diffusion](https://github.com/Acly/krita-ai-diffusion) `main` and adds:

- `pi_api.py`, `pi_api_bridge.py`, `pi_external.py` (new files)
- Modified `extension.py` (API startup/shutdown, collectors)
- Modified `model.py` (generate hook for pending requests)
- `scripts/krita_runtime.ps1` (deployment/launch helper)
- Minor changes to `settings.py` (API port config)

### Known Limitations

- **Fragile internal coupling**: The bridge reads model internals that may change across versions. Expect breakage on upstream updates.
- **Windows-only launcher**: `krita_runtime.ps1` is PowerShell. The API itself is platform-agnostic.
- **No authentication**: Listens on `127.0.0.1` only. Suitable for local use.
- **`/api/trigger` requires `mode=auto`**: There is no `watch` mode implementation yet. `manual` mode lets the user press the Generate button manually while API params are prepared.
- **Single document**: API operates on the active document only.

## Client Library

See [na-navi/krita-tools](https://github.com/na-navi/krita-tools) for a Python client that wraps this API with batch generation, txt2img pipelines, and AB comparison reports.

## License

Same as upstream: [MIT License](https://github.com/Acly/krita-ai-diffusion/blob/main/LICENSE).
