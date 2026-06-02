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
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any

VALID_MODES = ("manual", "watch", "auto")
DEFAULT_MODE = "manual"

# Allow-list of fields that an external client may set via /api/prepare.
# Kept as a frozenset so it cannot be mutated by callers at runtime.
ALLOWED_FIELDS = frozenset({"positive", "negative", "seed", "style", "strength"})

# Default API surface version. Bumped when /api/* contracts change.
API_VERSION = "step3.1-2026-05-25"


@dataclass
class PendingRequest:
    request_id: str
    document_id: str
    fields: dict[str, Any] = field(default_factory=dict)
    replace: bool = False
    created_at: float = 0.0
    expires_at: float = 0.0  # 0 == no expiry; otherwise epoch seconds
    # Trigger source the consumer should record into the committed snapshot.
    # Empty means "let the caller of consume_pending_for_model() decide"
    # (the model._generate() hook passes "ui"). _handle_trigger() sets this
    # to "api" when it re-stamps the pending right before model.generate().
    requested_trigger: str = ""


@dataclass
class CommittedSnapshot:
    request_id: str
    document_id: str
    fields: dict[str, Any] = field(default_factory=dict)
    run_id: str = ""
    trigger: str = ""  # "ui" | "api"
    committed_at: float = 0.0
    job_ids: list[str] = field(default_factory=list)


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


def new_request_id() -> str:
    return uuid.uuid4().hex


def new_run_id() -> str:
    return "run_" + uuid.uuid4().hex


class PiExternalStore:
    """Thread-safe data store used by both the HTTP and main threads."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._pending: PendingRequest | None = None
        self._last_committed: CommittedSnapshot | None = None
        self._last_error: str | None = None
        self._trigger_state: dict[str, TriggerEntry] = {}
        self._mode: str = _init_mode_from_env()
        # run_id -> [comfy job_id, ...]; one /api/trigger or one user click may
        # produce a batch of jobs.
        self._run_to_jobs: dict[str, list[str]] = {}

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
            if snapshot.run_id and snapshot.run_id not in self._run_to_jobs:
                self._run_to_jobs[snapshot.run_id] = list(snapshot.job_ids)

    def attach_job_id(self, run_id: str, job_id: str) -> None:
        if not run_id or not job_id:
            return
        with self._lock:
            jobs = self._run_to_jobs.setdefault(run_id, [])
            if job_id not in jobs:
                jobs.append(job_id)
            if self._last_committed and self._last_committed.run_id == run_id:
                if job_id not in self._last_committed.job_ids:
                    self._last_committed.job_ids.append(job_id)

    def jobs_for_run(self, run_id: str) -> list[str]:
        with self._lock:
            return list(self._run_to_jobs.get(run_id, []))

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
                "run_to_jobs": {k: list(v) for k, v in self._run_to_jobs.items()},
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
                "POST /api/prompt",
                "POST /api/prepare",
                "POST /api/trigger",
            ],
            "planned": [],
            "removed": [
                "POST /api/generate (410 Gone)",
            ],
        },
    }


# ----------------------------------------------------------------------
# Hooks called from ai_diffusion/model.py (always on the Qt main thread)
# ----------------------------------------------------------------------
# A short-lived "current run" pointer set by consume_pending_for_model().
# enqueue_jobs() looks at it to stamp pi_run_id into JobParams.metadata and
# to forward job ids to attach_job_id().
_active_run_lock = threading.Lock()
_active_run_id: str | None = None
_active_run_document_id: str | None = None


def _set_active_run(run_id: str | None, document_id: str | None = None) -> None:
    global _active_run_id, _active_run_document_id
    with _active_run_lock:
        _active_run_id = run_id
        _active_run_document_id = document_id


def get_active_run_id() -> str | None:
    with _active_run_lock:
        return _active_run_id


def consume_pending_for_model(
    model_document_id: str | None,
    apply_field: "_ApplyFieldFn",
    trigger: str,
) -> str | None:
    """Called at the top of Model._generate() on the Qt main thread.

    Returns the run_id the caller should stamp into JobParams.metadata, or
    None if there was nothing pending for this document.

    `apply_field` is a callback the caller provides to mutate the live model
    object for each whitelisted field. Doing it through a callback keeps this
    file free of Qt / model imports.
    """
    pending = store.peek_pending()
    if pending is None:
        # Even without pending, /api/trigger may have started a run. Reuse
        # whatever active_run_id is set so the upcoming jobs still get tagged.
        return get_active_run_id()
    if model_document_id and pending.document_id and pending.document_id != model_document_id:
        # Pending was prepared for a different document; do not apply here.
        return get_active_run_id()

    applied: dict[str, Any] = {}
    failures: list[str] = []
    for k, v in pending.fields.items():
        try:
            apply_field(k, v)
            applied[k] = v
        except Exception as e:
            failures.append(f"{k}: {e!r}")
    if failures:
        store.set_error("apply failures: " + "; ".join(failures))

    # The pending's requested_trigger wins over the caller's hint. /api/trigger
    # stamps "api" into the pending right before invoking model.generate(),
    # so the committed snapshot reflects the real source even though the
    # Model._generate() hook always passes trigger="ui".
    effective_trigger = pending.requested_trigger or trigger
    run_id = new_run_id()
    snap = CommittedSnapshot(
        request_id=pending.request_id,
        document_id=pending.document_id,
        fields=applied,
        run_id=run_id,
        trigger=effective_trigger,
        committed_at=time.time(),
    )
    store.record_committed(snap)
    store.clear_pending()
    # Mark trigger as committed if there was a matching trigger record.
    with store._lock:  # type: ignore[attr-defined]
        for rid, entry in store._trigger_state.items():  # type: ignore[attr-defined]
            if entry.request_id == pending.request_id and entry.state == "scheduled":
                entry.state = "triggered"
                entry.run_id = run_id
    _set_active_run(run_id, model_document_id)
    return run_id


def end_active_run() -> None:
    """Called by Model._generate() in a try/finally after enqueue."""
    _set_active_run(None, None)


# Typing helper -- keeps consume_pending_for_model signature readable.
from typing import Callable  # noqa: E402
_ApplyFieldFn = Callable[[str, Any], None]


def validate_prepare_fields(raw: Any) -> tuple[dict[str, Any] | None, str]:
    """Whitelist + light type check for /api/prepare. Pure stdlib."""
    if not isinstance(raw, dict):
        return None, "'fields' must be an object"
    out: dict[str, Any] = {}
    extra = [k for k in raw if k not in ALLOWED_FIELDS]
    if extra:
        return None, f"fields not allowed: {sorted(extra)}"
    for k, v in raw.items():
        if k in ("positive", "negative", "style"):
            if not isinstance(v, str):
                return None, f"field {k!r} must be string"
            out[k] = v
        elif k == "seed":
            if isinstance(v, bool) or not isinstance(v, int):
                return None, f"field 'seed' must be int"
            out[k] = int(v)
        elif k == "strength":
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                return None, f"field 'strength' must be number"
            f = float(v)
            if not (0.0 <= f <= 1.0):
                return None, "field 'strength' must be in [0, 1]"
            out[k] = f
    return out, "ok"
