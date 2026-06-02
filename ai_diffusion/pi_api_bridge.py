"""Qt main-thread bridge for the pi API server thread.

The HTTP server runs on a daemon thread (see pi_api.py). Touching Qt model
state from that thread is unsafe: Krita objects are not reentrant, and even
read-only access (e.g. Krita.instance().activeDocument()) can race.

This bridge provides a single contract:

    bridge.request_snapshot(timeout=...) -> dict

It is safe to call from the HTTP thread. Internally it emits a Qt signal
with Qt.QueuedConnection so the actual model collector runs on the main
thread, then signals back through a threading.Event.

The model collector itself is supplied by extension.py (which lives on the
main thread) and is the only place that imports `root` / `Krita.instance()`.
"""

from __future__ import annotations

import threading
from typing import Any, Callable

from PyQt5.QtCore import QObject, Qt, pyqtSignal

from .util import client_logger as log


class PiApiBridge(QObject):
    """Marshals snapshot/image/prepare/trigger requests from the HTTP thread
    to the Qt main thread."""

    # payload is (event, container). We pass a tuple via `object` to keep the
    # signature single-arg and avoid PyQt overload resolution surprises.
    _snapshot_request = pyqtSignal(object)
    _image_request = pyqtSignal(object)
    _prepare_request = pyqtSignal(object)
    _trigger_request = pyqtSignal(object)
    _prompt_request = pyqtSignal(object)

    def __init__(
        self,
        model_collector: Callable[[], dict[str, Any]],
        image_collector: Callable[[str, dict], dict[str, Any]] | None = None,
        prepare_handler: Callable[[dict], dict[str, Any]] | None = None,
        trigger_handler: Callable[[dict], dict[str, Any]] | None = None,
        prompt_handler: Callable[[dict], dict[str, Any]] | None = None,
    ) -> None:
        super().__init__()
        self._collect = model_collector
        # image_collector(kind, params) -> {bytes: bytes, content_type: str}
        # or {error: str}. kind is "canvas" or "result".
        self._image_collector = image_collector
        self._prepare_handler = prepare_handler
        self._trigger_handler = trigger_handler
        self._prompt_handler = prompt_handler
        # Affinity matters: the bridge must be constructed on the main thread
        # so these slots run there when invoked via QueuedConnection.
        self._snapshot_request.connect(self._on_snapshot_request, type=Qt.QueuedConnection)
        self._image_request.connect(self._on_image_request, type=Qt.QueuedConnection)
        self._prepare_request.connect(self._on_prepare_request, type=Qt.QueuedConnection)
        self._trigger_request.connect(self._on_trigger_request, type=Qt.QueuedConnection)
        self._prompt_request.connect(self._on_prompt_request, type=Qt.QueuedConnection)

    def _on_snapshot_request(self, payload: tuple[threading.Event, dict]) -> None:
        event, container = payload
        try:
            container["model"] = self._collect()
            container["error"] = None
        except Exception as e:
            # Never raise across thread boundaries; encode and continue.
            log.warning(f"[pi API] snapshot collector failed: {e!r}")
            container["model"] = None
            container["error"] = repr(e)
        finally:
            event.set()

    def _on_image_request(self, payload: tuple[threading.Event, dict, str, dict]) -> None:
        event, container, kind, params = payload
        try:
            if self._image_collector is None:
                container["error"] = "image collector not configured"
            else:
                result = self._image_collector(kind, params)
                container.update(result)
                container.setdefault("error", None)
        except Exception as e:
            log.warning(f"[pi API] image collector failed ({kind}): {e!r}")
            container["error"] = repr(e)
        finally:
            event.set()

    def _on_prepare_request(self, payload: tuple[threading.Event, dict, dict]) -> None:
        event, container, body = payload
        try:
            if self._prepare_handler is None:
                container["error"] = "prepare handler not configured"
            else:
                result = self._prepare_handler(body)
                container.update(result)
                container.setdefault("error", None)
        except Exception as e:
            log.warning(f"[pi API] prepare handler failed: {e!r}")
            container["error"] = repr(e)
        finally:
            event.set()

    def _on_trigger_request(self, payload: tuple[threading.Event, dict, dict]) -> None:
        event, container, body = payload
        try:
            if self._trigger_handler is None:
                container["error"] = "trigger handler not configured"
            else:
                result = self._trigger_handler(body)
                container.update(result)
                container.setdefault("error", None)
        except Exception as e:
            log.warning(f"[pi API] trigger handler failed: {e!r}")
            container["error"] = repr(e)
        finally:
            event.set()

    def _on_prompt_request(self, payload: tuple[threading.Event, dict, dict]) -> None:
        event, container, body = payload
        try:
            if self._prompt_handler is None:
                container["error"] = "prompt handler not configured"
            else:
                result = self._prompt_handler(body)
                container.update(result)
                container.setdefault("error", None)
        except Exception as e:
            log.warning(f"[pi API] prompt handler failed: {e!r}")
            container["error"] = repr(e)
        finally:
            event.set()

    # ------------------------------------------------------------------
    # Called from the HTTP thread.
    # ------------------------------------------------------------------
    def request_snapshot(self, timeout: float = 2.0) -> dict[str, Any]:
        event = threading.Event()
        container: dict[str, Any] = {}
        self._snapshot_request.emit((event, container))
        if not event.wait(timeout=timeout):
            return {"error": "timeout", "model": None}
        return container

    def request_image(self, kind: str, params: dict | None = None,
                      timeout: float = 5.0) -> dict[str, Any]:
        event = threading.Event()
        container: dict[str, Any] = {}
        self._image_request.emit((event, container, kind, params or {}))
        if not event.wait(timeout=timeout):
            return {"error": "timeout"}
        return container

    def request_prepare(self, body: dict, timeout: float = 2.0) -> dict[str, Any]:
        event = threading.Event()
        container: dict[str, Any] = {}
        self._prepare_request.emit((event, container, body))
        if not event.wait(timeout=timeout):
            return {"error": "timeout"}
        return container

    def request_trigger(self, body: dict, timeout: float = 2.0) -> dict[str, Any]:
        event = threading.Event()
        container: dict[str, Any] = {}
        self._trigger_request.emit((event, container, body))
        if not event.wait(timeout=timeout):
            return {"error": "timeout"}
        return container

    def request_set_prompt(self, body: dict, timeout: float = 2.0) -> dict[str, Any]:
        event = threading.Event()
        container: dict[str, Any] = {}
        self._prompt_request.emit((event, container, body))
        if not event.wait(timeout=timeout):
            return {"error": "timeout"}
        return container


