"""External pi API store.

Holds the data structures shared between the HTTP server thread and the Qt
main thread for the redesigned pi API:

  * Pending request (set by POST /api/prepare, consumed by /api/trigger or
    the user's Generate button hook).
  * Last committed snapshot (canonical record of what was actually sent to
    `model.generate()`).
  * Last error.
  * Trigger state map keyed by request_id.
  * Session-only mode (manual | watch | auto), seeded from env
    KRITA_AI_PI_API_MODE.

Design notes:
  * Pure Python, only the stdlib. Safe to import from the HTTP thread.
  * Snapshots returned by `snapshot()` are decoupled from the live store so
    callers cannot mutate internal state.
  * Step 2 only wires read access (snapshot / mode get-set / capabilities).
    `set_pending` / `take_pending` / commit / trigger entries are present so
    Step 3 can plug in without re-shaping this file again.
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Any

VALID_MODES = ("manual", "watch", "auto")
DEFAULT_MODE = "manual"

# Allow-list of fields that an external client may set via /api/prepare.
# Kept as a frozenset so it cannot be mutated by callers at runtime.
ALLOWED_FIELDS = frozenset({"positive", "negative", "seed", "style", "strength"})

# Default API surface version. Bumped when /api/* contracts change.
API_VERSION = "step2-2026-05-25"


@dataclass
class PendingRequest:
    request_id: str
    document_id: str
    fields: dict[str, Any] = field(default_factory=dict)
    replace: bool = False
    created_at: float = 0.0
    expires_at: float = 0.0  # 0 == no expiry; otherwise epoch seconds


@dataclass
class CommittedSnapshot:
    request_id: str
    document_id: str
    fields: dict[str, Any] = field(default_factory=dict)
    run_id: str = ""
    trigger: str = ""  # "ui" | "api"
    committed_at: float = 0.0


@dataclass
class TriggerEntry:
    request_id: str
    state: str  # "scheduled" | "triggered" | "rejected"
    run_id: str = ""
    reason: str = ""
    created_at: float = 0.0


def _init_mode_from_env() -> str:
    env = os.environ.get("KRITA_AI_PI_API_MODE", "").strip().lower()
    return env if env in VALID_MODES else DEFAULT_MODE


class PiExternalStore:
    """Thread-safe data store used by both the HTTP and main threads."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._pending: PendingRequest | None = None
        self._last_committed: CommittedSnapshot | None = None
        self._last_error: str | None = None
        self._trigger_state: dict[str, TriggerEntry] = {}
        self._mode: str = _init_mode_from_env()

    # ------------------------------------------------------------------
    # Mode (session-only; never persisted to settings.json)
    # ------------------------------------------------------------------
    def get_mode(self) -> str:
        with self._lock:
            return self._mode

    def set_mode(self, mode: str) -> tuple[bool, str]:
        m = (mode or "").strip().lower()
        if m not in VALID_MODES:
            return False, f"invalid mode {mode!r}; valid: {list(VALID_MODES)}"
        with self._lock:
            self._mode = m
        return True, m

    # ------------------------------------------------------------------
    # Pending request (Step 3 will start writing through here)
    # ------------------------------------------------------------------
    def set_pending(self, request: PendingRequest, replace: bool = False) -> tuple[bool, str]:
        with self._lock:
            current = self._pending
            if current is not None and not replace:
                if current.expires_at == 0 or current.expires_at > time.time():
                    return False, "pending already exists"
            self._pending = request
            return True, "ok"

    def clear_pending(self) -> None:
        with self._lock:
            self._pending = None

    def take_pending(self) -> PendingRequest | None:
        with self._lock:
            p = self._pending
            self._pending = None
            return p

    def peek_pending(self) -> PendingRequest | None:
        with self._lock:
            return self._pending

    # ------------------------------------------------------------------
    # Committed snapshot (Step 3 will populate this on _generate())
    # ------------------------------------------------------------------
    def record_committed(self, snapshot: CommittedSnapshot) -> None:
        with self._lock:
            self._last_committed = snapshot

    # ------------------------------------------------------------------
    # Trigger state (Step 3 will populate this on /api/trigger)
    # ------------------------------------------------------------------
    def record_trigger(self, entry: TriggerEntry) -> None:
        with self._lock:
            self._trigger_state[entry.request_id] = entry

    # ------------------------------------------------------------------
    # Error
    # ------------------------------------------------------------------
    def set_error(self, message: str | None) -> None:
        with self._lock:
            self._last_error = message

    # ------------------------------------------------------------------
    # Snapshot (read-only view, fully decoupled from internal state)
    # ------------------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "mode": self._mode,
                "pending": asdict(self._pending) if self._pending else None,
                "last_committed": asdict(self._last_committed) if self._last_committed else None,
                "last_error": self._last_error,
                "trigger_state": {k: asdict(v) for k, v in self._trigger_state.items()},
            }


# Module-level singleton. extension.py constructs the bridge with this.
store = PiExternalStore()


def capabilities() -> dict[str, Any]:
    """Static description of what the API accepts. No Qt access."""
    return {
        "version": API_VERSION,
        "mode": store.get_mode(),
        "allowed_fields": sorted(ALLOWED_FIELDS),
        "endpoints": {
            "implemented": [
                "GET /api/capabilities",
                "GET /api/snapshot",
                "GET /api/mode",
                "POST /api/mode",
                "GET /api/status",
                "GET /api/styles",
                "GET /api/jobs",
                "GET /api/canvas",
                "GET /api/result",
            ],
            "planned": [
                "POST /api/prepare",
                "POST /api/trigger",
            ],
            "removed": [
                "POST /api/generate (410 Gone)",
            ],
        },
    }
