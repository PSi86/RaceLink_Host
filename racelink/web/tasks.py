"""Task-state orchestration for the RaceLink web layer."""

from __future__ import annotations

import threading
import time
from typing import Optional

from flask import jsonify


class TaskManager:
    """Keep track of the single long-running task exposed to the UI."""

    def __init__(self, *, broadcaster, master_state, logger=None, wait_for_radio=None):
        """``wait_for_radio()``: called by every task before it begins. Returns
        when the host's own question to the nodes, if one is out, is over."""
        self._wait_for_radio = wait_for_radio
        self._broadcast = broadcaster
        self._master_state = master_state
        self._logger = logger
        self._lock = threading.Lock()
        # Snapshot and send in one go: with several threads reporting, an
        # older state must not reach the page after a newer one.
        self._publish_lock = threading.Lock()
        self._task = None
        self._task_seq = 0
        # Cooperative cancel: set by ``request_cancel`` from the web thread,
        # polled by long-running workers via ``is_cancel_requested``. Lives
        # only while a task is running; cleared in ``start`` for the next one.
        self._cancel_event: Optional[threading.Event] = None

    def snapshot(self):
        with self._lock:
            if not self._task:
                return None
            snap = dict(self._task)
        # Server-side elapsed seconds. Computed here (not stored as a
        # field) so every snapshot carries a fresh value without having
        # to update the task dict on every tick. The frontend uses this
        # as the authoritative timer base (host clock can drift from
        # the browser clock — without this the live timer starts off
        # by the skew, see useFwTimer.ts).
        started = snap.get("started_ts")
        if started:
            ended = snap.get("ended_ts")
            ref = ended if ended else time.time()
            snap["elapsed_s"] = max(0.0, ref - started)
        else:
            snap["elapsed_s"] = None
        now = time.monotonic()
        snap["waits"] = [
            {
                **{k: v for k, v in wait.items() if k != "deadline"},
                "gateway_id": gateway_id,
                "remaining_s": None if wait["deadline"] is None else max(0.0, wait["deadline"] - now),
            }
            for gateway_id, wait in snap["waits"].items()
        ]
        return snap

    def _publish(self):
        with self._publish_lock:
            self._broadcast("task", self.snapshot())

    def wait_reporter(self):
        """For the ``on_wait`` of whatever waits in the current task.

        What it is waiting for on each gateway (``services/wait_report.py``)
        becomes ``waits`` in the task. ``remaining_s`` is worked out for every
        snapshot, like ``elapsed_s``, so it needs no common clock with the
        browser. A report that comes after the task has ended is dropped.
        """
        with self._lock:
            task = self._task

        def report(transport, state):
            gateway_id = str(getattr(transport, "ident_mac", "") or "")
            with self._lock:
                if task is None or self._task is not task or task["state"] != "running":
                    return
                task["waits"] = {**task["waits"], gateway_id: dict(state)}
            self._publish()

        return report

    def step(self, meta: dict):
        """The next step begins. What the one before was waiting for is over."""
        self.update(meta=meta, waits={})

    def update(self, **updates):
        with self._lock:
            if not self._task:
                return
            for key, value in updates.items():
                self._task[key] = value
        self._publish()

    def is_running(self) -> bool:
        with self._lock:
            return bool(self._task and self._task.get("state") == "running")

    def request_cancel(self) -> bool:
        """Signal the currently running task to wind down.

        Returns ``True`` if a running task was signalled, ``False`` if no
        task is running (idempotent). Long-running workers must poll
        :meth:`is_cancel_requested` at their own cooperative cancel
        points — there is no thread-level abort here.
        """
        with self._lock:
            if not (self._task and self._task.get("state") == "running"):
                return False
            self._task["cancel_requested"] = True
            event = self._cancel_event
        if event is not None:
            event.set()
        # Broadcast outside the lock so SSE consumers see the
        # ``cancel_requested`` flag immediately (before the worker's next
        # state transition).
        self._publish()
        return True

    def is_cancel_requested(self) -> bool:
        """Cooperative cancel-poll for long-running workers."""
        event = self._cancel_event
        return bool(event is not None and event.is_set())

    def busy_response(self):
        return jsonify({"ok": False, "busy": True, "task": self.snapshot()}), 409

    def start(self, name: str, target_fn, meta: Optional[dict] = None):
        with self._lock:
            if self._task and self._task.get("state") == "running":
                return None
            self._task_seq += 1
            self._task = {
                "id": self._task_seq,
                "name": name,
                "state": "running",
                "started_ts": time.time(),
                "ended_ts": None,
                "meta": meta or {},
                "rx_replies": 0,
                "rx_window_events": 0,
                "rx_count_delta_total": 0,
                "last_error": None,
                "result": None,
                "cancel_requested": False,
                "waits": {},
            }
            # Fresh cancel event per task. The previous task's event (if
            # any) is dropped here — no need to clear it; the worker that
            # observed it has already exited.
            self._cancel_event = threading.Event()

        self._publish()

        def runner():
            try:
                # Diagnostic only — gateway-driven state mirror updates via
                # EV_STATE_CHANGED (Batch B). last_event flags the task
                # boundary in the master detail line; ``state`` itself is
                # owned by MasterState.apply_gateway_state.
                self._master_state.set(last_event=f"TASK_{name.upper()}_START")
                if self._wait_for_radio is not None:
                    self._wait_for_radio()
                result = target_fn()
                self.update(state="done", ended_ts=time.time(), result=result)
                # Mirror the success path of TX_DONE / device-reply in sse.py:
                # a clean task completion supersedes any stale transport error
                # left over from a previous USB hiccup / link-lost cycle.
                self._master_state.set(last_event=f"TASK_{name.upper()}_DONE", last_error=None)
                self._broadcast("refresh", {"what": ["groups", "devices"]})
            except Exception as ex:
                # swallow-ok: surfaces via task state + master pill +
                # logger.exception. Include exception type so the
                # operator-visible error text distinguishes a logic
                # bug (AttributeError) from a transport/IO error.
                err_text = f"{type(ex).__name__}: {ex}"
                self.update(state="error", ended_ts=time.time(), last_error=err_text)
                # last_error remains a host-side concern (task framework
                # bookkeeping); state stays gateway-driven.
                self._master_state.set(
                    last_event=f"TASK_{name.upper()}_ERROR",
                    last_error=err_text,
                )
                if self._logger:
                    try:
                        self._logger.exception("RaceLink task %s failed", name)
                    except Exception:
                        # swallow-ok: logger itself failed - we already captured the error above
                        pass

        # A8: include the task name so concurrent task threads (e.g.
        # ``rl-task-discover`` vs ``rl-task-fwupdate``) are
        # distinguishable in any thread dump.
        thread = threading.Thread(
            target=runner, daemon=True, name=f"rl-task-{name}",
        )
        thread.start()
        return self.snapshot()
