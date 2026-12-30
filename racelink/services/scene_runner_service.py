"""Scene runner — sequential dispatcher for scenes persisted via SceneService.

The runner walks the scene's ``actions`` list in order. Each action is
dispatched by ``kind`` to either an existing :class:`ControlService` method,
to :class:`SyncService.send_sync` (for ``sync`` actions), or to
``time.sleep`` (for ``delay`` actions). One action runs at a time; choreographed
simultaneity is achieved by setting ``arm_on_sync=True`` on multiple
dispatchable actions and inserting a ``sync`` action after them.

Per-action results are collected into a :class:`SceneRunResult`. v1 policy:
**continue on error** — a failed action records its error and the next action
runs. This matches the way real-world scene playback degrades gracefully when
a single device drops off (we still want the rest of the show to happen).

The runner is sequential and synchronous on the calling thread. The REST
endpoint that exposes ``run`` will spawn a background thread and stream
per-action progress over SSE; that wiring lives in the API layer (Phase B).
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, List, Optional

from ..transport.broadcast_fanout import has_gateway, networks_of_group
from ..transport.broadcast_target import BroadcastTarget
from ..transport.gateway_events import OFF_CHANNEL_TEXT
from .fade_service import NO_GATEWAY
from .group_change_gate import SCENE_REFUSED
from .dispatch_planner import (
    ActionDispatchPlan,
    plan_action_dispatch,
)
from .scene_network_scope import _network_ids_for_target, scene_network_ids
from .scenes_service import (
    KIND_DELAY,
    KIND_FADE,
    KIND_OFFSET_GROUP,
    KIND_RL_PRESET,
    KIND_STARTBLOCK,
    KIND_SYNC,
    KIND_RL_EFFECT,
    KIND_WLED_PRESET,
)


logger = logging.getLogger(__name__)


# ---- result types --------------------------------------------------------


@dataclass
class ActionResult:
    index: int
    kind: str
    ok: bool
    error: Optional[str] = None
    degraded: bool = False
    duration_ms: int = 0
    detail: Dict[str, Any] = field(default_factory=dict)

    @property
    def state(self) -> str:
        """Terminal state used by SSE progress events and the editor's
        per-action status border. The editor consumes a unified
        ``state`` enum (``"started" | "ok" | "error" | "degraded" |
        "skipped"``) for both live progress and the post-run snapshot —
        this property derives the post-run value from ``ok``,
        ``degraded``, and the ``"skipped: aborted"`` placeholder error.
        """
        if self.error == "skipped: aborted":
            return "skipped"
        if self.degraded:
            return "degraded"
        if self.ok:
            return "ok"
        return "error"

    def to_dict(self) -> Dict[str, Any]:
        out = {
            "index": self.index,
            "kind": self.kind,
            "ok": self.ok,
            "state": self.state,
            "duration_ms": self.duration_ms,
        }
        if self.error is not None:
            out["error"] = self.error
        if self.degraded:
            out["degraded"] = True
        if self.detail:
            out["detail"] = dict(self.detail)
        return out


@dataclass
class SceneRunResult:
    scene_key: str
    ok: bool
    error: Optional[str] = None
    actions: List[ActionResult] = field(default_factory=list)
    # Batch A (2026-04-28): when ``stop_on_error`` aborts a run mid-
    # sequence, ``aborted_at_index`` carries the 0-based index of the
    # action that triggered the abort. Subsequent action indices are
    # represented by ``ActionResult`` entries with ``error="skipped:
    # aborted"`` so the UI can show why they didn't run. ``None`` when
    # the run completed every action (whether ok or not).
    aborted_at_index: Optional[int] = None
    # Wall-clock duration of the entire run (from ``run()`` entry to the
    # construction of this result), in milliseconds. Always ≥ the sum
    # of per-action ``duration_ms`` because it includes inter-action
    # bookkeeping. Surfaced by the editor's SceneCostBadge as
    # "actual: NNNms" alongside the projected airtime estimate.
    total_duration_ms: int = 0

    def to_dict(self) -> Dict[str, Any]:
        out = {
            "scene_key": self.scene_key,
            "ok": self.ok,
            "actions": [a.to_dict() for a in self.actions],
            "total_duration_ms": int(self.total_duration_ms),
        }
        if self.error is not None:
            out["error"] = self.error
        if self.aborted_at_index is not None:
            out["aborted_at_index"] = int(self.aborted_at_index)
        return out


# ---- runner --------------------------------------------------------------


class SceneRunnerService:
    """Sequential executor for scenes."""

    def __init__(
        self,
        *,
        controller,
        scenes_service,
        control_service,
        sync_service,
        rl_presets_service=None,
        sleep: Callable[[float], None] = time.sleep,
        clock_ms: Callable[[], int] = lambda: int(time.time() * 1000),
    ):
        self.controller = controller
        self.scenes_service = scenes_service
        self.control_service = control_service
        self.sync_service = sync_service
        # rl_presets_service is optional at construction; we resolve it
        # lazily so test harnesses without it can still drive the runner
        # for non-rl_preset action kinds.
        self._rl_presets_service = rl_presets_service
        self._sleep = sleep
        self._clock_ms = clock_ms
        # Set by run() for the duration of one scene execution and
        # cleared in the matching finally clause. Provides the broadcast
        # scope (computed via :func:`scene_network_ids` — honours the
        # scene's explicit ``network_scope`` field if set, else walks
        # action targets). Applied to ALL broadcast opcodes — SYNC,
        # PRESET, CONTROL, OFFSET — when ``target_group == 255``. The
        # runner is single-threaded per scene, so this attribute does
        # not require locking — concurrent run() calls on the same
        # instance would already corrupt other runner state.
        self._current_broadcast_scope: Optional[BroadcastTarget] = None
        # Companion flag: True when the scene's network_scope is
        # explicit but every id soft-filtered out (e.g. the scope
        # referenced a now-deleted network). In that case we must NOT
        # fall back to "all attached" for SYNC broadcasts — the
        # operator-resolved choice is "send to nobody, mark degraded".
        # Distinguishes the explicit-empty case from auto-empty (the
        # latter still falls back to all_attached for back-compat).
        self._broadcast_is_explicit_empty: bool = False
        # What the start blocks did not confirm in the current step.
        self._startblock_problem: Optional[str] = None

    @property
    def rl_presets_service(self):
        if self._rl_presets_service is not None:
            return self._rl_presets_service
        return getattr(self.controller, "rl_presets_service", None)

    # ---- public API ------------------------------------------------------

    def run(
        self,
        scene_key: str,
        *,
        progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
        scene: Optional[Dict[str, Any]] = None,
    ) -> SceneRunResult:
        """Run a scene and optionally emit per-action progress events.

        ``progress_cb`` (when supplied) is invoked twice per action:
        - once with ``state="started"`` before the action dispatches, and
        - once with ``state="ok" | "error" | "degraded"`` after it returns.

        The aborted-tail placeholders fire one event per skipped action
        with ``state="skipped"`` (no preceding "started" because they
        never ran). The unified ``state`` field name + enum mirrors the
        ``SceneProgressEvent`` type contract on the frontend — same shape
        whether the row's status arrives via SSE during the run or via
        ``SceneRunResult.actions[].state`` after it finishes.

        Callback exceptions are swallowed so an SSE outage on the consumer
        side cannot abort the run. The synchronous ``SceneRunResult`` is
        unchanged — the callback is purely additive observability.

        ``scene`` (optional): when supplied, the runner uses this dict as
        the source-of-truth instead of looking ``scene_key`` up in storage.
        Used by the editor's "Run executes the displayed draft without
        overwriting the saved scene" path. ``scene_key`` is still required
        — it identifies the broadcast key on ``scene_progress`` SSE events
        so listeners (the editor's ``activeRunKey`` filter) match the run
        the operator just kicked off. The supplied dict must already be in
        canonical form (validated via ``_canonical_actions``); the runner
        does not re-validate.

        Refused while the group numbers are being changed: the scene would
        address nodes that do not know their new number yet.
        """
        gate = getattr(self.controller, "group_change_gate", None)
        if gate is None:
            return self._run(scene_key, progress_cb=progress_cb, scene=scene)
        if not gate.enter_scene():
            logger.warning("RaceLink: scene %r not started: %s", scene_key, SCENE_REFUSED)
            return SceneRunResult(scene_key=scene_key, ok=False, error=SCENE_REFUSED)
        try:
            return self._run(scene_key, progress_cb=progress_cb, scene=scene)
        finally:
            gate.leave_scene()

    def _run(
        self,
        scene_key: str,
        *,
        progress_cb: Optional[Callable[[Dict[str, Any]], None]],
        scene: Optional[Dict[str, Any]],
    ) -> SceneRunResult:
        run_started_ms = self._clock_ms()
        if scene is None:
            scene = self.scenes_service.get(scene_key)
            if scene is None:
                return SceneRunResult(
                    scene_key=scene_key,
                    ok=False,
                    error="scene_not_found",
                    total_duration_ms=self._clock_ms() - run_started_ms,
                )

        # Batch A (2026-04-28): per-scene stop-on-error gate. Default
        # True for both legacy scenes (loaded without the field) and
        # newly-created ones — matches the editor checkbox default.
        # Operators who want the legacy "play through every action"
        # semantic explicitly opt out per scene.
        stop_on_error = bool(scene.get("stop_on_error", True))

        # Compute the broadcast scope this scene's broadcast actions
        # (SYNC, PRESET, CONTROL, OFFSET with target_group == 255)
        # should fan out to. ``scene_network_ids`` honours the scene's
        # explicit ``network_scope`` field if set (operator override),
        # otherwise unions every non-sync action's resolved network
        # membership.
        #
        # Three outcomes:
        #   * scope_ids non-empty → broadcast_scope = BroadcastTarget(...)
        #     (the normal case).
        #   * scope_ids empty AND scope was auto/missing → broadcast_scope
        #     = None (SYNC falls back to all_attached with a deprecation
        #     warning — preserves pre-scope-feature behaviour).
        #   * scope_ids empty AND scope was explicit (every id stale) →
        #     broadcast_scope = None BUT ``_broadcast_is_explicit_empty``
        #     is True. The dispatch path checks this flag and refuses to
        #     fan out — sending the SYNC to all_attached here would be a
        #     silent scope widening, exactly what the operator's
        #     explicit choice was meant to prevent.
        scope_ids = scene_network_ids(scene, controller=self.controller)
        raw_scope = scene.get("network_scope") if isinstance(scene, dict) else None
        explicit_mode = (
            isinstance(raw_scope, dict) and raw_scope.get("mode") == "explicit"
        )
        broadcast_scope = (
            BroadcastTarget.from_ids(scope_ids) if scope_ids else None
        )
        explicit_empty = explicit_mode and not scope_ids

        prev_broadcast_scope = self._current_broadcast_scope
        prev_explicit_empty = self._broadcast_is_explicit_empty
        self._current_broadcast_scope = broadcast_scope
        self._broadcast_is_explicit_empty = explicit_empty

        scene_actions = list(scene["actions"])
        results: List[ActionResult] = []
        aborted_at_index: Optional[int] = None
        try:
            for index, action in enumerate(scene_actions):
                self._emit_progress(progress_cb, {
                    "scene_key": scene_key,
                    "index": index,
                    "kind": action.get("kind"),
                    "state": "started",
                })
                result = self._dispatch(index, action)
                results.append(result)
                self._emit_progress(progress_cb, {
                    "scene_key": scene_key,
                    "index": index,
                    "kind": result.kind,
                    "state": result.state,
                    "error": result.error,
                    "duration_ms": result.duration_ms,
                })

                # Abort the rest of the scene on first failure when
                # stop_on_error is on. ``degraded`` does NOT trigger abort
                # — degraded means "ran with caveats" (e.g. unknown device
                # target collapsed to a no-op, or a network without a
                # gateway); the runner saw a sensible outcome. Only outright
                # ``ok=False`` terminates.
                if stop_on_error and not result.ok and not result.degraded:
                    aborted_at_index = index
                    # Append "skipped" placeholders for every remaining
                    # action so the UI / SSE consumer can render the abort
                    # cleanly without needing to reason about the absence.
                    for skipped_idx in range(index + 1, len(scene_actions)):
                        skipped_action = scene_actions[skipped_idx]
                        skipped_result = ActionResult(
                            index=skipped_idx,
                            kind=skipped_action.get("kind") or "unknown",
                            ok=False,
                            error="skipped: aborted",
                            duration_ms=0,
                        )
                        results.append(skipped_result)
                        self._emit_progress(progress_cb, {
                            "scene_key": scene_key,
                            "index": skipped_idx,
                            "kind": skipped_result.kind,
                            "state": "skipped",
                            "error": skipped_result.error,
                            "duration_ms": 0,
                        })
                    break
        finally:
            # Clear scene-scoped state so a follow-up run() (or a
            # nested call from a future container kind) starts from a
            # clean slate. ``prev_broadcast_scope`` will be None in
            # normal usage; the restore exists so reentrant calls —
            # should they ever happen — don't leak state across
            # boundaries.
            self._current_broadcast_scope = prev_broadcast_scope
            self._broadcast_is_explicit_empty = prev_explicit_empty

        # ``ok`` reflects whether *every* action succeeded — an aborted
        # run with skipped placeholders is not ``ok``.
        ok = all(r.ok for r in results)
        return SceneRunResult(
            scene_key=scene_key,
            ok=ok,
            actions=results,
            aborted_at_index=aborted_at_index,
            total_duration_ms=self._clock_ms() - run_started_ms,
        )

    @staticmethod
    def _emit_progress(progress_cb, payload):
        if progress_cb is None:
            return
        try:
            progress_cb(payload)
        except Exception:
            # swallow-ok: SSE listener crash must not undo a scene run
            logger.exception("scene runner: progress_cb raised")

    # ---- dispatch --------------------------------------------------------

    def _dispatch(self, index: int, action: dict) -> ActionResult:
        kind = action.get("kind")
        started = self._clock_ms()
        try:
            if kind == KIND_RL_PRESET:
                return self._run_rl_preset(index, action, started)
            if kind == KIND_WLED_PRESET:
                return self._run_wled_preset(index, action, started)
            if kind == KIND_RL_EFFECT:
                return self._run_rl_effect(index, action, started)
            if kind == KIND_STARTBLOCK:
                return self._run_startblock(index, action, started)
            if kind == KIND_SYNC:
                return self._run_sync(index, started)
            if kind == KIND_DELAY:
                return self._run_delay(index, action, started)
            if kind == KIND_OFFSET_GROUP:
                return self._run_offset_group(index, action, started)
            if kind == KIND_FADE:
                return self._run_fade(index, action, started)
            return ActionResult(
                index=index, kind=str(kind), ok=False,
                error="unknown_kind",
                duration_ms=self._clock_ms() - started,
            )
        except Exception as exc:
            logger.exception("scene runner: action %d (%s) raised", index, kind)
            return ActionResult(
                index=index, kind=str(kind), ok=False,
                error=f"exception: {exc}",
                duration_ms=self._clock_ms() - started,
            )

    # ---- planner inputs + dispatch adapter -----------------------------
    #
    # Every per-kind handler funnels through ``plan_action_dispatch`` (in
    # ``dispatch_planner``) and ``_execute_plan``. The planner is pure
    # — no transport, no SSE — and its WireOp output is the **single
    # source of truth** the cost estimator also consumes. See the parity
    # tests in tests/test_dispatch_parity.py for the contract.

    def _planner_inputs(self) -> dict:
        """Build the kwargs the dispatch planner needs from runner state."""
        return {
            "known_group_ids": self._known_group_ids(),
            "rl_preset_lookup": self._make_rl_preset_lookup(),
            "device_lookup": getattr(self.controller, "getDeviceFromAddress", None),
        }

    def _make_rl_preset_lookup(self):
        """Closure exposing the runner's rl-preset-service lookup to
        the planner so preset references resolve to the same merged
        params the runner would emit. Returns ``None`` when the
        service isn't wired (planner falls back to action params,
        matches today's behaviour).
        """
        rl_service = self.rl_presets_service
        if rl_service is None:
            return None
        def lookup(ref):
            try:
                if isinstance(ref, str) and ref.startswith("RL:"):
                    return rl_service.get(ref[3:])
                if isinstance(ref, int):
                    return rl_service.get_by_id(ref)
                if isinstance(ref, str):
                    stripped = ref.strip()
                    if stripped.isdigit():
                        return rl_service.get_by_id(int(stripped))
                    return rl_service.get(stripped)
            except Exception:
                logger.debug("rl_preset lookup failed for ref=%r", ref, exc_info=True)
                return None
            return None
        return lookup

    def _target_for_op(self, op) -> Optional[BroadcastTarget]:
        """Return the scene's broadcast scope when ``op`` is a true
        broadcast (target_group == 255); otherwise ``None``.

        Group / device-pinned ops (target_group != 255 or a unicast
        device send) get ``None`` because their underlying service
        method routes via ``transport_for_group`` / per-device
        transport — passing a target there would be misleading and
        would override the per-group routing.

        For broadcast ops the scope comes from
        ``self._current_broadcast_scope`` which run() computed at
        scene start. ``None`` is also returned when the scope is empty
        — the service then falls back to its single-transport route
        (which on N≥2 gateways returns False, surfacing as a
        send_failed action). Callers that must distinguish "no scope"
        from "explicit-empty scope" should consult
        :meth:`_broadcast_blocked` first.
        """
        if getattr(op, "target_group", None) != 255:
            return None
        return self._current_broadcast_scope

    def _broadcast_blocked(self, op) -> bool:
        """True when ``op`` is a broadcast (target_group == 255) AND
        the scene's explicit scope resolved to an empty set (every
        listed network is stale). The dispatch path must skip the
        service call in this case so the SYNC fallback to all_attached
        cannot silently widen the broadcast back to fleet-wide. The
        op is recorded as a degraded action instead.

        Returns False for auto-mode empty scope (the SYNC fallback to
        all_attached is the intended back-compat behaviour there).
        """
        if getattr(op, "target_group", None) != 255:
            return False
        return self._broadcast_is_explicit_empty

    def _dispatch_op(self, op) -> bool:
        """Translate one ``WireOp`` into the matching service call.

        The op's ``sender`` is the symbolic dispatch key the planner
        sets; this method is the only place that maps it to a concrete
        method on ``control_service`` / ``sync_service`` /
        ``controller``. Keeping this adapter inside the runner (and
        out of the planner) keeps the planner side-effect-free.
        """
        sender = op.sender
        payload = dict(op.payload)
        # Broadcast-blocked check: when the scene's explicit scope
        # resolved empty (all listed networks stale), broadcast ops
        # are degraded WITHOUT calling the underlying service. This
        # prevents the SYNC fallback from silently widening back to
        # all_attached, which would defeat the whole point of the
        # operator's explicit-scope choice.
        if self._broadcast_blocked(op):
            logger.warning(
                "scene runner: broadcast op (sender=%s) skipped — "
                "scene's explicit network_scope resolved to empty "
                "(every listed network is stale)",
                sender,
            )
            return False
        if sender == "send_offset":
            return bool(self.control_service.send_offset(
                targetGroup=op.target_group,
                target=self._target_for_op(op),
                **payload,
            ))
        if sender == "send_control":
            return bool(self.control_service.send_control(
                target=self._target_for_op(op),
                **payload,
            ))
        if sender == "send_wled_preset":
            return bool(self.control_service.send_wled_preset(
                target=self._target_for_op(op),
                **payload,
            ))
        if sender == "send_sync":
            ts24 = int(self._clock_ms()) & 0xFFFFFF
            # SYNC is always broadcast (recv3=FFFFFF); pass the scene-
            # level scope unconditionally. The empty-explicit guard
            # above already routed away from this path so we never
            # widen back to all_attached on a degenerate scope.
            return bool(self.sync_service.send_sync(
                ts24,
                payload.get("brightness", 0),
                trigger_armed=bool(payload.get("trigger_armed", False)),
                target=self._current_broadcast_scope,
            ))
        if sender == "send_startblock":
            method = getattr(self.controller, "sendStartblockControl", None)
            if method is None:
                return False
            scope = self._target_for_op(op)
            if scope is not None:
                payload["networks"] = scope.network_ids
            outcome = method(**payload)
            if isinstance(outcome, dict):
                self._startblock_problem = outcome.get("problem")
            return bool(outcome)
        logger.debug("scene runner: unknown op.sender %r — skipped", sender)
        return False

    def _networks_of(self, op) -> set:
        """Ids of the networks this op is meant for. One without devices is not among them."""
        device = op.payload.get("targetDevice")
        if device is not None:
            return {str(device.network_id)} if getattr(device, "network_id", None) else set()
        if op.target_group == 255 or op.sender == "send_sync":
            if op.sender == "send_startblock":
                blocks = self.controller.startblock_service.iter_startblock_devices()
                wanted = {str(dev.network_id) for dev in blocks if dev.network_id}
            else:
                wanted = set(networks_of_group(self.controller, 255))
            if self._current_broadcast_scope is not None:
                wanted &= set(self._current_broadcast_scope.network_ids)
            return wanted
        return set(networks_of_group(self.controller, op.target_group))

    def _why_failed(self, op) -> Optional[str]:
        """The reason for the operator, if it is a gateway that is on another channel."""
        away = {
            str(getattr(t, "network_id", None)) for t in getattr(self.controller, "transports", None) or ()
            if getattr(t, "is_off_channel", False)
        }
        if not away:
            return None
        networks = [self.controller.network_repository.get_by_id(nid) for nid in sorted(away & self._networks_of(op))]
        return _not_sent_in([str(n.name or n.id) for n in networks if n is not None], OFF_CHANNEL_TEXT)

    def _missed_networks(self, op) -> tuple[List[str], bool]:
        """Networks this op is meant for that have no gateway, and whether that is all of them.

        A network without devices is not missed. Without any gateway nothing is
        reported here: then the whole scene is pointless, and the step fails.
        """
        if not getattr(self.controller, "transports", None):
            return [], False
        wanted = self._networks_of(op)
        networks = [self.controller.network_repository.get_by_id(nid) for nid in sorted(wanted)]
        missed = [n for n in networks if n is not None and not has_gateway(self.controller, n.id)]
        return [str(n.name or n.id) for n in missed], bool(missed) and len(missed) == len(wanted)

    def _execute_plan(
        self, *, index: int, kind: str, plan: ActionDispatchPlan, started: int,
    ) -> ActionResult:
        """Iterate ``plan.ops``, dispatch each via :meth:`_dispatch_op`,
        AND-fold the booleans, build the ``ActionResult``. A degraded
        plan sends nothing, except for a container in which only some of
        the children have no receiver: the others go out. The offset_group
        container's per-phase ``detail`` (``offset_packets`` map +
        ``children`` list) is rebuilt from the per-op results.

        An op that did not go out because its network has no gateway makes the
        action degraded, not failed: the rest of the scene is for other
        networks.
        """
        if plan.degraded and not any((op.detail or {}).get("phase") == "child" for op in plan.ops):
            return ActionResult(
                index=index, kind=kind, ok=False,
                error=plan.error or "degraded",
                degraded=True,
                duration_ms=self._clock_ms() - started,
                detail=_strip_runtime_only(dict(plan.detail or {})),
            )

        # Track per-op results so the offset_group detail roll-up
        # below sees what the wire just carried.
        op_outcomes: List[Dict[str, Any]] = []
        all_ok = True
        missed: List[str] = []
        why: Optional[str] = None
        for op in plan.ops:
            names, all_missed = self._missed_networks(op)
            ok = all_missed or self._dispatch_op(op)
            reason = None if ok else self._why_failed(op)
            why = why or reason
            op_outcomes.append({
                "ok": ok and not names, "op": op, "missed": _not_sent_in(names) if ok and names else None,
                "why": reason,
            })
            if ok:
                missed.extend(name for name in names if name not in missed)
            else:
                all_ok = False

        # Build the action's detail. For offset_group containers the
        # detail mirrors today's runner output (offset_packets dict +
        # children list); for everything else the planner's detail
        # carries through (e.g. preset_key).
        if kind == KIND_OFFSET_GROUP:
            detail = _build_offset_group_detail(plan, op_outcomes)
            error = None if all_ok else why or "offset_group_partial_failure"
            # Empty plan with no ops AND no children → not-ok per
            # historical behaviour ("nothing to do, mark failed").
            if all_ok and not plan.ops and detail.get("child_count", 0) == 0:
                all_ok = False
        else:
            detail = _strip_runtime_only(dict(plan.detail or {}))
            error = None if all_ok else why or "send_failed"

        incomplete = (plan.degraded or bool(missed)) and all_ok
        return ActionResult(
            index=index, kind=kind, ok=all_ok and not incomplete,
            error=(_not_sent_in(missed) or plan.error or "degraded") if incomplete else error,
            degraded=incomplete,
            duration_ms=self._clock_ms() - started,
            detail=detail,
        )

    # ---- per-kind handlers ----------------------------------------------

    def _run_rl_preset(self, index: int, action: dict, started: int) -> ActionResult:
        return self._plan_and_execute(KIND_RL_PRESET, index, action, started)

    def _run_wled_preset(self, index: int, action: dict, started: int) -> ActionResult:
        return self._plan_and_execute(KIND_WLED_PRESET, index, action, started)

    def _run_rl_effect(self, index: int, action: dict, started: int) -> ActionResult:
        return self._plan_and_execute(KIND_RL_EFFECT, index, action, started)

    def _run_offset_group(self, index: int, action: dict, started: int) -> ActionResult:
        """Dispatch an ``offset_group`` container action.

        Phase 1 (OPC_OFFSET sequence — broadcast formula / per-group
        EXPLICIT / formula+overrides) and Phase 2 (children) are
        planned together by :func:`plan_action_dispatch`. The runner
        iterates the resulting ops and dispatches each via
        ``_dispatch_op``; per-phase detail rebuilds via the op-detail
        tags (``phase = "offset" | "child"``).
        """
        plan = plan_action_dispatch(action, **self._planner_inputs())
        logger.info(
            "offset_group dispatch: target=%s offset.mode=%s strategy=%s "
            "offset_packets=%d children=%d",
            action.get("target"), plan.detail.get("offset_mode"),
            plan.detail.get("wire_path"),
            plan.detail.get("offset_packets", 0),
            plan.detail.get("child_count", 0),
        )
        # Scope inheritance: a child action's "broadcast" must mean "the full
        # scope of the parent (this container)", not fleet-wide. For a
        # non-broadcast container we narrow the broadcast scope to the
        # networks the container's own target resolves to, for the duration
        # of this container's dispatch — so a child broadcast op (and the
        # container's own broadcast-formula offset op) fan out only to the
        # parent's networks. A broadcast container leaves the scene-level
        # scope untouched (broadcast parent = the scene's full scope).
        container_target = action.get("target")
        is_broadcast_container = (
            not isinstance(container_target, dict)
            or container_target.get("kind") == "broadcast"
        )
        prev_scope = self._current_broadcast_scope
        prev_explicit_empty = self._broadcast_is_explicit_empty
        if not is_broadcast_container:
            nids = list(_network_ids_for_target(self.controller, container_target))
            self._current_broadcast_scope = (
                BroadcastTarget.from_ids(nids) if nids else None
            )
            # The container's concrete target governs now; the scene-level
            # explicit-empty guard (which gates fleet-wide SYNC fallback)
            # does not apply to a parent that names its own networks.
            self._broadcast_is_explicit_empty = False
        try:
            return self._execute_plan(
                index=index, kind=KIND_OFFSET_GROUP, plan=plan, started=started,
            )
        finally:
            self._current_broadcast_scope = prev_scope
            self._broadcast_is_explicit_empty = prev_explicit_empty

    def _run_fade(self, index: int, action: dict, started: int) -> ActionResult:
        """Hand a fade to :class:`FadeService`, which knows who is in which network.

        "Only these groups" go to the networks they are in, whatever the scope
        of the scene, like the groups of any other step. "All" and "all except"
        follow the scope. A fade nobody would see is degraded, like any other
        step without a receiver or without a gateway for its network; one that
        a gateway could not send has failed.
        """
        plan = plan_action_dispatch(action, **self._planner_inputs())
        if plan.degraded:
            return self._execute_plan(index=index, kind=KIND_FADE, plan=plan, started=started)
        op = plan.ops[0]
        if not op.payload["only"] and self._broadcast_blocked(op):
            result = None
            error = "the networks of this scene do not exist any more"
        else:
            result = self.controller.fade_service.send_fade(
                target=self._target_for_op(op), **op.payload)
            error = result.error
        return ActionResult(
            index=index, kind=KIND_FADE, ok=error is None, error=error,
            degraded=bool(result and (
                result.nobody or result.only_no_gateway and getattr(self.controller, "transports", None))),
            duration_ms=self._clock_ms() - started,
        )

    def _known_group_ids(self) -> List[int]:
        """Best-effort list of currently-configured group ids.

        Used by the optimizer to decide between broadcast-formula and
        per-group strategies. Falls back to an empty list when no device
        repository is wired (test environments) — Strategy A still works
        because the broadcast doesn't need a device list.
        """
        repo = getattr(self.controller, "device_repository", None)
        if repo is None:
            return []
        try:
            devices = list(repo.list())
        except Exception:
            # swallow-ok: optimizer falls back to no-known-devices (Strategy A
            # broadcast still works without a device list); a flaky repository
            # call must not break scene playback. Debug-log so a recurring
            # repository regression is diagnosable.
            logger.debug(
                "scene runner: device_repository.list() failed; "
                "optimizer falls back to no-known-devices",
                exc_info=True,
            )
            return []
        ids: set[int] = set()
        for d in devices:
            gid = getattr(d, "groupId", None)
            if isinstance(gid, int) and 0 <= gid <= 254:
                ids.add(gid)
        return sorted(ids)

    def _run_startblock(self, index: int, action: dict, started: int) -> ActionResult:
        """A start block that did not confirm makes the step degraded. The scene goes on."""
        self._startblock_problem = None
        result = self._plan_and_execute(KIND_STARTBLOCK, index, action, started)
        if not (result.ok and self._startblock_problem):
            return result
        return replace(result, ok=False, degraded=True, error=self._startblock_problem)

    def _run_sync(self, index: int, started: int) -> ActionResult:
        # ts24 is injected at dispatch time inside ``_dispatch_op`` —
        # the planner emits a placeholder OPC_SYNC op with brightness=0
        # and trigger_armed=True (the runner's deliberate-sync contract,
        # distinct from autosync's flags=0 form).
        plan = plan_action_dispatch({"kind": KIND_SYNC}, known_group_ids=[])
        return self._execute_plan(
            index=index, kind=KIND_SYNC, plan=plan, started=started,
        )

    def _run_delay(self, index: int, action: dict, started: int) -> ActionResult:
        # Delay has no wire ops; the planner returns an empty op list
        # plus ``detail.duration_ms``. The runner sleeps and reports.
        duration_ms = int(action.get("duration_ms", 0))
        self._sleep(duration_ms / 1000.0)
        return ActionResult(
            index=index, kind=KIND_DELAY, ok=True,
            duration_ms=self._clock_ms() - started,
            detail={"requested_ms": duration_ms},
        )

    def _plan_and_execute(
        self, kind: str, index: int, action: dict, started: int,
    ) -> ActionResult:
        """Plan via the shared dispatcher, then execute. The single
        runner pattern that all per-kind handlers (except sync /
        delay, which have special enter/exit logic) collapse into."""
        plan = plan_action_dispatch(action, **self._planner_inputs())
        return self._execute_plan(
            index=index, kind=kind, plan=plan, started=started,
        )


def _not_sent_in(names: List[str], why: str = NO_GATEWAY) -> Optional[str]:
    """Same wording as :attr:`FadeResult.error`."""
    if not names:
        return None
    return "not sent in " + ", ".join(f"network {name} ({why})" for name in names)


# ---- module-level detail helpers -----------------------------------------
#
# Kept at module scope so the per-action detail roll-up (offset_group's
# {"offset_packets": ..., "children": ..., ...}) is easy to test in
# isolation. The runner is the only caller today.


# Internal-only keys the planner attaches to its detail blob — these
# are useful for the runner's per-op aggregation but should not leak
# into the operator-facing ``ActionResult.detail`` (the WebUI shows
# the post-strip dict). ``child_plans`` contains nested
# ActionDispatchPlan objects (not JSON-serialisable) and would also
# bloat the SSE payload.
_PLAN_DETAIL_RUNTIME_ONLY_KEYS = ("child_plans",)


def _strip_runtime_only(detail: Dict[str, Any]) -> Dict[str, Any]:
    """Remove planner-internal keys from a detail dict before it
    becomes ActionResult.detail. Returns a fresh dict."""
    return {k: v for k, v in detail.items()
            if k not in _PLAN_DETAIL_RUNTIME_ONLY_KEYS}


def _build_offset_group_detail(
    plan: "ActionDispatchPlan",
    op_outcomes: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Re-build the ``ActionResult.detail`` dict an ``offset_group``
    produces today from the per-op outcomes the runner just collected.

    Output shape (preserved from pre-refactor behaviour for SSE
    consumers):

    * ``wire_path``, ``offset_mode``, ``offset_packet_count``,
      ``offset_total_bytes`` — copied from ``plan.detail``.
    * ``offset_packets``: dict keyed by ``str(target_group)`` with
      per-OPC_OFFSET ``ok`` + ``mode`` + (on failure) ``stage`` +
      ``error``. Only Phase 1 ops contribute.
    * ``children``: list of per-child outcome dicts, one entry per
      child action of the container, indexed by ``child_index``.
      Each carries ``ok`` + ``kind`` + (on failure) ``error`` +
      (when degraded) ``degraded`` + ``target``.
    """
    offset_packets: Dict[str, Dict[str, Any]] = {}
    # Children may have multiple ops (groups[N] fan-out). Aggregate
    # per child_index — failure of any op marks the child failed.
    per_child: Dict[int, Dict[str, Any]] = {}

    child_plans = list(plan.detail.get("child_plans") or [])

    for outcome in op_outcomes:
        op = outcome["op"]
        ok = outcome["ok"]
        phase = (op.detail or {}).get("phase")
        if phase == "offset":
            row: Dict[str, Any] = {"ok": ok, "mode": op.payload.get("mode")}
            if op.target_group != 255:
                row["target_group"] = op.target_group
            if not ok:
                row["stage"] = "offset"
                row["error"] = outcome.get("missed") or outcome.get("why") or "send_offset_failed"
            offset_packets[str(op.target_group)] = row
        elif phase == "child":
            child_idx = (op.detail or {}).get("child_index", 0)
            child_kind = (op.detail or {}).get("child_kind")
            entry = per_child.setdefault(child_idx, {
                "index": child_idx, "kind": child_kind, "ok": True,
            })
            if not ok:
                missed = outcome.get("missed")
                # A real failure of one group counts more than a missing gateway of another.
                if missed is None or entry["ok"]:
                    entry["error"] = missed or outcome.get("why") or "send_failed"
                    entry.pop("degraded", None)
                    if missed:
                        entry["degraded"] = True
                entry["ok"] = False

    # Children that planned to ZERO ops (degraded — e.g. unresolved
    # device target) need entries too — pull from child_plans.
    for child_idx, child_plan in enumerate(child_plans):
        if child_idx in per_child:
            continue
        entry: Dict[str, Any] = {
            "index": child_idx, "kind": child_plan.kind,
            "ok": not child_plan.degraded,
        }
        if child_plan.degraded:
            entry["degraded"] = True
            if child_plan.error:
                entry["error"] = child_plan.error
            if child_plan.detail and "target" in child_plan.detail:
                entry["target"] = dict(child_plan.detail["target"])
        per_child[child_idx] = entry

    children = [per_child[idx] for idx in sorted(per_child.keys())]

    detail: Dict[str, Any] = {
        "wire_path":            plan.detail.get("wire_path"),
        "offset_mode":          plan.detail.get("offset_mode"),
        "offset_packets":       offset_packets,
        "offset_packet_count":  plan.detail.get("offset_packets", 0),
        "offset_total_bytes":   plan.detail.get("offset_total_bytes", 0),
        "children":             children,
    }
    return detail