# Module-level singleton, set by extension.py on the main thread.
_bridge: PiApiBridge | None = None


def set_bridge(bridge: PiApiBridge | None) -> None:
    global _bridge
    _bridge = bridge


def get_bridge() -> PiApiBridge | None:
    return _bridge


def request_snapshot(timeout: float = 2.0) -> dict[str, Any]:
    """Convenience wrapper used by pi_api.py handlers. Safe from HTTP thread."""
    b = _bridge
    if b is None:
        return {"error": "bridge not initialized", "model": None}
    return b.request_snapshot(timeout=timeout)


def request_image(kind: str, params: dict | None = None,
                  timeout: float = 5.0) -> dict[str, Any]:
    b = _bridge
    if b is None:
        return {"error": "bridge not initialized"}
    return b.request_image(kind, params=params, timeout=timeout)


def request_prepare(body: dict, timeout: float = 2.0) -> dict[str, Any]:
    b = _bridge
    if b is None:
        return {"error": "bridge not initialized"}
    return b.request_prepare(body, timeout=timeout)


def request_trigger(body: dict, timeout: float = 2.0) -> dict[str, Any]:
    b = _bridge
    if b is None:
        return {"error": "bridge not initialized"}
    return b.request_trigger(body, timeout=timeout)


def request_set_prompt(body: dict, timeout: float = 2.0) -> dict[str, Any]:
    b = _bridge
    if b is None:
        return {"error": "bridge not initialized"}
    return b.request_set_prompt(body, timeout=timeout)
