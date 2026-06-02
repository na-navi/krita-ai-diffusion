"""HTTP API server for external control of Krita AI Diffusion.

Uses only stdlib (http.server) to avoid dependency on aiohttp
which is not bundled with the Krita plugin.

Runs on port 8900 by default.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import traceback
from datetime import datetime, timezone
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse, parse_qs

from . import pi_api_bridge, pi_external
from .style import Styles
from .util import client_logger as log


# ---------------------------------------------------------------------------
# Audit log
# ---------------------------------------------------------------------------

_AUDIT_PATH = Path(__file__).resolve().parent / ".pi_api_audit.jsonl"


def _audit_log(entry: dict) -> None:
    """Append one JSONL line to the audit log. Best-effort; never raises."""
    try:
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        with open(_AUDIT_PATH, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass  # audit failure must never break the API

_PORT = 8900
_server: HTTPServer | None = None
_server_thread: threading.Thread | None = None
_running: bool = False


def is_running() -> bool:
    return _running


def _get_port() -> int:
    from .settings import settings
    return settings.pi_api_port


# NOTE: This module no longer reaches into Qt or Krita state directly.
# All Krita / model access goes through pi_api_bridge so it happens on the
# main Qt thread. The two helpers below are kept only for handlers that have
# not yet been migrated (none, as of Step 2) -- they are intentionally
# unused so any new call site is easy to spot in review.
_SNAPSHOT_TIMEOUT = 2.0
_IMAGE_TIMEOUT = 5.0


class ApiResponse:
    @staticmethod
    def ok(data: dict | None = None) -> tuple[bytes, int, str]:
        body = {"status": "ok"}
        if data:
            body["data"] = data
        return json.dumps(body, ensure_ascii=False).encode("utf-8"), 200, "application/json"

    @staticmethod
    def error(message: str, code: int = 400) -> tuple[bytes, int, str]:
        body = {"status": "error", "error": message}
        return json.dumps(body, ensure_ascii=False).encode("utf-8"), code, "application/json"

    @staticmethod
    def image(data: bytes, fmt: str = "png") -> tuple[bytes, int, str]:
        return data, 200, f"image/{fmt}"


class PiApiHandler(BaseHTTPRequestHandler):
    """HTTP request handler for pi API."""

    def log_message(self, format, *args):
        log.info(f"[pi API] {args[0] if args else format}")

    def _send_response(self, data: bytes, code: int, content_type: str):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(data)

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length", 0))
        return self.rfile.read(length) if length > 0 else b""

    def _parse_query(self) -> dict:
        parsed = urlparse(self.path)
        return {k: v[0] for k, v in parse_qs(parsed.query).items()}

    def _get_route(self) -> str:
        return urlparse(self.path).path.rstrip("/")

    # ------------------------------------------------------------------
    # GET routes
    # ------------------------------------------------------------------

    def do_GET(self):
        route = self._get_route()
        ts_start = datetime.now(timezone.utc)
        try:
            if route == "/api/status":
                data, code, ct = self._handle_status()
            elif route == "/api/styles":
                data, code, ct = self._handle_styles()
            elif route == "/api/prompt":
                data, code, ct = self._handle_prompt()
            elif route == "/api/canvas":
                data, code, ct = self._handle_canvas()
            elif route == "/api/result":
                data, code, ct = self._handle_result()
            elif route == "/api/jobs":
                data, code, ct = self._handle_jobs()
            elif route == "/api/capabilities":
                data, code, ct = self._handle_capabilities()
            elif route == "/api/snapshot":
                data, code, ct = self._handle_snapshot()
            elif route == "/api/mode":
                data, code, ct = self._handle_get_mode()
            else:
                data, code, ct = ApiResponse.error("Not found", 404)
        except Exception as e:
            log.error(f"[pi API] GET {route} error: {e}")
            data, code, ct = ApiResponse.error(str(e), 500)

        self._send_response(data, code, ct)
        elapsed = (datetime.now(timezone.utc) - ts_start).total_seconds() * 1000
        _audit_log({
            "ts": ts_start.isoformat(),
            "method": "GET",
            "path": route,
            "status": code,
            "bytes": len(data),
            "elapsed_ms": round(elapsed, 1),
            "ip": self.client_address[0],
        })

    # ------------------------------------------------------------------
    # POST routes
    # ------------------------------------------------------------------

    def do_POST(self):
        route = self._get_route()
        ts_start = datetime.now(timezone.utc)
        body_raw = b""
        try:
            if route == "/api/generate":
                body_raw = self._read_body()
                data, code, ct = self._handle_generate(body_raw)
            elif route == "/api/mode":
                body_raw = self._read_body()
                data, code, ct = self._handle_set_mode(body_raw)
            elif route == "/api/prepare":
                body_raw = self._read_body()
                data, code, ct = self._handle_prepare(body_raw)
            elif route == "/api/trigger":
                body_raw = self._read_body()
                data, code, ct = self._handle_trigger(body_raw)
            elif route == "/api/prompt":
                body_raw = self._read_body()
                data, code, ct = self._handle_set_prompt(body_raw)
            else:
                data, code, ct = ApiResponse.error("Not found", 404)
        except Exception as e:
            log.error(f"[pi API] POST {route} error: {e}")
            data, code, ct = ApiResponse.error(str(e), 500)

        self._send_response(data, code, ct)
        elapsed = (datetime.now(timezone.utc) - ts_start).total_seconds() * 1000
        entry = {
            "ts": ts_start.isoformat(),
            "method": "POST",
            "path": route,
            "status": code,
            "bytes": len(data),
            "elapsed_ms": round(elapsed, 1),
            "ip": self.client_address[0],
        }
        if body_raw:
            entry["body_hash"] = hashlib.md5(body_raw).hexdigest()[:8]
        _audit_log(entry)

    # ------------------------------------------------------------------
    # OPTIONS (CORS preflight)
    # ------------------------------------------------------------------

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    # ==================================================================
    # Handler implementations
    # ==================================================================

    def _handle_status(self):
        snap = pi_api_bridge.request_snapshot(timeout=_SNAPSHOT_TIMEOUT)
        if snap.get("error"):
            return ApiResponse.error(f"snapshot failed: {snap['error']}", 503)
        m = snap.get("model") or {}

        data = {
            # Connection state is not yet routed through the bridge; keep a
            # conservative placeholder so existing clients still see the key.
            "connection": "unknown",
            "has_document": bool(m.get("has_document")),
        }

        if not m.get("has_document"):
            data["jobs"] = {"queued": 0, "executing": 0, "finished": 0}
            return ApiResponse.ok(data)

        data["document"] = m.get("document")
        data["style"] = m.get("style")
        data["workspace"] = m.get("workspace")
        data["strength"] = m.get("strength")
        data["seed"] = m.get("seed")
        data["error"] = m.get("error")
        jobs = m.get("jobs") or {}
        data["jobs"] = {
            "queued": jobs.get("queued", 0),
            "executing": jobs.get("executing", 0),
            "finished": jobs.get("finished", 0),
        }

        return ApiResponse.ok(data)

    def _handle_prompt(self):
        snap = pi_api_bridge.request_snapshot(timeout=_SNAPSHOT_TIMEOUT)
        if snap.get("error"):
            return ApiResponse.error(f"snapshot failed: {snap['error']}", 503)
        m = snap.get("model") or {}
        if not m.get("has_document"):
            return ApiResponse.error("No active document", 404)
        prompt = _prompt_from_model_snapshot(m)
        if prompt is None:
            return ApiResponse.error("Prompt fields are not available", 404)
        return ApiResponse.ok(prompt)

    def _handle_set_prompt(self, body: bytes):
        try:
            data = json.loads(body) if body else {}
        except json.JSONDecodeError:
            return ApiResponse.error("Invalid JSON body")
        fields, reason = _validate_prompt_update(data)
        if fields is None:
            return ApiResponse.error(reason)
        result = pi_api_bridge.request_set_prompt({"fields": fields}, timeout=_SNAPSHOT_TIMEOUT)
        if result.get("error"):
            code = int(result.get("http_code", 400))
            return ApiResponse.error(result["error"], code)
        payload = result.get("data") or {}
        code = int(result.get("http_code", 200))
        if code != 200:
            return ApiResponse.error(str(payload), code)
        return ApiResponse.ok(payload)

    def _handle_styles(self):
        styles_list = Styles.list()
        styles_data = []
        for s in styles_list.filtered():
            styles_data.append({
                "name": s.name,
                "filename": s.filename,
                "architecture": s.architecture.value if s.architecture else "auto",
                "checkpoints": s.checkpoints,
                "sampler": s.sampler,
                "sampler_steps": s.sampler_steps,
                "cfg_scale": s.cfg_scale,
            })
        return ApiResponse.ok({"styles": styles_data, "count": len(styles_data)})

    def _handle_canvas(self):
        result = pi_api_bridge.request_image("canvas", timeout=_IMAGE_TIMEOUT)
        if result.get("error"):
            code = int(result.get("http_code", 400))
            return ApiResponse.error(result["error"], code)
        data = result.get("bytes")
        ct = result.get("content_type", "image/png")
        if not data:
            return ApiResponse.error("canvas returned no bytes", 500)
        fmt = ct.split("/", 1)[1] if "/" in ct else "png"
        return ApiResponse.image(data, fmt)

    def _handle_result(self):
        query = self._parse_query()
        params = {
            "index": int(query.get("index", "0")),
        }
        job_id = query.get("job_id")
        if job_id:
            params["job_id"] = job_id

        result = pi_api_bridge.request_image("result", params=params, timeout=_IMAGE_TIMEOUT)
        if result.get("error"):
            code = int(result.get("http_code", 400))
            return ApiResponse.error(result["error"], code)
        data = result.get("bytes")
        ct = result.get("content_type", "image/png")
        if not data:
            return ApiResponse.error("result returned no bytes", 500)
        fmt = ct.split("/", 1)[1] if "/" in ct else "png"
        return ApiResponse.image(data, fmt)

    def _handle_jobs(self):
        snap = pi_api_bridge.request_snapshot(timeout=_SNAPSHOT_TIMEOUT)
        if snap.get("error"):
            return ApiResponse.error(f"snapshot failed: {snap['error']}", 503)
        m = snap.get("model") or {}
        if not m.get("has_document"):
            return ApiResponse.ok({
                "queued": 0,
                "executing": 0,
                "progress": 0.0,
                "finished": [],
                "has_document": False,
            })
        jobs = m.get("jobs") or {}
        return ApiResponse.ok({
            "queued": jobs.get("queued", 0),
            "executing": jobs.get("executing", 0),
            "progress": jobs.get("progress", 0.0),
            "finished": jobs.get("recent", []),
            "has_document": True,
        })

    # ------------------------------------------------------------------
    # Step 2 new endpoints: capabilities / snapshot / mode
    # ------------------------------------------------------------------

    def _handle_capabilities(self):
        return ApiResponse.ok(pi_external.capabilities())

    def _handle_snapshot(self):
        # Combine the external (pure Python) store and the Qt model snapshot.
        snap = pi_api_bridge.request_snapshot(timeout=_SNAPSHOT_TIMEOUT)
        merged = {
            "pi_external": pi_external.store.snapshot(),
            "model": snap.get("model"),
        }
        if snap.get("error"):
            merged["snapshot_error"] = snap["error"]
        return ApiResponse.ok(merged)

    def _handle_prepare(self, body: bytes):
        try:
            data = json.loads(body) if body else {}
        except json.JSONDecodeError:
            return ApiResponse.error("Invalid JSON body")
        if not isinstance(data, dict):
            return ApiResponse.error("Body must be a JSON object")
        result = pi_api_bridge.request_prepare(data, timeout=_SNAPSHOT_TIMEOUT)
        if result.get("error"):
            code = int(result.get("http_code", 400))
            return ApiResponse.error(result["error"], code)
        payload = result.get("data") or {}
        code = int(result.get("http_code", 200))
        if code != 200:
            return ApiResponse.error(str(payload), code)
        return ApiResponse.ok(payload)

    def _handle_trigger(self, body: bytes):
        try:
            data = json.loads(body) if body else {}
        except json.JSONDecodeError:
            return ApiResponse.error("Invalid JSON body")
        if not isinstance(data, dict):
            return ApiResponse.error("Body must be a JSON object")
        result = pi_api_bridge.request_trigger(data, timeout=_SNAPSHOT_TIMEOUT)
        if result.get("error"):
            code = int(result.get("http_code", 400))
            return ApiResponse.error(result["error"], code)
        payload = result.get("data") or {}
        code = int(result.get("http_code", 202))
        body_json = json.dumps({"status": "ok", "data": payload}).encode("utf-8")
        return body_json, code, "application/json"

    def _handle_get_mode(self):
        return ApiResponse.ok({"mode": pi_external.store.get_mode()})

    def _handle_set_mode(self, body: bytes):
        try:
            data = json.loads(body) if body else {}
        except json.JSONDecodeError:
            return ApiResponse.error("Invalid JSON body")
        mode = data.get("mode")
        if not isinstance(mode, str):
            return ApiResponse.error("body must contain string field 'mode'")
        ok, value = pi_external.store.set_mode(mode)
        if not ok:
            return ApiResponse.error(value)
        log.info(f"[pi API] mode set to {value!r} (session only)")
        return ApiResponse.ok({"mode": value})

    def _handle_generate(self, body: bytes):
        del body  # intentionally not parsed; do not touch Qt state from here
        log.warning(
            "[pi API] POST /api/generate is gone (410). "
            "Use POST /api/prepare + POST /api/trigger (planned)."
        )
        return ApiResponse.error(
            "POST /api/generate has been removed. "
            "Use POST /api/prepare + POST /api/trigger (planned).",
            410,
        )


def _prompt_from_model_snapshot(model: dict) -> dict | None:
    prompt = model.get("prompt")
    if not isinstance(prompt, dict):
        return None

    data = {
        "positive": str(prompt.get("positive", "") or ""),
        "negative": str(prompt.get("negative", "") or ""),
    }
    if "negative_enabled" in prompt:
        data["negative_enabled"] = bool(prompt.get("negative_enabled"))
    for key in ("seed", "strength", "style", "workspace"):
        if key in model and model[key] is not None:
            data[key] = model[key]
    return data


def _validate_prompt_update(raw: object) -> tuple[dict[str, str] | None, str]:
    if not isinstance(raw, dict):
        return None, "Body must be a JSON object"
    extra = sorted(key for key in raw if key not in {"positive", "negative"})
    if extra:
        return None, f"fields not allowed: {extra}"
    fields: dict[str, str] = {}
    for key in ("positive", "negative"):
        if key in raw:
            value = raw[key]
            if not isinstance(value, str):
                return None, f"field {key!r} must be string"
            fields[key] = value
    if not fields:
        return None, "body must contain 'positive' or 'negative'"
    return fields, "ok"


# ---------------------------------------------------------------------------
# Server lifecycle
# ---------------------------------------------------------------------------

def _run_server():
    global _server, _running
    port = _get_port()
    try:
        _running = True
        _server = HTTPServer(("127.0.0.1", port), PiApiHandler)
        log.info(f"[pi API] Listening on http://127.0.0.1:{port}")
        _server.serve_forever()
    except Exception as e:
        log.error(f"[pi API] Server error: {e}")
        traceback.print_exc()
    finally:
        _running = False


def start():
    """Start the API server in a background thread."""
    global _server_thread
    if _server_thread and _server_thread.is_alive():
        log.warning("[pi API] Already running")
        return

    _server_thread = threading.Thread(target=_run_server, daemon=True, name="pi-api-server")
    _server_thread.start()
    log.info("[pi API] Server thread started")


def stop():
    """Stop the API server."""
    global _server, _running
    _running = False
    if _server:
        _server.shutdown()
        _server = None
        log.info("[pi API] Server stopped")
