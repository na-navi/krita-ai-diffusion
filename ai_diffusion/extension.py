import os
import sys
from collections.abc import Callable
from pathlib import Path

from krita import DockWidgetFactory, DockWidgetFactoryBase, Extension, Krita, Window  # type: ignore
from PyQt5.QtWidgets import QAction

from . import __version__, eventloop
from .model.model import Workspace
from .model.root import root
from .settings import settings
from .ui import actions
from .ui.diffusion import ImageDiffusionWidget
from .ui.settings import SettingsDialog
from .util import client_logger as log


class AIToolsExtension(Extension):
    def __init__(self, parent):
        super().__init__(parent)
        self._actions: dict[str, QAction] = {}

        log.info(f"Extension initialized, Version: {__version__}, Python: {sys.version}")

        extension_dir = Path(__file__).parent
        debugpy_path = extension_dir / "debugpy" / "src"
        if debugpy_path.exists():
            try:
                sys.path.insert(0, str(debugpy_path))
                import debugpy

                debugpy.listen(("127.0.0.1", 5678), in_process_debug_adapter=True)
                log.info("Developer mode: debugpy listening on port 5678")
            except ImportError:
                pass

        pykrita_dir = extension_dir.parent
        if pykrita_dir.name != "pykrita" and not (pykrita_dir / ".git").exists():
            log.warning(
                "Plugin is not installed in a 'pykrita' directory, this may break user files "
                f"and settings. Detected installation path is: {pykrita_dir}"
            )

        eventloop.setup()
        settings.load()
        root.init()
        self._settings_dialog = SettingsDialog(root.server)

        notifier = Krita.instance().notifier()
        notifier.setActive(True)
        notifier.applicationClosing.connect(self.shutdown)  # type: ignore

    def setup(self):
        eventloop.run(root.autostart(self._settings_dialog.connection.update_ui))
        self._start_pi_api()

    def shutdown(self):
        self._stop_pi_api()
        root.server.terminate()
        eventloop.stop()

    def _start_pi_api(self):
        # API is opened only when env KRITA_AI_PI_API=1 at Krita launch.
        # There is no settings toggle: persistence across restarts would let the
        # API stay open silently. -PiApi switch in scripts/krita_runtime.ps1
        # sets this env per session.
        if os.environ.get("KRITA_AI_PI_API", "") != "1":
            log.info("pi API closed (env KRITA_AI_PI_API not set to 1)")
            return
        try:
            # Bridge MUST be constructed on the main thread before the HTTP
            # server thread starts, so QueuedConnection lands on this thread
            # and `_collect_model_snapshot` only ever touches Qt state here.
            from .pi_api_bridge import PiApiBridge, set_bridge
            from .pi_api import start as pi_api_start
            set_bridge(PiApiBridge(_collect_model_snapshot, _collect_image, prompt_handler=_set_model_prompt))
            pi_api_start()
            log.info("pi API server started (env KRITA_AI_PI_API=1)")
        except Exception as e:
            log.warning(f"Failed to start pi API server: {e}")

    def _stop_pi_api(self):
        try:
            from .pi_api import stop as pi_api_stop
            from .pi_api_bridge import set_bridge
            pi_api_stop()
            set_bridge(None)
        except Exception:
            pass

    def _create_action(self, window: Window, name: str, func: Callable[[], None]):
        action = window.createAction(f"ai_diffusion_{name}", "", "")
        action.triggered.connect(func)
        self._actions[name] = action

    def createActions(self, window):
        self._create_action(window, "settings", self._settings_dialog.show)
        self._create_action(window, "generate", actions.generate)
        self._create_action(window, "cancel", actions.cancel_active)
        self._create_action(window, "cancel_queued", actions.cancel_queued)
        self._create_action(window, "cancel_all", actions.cancel_all)
        self._create_action(window, "toggle_preview", actions.toggle_preview)
        self._create_action(window, "apply", actions.apply)
        self._create_action(window, "apply_alternative", actions.apply_alternative)
        self._create_action(window, "create_region", actions.create_region)
        self._create_action(
            window, "switch_workspace_generation", actions.set_workspace(Workspace.generation)
        )
        self._create_action(
            window, "switch_workspace_upscaling", actions.set_workspace(Workspace.upscaling)
        )
        self._create_action(window, "switch_workspace_live", actions.set_workspace(Workspace.live))
        self._create_action(
            window, "switch_workspace_graph", actions.set_workspace(Workspace.custom)
        )
        self._create_action(window, "toggle_workspace", actions.toggle_workspace)
        self._create_action(window, "toggle_edit_mode", actions.toggle_edit_mode)


