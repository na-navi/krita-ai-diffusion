"""HTTP API server for external control of Krita AI Diffusion.

Uses only stdlib (http.server) to avoid dependency on aiohttp
which is not bundled with the Krita plugin.

Runs on port 8900 by default.
"""

from __future__ import annotations

import io
import json
import threading
import traceback
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

from .style import Styles
from .util import client_logger as log

_PORT = 8900
_server: HTTPServer | None = None
_server_thread: threading.Thread | None = None
_running: bool = False


def is_running() -> bool:
    return _running


def _get_port() -> int:
    from .settings import settings
    return settings.pi_api_port


def _get_root():
    from .root import root
    return root


def _get_active_model():
    r = _get_root()
    return r.model_for_active_document()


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
        try:
            if route == "/api/status":
                data, code, ct = self._handle_status()
            elif route == "/api/styles":
                data, code, ct = self._handle_styles()
            elif route == "/api/canvas":
                data, code, ct = self._handle_canvas()
            elif route == "/api/result":
                data, code, ct = self._handle_result()
            elif route == "/api/jobs":
                data, code, ct = self._handle_jobs()
            else:
                data, code, ct = ApiResponse.error("Not found", 404)
        except Exception as e:
            log.error(f"[pi API] GET {route} error: {e}")
            data, code, ct = ApiResponse.error(str(e), 500)

        self._send_response(data, code, ct)

    # ------------------------------------------------------------------
    # POST routes
    # ------------------------------------------------------------------

    def do_POST(self):
        route = self._get_route()
        try:
            if route == "/api/generate":
                body = self._read_body()
                data, code, ct = self._handle_generate(body)
            else:
                data, code, ct = ApiResponse.error("Not found", 404)
        except Exception as e:
            log.error(f"[pi API] POST {route} error: {e}")
            data, code, ct = ApiResponse.error(str(e), 500)

        self._send_response(data, code, ct)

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
        r = _get_root()
        conn = r.connection
        model = _get_active_model()

        data = {
            "connection": conn.state.name if conn.state else "unknown",
            "has_document": model is not None,
        }

        if not model:
            data["jobs"] = {"queued": 0, "executing": 0, "finished": 0}
            return ApiResponse.ok(data)

        doc = model.document
        data["document"] = {
            "name": doc.filename or "Untitled",
            "width": doc.extent[0],
            "height": doc.extent[1],
        }
        data["style"] = model.style.name if model.style else None
        data["workspace"] = model.workspace.name if model.workspace else None
        data["strength"] = model.strength
        data["seed"] = model.seed
        data["error"] = str(model.error) if model.error and model.error.message else None
        from .jobs import JobState
        data["jobs"] = {
            "queued": model.jobs.count(JobState.queued),
            "executing": model.jobs.count(JobState.executing),
            "finished": model.jobs.count(JobState.finished),
        }

        return ApiResponse.ok(data)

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
        model = _get_active_model()
        if not model:
            return ApiResponse.error("No active document")

        from .image import Bounds
        extent = model.document.extent
        bounds = Bounds(0, 0, *extent)
        img = model.document.get_image(bounds)
        if img is None:
            return ApiResponse.error("Failed to get canvas image")

        buf = io.BytesIO()
        img.to_bytes(buf, format="PNG")
        return ApiResponse.image(buf.getvalue(), "png")

    def _handle_result(self):
        model = _get_active_model()
        if not model:
            return ApiResponse.error("No active document")

        query = self._parse_query()
        index = int(query.get("index", "0"))

        from .jobs import JobState
        finished = [j for j in model.jobs if j.state is JobState.finished]
        if not finished:
            return ApiResponse.error("No finished jobs", 404)

        job = finished[-1]
        job_id = query.get("job_id")
        if job_id:
            found = model.jobs.find(job_id)
            if found:
                job = found

        results = job.results if hasattr(job, "results") else []
        if not results:
            return ApiResponse.error("Job has no result images", 404)

        if index >= len(results):
            return ApiResponse.error(f"Index {index} out of range (max {len(results)-1})")

        img = results[index]
        buf = io.BytesIO()
        img.to_bytes(buf, format="PNG")
        return ApiResponse.image(buf.getvalue(), "png")

    def _handle_jobs(self):
        model = _get_active_model()
        if not model:
            return ApiResponse.ok({
                "queued": 0,
                "executing": 0,
                "progress": 0.0,
                "finished": [],
                "has_document": False,
            })

        from .jobs import JobState
        jobs_data = {
            "queued": model.jobs.count(JobState.queued),
            "executing": model.jobs.count(JobState.executing),
            "progress": model.progress,
            "finished": [],
            "has_document": True,
        }

        finished = [j for j in model.jobs if j.state is JobState.finished]
        for job in finished[-10:]:
            jobs_data["finished"].append({
                "id": job.id,
                "name": job.params.name if job.params else "",
                "state": job.state.name if hasattr(job.state, "name") else str(job.state),
                "result_count": len(job.results) if hasattr(job, "results") else 0,
            })

        return ApiResponse.ok(jobs_data)

    def _handle_generate(self, body: bytes):
        model = _get_active_model()
        if not model:
            return ApiResponse.error("No active document")

        try:
            data = json.loads(body) if body else {}
        except json.JSONDecodeError:
            return ApiResponse.error("Invalid JSON body")

        # Apply style
        style_name = data.get("style")
        if style_name:
            styles_list = Styles.list().filtered()
            matching = [s for s in styles_list if s.name == style_name]
            if not matching:
                available = [s.name for s in styles_list]
                return ApiResponse.error(f"Style '{style_name}' not found. Available: {available}")
            model.set_style(matching[0])

        # Apply parameters
        if "strength" in data:
            model.strength = float(data["strength"])
        if "seed" in data:
            model.seed = int(data["seed"])
            model.fixed_seed = True
        if "batch_count" in data:
            model.batch_count = int(data["batch_count"])

        # Set prompts
        prompt = data.get("prompt")
        negative = data.get("negative_prompt")
        if prompt is not None:
            model.regions.positive = prompt
        if negative is not None:
            model.regions.negative = negative

        # Trigger generation
        try:
            model.generate()
        except Exception as e:
            log.error(f"API generate failed: {e}")
            return ApiResponse.error(f"Generation failed: {e}")

        from .jobs import JobState
        return ApiResponse.ok({
            "message": "Generation queued",
            "style": model.style.name,
            "seed": model.seed,
            "jobs_queued": model.jobs.count(JobState.queued),
        })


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