def _collect_image(kind: str, params: dict) -> dict:
    """Build a canvas or result PNG on the main thread.

    Called by PiApiBridge inside a Qt.QueuedConnection slot, so all Krita
    document access happens on the main thread.
    """
    import io
    try:
        model = root.model_for_active_document()
    except Exception as e:
        return {"error": f"model lookup failed: {e!r}"}
    if model is None:
        return {"error": "No active document"}

    if kind == "canvas":
        try:
            from .image import Bounds, ImageFileFormat
            extent = model.document.extent
            bounds = Bounds(0, 0, *extent)
            img = model.document.get_image(bounds)
            if img is None:
                return {"error": "Failed to get canvas image"}
            buf = io.BytesIO()
            img.to_bytes(format=ImageFileFormat.png)
            return {"bytes": buf.getvalue(), "content_type": "image/png"}
        except Exception as e:
            return {"error": f"canvas build failed: {e!r}"}

    if kind == "result":
        try:
            from .jobs import JobState
            finished = [j for j in model.jobs if j.state is JobState.finished]
            if not finished:
                return {"error": "No finished jobs", "http_code": 404}
            job_id = params.get("job_id")
            if job_id:
                found = model.jobs.find(job_id)
                job = found if found else finished[-1]
            else:
                job = finished[-1]
            results = job.results if hasattr(job, "results") else []
            if not results:
                return {"error": "Job has no result images", "http_code": 404}
            index = int(params.get("index", 0))
            if index >= len(results):
                return {"error": f"Index {index} out of range (max {len(results)-1})"}
            img = results[index]
            buf = io.BytesIO()
            img.to_bytes(format=ImageFileFormat.png)
            return {"bytes": buf.getvalue(), "content_type": "image/png"}
        except Exception as e:
            return {"error": f"result build failed: {e!r}"}

    return {"error": f"unknown image kind {kind!r}"}


def _set_model_prompt(body: dict) -> dict:
    """Apply root prompt fields to the active model on the main thread."""
    fields = body.get("fields") if isinstance(body, dict) else None
    if not isinstance(fields, dict):
        return {"error": "'fields' must be an object", "http_code": 400}
    extra = sorted(key for key in fields if key not in {"positive", "negative"})
    if extra:
        return {"error": f"fields not allowed: {extra}", "http_code": 400}
    if not any(key in fields for key in ("positive", "negative")):
        return {"error": "fields must contain 'positive' or 'negative'", "http_code": 400}
    for key, value in fields.items():
        if not isinstance(value, str):
            return {"error": f"field {key!r} must be string", "http_code": 400}

    try:
        model = root.model_for_active_document()
    except Exception as e:
        return {"error": f"model lookup failed: {e!r}", "http_code": 500}
    if model is None:
        return {"error": "No active document", "http_code": 404}

    try:
        if "positive" in fields:
            model.regions.positive = fields["positive"]
        if "negative" in fields:
            model.regions.negative = fields["negative"]
        return {
            "data": {
                "positive": str(model.regions.positive),
                "negative": str(model.regions.negative),
                "negative_enabled": bool(model.regions.negative_enabled),
                "style": model.style.name if model.style else None,
                "workspace": model.workspace.name if model.workspace else None,
                "strength": float(model.strength),
                "seed": int(model.seed),
            },
            "http_code": 200,
        }
    except Exception as e:
        return {"error": f"prompt update failed: {e!r}", "http_code": 500}


def _collect_model_snapshot() -> dict:
    """Build a serializable snapshot of the active document/model on the main thread.

    Called by PiApiBridge inside a Qt.QueuedConnection slot, so it always runs
    on the main thread. Returns plain JSON-safe types only.
    """
    try:
        model = root.model_for_active_document()
    except Exception as e:
        return {"document_id": None, "error": f"model lookup failed: {e!r}"}

    if model is None:
        return {"document_id": None, "has_document": False, "jobs": {"queued": 0, "executing": 0, "finished": 0}}

    try:
        from .jobs import JobState
        doc = model.document
        finished_jobs = [j for j in model.jobs if j.state is JobState.finished]
        return {
            "document_id": getattr(doc, "id", None),
            "has_document": True,
            "document": {
                "name": doc.filename or "Untitled",
                "width": doc.extent[0],
                "height": doc.extent[1],
            },
            "style": model.style.name if model.style else None,
            "workspace": model.workspace.name if model.workspace else None,
            "strength": float(model.strength),
            "seed": int(model.seed),
            "prompt": {
                "positive": str(model.regions.positive),
                "negative": str(model.regions.negative),
                "negative_enabled": bool(model.regions.negative_enabled),
            },
            "error": str(model.error) if model.error and model.error.message else None,
            "jobs": {
                "queued": model.jobs.count(JobState.queued),
                "executing": model.jobs.count(JobState.executing),
                "finished": model.jobs.count(JobState.finished),
                "progress": float(getattr(model, "progress", 0.0)),
                "recent": [
                    {
                        "id": j.id,
                        "name": j.params.name if j.params else "",
                        "state": j.state.name if hasattr(j.state, "name") else str(j.state),
                        "result_count": len(j.results) if hasattr(j, "results") else 0,
                    }
                    for j in finished_jobs[-10:]
                ],
            },
        }
    except Exception as e:
        return {"document_id": None, "has_document": False, "error": f"snapshot build failed: {e!r}"}


Krita.instance().addExtension(AIToolsExtension(Krita.instance()))
Krita.instance().addDockWidgetFactory(
    DockWidgetFactory("imageDiffusion", DockWidgetFactoryBase.DockRight, ImageDiffusionWidget)  # type: ignore
)
