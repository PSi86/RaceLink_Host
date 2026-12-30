"""Gateway orchestration service: transport events, reply matching, lifecycle.

The single largest service in the host. Owns:

* The **pending-matcher registry** (:class:`PendingMatcherRegistry` from
  ``pending_requests``) used for unicast and multi-sender request/reply
  matching via ``send_and_match``.
* The **TX listener path** (``on_transport_tx``) that stamps a pending
  expectation when a unicast request goes out, and the matching
  **RX listener path** (``on_transport_event`` →
  ``pending_try_match``) that clears the expectation on a reply. A
  device that has not answered in time is shown as offline
  (``_answer_overdue``).
* **Reconnect** (``schedule_reconnect``) and **auto-restore**
  (``_spawn_auto_reassign_worker`` via a bounded
  ``ThreadPoolExecutor``) when the gateway disconnects or a node
  comes back with the wrong groupId.
* **High-level dispatch helpers**: ``send_config``, ``send_sync``,
  ``send_stream`` — orchestrate the transport's primitive
  ``send_*`` ops with retries and ACK-collection.

Threading: this module is the host's primary cross-thread surface.
The transport's RX reader thread fans out to ``on_transport_event``;
web request threads + the scene runner call the dispatch helpers
synchronously. Audit findings A1–A6 + B5 (see the active project-
wide audit plan in ``.claude/plans/``) added the TX-serialization
lock, the ``_pending_config_lock`` and ``_pending_expect_lock``,
and the SSE broadcast lock-discipline fix that this service
depends on.
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any, Optional

from ..domain import create_device, default_device_name, get_dev_type_info, state_scope
from ..domain.group_numbers import group_exists
from ..protocol import opcode_name as protocol_opcode_name
from ..protocol import request_direction, response_opcode, response_policy, rules as protocol_rules
from ..transport.broadcast_fanout import (
    broadcast_fanout,
    resolve_broadcast_transports,
    resolve_group_transports,
    serves_another_network,
)
from ..transport.broadcast_target import BroadcastTarget
from ..transport.framing import mac_last3_from_hex
from ..transport.gateway_events import (
    EV_ERROR,
    EV_RF_CHANGED,
    EV_STATE_CHANGED,
    EV_STATE_REPORT,
    EV_TX_DONE,
    EV_TX_REJECTED,
    GATEWAY_STATE_IDLE,
    GATEWAY_STATE_NAME,
    GATEWAY_STATE_RX,
    GATEWAY_STATE_RX_WINDOW,
    GATEWAY_STATE_UNKNOWN,
    LP,
    RF_CHANGE_OK,
    RF_CHANGE_REASON_NAME,
)
from ..transport.send_retry import was_busy
from .pending_requests import (
    PendingMatcher,
    PendingMatcherRegistry,
)
from . import rf_timing
from .wait_report import report_wait

# Without an answer to these it is open whether the device is there: older
# firmware does not answer when it does not know the setting.
_MAY_STAY_UNANSWERED = frozenset({int(LP.OPC_GET_CONFIG) & 0x7F, int(LP.OPC_GET_RF_CONFIG) & 0x7F})

#: How often a gateway is told to go back to its channel, 1 s each.
RETURN_ATTEMPTS = 3
#: What the operator can do when it has not worked.
NOT_BACK_ON_CHANNEL = (
    "The gateway has not confirmed that it is back on its channel. Unplug it and plug "
    "it in again. Until then nothing is sent to its network."
)

logger = logging.getLogger(__name__)


class _NullLock:
    """Fallback context manager used when no state lock is available."""

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class GatewayService:
    def __init__(self, controller):
        self.controller = controller
        self._auto_reassign_cooldown_s = 2.0
        # Stage 2 Part 3: cooldown keyed by ``(gateway_id, mac)``. The
        # leading ``Optional[str]`` element is ``None`` for the legacy
        # single-gateway code path (gateway_id unknown / wildcard) and
        # the transport's ``ident_mac`` once events carry the tag.
        self._auto_reassign_recent: dict[tuple[Optional[str], str], float] = {}
        self._auto_reassign_lock = threading.Lock()
        # A7: bounded executor for auto-restore workers. The previous
        # implementation kept a ``list[Thread]`` and pruned dead
        # entries on every spawn — which never pruned if no further
        # spawns happened, leaving up to N+1 dead Thread objects in
        # memory until process exit. ``ThreadPoolExecutor`` caps
        # concurrent work at ``max_workers`` (8 is plenty for typical
        # fleets) and reuses threads across submissions; an idle pool
        # holds 0 active threads.
        #
        # ``_auto_restore_futures`` keeps the in-flight futures so the
        # test hook ``_join_auto_restore_workers`` can wait on them
        # deterministically (mirrors the previous behaviour).
        self._auto_restore_executor = ThreadPoolExecutor(
            max_workers=8,
            thread_name_prefix="rl-auto-restore",
        )
        self._auto_restore_futures: list[Future] = []
        # Per-MAC tracking so OTA can wait specifically on the auto-restore
        # worker for the device it just flashed, rather than the global
        # list (which may include unrelated workers). Keyed by 12-char
        # uppercase MAC hex. See ``wait_for_auto_restore``.
        self._auto_restore_futures_by_mac: dict[str, Future] = {}
        # One entry per search that is listening right now: the gateway it
        # listens on (None for all) and the nodes waiting for their group. See
        # ``hold_group_restores``. Guarded by ``_auto_reassign_lock``.
        self._group_restore_holds: list[tuple[Optional[str], dict[str, tuple]]] = []
        # Per-MAC threading.Event signalling "device sent IDENTIFY_REPLY".
        # Used by OTA to gate "next device starts" on "previous device
        # rebooted and re-registered on RaceLink radio". The event is
        # cleared by the OTA workflow before each AP-Open and set in
        # ``on_transport_event`` when an IDENTIFY_REPLY arrives.
        self._identify_events: dict[str, threading.Event] = {}
        self._identify_events_lock = threading.Lock()
        # Transport redesign (plan Phase B): the Host owns request/reply
        # matching now that the Gateway stays in Continuous RX. The registry
        # unblocks unicast waiters as soon as the expected frame arrives; any
        # unmatched frame continues through the existing unsolicited pipeline
        # in ``on_transport_event``.
        #
        # Stage 2 Part 3: the registry is now keyed per-transport (by
        # ``gateway_id`` = transport.ident_mac). At N=1 attached gateway,
        # every matcher/event lands in the same default-bucket and the
        # behaviour is byte-identical to Stage 2 Part 2. With multiple
        # transports, matchers tagged with a concrete ``gateway_id``
        # only see events from their own transport, eliminating the
        # bucket-key collision risk for two devices that share the
        # same last-3 MAC bytes across different gateways.
        self._pending_registries: dict[Optional[str], PendingMatcherRegistry] = {}
        self._pending_registries_lock = threading.Lock()
        # Default / wildcard registry: matchers with ``gateway_id=None``
        # (legacy single-gateway code paths) live here. Eagerly created
        # so ``self._pending_registry`` always resolves without locking.
        self._pending_registries[None] = PendingMatcherRegistry()
        # Reserved for future use; disabled by default because the observed
        # "bulk set group times out on the second device" problem turned out
        # to be a host-side deadlock (web thread held ``ctx.rl_lock`` across
        # the blocking wait, starving the reader thread in
        # ``handle_ack_event``). See ``_apply_device_meta_updates`` in
        # ``racelink/web/api.py`` for the lock-scope fix. Keep this knob at
        # 0.0 unless a separate diagnostic specifically warrants it.
        self.post_match_settle_s: float = 0.0

    @property
    def transport(self):
        return getattr(self.controller, "transport", None)

    @property
    def _pending_registry(self) -> PendingMatcherRegistry:
        """Back-compat accessor for the default / wildcard registry.

        Stage 2 Part 3 keeps a per-gateway dict of registries; this
        property returns the ``gateway_id=None`` bucket, which is the
        bucket the single-gateway code paths used before the split.
        Tests and any non-routing call site can keep using this name.
        """
        return self._pending_registries[None]

    def _registry_for(self, gateway_id: Optional[str]) -> PendingMatcherRegistry:
        """Return (lazily creating) the registry for ``gateway_id``.

        ``None`` always resolves to the default/wildcard registry that
        was created eagerly in ``__init__``. A concrete ``ident_mac``
        gets its own registry so the fast-bucket lookup keys cannot
        collide across transports that happen to share the same
        last-3 MAC bytes on different devices.
        """
        if gateway_id is None:
            return self._pending_registries[None]
        with self._pending_registries_lock:
            reg = self._pending_registries.get(gateway_id)
            if reg is None:
                reg = PendingMatcherRegistry()
                self._pending_registries[gateway_id] = reg
            return reg

    def _state_lock(self):
        """Return the state-repository mutation lock, or a no-op fallback.

        Callers use this as a context manager to serialize device/group
        mutations that race with web-thread reads (plan P1-4).
        """
        repo = getattr(self.controller, "state_repository", None)
        lock = getattr(repo, "lock", None) if repo is not None else None
        if lock is None:
            return _NullLock()
        return lock

    def send_and_match(
        self,
        send_fn,
        matcher: PendingMatcher,
        *,
        transport=None,
    ) -> tuple[list[dict], str]:
        """Unified send + wait-for-matching-events primitive.

        Registers ``matcher`` with the host's pending-matcher registry,
        invokes ``send_fn``, and blocks on the matcher's condition until
        one of: ``expected_count`` events collected, idle window expires,
        or hard ceiling reached.

        Returns ``(collected_events, reason)`` where ``reason ∈
        {"count", "idle", "max_timeout", "no_reply", "stopped"}``. The matcher is
        always removed from the registry in the ``finally`` block — safe
        to call multiple times if needed.

        The single primitive for all "outbound TX → inbound reply"
        coordination — covers unicast 1-reply, multi-sender N-reply,
        and wildcard discovery flows.

        ``transport``: Stage 2 Part 3 hook for explicit multi-network
        routing. When supplied, hooks are installed on that specific
        transport and the matcher inherits its ``ident_mac`` as the
        ``gateway_id`` filter (so cross-transport replies cannot
        accidentally satisfy the wait). Defaults to ``self.transport``
        which is ``_transports[0]`` — i.e. legacy single-gateway
        behaviour.
        """
        if transport is None:
            transport = self.transport
        if not transport:
            return [], "no_reply"

        # If the caller did not pre-set ``matcher.gateway_id`` and the
        # routed transport has a known identity, tag the matcher so
        # the per-gateway registry routes events from sibling
        # transports past it. Concrete-id callers (e.g. tests) keep
        # whatever value they put on the matcher.
        if matcher.gateway_id is None:
            ident = getattr(transport, "ident_mac", None)
            if ident:
                matcher.gateway_id = ident

        self.install_transport_hooks(transport=transport)
        registry = self._registry_for(matcher.gateway_id)
        registry.register(matcher)
        t_start = time.monotonic()
        try:
            send_fn()
            # From here, not from ``t_start``: sending waits until the
            # gateway is free, and that is no time the node had to answer.
            reason = matcher.wait(on_send_complete=time.monotonic())
        finally:
            registry.cancel(matcher)
        logger.debug(
            "%s send_and_match EXIT reason=%s collected=%d elapsed=%.3fs",
            self._gateway_label_for_transport(transport),
            reason,
            len(matcher.collected),
            time.monotonic() - t_start,
        )
        return list(matcher.collected), reason

    def send_broadcast_and_match(
        self,
        send_factory,
        matcher: PendingMatcher,
    ) -> tuple[list[dict], str]:
        """Broadcast variant of :meth:`send_and_match` — fan out across
        every attached transport, collect replies through a single
        wildcard matcher.

        ``send_factory(transport)`` is invoked once per transport in
        ``controller.transports`` to fire the broadcast through that
        specific port. The matcher must use ``gateway_id=None``
        (wildcard) so it collects replies from any transport; this
        helper enforces that constraint defensively. RX events from
        every transport land in the default registry where the
        wildcard matcher lives — see ``on_transport_event``'s dispatch
        that always offers each event to the ``None`` bucket.

        At N=1 attached gateway this collapses to one ``send_factory``
        call and is byte-identical to ``send_and_match``. Stage 3
        callers (discovery, multi-network broadcast streams) swap
        their fixed ``send_fn`` over to this fan-out.
        """
        transports = list(getattr(self.controller, "transports", None) or [])
        if not transports:
            return [], "no_reply"
        # The matcher must be wildcard so replies from any transport
        # can collect into it; force-clear any concrete gateway_id.
        matcher.gateway_id = None
        for t in transports:
            self.install_transport_hooks(transport=t)
        registry = self._registry_for(None)
        registry.register(matcher)
        t_start = time.monotonic()
        try:
            for t in transports:
                try:
                    send_factory(t)
                except Exception:
                    logger.exception(
                        "send_broadcast_and_match: send_factory raised for transport %r",
                        getattr(t, "ident_mac", "?"),
                    )
            # Counted from the last gateway, see ``send_and_match``.
            reason = matcher.wait(on_send_complete=time.monotonic())
        finally:
            registry.cancel(matcher)
        logger.debug(
            "send_broadcast_and_match EXIT reason=%s collected=%d transports=%d elapsed=%.3fs",
            reason,
            len(matcher.collected),
            len(transports),
            time.monotonic() - t_start,
        )
        return list(matcher.collected), reason

    def _build_unicast_matcher(
        self,
        recv3: bytes,
        opcode7: int,
        timeout_s: float,
        discriminator: Optional[int] = None,
        *,
        gateway_id: Optional[str] = None,
    ) -> Optional[PendingMatcher]:
        """Build a single-reply matcher for unicast request/response.

        Returns ``None`` when the opcode has no expected reply
        (``RESP_NONE`` policy) — the caller should fire-and-forget in
        that case. Broadcast targets (``recv3 == FFFFFF``) get a
        wildcard ``sender_filter`` with idle-timeout enabled so the
        first reply wins and stragglers tail off cleanly.

        ``gateway_id`` (Stage 3): the ``ident_mac`` of the routed
        transport, stamped onto the matcher so the registry refuses
        replies from sibling transports. Required for unicast
        targets (non-broadcast ``recv3``); pure-broadcast matchers
        (``recv3 == FFFFFF``) keep ``gateway_id=None`` as the
        wildcard semantics.
        """
        opcode7 = int(opcode7) & 0x7F
        recv3_b = bytes(recv3 or b"")
        sender_filter_bytes = recv3_b if recv3_b and recv3_b != b"\xFF\xFF\xFF" else None

        try:
            rule = protocol_rules.find_rule(opcode7)
        except Exception:
            # swallow-ok: unknown opcode -> no rule -> caller downgrades policy to RESP_NONE
            rule = None

        policy = int(response_policy(opcode7)) if rule else int(protocol_rules.RESP_NONE)
        if policy == int(protocol_rules.RESP_NONE):
            return None

        sender_filter = (
            frozenset({sender_filter_bytes}) if sender_filter_bytes is not None else None
        )
        idle_s = rf_timing.COLLECT_IDLE_TIMEOUT_S if sender_filter is None else 0.0

        # Stage 3: concrete sender_filter requires gateway_id; the
        # registry's ``register`` would otherwise raise. We let the
        # error propagate from there rather than swallowing here so
        # the call-site stacktrace is meaningful when this misfires.
        matcher_gateway_id = gateway_id if sender_filter is not None else None

        if policy == int(protocol_rules.RESP_ACK):
            return PendingMatcher(
                sender_filter=sender_filter,
                expected_ack_of=opcode7,
                gateway_id=matcher_gateway_id,
                expected_count=1,
                idle_timeout_s=idle_s,
                max_timeout_s=float(timeout_s),
            )
        # RESP_SPECIFIC
        rsp_opc = int(response_opcode(opcode7)) & 0x7F if rule else opcode7
        return PendingMatcher(
            sender_filter=sender_filter,
            expected_opcode=rsp_opc,
            gateway_id=matcher_gateway_id,
            discriminator_field="option" if discriminator is not None else None,
            discriminator_value=discriminator,
            expected_count=1,
            idle_timeout_s=idle_s,
            max_timeout_s=float(timeout_s),
        )

    def send_and_wait_with_retries(
        self,
        recv3: bytes,
        opcode7: int,
        send_fn,
        *,
        attempts: Optional[int] = None,
        per_attempt_timeout_s: Optional[float] = None,
        retry_delay_s: Optional[float] = None,
        transport=None,
        on_wait=None,
    ) -> tuple[list[dict], bool]:
        """Wait-for-reply with bounded retries on transient timeout.

        Builds a unicast :class:`PendingMatcher` per attempt and
        delegates to :meth:`send_and_match`. The per-attempt timeout is
        short (``rf_timing.UNICAST_ATTEMPT_TIMEOUT_S``, default 1.5 s); a
        single dropped frame on either direction triggers an automatic
        retry rather than a false-negative timeout for the caller.
        Success on any attempt short-circuits.

        Defaults pulled from :mod:`rf_timing`. Worst case
        ≈ ``per_attempt × attempts + retry_delay × (attempts - 1)``,
        which with the defaults is ~4.7 s — *shorter* than the
        old 8 s single-attempt timeout this helper replaces, even
        for genuinely-offline devices.

        ``transport``: Stage 2 Part 3 multi-network routing hook. When
        ``None`` (the default), the unicast target's transport is
        derived from ``controller.transport_for_device(recv3)``. At
        N=1 attached gateway this resolves to the same transport every
        caller already closed over in ``send_fn`` — behaviour is
        identical to the pre-Part-3 path. Callers that already chose a
        transport explicitly (e.g. ``setNodeGroupId``) pass it through
        so the matcher's ``gateway_id`` tag matches the actual sender.

        ``on_wait``: told about every attempt, see
        :mod:`racelink.services.wait_report`.
        """
        opcode7 = int(opcode7) & 0x7F
        n = int(attempts if attempts is not None else rf_timing.UNICAST_MAX_ATTEMPTS)
        if n < 1:
            n = 1
        per = float(
            per_attempt_timeout_s
            if per_attempt_timeout_s is not None
            else rf_timing.UNICAST_ATTEMPT_TIMEOUT_S
        )
        delay = float(
            retry_delay_s if retry_delay_s is not None else rf_timing.UNICAST_RETRY_DELAY_S
        )

        # Resolve the optional sender device once for the mark_online hook.
        recv3_b = bytes(recv3 or b"")
        sender_filter_bytes = recv3_b if recv3_b and recv3_b != b"\xFF\xFF\xFF" else None
        sender_filter_hex = sender_filter_bytes.hex().upper() if sender_filter_bytes else ""
        sender_dev = (
            self.controller.getDeviceFromAddress(sender_filter_hex)
            if sender_filter_hex
            else None
        )

        # Resolve the routed transport. Explicit ``transport=`` wins;
        # otherwise prefer the device's network binding (multi-network
        # path); finally fall back to ``self.transport`` (single-
        # gateway default).
        routed_transport = transport
        if routed_transport is None and sender_filter_hex:
            try:
                routed_transport = self.controller.transport_for_device(sender_filter_hex)
            except Exception:
                # swallow-ok: routing helper is best-effort, fall back
                # to the singleton.
                routed_transport = None
        if routed_transport is None:
            routed_transport = self.transport
        if not routed_transport:
            return [], False
        gateway_id_filter = getattr(routed_transport, "ident_mac", None)

        # Stage 3: a unicast send requires a concrete ``gateway_id``
        # so the matcher can reject cross-transport replies. The only
        # case ``ident_mac`` is ``None`` is the brief pre-handshake
        # window before ``discover_and_open`` populates it; refusing
        # to send here is strictly safer than stamping a wildcard
        # matcher and letting a sibling transport's RX feed satisfy
        # it. Broadcast sends (``recv3 == FFFFFF``) still flow — the
        # matcher's ``sender_filter`` is ``None`` there and the
        # registry allows wildcard gateway_id.
        if sender_filter_hex and not gateway_id_filter:
            logger.warning(
                "send_and_wait_with_retries: routed transport has no "
                "ident_mac yet (pre-handshake?); refusing to send unicast "
                "opcode=0x%02X to %s",
                opcode7, sender_filter_hex,
            )
            return [], False

        opcode_name = self.opcode_name(opcode7)
        last_events: list[dict] = []
        for attempt in range(n):
            matcher = self._build_unicast_matcher(
                recv3, opcode7, per,
                discriminator=None,
                gateway_id=gateway_id_filter,
            )
            if matcher is None:
                # Opcode with no expected reply — fire-and-forget; no point
                # retrying. Mirrors the legacy ``RESP_NONE`` short-circuit.
                self.install_transport_hooks(transport=routed_transport)
                send_fn()
                return [], False
            matcher.on_window = lambda _got, window_s, deadline, number=attempt + 1: report_wait(
                on_wait, routed_transport, "reply", round=number, rounds=n, expected=1,
                window_s=window_s, deadline=deadline,
            )
            t0 = time.monotonic()
            gw_label = self._gateway_label_for_transport(routed_transport)
            logger.debug(
                "%s send_and_wait ENTER sender=%s opcode=0x%02X(%s) attempt=%d/%d timeout=%.2fs",
                gw_label,
                sender_filter_hex or "broadcast",
                opcode7,
                opcode_name,
                attempt + 1,
                n,
                per,
            )
            events, reason = self.send_and_match(send_fn, matcher, transport=routed_transport)
            elapsed = time.monotonic() - t0
            if events:
                logger.debug(
                    "%s send_and_wait EXIT  MATCHED sender=%s opcode=0x%02X(%s) reason=%s "
                    "attempt=%d/%d elapsed=%.3fs",
                    gw_label,
                    sender_filter_hex or "broadcast",
                    opcode7,
                    opcode_name,
                    reason,
                    attempt + 1,
                    n,
                    elapsed,
                )
                if sender_dev is not None:
                    try:
                        with self._state_lock():
                            sender_dev.mark_online()
                    except Exception:
                        logger.exception("RaceLink: mark_online after match raised")
                # Post-match settle (default 0.0 — diagnostic knob only).
                settle = float(getattr(self, "post_match_settle_s", 0.0) or 0.0)
                if settle > 0.0:
                    time.sleep(settle)
                return events, True
            logger.debug(
                "%s send_and_wait EXIT  TIMEOUT sender=%s opcode=0x%02X(%s) reason=%s "
                "attempt=%d/%d elapsed=%.3fs",
                gw_label,
                sender_filter_hex or "broadcast",
                opcode7,
                opcode_name,
                reason,
                attempt + 1,
                n,
                elapsed,
            )
            last_events = events
            if attempt < n - 1 and delay > 0.0:
                time.sleep(delay)
        logger.debug(
            "send_and_wait_with_retries: exhausted %d attempts (opcode=0x%02X, per=%.2fs)",
            n,
            opcode7,
            per,
        )
        if sender_dev is not None and opcode7 not in _MAY_STAY_UNANSWERED:
            with self._state_lock():
                sender_dev.mark_offline(f"Missing reply ({opcode_name})")
        return last_events, False


    @staticmethod
    def compute_collect_max_timeout(
        expected: int,
        *,
        base_s: float = rf_timing.COLLECT_BASE_S,
        per_device_s: float = rf_timing.COLLECT_PER_DEVICE_S,
        ceiling_s: float = rf_timing.COLLECT_MAX_CEILING_S,
    ) -> float:
        """Derive a max-timeout ceiling from the expected responder count.

        ``base_s`` covers LBT/jitter + first-reply latency; ``per_device_s``
        scales with the known population. The final value is clamped to
        ``ceiling_s`` so very large groups cannot pin the server thread.
        """
        n = max(0, int(expected))
        return min(ceiling_s, base_s + n * float(per_device_s))

    def send_config(
        self,
        option,
        data0=0,
        data1=0,
        data2=0,
        data3=0,
        recv3=b"\xFF\xFF\xFF",
        wait_for_ack: bool = False,
        timeout_s: Optional[float] = None,
        on_wait=None,
    ):
        recv3_hex = recv3.hex().upper() if isinstance(recv3, (bytes, bytearray)) else ""

        # Multi-network routing: OPC_CONFIG is unicast-only by design
        # (see config_service.send_config docstring). Route to the
        # device's bound transport instead of the singleton primary,
        # otherwise on N≥2 gateways the wire goes out the wrong radio
        # and the device never sees the config — and the matcher
        # (which IS routed via transport_for_device in
        # send_and_wait_with_retries) waits forever on its own gateway.
        transport = None
        if recv3_hex and recv3_hex != "FFFFFF":
            try:
                transport = self.controller.transport_for_device(recv3_hex)
            except Exception:
                # swallow-ok: routing helper best-effort; fall back to
                # singleton — at N=1 that IS the device's gateway.
                logger.debug(
                    "sendConfig: transport_for_device raised for %s",
                    recv3_hex, exc_info=True,
                )
                transport = None
        if transport is None:
            transport = self.transport
        if transport is None:
            logger.warning("sendConfig: communicator not ready")
            return False if wait_for_ack else None

        dev = None
        if recv3_hex and recv3_hex != "FFFFFF":
            # Locked stash — paired with ``take_pending_config`` on the RX
            # path below. See controller docstring for the threading
            # contract.
            self.controller.stash_pending_config(recv3_hex, option, data0)
            dev = self.controller.getDeviceFromAddress(recv3_hex)
            if dev and wait_for_ack:
                dev.ack_clear()

        def _send():
            return transport.send_config(
                recv3=recv3,
                option=int(option) & 0xFF,
                data0=int(data0) & 0xFF,
                data1=int(data1) & 0xFF,
                data2=int(data2) & 0xFF,
                data3=int(data3) & 0xFF,
            )

        if wait_for_ack:
            if not dev:
                _send()
                return False
            per_attempt = (
                float(timeout_s)
                if timeout_s is not None
                else rf_timing.UNICAST_ATTEMPT_TIMEOUT_S
            )
            events, _ = self.send_and_wait_with_retries(
                recv3,
                LP.OPC_CONFIG,
                _send,
                per_attempt_timeout_s=per_attempt,
                transport=transport,
                on_wait=on_wait,
            )
            if not events:
                return False
            ev = events[-1]
            return bool(int(ev.get("ack_status", 1)) == 0)
        # No ACK is awaited, so the outcome of the send is all the caller can
        # learn: falsy when the gateway refused the message or did not answer.
        outcome = _send()
        return True if outcome is None else outcome

    def send_sync(self, ts24, brightness, recv3=b"\xFF\xFF\xFF", *,
                  trigger_armed: bool = False,
                  target: Optional[BroadcastTarget] = None) -> bool:
        """Send an ``OPC_SYNC`` clock-tick packet.

        Unicast (``recv3 != FFFFFF``) routes via ``transport_for_device``
        and the ``target`` kwarg is ignored — the receiver's network
        membership determines the radio.

        Broadcast (``recv3 == FFFFFF``):

        * ``target`` is the explicit set of networks the broadcast
          addresses. Scene-driven sync passes
          ``BroadcastTarget.from_ids(scene_network_set)``; manual /
          fleet-wide callers pass ``BroadcastTarget.all_attached(controller)``.
        * Each addressed network's frame is sent on its bound
          transport. Workers dispatch in parallel via
          :func:`broadcast_fanout` — the wall-clock cost is bounded
          by the slowest single-radio airtime, not by N × airtime.
        * Cross-network ``arm_on_sync`` coordination works because all
          ``setTx`` calls land within a few ms of each other (Thread
          start latency dominates over USB write).

        Back-compat fallback: when ``target`` is None, the call
        defaults to "all attached transports" with a deprecation
        warning. Callers should be migrated to set ``target``
        explicitly so unintended cross-network sync ticks (and the
        ``arm_on_sync`` fires they could trigger on uninvolved
        networks) are eliminated.

        ``trigger_armed`` adds ``SYNC_FLAG_TRIGGER_ARMED`` to the
        wire body (operator-driven sync that materialises pending
        arm-on-sync state). Autosync MUST leave it ``False``.

        Returns ``True`` if every addressed gateway has sent it.
        """
        from ..protocol.packets import SYNC_FLAG_TRIGGER_ARMED
        flags = SYNC_FLAG_TRIGGER_ARMED if trigger_armed else 0
        ts24_int = int(ts24) & 0xFFFFFF
        brightness_int = int(brightness) & 0xFF
        recv3_b = bytes(recv3 or b"")

        # Unicast: route to the device's network-bound transport.
        if recv3_b and recv3_b != b"\xFF\xFF\xFF":
            controller = getattr(self, "controller", None)
            routed = None
            if controller is not None:
                try:
                    sender_hex = recv3_b.hex().upper()
                    routed = controller.transport_for_device(sender_hex)
                except Exception:
                    # swallow-ok: routing helper is best-effort; the
                    # fallback singleton still works at N=1.
                    routed = None
            if routed is None:
                routed = self.transport
            if routed is None:
                logger.warning("sendSync: communicator not ready")
                return False
            outcome = routed.send_sync(recv3=recv3_b, ts24=ts24_int,
                                       brightness=brightness_int, flags=flags)
            return outcome is None or bool(outcome) or was_busy(outcome)

        # Broadcast: resolve target → transports, then fan out in parallel.
        transports = resolve_broadcast_transports(
            self.controller, target,
            label="send_sync",
            fallback_transport=self.transport,
        )
        if not transports:
            return False

        results = broadcast_fanout(
            transports,
            lambda t: t.send_sync(
                recv3=recv3_b, ts24=ts24_int,
                brightness=brightness_int, flags=flags,
            ),
            label="send_sync",
        )
        # A busy gateway refuses the SYNC, but keeps it and sends it itself as
        # soon as it is free. Sending it again would only delay that.
        sent = [r.ok or was_busy(r.outcome) for r in results]
        for result, was_sent in zip(results, sent):
            if not was_sent:
                logger.warning(
                    "send_sync: not sent by gateway %s (%s)", getattr(result.transport, "ident_mac", None),
                    result.error or getattr(result.outcome, "code", "") or "no result in time",
                )
        watch = getattr(self.controller, "dimming_watch", None)
        if trigger_armed and watch is not None:
            for transport in transports:
                watch.sync_sent(transport)
        return all(sent)

    def send_stream(
        self,
        payload: bytes,
        groupId: Optional[int] = None,
        device=None,
        retries: int = rf_timing.STREAM_MAX_ATTEMPTS - 1,
        timeout_s: float = rf_timing.STREAM_ATTEMPT_TIMEOUT_S,
        expected_devices=None,
    ) -> dict[str, Any]:
        """Send one payload and collect the ACKs.

        ``{"expected": n, "acked": n, "silent": [address, ...]}``; ``silent``
        are the devices that were expected to answer and have not. Empty
        without a gateway.
        """
        if device is None and groupId is None:
            raise ValueError("sendStream requires groupId or device")
        # ``expected_devices`` (group broadcast only): the explicit set of
        # devices to wait for ACKs from, decoupled from the broadcast target.
        # The frame still goes to the whole group (recv3=FFFFFF) so every
        # device receives it, but only these devices count toward the
        # expected-ACK total. The startblock control uses it to wait on just
        # the STARTBLOCK-capable members of a group — a plain WLED node in the
        # group never ACKs an OPC_STREAM and would otherwise burn the retry
        # budget. When ``None`` the expected set is every online group member
        # (back-compat).

        # Multi-network routing: a stream addresses one device (unicast)
        # or one group (broadcast within the network owning that group).
        # Either way the right transport is the device's / group's bound
        # one, not the singleton primary. Without this, on N≥2 gateways
        # the wire goes out the wrong radio and the stream silently
        # never reaches the targets.
        if device is not None:
            transport = None
            try:
                addr = str(getattr(device, "addr", "") or "")
                if addr:
                    transport = self.controller.transport_for_device(addr)
            except Exception:
                logger.debug(
                    "sendStream: transport routing raised", exc_info=True,
                )
            if transport is None:
                attached = list(getattr(self.controller, "transports", None) or ())
                network_id = getattr(device, "network_id", None)
                if len(attached) > 1 or any(serves_another_network(self.controller, t, network_id) for t in attached):
                    logger.warning(
                        "sendStream: not sent to %s, %s", device.addr, self.controller._no_route_hint(network_id),
                    )
                    return {"expected": 1, "acked": 0, "silent": [device.addr]}
                transport = self.transport
            if transport is None:
                logger.warning("sendStream: communicator not ready")
                return {}
            return self._stream_on(transport, payload, groupId, device, retries, timeout_s, None)

        assert groupId is not None  # narrowed by the guard above
        routes = resolve_group_transports(
            self.controller, int(groupId), label="sendStream", fallback_transport=self.transport,
        )
        if len(routes) <= 1:
            if not routes:
                return {}
            return self._stream_on(routes[0], payload, groupId, None, retries, timeout_s, expected_devices)
        # Group 0 is in no network, its devices can be in several.
        with self._state_lock():
            pool = list(expected_devices) if expected_devices is not None else [
                dev for dev in self.controller.device_repository.list() if int(dev.groupId or 0) == int(groupId)
            ]
        route_of = {dev.addr: self.controller.transport_for_device(dev.addr) for dev in pool}
        # One without a gateway gets nothing, and is not confirmed.
        unreached = [addr for addr, route in route_of.items() if route not in routes]
        total: dict[str, Any] = {"expected": len(unreached), "acked": 0, "silent": unreached}
        # First where a device is online: nobody waits for the answer of one that is off.
        online = [route_of[dev.addr] for dev in pool if dev.link_online]
        for route in sorted(routes, key=lambda route: route not in online):
            part = self._stream_on(route, payload, groupId, None, retries, timeout_s, [
                dev for dev in pool if route_of[dev.addr] is route
            ])
            total = {key: value + part[key] for key, value in total.items()}
        return total

    def _stream_on(
        self, transport, payload: bytes, groupId: Optional[int], device, retries: int, timeout_s: float,
        expected_devices,
    ) -> dict[str, Any]:
        """:meth:`send_stream` on one gateway."""
        self.install_transport_hooks(transport=transport)

        # For OPC_STREAM the host provides one logical payload. The gateway is
        # responsible for fragmenting it into radio packets and assigning the
        # per-packet stream control bytes.
        data = bytes(payload or b"")
        if len(data) > 128:
            raise ValueError("payload too large (max 128 bytes)")

        if device is None:
            assert groupId is not None  # narrowed by the guard above
            group_filter = int(groupId)
            # A6: snapshot the matching devices under the state lock so a
            # concurrent IDENTIFY append / device delete cannot raise on
            # iteration. The list comprehension materialises the result
            # immediately, so the lock can be released before the slower
            # downstream stream-send work begins.
            if expected_devices is not None:
                # Caller named the exact ACK-expectation set (e.g. the
                # STARTBLOCK-capable members covering this slot). Non-listed
                # group members — including plain WLED nodes that never ACK an
                # OPC_STREAM — are ignored entirely.
                ack_pool = list(expected_devices)
            else:
                with self._state_lock():
                    ack_pool = [
                        dev
                        for dev in self.controller.device_repository.list()
                        if int(getattr(dev, "groupId", 0) or 0) == group_filter
                    ]
            # Only wait for ACKs from currently-online members. An offline
            # device can't ACK, and chasing it burns the full retry budget on
            # EVERY frame — a startblock control pushes one OPC_STREAM per slot,
            # so a single offline/unreachable member turned a ~1 s update into
            # ~30 s of redundant retransmits. The stream is a broadcast
            # (recv3=FFFFFF), so it still physically reaches every device; we
            # just don't retry for the ones known to be offline. If NONE are
            # online, fall back to the full pool so the broadcast still fires
            # once (covers a present-but-not-yet-seen device).
            online_members = [
                dev for dev in ack_pool
                if bool(getattr(dev, "link_online", False))
            ]
            targets = online_members or ack_pool
        else:
            targets = [device]
        if not any(bool(getattr(dev, "link_online", False)) for dev in targets):
            # Nobody is expected to answer. One attempt still reaches a device
            # that has just been switched on; its ACK marks it online, and the
            # next frame gets the full retry budget again. The attempt keeps
            # its reply window: the gateway sends a stream in several packets
            # and rejects the next frame until the last one is out.
            retries = 0

        target_last3 = {mac_last3_from_hex(dev.addr) for dev in targets if dev and dev.addr}
        target_last3.discard(b"\xFF\xFF\xFF")
        expected = len(target_last3)
        if expected == 0:
            return {"expected": 0, "acked": 0, "silent": []}

        acked: set[bytes] = set()

        def outcome() -> dict[str, Any]:
            silent = [dev.addr for dev in targets if mac_last3_from_hex(dev.addr) in target_last3 - acked]
            return {"expected": expected, "acked": len(acked), "silent": silent}

        recv3 = b"\xFF\xFF\xFF" if device is None else mac_last3_from_hex(device.addr)
        if recv3 == b"\xFF\xFF\xFF" and device is not None:
            return outcome()

        try:
            transport.drain_events(0.0)
        except Exception:
            logger.debug("RaceLink: drain_events before send_stream raised", exc_info=True)

        # Plan Phase C (revised): each retry iteration returns as soon as all
        # targets have ACKed, or after ``idle_timeout_s`` of silence on an
        # already-partial set, capped by a max derived from the target count.
        max_ceiling = float(timeout_s)
        max_timeout = min(
            max_ceiling,
            self.compute_collect_max_timeout(expected, ceiling_s=max_ceiling),
        )
        # Stage 3: multi-sender N-reply matchers also require a concrete
        # gateway_id (the target group lives on one network — Part-B
        # boundary enforcement guarantees this). The transport this
        # stream goes out on owns that network; use its ident_mac as
        # the matcher's filter.
        stream_gateway_id = getattr(transport, "ident_mac", None)
        if not stream_gateway_id:
            logger.warning(
                "send_stream: transport has no ident_mac yet; refusing "
                "to send to %d target(s) (recv3=%s)",
                expected, recv3.hex().upper(),
            )
            return outcome()
        for attempt in range(max(0, int(retries)) + 1):
            remaining = target_last3 - acked
            if not remaining:
                break
            matcher = PendingMatcher(
                sender_filter=frozenset(remaining),
                expected_ack_of=int(LP.OPC_STREAM) & 0x7F,
                gateway_id=stream_gateway_id,
                expected_count=len(remaining),
                idle_timeout_s=rf_timing.COLLECT_IDLE_TIMEOUT_S,
                max_timeout_s=max_timeout,
            )
            replies, _reason = self.send_and_match(
                lambda: transport.send_stream(recv3=recv3, payload=data),
                matcher,
                transport=transport,
            )
            for ev in replies:
                s3 = ev.get("sender3")
                if isinstance(s3, (bytes, bytearray)):
                    acked.add(bytes(s3))
            if len(acked) >= expected:
                break
            if attempt < int(retries):
                time.sleep(rf_timing.STREAM_RETRY_DELAY_S)

        result = outcome()
        if device is not None and result["silent"]:
            with self._state_lock():
                device.mark_offline("Missing reply (STREAM_M2N)")
        return result

    def wait_rx_window(
        self,
        send_fn,
        collect_pred=None,
        fail_safe_s: float = 8.0,
        *,
        stop_on_match: bool = False,
    ):
        """Legacy reply-window helper (deprecated -- plan Transport Redesign D).

        The Gateway no longer drives a Timed RX window after unicast TX; it
        stays in Continuous RX. New callers should build a
        :class:`PendingMatcher` and call :meth:`send_and_match`
        — covers both unicast 1-reply and multi-sender N-reply paths.

        Batch B (2026-04-28) collapsed EV_RX_WINDOW_OPEN/CLOSED into
        EV_STATE_CHANGED; the "window closed" signal is now an
        EV_STATE_CHANGED transition out of the RX_WINDOW state byte. This
        helper detects that transition while remaining backwards-compatible
        with its (collected, got_closed) return tuple.
        """
        if not self.transport:
            return [], False

        transport = self.transport
        collected = []
        got_closed = False

        def _is_window_closed_transition(ev: dict) -> bool:
            # EV_STATE_CHANGED away from RX_WINDOW = the legacy "closed".
            if ev.get("type") != EV_STATE_CHANGED:
                return False
            new_state = int(ev.get("state_byte", -1))
            return new_state != GATEWAY_STATE_RX_WINDOW

        if hasattr(transport, "add_listener") and hasattr(transport, "remove_listener"):
            closed_ev = threading.Event()

            def _cb(ev: dict):
                nonlocal got_closed
                try:
                    if not isinstance(ev, dict):
                        return
                    if _is_window_closed_transition(ev):
                        got_closed = True
                        closed_ev.set()
                        return
                    if collect_pred and collect_pred(ev):
                        collected.append(ev)
                        if stop_on_match:
                            closed_ev.set()
                except Exception:
                    logger.exception("RaceLink: reply-collector callback raised")

            transport.add_listener(_cb)
            try:
                send_fn()
                closed_ev.wait(timeout=float(fail_safe_s))
            finally:
                try:
                    transport.remove_listener(_cb)
                except Exception:
                    logger.debug("RaceLink: remove_listener failed during cleanup", exc_info=True)
            return collected, got_closed

        send_fn()
        t_end = time.time() + float(fail_safe_s)
        while time.time() < t_end:
            for ev in transport.drain_events(timeout_s=0.1):
                if _is_window_closed_transition(ev):
                    got_closed = True
                    return collected, got_closed
                if collect_pred and collect_pred(ev):
                    collected.append(ev)
                    if stop_on_match:
                        return collected, got_closed
        return collected, got_closed

    def query_state(self, *, timeout_s: float = 0.5, transport=None) -> dict:
        """Send GW_CMD_STATE_REQUEST and wait for the matching EV_STATE_REPORT.

        Returns a dict with the same shape the SSE layer broadcasts:

            {
                "state": "IDLE" | "TX" | "RX_WINDOW" | "RX" | "ERROR" | "UNKNOWN",
                "state_byte": int,
                "state_metadata_ms": int,
                "ok": bool,            # True iff a STATE_REPORT actually arrived
            }

        Used at startup (host-side seed of the master pill before any
        spontaneous EV_STATE_CHANGED would have fired) and from the master-
        pill ↻ refresh button. ``timeout_s`` is short by design — the round-
        trip is a USB write + USB read with no LoRa airtime; 500 ms is
        generous.

        ``transport`` (Round 3 Task 4): query a specific transport
        instance instead of the controller's primary slot. The
        ``/api/gateways/query-state`` route fanouts over every attached
        transport so the multi-network MasterBar can refresh all pills
        at once.
        """
        if transport is None:
            transport = self.transport
        if transport is None:
            return {
                "ok": False,
                "state": "UNKNOWN",
                "state_byte": GATEWAY_STATE_UNKNOWN,
                "state_metadata_ms": 0,
            }

        replied = threading.Event()
        result: dict = {}

        def _cb(ev: dict):
            try:
                if not isinstance(ev, dict):
                    return
                if ev.get("type") != EV_STATE_REPORT:
                    return
                result["state"] = ev.get("state") or GATEWAY_STATE_NAME.get(
                    int(ev.get("state_byte", GATEWAY_STATE_UNKNOWN)), "UNKNOWN",
                )
                result["state_byte"] = int(ev.get("state_byte", GATEWAY_STATE_UNKNOWN))
                result["state_metadata_ms"] = int(ev.get("state_metadata_ms", 0) or 0)
                replied.set()
            except Exception:
                logger.debug("query_state callback raised", exc_info=True)

        try:
            transport.add_listener(_cb)
        except Exception:
            logger.debug("query_state: add_listener failed", exc_info=True)
            # Fall through to write-and-snapshot — better than failing hard.

        try:
            ok_write = True
            try:
                send = getattr(transport, "send_state_request", None)
                if callable(send):
                    ok_write = bool(send())
            except Exception:
                logger.debug("query_state: send_state_request raised", exc_info=True)
                ok_write = False

            if ok_write:
                replied.wait(timeout=float(timeout_s))
        finally:
            try:
                transport.remove_listener(_cb)
            except Exception:
                logger.debug("query_state: remove_listener failed", exc_info=True)

        if result:
            result["ok"] = True
            return result

        # Fallback: report the transport's last-known state. Better than
        # nothing — the operator at least sees whatever the pill mirror has.
        snap = getattr(transport, "gateway_state_snapshot", None)
        if callable(snap):
            try:
                snap_obj = snap()
                if isinstance(snap_obj, dict):
                    base: dict = dict(snap_obj)
                    base["ok"] = False
                    return base
            except Exception:
                logger.debug("query_state: snapshot raised", exc_info=True)
        return {
            "ok": False,
            "state": "UNKNOWN",
            "state_byte": GATEWAY_STATE_UNKNOWN,
            "state_metadata_ms": 0,
        }

    # ---- Gateway RF config (USB-CDC round-trip, no LoRa) -----------------

    def query_gateway_rf_config(
        self,
        *,
        timeout_s: float = 1.5,
        transport=None,
    ) -> dict:
        """Send GW_CMD_GET_RF_CONFIG and wait for the matching EV_RF_CHANGED.

        Returns:
            ``{"ok": True, "rf_config": {...}}`` on success;
            ``{"ok": False, "error": "..."}`` on transport unavailable or
            timeout. The success ``rf_config`` shape is the wire-format
            P_RfConfig dict (freq_hz / bw_khz_x10 / sf / cr_den /
            sync_word / tx_power_dbm / preamble).

        Round 4 Task 5: timeout was raised from 500 ms to 1.5 s because
        the first call right after ``transport.open()`` races the USB-
        CDC handshake — the gateway firmware can take longer than 500
        ms to surface its first reply during reconnect-stress. One
        retry after a 200 ms settle handles the truly-loaded path.

        ``transport`` (Stage 3 Part D): query a specific transport
        instance instead of the controller's primary slot. Used by
        the bind service to evaluate every newly-attached transport
        in turn — at N=1 the default of ``self.transport`` is the
        right transport anyway, but multi-gateway deployments need
        to address the right one.
        """
        if transport is None:
            transport = self.transport
        if transport is None:
            return {"ok": False, "error": "transport unavailable"}

        def _single_attempt() -> dict:
            replied = threading.Event()
            result: dict = {}

            def _cb(ev: dict):
                try:
                    if not isinstance(ev, dict):
                        return
                    if ev.get("type") != EV_RF_CHANGED:
                        return
                    cfg = ev.get("rf_config")
                    if isinstance(cfg, dict):
                        result["rf_config"] = cfg
                        result["reason"] = int(ev.get("reason", RF_CHANGE_OK))
                        result["reason_name"] = ev.get(
                            "reason_name",
                            RF_CHANGE_REASON_NAME.get(result["reason"], "unknown"),
                        )
                        replied.set()
                except Exception:
                    logger.debug("query_gateway_rf_config callback raised", exc_info=True)

            try:
                transport.add_listener(_cb)
            except Exception:
                logger.debug("query_gateway_rf_config: add_listener failed", exc_info=True)

            try:
                ok_write = True
                try:
                    send = getattr(transport, "send_get_rf_config", None)
                    if callable(send):
                        ok_write = bool(send())
                    else:
                        ok_write = False
                except Exception:
                    logger.debug("query_gateway_rf_config: send raised", exc_info=True)
                    ok_write = False

                if ok_write:
                    replied.wait(timeout=float(timeout_s))
            finally:
                try:
                    transport.remove_listener(_cb)
                except Exception:
                    logger.debug("query_gateway_rf_config: remove_listener failed", exc_info=True)

            if "rf_config" in result:
                result["ok"] = True
                return result
            return {"ok": False, "error": "no reply within timeout"}

        first = _single_attempt()
        if first.get("ok"):
            return first
        # Round 4 Task 5: one retry after a short settle. The cost is
        # bounded by ``timeout_s`` so a truly-dead gateway still fails
        # within ~3 s total. The retry catches the common case where
        # the gateway's USB-CDC stack needed a few hundred ms post-
        # open before it would honour the first GET_RF_CONFIG.
        time.sleep(0.2)
        retry = _single_attempt()
        if retry.get("ok"):
            return retry
        return first  # keep the original error payload

    def set_gateway_rf_config(
        self,
        rf_config: dict,
        *,
        persist: bool = True,
        timeout_s: float = 1.0,
        transport=None,
    ) -> dict:
        """Send GW_CMD_SET_RF_CONFIG and wait for the matching EV_RF_CHANGED.

        ``persist=True`` writes NVS and reboots the gateway (the EV is
        emitted ~100 ms BEFORE the reboot so we still catch it). With
        ``persist=False`` the gateway live-reconfigures and stays up.

        ``transport`` (Stage 3 Part E): address a specific gateway
        instance instead of the controller's primary slot. The
        migration engine targets one network at a time and routes the
        switch via the bound transport.

        Returns ``{"ok": bool, "reason": int, "reason_name": str,
                   "rf_config": {...} | None}``. ``ok`` is True only for
        ``reason == RF_CHANGE_OK``; any rejection (range / NVS / CRC)
        sets ``ok=False`` and carries the still-active config in
        ``rf_config`` (per the firmware contract).
        """
        if transport is None:
            transport = self.transport
        if transport is None:
            return {"ok": False, "error": "transport unavailable"}

        replied = threading.Event()
        result: dict = {}

        def _cb(ev: dict):
            try:
                if not isinstance(ev, dict):
                    return
                if ev.get("type") != EV_RF_CHANGED:
                    return
                result["reason"] = int(ev.get("reason", 0))
                result["reason_name"] = ev.get(
                    "reason_name",
                    RF_CHANGE_REASON_NAME.get(result["reason"], "unknown"),
                )
                result["rf_config"] = ev.get("rf_config")
                replied.set()
            except Exception:
                logger.debug("set_gateway_rf_config callback raised", exc_info=True)

        try:
            transport.add_listener(_cb)
        except Exception:
            logger.debug("set_gateway_rf_config: add_listener failed", exc_info=True)

        try:
            ok_write = True
            try:
                send = getattr(transport, "send_set_rf_config", None)
                if callable(send):
                    ok_write = bool(send(rf_config, persist=persist))
                else:
                    ok_write = False
            except Exception:
                logger.debug("set_gateway_rf_config: send raised", exc_info=True)
                ok_write = False

            if ok_write:
                replied.wait(timeout=float(timeout_s))
        finally:
            try:
                transport.remove_listener(_cb)
            except Exception:
                logger.debug("set_gateway_rf_config: remove_listener failed", exc_info=True)

        if "reason" in result:
            result["ok"] = (result["reason"] == RF_CHANGE_OK)
            if result["ok"] and persist and getattr(transport, "is_off_channel", False):
                transport.back_on_channel()  # this is its channel from now on
            return result

        return {"ok": False, "error": "no reply within timeout"}

    # ---- Node RF config (LoRa OPC_RF_CONFIG / OPC_GET_RF_CONFIG) ---------

    def set_node_rf_config(
        self,
        mac: str,
        rf_config: dict,
        *,
        timeout_s: Optional[float] = None,
        transport=None,
        on_wait=None,
    ) -> dict:
        """Push a new ``P_RfConfig`` to a node over LoRa (OPC_RF_CONFIG).

        The node validates, persists to NVS, ACKs (``ACK_OK`` or
        ``ACK_BAD_LEN`` / ``ACK_ERROR``), then reboots onto the new RF
        settings once that answer is out. The reboot drops the link, which is
        expected — the operator-facing outcome is the ACK, not a
        post-reboot heartbeat.

        ``transport`` (Stage 3 Part E): route the push via a specific
        gateway transport, e.g. when the migration engine is talking
        through a particular network's gateway. The default
        ``transport_for_device(mac)`` resolution covers single-gateway
        callers; multi-network callers pass it explicitly.

        Returns ``{"ok": bool, "ack_status": int | None, "error": str?}``.
        ``ok`` is True iff ``ack_status == 0`` (ACK_OK). Range / NVS
        rejections return ``ok=False`` with the FW's ack_status; transport
        timeouts return ``ok=False`` with ``error="timeout"``.
        """
        # ``transport`` chooses both the wire-send transport and the
        # routed matcher. Falling back to ``self.transport`` mirrors
        # the pre-Stage-3 behaviour at N=1.
        if transport is None:
            # Prefer the device's network-bound transport so the actual
            # ``send_rf_config`` goes via the right radio.
            controller = getattr(self, "controller", None)
            if controller is not None:
                try:
                    transport = controller.transport_for_device(
                        str(mac or "").strip().upper()
                    )
                except Exception:
                    # swallow-ok: routing helper is best-effort; the
                    # fallback singleton still works at N=1.
                    transport = None
        if transport is None:
            transport = self.transport
        if transport is None:
            return {"ok": False, "error": "transport unavailable"}

        mac_str = str(mac or "").strip().upper()
        if len(mac_str) != 12:
            return {"ok": False, "error": "mac must be 12 hex chars"}

        recv3 = mac_last3_from_hex(mac_str)
        if recv3 == b"\xFF\xFF\xFF":
            # Defence in depth: the firmware also rejects broadcast for
            # OPC_RF_CONFIG, but we should never even hit the wire with
            # a broadcast send — it would brick every reachable node.
            return {"ok": False, "error": "broadcast forbidden for OPC_RF_CONFIG"}

        # Clear any stale ACK state on the device so the caller's `ok`
        # signal isn't a stale read from a previous send.
        dev = self.controller.getDeviceFromAddress(mac_str)
        if dev is not None:
            try:
                dev.ack_clear()
            except Exception:
                # swallow-ok: best-effort; ack_clear only fails on
                # malformed device records that other paths already
                # log.
                logger.debug("set_node_rf_config: ack_clear failed for %s", mac_str, exc_info=True)

        def _send():
            transport.send_rf_config(recv3=recv3, rf_config=rf_config)

        per_attempt = (
            float(timeout_s)
            if timeout_s is not None
            else rf_timing.UNICAST_ATTEMPT_TIMEOUT_S
        )
        events, _ = self.send_and_wait_with_retries(
            recv3,
            LP.OPC_RF_CONFIG,
            _send,
            per_attempt_timeout_s=per_attempt,
            transport=transport,
            on_wait=on_wait,
        )
        if not events:
            return {"ok": False, "error": "timeout"}
        ev = events[-1]
        ack_status = int(ev.get("ack_status", 1))
        return {
            "ok": ack_status == 0,
            "ack_status": ack_status,
        }

    def query_node_rf_config(
        self,
        mac: str,
        *,
        timeout_s: Optional[float] = None,
        attempts: Optional[int] = None,
        on_wait=None,
    ) -> dict:
        """Read back a node's currently active P_RfConfig over LoRa.

        Sends OPC_GET_RF_CONFIG; the node replies with a 12 B P_RfConfig
        body (decoded by :func:`parse_reply_event`). Returns
        ``{"ok": bool, "rf_config": {...}}`` on success.

        Multi-network routing: unicast OPC_GET_RF_CONFIG must go via the
        device's bound transport so the matcher's gateway_id filter
        matches. Falls back to the singleton primary for single-gateway
        deployments.
        """
        mac_str = str(mac or "").strip().upper()
        if len(mac_str) != 12:
            return {"ok": False, "error": "mac must be 12 hex chars"}

        transport = None
        try:
            transport = self.controller.transport_for_device(mac_str)
        except Exception:
            logger.debug(
                "query_node_rf_config: transport_for_device raised for %s",
                mac_str, exc_info=True,
            )
            transport = None
        if transport is None:
            transport = self.transport
        if transport is None:
            return {"ok": False, "error": "transport unavailable"}

        recv3 = mac_last3_from_hex(mac_str)
        if recv3 == b"\xFF\xFF\xFF":
            return {"ok": False, "error": "broadcast forbidden for OPC_GET_RF_CONFIG"}

        def _send():
            transport.send_get_rf_config_to_node(recv3=recv3)

        per_attempt = (
            float(timeout_s)
            if timeout_s is not None
            else rf_timing.UNICAST_ATTEMPT_TIMEOUT_S
        )
        events, _ = self.send_and_wait_with_retries(
            recv3,
            LP.OPC_GET_RF_CONFIG,
            _send,
            attempts=attempts,
            per_attempt_timeout_s=per_attempt,
            transport=transport,
            on_wait=on_wait,
        )
        if not events:
            return {"ok": False, "error": "timeout"}
        ev = events[-1]
        rf_config = ev.get("rf_config")
        if not isinstance(rf_config, dict):
            return {"ok": False, "error": "malformed reply", "raw": ev.get("body_raw")}
        return {"ok": True, "rf_config": rf_config}

    def opcode_name(self, opcode7: int) -> str:
        return protocol_opcode_name(int(opcode7) & 0x7F)

    def log_transport_reply(self, ev: dict) -> None:
        try:
            opc = int(ev.get("opc", -1)) & 0x7F
        except Exception:
            # swallow-ok: malformed event in a best-effort log helper
            return

        sender3_hex = self.controller._to_hex_str(ev.get("sender3")) or "??????"

        if opc == int(LP.OPC_ACK):
            ack_of = ev.get("ack_of")
            ack_status = ev.get("ack_status")
            ack_seq = ev.get("ack_seq")
            if ack_of is None or ack_status is None:
                return
            ack_name = self.opcode_name(int(ack_of))
            label = self._gateway_label_for_event(ev)
            logger.debug(
                "%s ACK from %s: ack_of=%s (%s) status=%s seq=%s",
                label, sender3_hex, int(ack_of), ack_name, int(ack_status), ack_seq,
            )
            return

        if opc == int(LP.OPC_STATUS) and ev.get("reply") == "STATUS_REPLY":
            label = self._gateway_label_for_event(ev)
            logger.debug(
                "%s STATUS from %s: flags=0x%02X cfg=0x%02X effect=%s bri=%s vbat=%s rssi=%s snr=%s host_rssi=%s host_snr=%s",
                label,
                sender3_hex,
                int(ev.get("flags", 0) or 0) & 0xFF,
                int(ev.get("configByte", 0) or 0) & 0xFF,
                ev.get("effectId"),
                ev.get("brightness"),
                ev.get("vbat_mV"),
                ev.get("node_rssi"),
                ev.get("node_snr"),
                ev.get("host_rssi"),
                ev.get("host_snr"),
            )
            return

        if opc == int(LP.OPC_DEVICES) and ev.get("reply") == "IDENTIFY_REPLY":
            mac6 = ev.get("mac6")
            mac12 = bytes(mac6).hex().upper() if isinstance(mac6, (bytes, bytearray)) and len(mac6) == 6 else None
            dev_type = ev.get("caps")
            dtype_name = get_dev_type_info(dev_type).get("name")
            label = self._gateway_label_for_event(ev)
            logger.debug(
                "%s IDENTIFY from %s: mac=%s group=%s ver=%s dev_type=%s (%s) host_rssi=%s host_snr=%s",
                label,
                sender3_hex,
                mac12 or sender3_hex,
                ev.get("groupId"),
                ev.get("version"),
                dev_type,
                dtype_name,
                ev.get("host_rssi"),
                ev.get("host_snr"),
            )
            return

        if ev.get("reply"):
            label = self._gateway_label_for_event(ev)
            logger.debug(
                "%s RX %s from %s (opc=0x%02X)",
                label, ev.get("reply"), sender3_hex, opc,
            )

    def log_state_event(self, ev: dict) -> None:
        """Log a Batch-B EV_STATE_CHANGED / EV_STATE_REPORT event for diagnostics.

        Replaces the pre-Batch-B ``log_rx_window_event``: the window-open /
        window-closed pair is now expressed as transitions of the gateway's
        single state byte. RX_WINDOW carries ``state_metadata_ms`` (the
        ``min_ms`` window size); other states carry 0.
        """
        t = ev.get("type")
        if t not in (EV_STATE_CHANGED, EV_STATE_REPORT):
            return
        state_name = ev.get("state") or GATEWAY_STATE_NAME.get(int(ev.get("state_byte", -1)), "UNKNOWN")
        meta_ms = int(ev.get("state_metadata_ms", 0) or 0)
        label = self._gateway_label_for_event(ev)
        if state_name == "RX_WINDOW":
            logger.debug("%s Gateway state -> RX_WINDOW (min_ms=%s)", label, meta_ms)
        else:
            logger.debug("%s Gateway state -> %s", label, state_name)

    def handle_ack_event(self, ev: dict) -> None:
        try:
            sender3_hex = self.controller._to_hex_str(ev.get("sender3"))
            with self._state_lock():
                dev = self.controller.getDeviceFromAddress(sender3_hex) if sender3_hex else None
                if not dev:
                    return

                ack_of = ev.get("ack_of")
                ack_status = ev.get("ack_status")
                ack_seq = ev.get("ack_seq")
                host_rssi = ev.get("host_rssi")
                host_snr = ev.get("host_snr")

                if ack_of is None or ack_status is None:
                    return

                dev.ack_update(int(ack_of), int(ack_status), ack_seq, host_rssi, host_snr)

                if int(ack_of) == int(LP.OPC_CONFIG) and int(ack_status) == 0:
                    # Locked pop — paired with ``stash_pending_config`` on
                    # the TX path. ``_apply_config_update`` runs outside
                    # the pending-config lock so a slow ConfigService
                    # callback cannot delay the next stash.
                    pending = self.controller.take_pending_config(sender3_hex)
                    if pending:
                        self.controller._apply_config_update(dev, pending.get("option", 0), pending.get("data0", 0))

        except Exception:
            logger.exception("ACK handling failed")

    def install_transport_hooks(self, transport=None) -> None:
        """Idempotently wire RX + TX listeners onto ``transport``.

        Stage 2 Part 3: ``transport`` defaults to ``self.transport``
        (the controller's primary slot) for full backwards-compat. When
        the controller holds multiple transports each one must be
        wired separately; callers that have already routed via
        ``transport_for_device`` pass the resolved transport through
        so its RX events also reach this service's dispatcher.

        Tracked per-transport via ``controller._transport_hooks_installed_for``
        keyed by ``id(transport)`` — the new identity replaces the
        prior single-bool flag that blocked re-installing onto
        sibling transports.
        """
        if transport is None:
            transport = self.transport
        if not transport:
            return
        key = id(transport)
        installed_set = self.controller._transport_hooks_installed_for
        if key in installed_set:
            return

        try:
            if hasattr(transport, "add_listener"):
                transport.add_listener(self.on_transport_event)
            else:
                prev = getattr(transport, "on_event", None)

                def _mux(ev):
                    try:
                        self.on_transport_event(ev)
                    except Exception:
                        logger.exception("RaceLink: gateway service transport handler raised")
                    if prev:
                        try:
                            prev(ev)
                        except Exception:
                            logger.exception("RaceLink: downstream on_event handler raised")

                transport.on_event = _mux
        except Exception:
            logger.exception("RaceLink: failed to install transport RX listener")

        try:
            if hasattr(transport, "add_tx_listener"):
                transport.add_tx_listener(self.on_transport_tx)
                watch = getattr(self.controller, "dimming_watch", None)
                if watch is not None:
                    transport.add_tx_listener(watch.on_sent)
        except Exception:
            logger.exception("RaceLink: failed to install transport TX listener")

        installed_set.add(key)
        # Loud confirmation per transport so multi-gateway bench tests
        # can verify every transport actually has the service's RX
        # listener (and not just the SSE bridge's). Pre-fix, this line
        # only ever fired for _transports[0].
        logger.info(
            "GatewayService: RX listener attached to transport ident_mac=%s port=%s",
            getattr(transport, "ident_mac", "?"),
            getattr(transport, "port", "?"),
        )

    def on_transport_tx(self, ev: dict) -> None:
        try:
            if ev and ev.get("type") == "TX_OUTCOME" and ev.get("outcome") != "SUCCESS":
                # It was not sent, so the device owes no answer.
                refused = self.controller.read_pending_expect(gateway_id=ev.get("gateway_id"))
                if refused and refused["sender_last3"] == bytes(ev.get("recv3") or b"").hex().upper():
                    self.controller.clear_pending_expect_if(refused)
                return
            if not ev or ev.get("type") != "TX_M2N":
                return
            recv3 = ev.get("recv3")
            if not isinstance(recv3, (bytes, bytearray)) or len(recv3) != 3:
                return
            recv3_b = bytes(recv3)

            if recv3_b == b"\xFF\xFF\xFF":
                return

            opcode7 = int(ev.get("opc", -1)) & 0x7F
            try:
                rule = protocol_rules.find_rule(opcode7)
            except Exception:
                # swallow-ok: unknown opcode treated as "no rule" -> skip TX tracking
                rule = None
            if not rule:
                return

            if int(request_direction(opcode7)) != int(protocol_rules.DIR_M2N):
                return

            policy = int(response_policy(opcode7))
            if policy == int(protocol_rules.RESP_NONE):
                return

            dev = self.controller.getDeviceFromAddress(recv3_b.hex().upper())
            if not dev:
                return

            # A5: stash via the controller helper so the TX-listener
            # write is atomic against the RX-reader's match/clear path.
            # Stage 2 Part 3: keyed per-gateway so two transports cannot
            # overwrite each other's in-flight expectations. The
            # transport layer tags every TX event with ``gateway_id``
            # (its ident_mac) in ``_emit_tx``.
            self.controller.set_pending_expect(
                dev=dev,
                rule=rule,
                opcode7=opcode7,
                sender_last3=(dev.addr or "").upper()[-6:],
                ts=time.time(),
                gateway_id=ev.get("gateway_id"),
            )
            if opcode7 not in _MAY_STAY_UNANSWERED:
                awaited = self.controller.read_pending_expect(gateway_id=ev.get("gateway_id"))
                timer = threading.Timer(rf_timing.ANSWER_OVERDUE_S, self._answer_overdue, [awaited])
                timer.daemon = True
                timer.start()
        except Exception:
            logger.exception("RaceLink: TX hook failed")

    def _gateway_label_for_event(self, ev: dict) -> str:
        """Round 5 follow-up: short human label for the gateway that
        emitted ``ev``. Delegates to ``controller.format_gateway_label``
        when available so all callers render identically. Falls back to
        ``[? unknown]`` for pre-handshake events without ``gateway_id``."""
        gateway_id = ev.get("gateway_id") if isinstance(ev, dict) else None
        return self._gateway_label_for_id(gateway_id)

    def _gateway_label_for_id(self, gateway_id) -> str:
        """Label by ident_mac — used by send_and_wait / send_and_match
        where we hold the routed transport directly, not an event."""
        fmt = getattr(self.controller, "format_gateway_label", None)
        if callable(fmt):
            try:
                label = fmt(gateway_id)
                if isinstance(label, str):
                    return label
            except Exception:
                logger.debug(
                    "format_gateway_label raised for gateway_id=%r",
                    gateway_id, exc_info=True,
                )
        return f"[{gateway_id}]" if gateway_id else "[? unknown]"

    def _gateway_label_for_transport(self, transport) -> str:
        """Label for a transport (or ``None`` when single-gateway default
        routing falls back to ``self.transport``)."""
        if transport is None:
            transport = self.transport
        ident = getattr(transport, "ident_mac", None) if transport else None
        return self._gateway_label_for_id(ident)

    def on_transport_event(self, ev: dict) -> None:
        try:
            if not isinstance(ev, dict):
                return

            t = ev.get("type")
            # Round 5 follow-up: compact human label for log prefixing
            # so multi-gateway traces show ``[#0 1C:10/Pit-Lane]``
            # rather than uncorrelated lines. Computed once per event.
            label = self._gateway_label_for_event(ev)

            if t == EV_ERROR:
                reason = str(ev.get("data") or "unknown error")
                # Round 5 follow-up: per-transport cleanup whenever the
                # event carries a known gateway_id (post-handshake) —
                # regardless of N. The previous ``len > 1`` guard meant
                # the N=1 case fell through to the global reconnect
                # path; that path then tried ``soft_rediscover`` (Round
                # 4 Task 3) but ``soft_rediscover`` skips already-in-
                # _transports MACs, so the dying transport's corpse
                # never got cleaned up and ``controller.ready=False``
                # stayed stuck. Per-transport cleanup properly removes
                # the dead transport, fires ``gateway_detached``, and
                # arms the tracker for hot-reconnect — all N cases.
                dead_ident = ev.get("gateway_id")
                if dead_ident:
                    self._detach_one_transport(dead_ident, reason)
                    return
                self.controller.ready = False
                now = time.time()
                if (now - self.controller._last_error_notify_ts) > 2:
                    self.controller._last_error_notify_ts = now
                    try:
                        host_api = getattr(self.controller, "_host_api", None)
                        ui = getattr(host_api, "ui", None) if host_api is not None else None
                        notify = getattr(ui, "message_notify", None) if ui is not None else None
                        translator = getattr(host_api, "__", None) if host_api is not None else None
                        if callable(notify):
                            template = "RaceLink Gateway disconnected: {}"
                            if callable(translator):
                                translated = translator(template)
                                template = translated if isinstance(translated, str) else template
                            notify(template.format(reason))
                    except Exception:
                        logger.exception("RaceLink: failed to notify UI about disconnect")
                self.schedule_reconnect(reason)
                return

            if t in (EV_STATE_CHANGED, EV_STATE_REPORT):
                # The state says nothing about an answer that is still awaited.
                # The gateway is IDLE, that is receiving, a few ms after every
                # message; only a stream opens a window. See _answer_overdue.
                self.log_state_event(ev)
                return

            if t == EV_TX_REJECTED:
                # Diagnostic surface only — _send_m2n's outcome wait already
                # received this NACK and converted it to a SendOutcome.REJECTED.
                # Logging keeps the failure observable for non-_send_m2n paths
                # (e.g. orphan NACKs from gateway-internal auto-sync).
                logger.debug(
                    "EV_TX_REJECTED type=0x%02X opc=0x%02X reason=%s",
                    int(ev.get("type_full", 0) or 0),
                    int(ev.get("opc", 0) or 0),
                    ev.get("reason_name") or ev.get("reason"),
                )
                return

            if t == EV_TX_DONE:
                # Post-redesign diagnostic: when an inbound reply never
                # arrives, knowing whether the Gateway ever emitted TX_DONE
                # distinguishes "CAD/LBT stuck" from "RF ACK lost".
                logger.debug(
                    "%s EV_TX_DONE last_len=%s ts=%.3f",
                    label, ev.get("last_len"), ev.get("ts", time.time()),
                )
                return

            opc = ev.get("opc")
            if opc is None:
                # Any unknown event byte (e.g. EV_IDLE 0xF4) -- still log so
                # we can see the full USB event stream during diagnostics.
                if t is not None:
                    logger.debug(
                        "%s transport event type=0x%02X data=%r",
                        label, int(t), ev.get("data"),
                    )
                return

            self.log_transport_reply(ev)

            # Unified matcher routing: any registered PendingMatcher whose
            # filters accept this event is signalled here. Unblocks the
            # blocking caller in ``send_and_match``; the remainder of this
            # handler then updates device state for the same event so the
            # unsolicited pipeline keeps working.
            #
            # Stage 2 Part 3: dispatch into the per-gateway registry
            # whose ``gateway_id`` matches the event's source transport,
            # then also offer it to the wildcard (None) registry so any
            # legacy unrouted matcher still sees it. Concrete matchers
            # in foreign registries never see this event — that is the
            # whole point of the split.
            try:
                ev_gw = ev.get("gateway_id")
                if ev_gw is not None:
                    routed_reg = self._pending_registries.get(ev_gw)
                    if routed_reg is not None:
                        routed_reg.try_match(ev)
                self._pending_registries[None].try_match(ev)
            except Exception:
                logger.exception("RaceLink: pending-registry match raised")

            if int(opc) == int(LP.OPC_ACK):
                self.handle_ack_event(ev)
            elif int(opc) == int(LP.OPC_STATUS) and ev.get("reply") == "STATUS_REPLY":
                sender3_hex = self.controller._to_hex_str(ev.get("sender3"))
                answering = None
                with self._state_lock():
                    dev = self.controller.getDeviceFromAddress(sender3_hex) if sender3_hex else None
                    if dev:
                        # Cross-network frame guard: a STATUS_REPLY that
                        # arrives via a gateway different from the one
                        # bound to this device's network means the device
                        # is physically on the wrong radio (mid-migration,
                        # or stuck on an old gateway because its persisted
                        # master never got cleared). Don't promote
                        # link_online from such a frame; mark offline so
                        # the operator sees the divergence in the UI
                        # instead of a misleading green dot.
                        ev_gw = str(ev.get("gateway_id") or "").upper() or None
                        expected_t = None
                        try:
                            expected_t = self.controller.transport_for_device(sender3_hex)
                        except Exception:
                            logger.exception(
                                "RaceLink: transport_for_device raised in STATUS_REPLY guard"
                            )
                        expected_gw = (
                            (str(getattr(expected_t, "ident_mac", "") or "").upper() or None)
                            if expected_t is not None
                            else None
                        )
                        if ev_gw and expected_gw and ev_gw != expected_gw:
                            logger.warning(
                                "cross-net STATUS_REPLY from %s on gw=%s "
                                "(device's network gw=%s) -- not promoting online",
                                sender3_hex, ev_gw, expected_gw,
                            )
                            try:
                                dev.mark_offline(
                                    reason=f"cross-net heartbeat via {ev_gw}"
                                )
                            except Exception:
                                logger.exception(
                                    "RaceLink: mark_offline raised in cross-net guard"
                                )
                        else:
                            dev.update_from_status(
                                ev.get("flags"),
                                ev.get("configByte"),
                                ev.get("effectId"),
                                ev.get("brightness"),
                                ev.get("vbat_mV"),
                                ev.get("node_rssi"),
                                ev.get("node_snr"),
                                ev.get("host_rssi"),
                                ev.get("host_snr"),
                            )
                            answering = dev
                if answering is not None and answering.group_pending:
                    # It is back in range and has missed its new number.
                    self._queue_group_restore(answering, ev.get("gateway_id"))
            elif int(opc) == int(LP.OPC_GET_CONFIG) and ev.get("reply") == "GET_CONFIG_REPLY":
                # Pending-registry match above already handed the parsed
                # event to the waiting ``ConfigService.read_config``
                # caller; no further state mutation here. The host
                # deliberately does NOT auto-update ``dev.specials`` —
                # the operator drives import via the dialog's
                # divergence-resolution buttons (POST
                # /api/specials/config/import).
                with self._state_lock():
                    dev = self.controller.getDeviceFromAddress(self.controller._to_hex_str(ev.get("sender3")))
                    if dev:
                        dev.mark_online()
            elif int(opc) == int(LP.OPC_DEVICES) and ev.get("reply") == "IDENTIFY_REPLY":
                mac6 = ev.get("mac6")
                if isinstance(mac6, (bytes, bytearray)) and len(mac6) == 6:
                    mac12 = bytes(mac6).hex().upper()
                    # Lock-ordering invariant (multi-gateway concurrency):
                    # this handler takes _state_lock FIRST, releases it,
                    # then takes _identify_events_lock. The two `with`
                    # blocks are intentionally NOT nested — there is no
                    # need to hold the device-repo lock across the
                    # event-signal. Concurrent IDENTIFY_REPLYs from
                    # different gateways arrive on independent RX-reader
                    # threads; each briefly serialises on _state_lock
                    # for its append/update, then briefly on
                    # _identify_events_lock for its per-mac Event. Pin
                    # this order in any future refactor that needs both
                    # locks at once, to keep the no-deadlock guarantee.
                    with self._state_lock():
                        dev = self.controller.getDeviceFromAddress(mac12)
                        if not dev:
                            dev_type = ev.get("caps", 0)
                            dev = create_device(addr=mac12, dev_type=int(dev_type or 0), name=default_device_name(mac12))
                            self.controller.device_repository.append(dev)

                        inferred_nid = self._network_id_for_gateway_id(
                            ev.get("gateway_id")
                        )
                        if dev.network_id and self._is_off_channel(ev.get("gateway_id")):
                            # Its answer on another channel does not say that
                            # it is in the network of this gateway.
                            inferred_nid = dev.network_id
                        dev.update_from_identify(
                            ev.get("version"),
                            ev.get("caps"),
                            ev.get("groupId")
                            if self._may_join(dev, ev.get("groupId"), inferred_nid) else 0,
                            mac6,
                            ev.get("host_rssi"),
                            ev.get("host_snr"),
                        )
                        if not ev.get("groupId"):
                            dev.look_unknown()  # nodes lose their group with a restart
                        # Bind the device to the network of the gateway that
                        # just heard it. Without a binding an RF-discovered
                        # device keeps network_id=None, so on a multi-gateway
                        # host every unicast to it (the auto-restore SET_GROUP
                        # below, status polls, the group's reconciled network)
                        # falls back to an arbitrary transport instead of the
                        # gateway it actually lives on. ETH idents encode the
                        # network id; RF idents resolve via the receiving
                        # transport's bound network_id (stamped at attach).
                        #
                        # Runs AFTER update_from_identify on purpose: that call
                        # writes the group the device reports on the wire, which
                        # would otherwise undo the group-drop a relocation has
                        # to perform.
                        current_nid = str(getattr(dev, "network_id", "") or "")
                        if inferred_nid and str(inferred_nid) != current_nid:
                            if current_nid:
                                # The device is transmitting on a gateway that
                                # belongs to a different network than we had
                                # recorded. The hardware is the authority: it
                                # is provably on this radio right now, whatever
                                # the record says. Following it here is what
                                # keeps unicasts routable — the alternative is
                                # a record pointing at a network that cannot
                                # reach the device, which is exactly how a
                                # device ends up permanently "offline" while
                                # answering every discovery.
                                self._relocate_device_network(dev, str(inferred_nid))
                            else:
                                dev.network_id = str(inferred_nid)
                                # Let the device's group adopt the same network
                                # so GROUP-broadcast routing (transport_for_group)
                                # resolves to the right gateway too — not just
                                # the device unicast path. The group was likely
                                # reconciled to None when this device joined it
                                # unbound; re-derive it now from the freshly
                                # bound member. No-op for Unconfigured (0) and
                                # static groups (reconcile_group_network skips
                                # them). Best-effort: a reconcile failure must
                                # not break IDENTIFY handling.
                                try:
                                    self.controller.reconcile_group_network(
                                        getattr(dev, "groupId", 0)
                                    )
                                except Exception:
                                    logger.debug(
                                        "RaceLink: reconcile_group_network after "
                                        "IDENTIFY-stamp raised for %s (group=%s)",
                                        mac12, getattr(dev, "groupId", "?"),
                                        exc_info=True,
                                    )

                    # Signal any ``wait_for_identify`` waiter for this MAC.
                    # Set before ``_restore_known_device_group`` so OTA can
                    # immediately move on to waiting for the auto-restore
                    # worker that the next line is about to spawn.
                    with self._identify_events_lock:
                        identify_event = self._identify_events.get(mac12)
                        if identify_event is None:
                            identify_event = threading.Event()
                            self._identify_events[mac12] = identify_event
                    identify_event.set()
                    self._restore_known_device_group(
                        dev,
                        reported_group=ev.get("groupId"),
                        gateway_id=ev.get("gateway_id"),
                    )

            self.pending_try_match(ev)
        except Exception:
            logger.exception("RaceLink: RX hook failed")

    def _network_name(self, network_id) -> str:
        try:
            net = self.controller.network_repository.get_by_id(network_id)
        except Exception:
            # swallow-ok: the name is only for the operator-facing note and
            # log line; a controller without a network repository (older
            # build / test fake) still gets the relocation itself.
            return ""
        return str(getattr(net, "name", "") or "") if net is not None else ""

    def _is_off_channel(self, gateway_id) -> bool:
        """Whether a gateway looks around on a channel that is not its network's,
        see :mod:`racelink.transport.off_channel`."""
        ident = str(gateway_id or "").upper()
        return any(
            getattr(t, "is_off_channel", False) for t in getattr(self.controller, "transports", None) or ()
            if str(getattr(t, "ident_mac", "") or "").upper() == ident
        )

    def return_to_channel(self, transport, rf_config: dict) -> bool:
        """Bring a gateway back that was on another channel for a moment.

        The gateway confirms the change when it has made it. Without that
        nobody knows where it is: the messages to its network stay refused then
        instead of being lost, until the gateway is connected again.
        """
        for _ in range(RETURN_ATTEMPTS):
            try:
                if self.set_gateway_rf_config(rf_config, persist=False, transport=transport).get("ok"):
                    transport.back_on_channel()
                    return True
            except Exception:
                logger.exception("return_to_channel: set_gateway_rf_config raised")
        transport.leave_channel()  # nobody has to wait for it any more
        logger.error(
            "%s has not confirmed that it is back on its channel. Nothing is sent to its "
            "network until it is connected again.", self._gateway_label_for_transport(transport),
        )
        return False

    def _relocate_device_network(self, dev, new_nid: str) -> None:
        """Follow a device that turned up on another network's gateway.

        Groups are network-scoped, so a device that changes network cannot
        stay in a group belonging to the old one — it would make that
        group span two networks and break group-broadcast routing. We drop
        it to Unconfigured rather than silently leaving a cross-network
        member behind.

        That drop is invisible to the operator unless we say so, hence the
        note on the device and the WARNING in the log: from the outside it
        looks like a device spontaneously left its group.
        """
        old_nid = str(getattr(dev, "network_id", "") or "")
        mac = str(getattr(dev, "addr", "") or "")
        old_group_id = int(getattr(dev, "groupId", 0) or 0)
        old_group_name = ""
        left_group = False

        # Only leave the group when it actually belongs to the network the
        # device is leaving. A network-agnostic group (no members yet, or
        # the Unconfigured bucket) travels with the device just fine.
        try:
            groups = list(self.controller.group_repository.list())
        except Exception:
            # swallow-ok: no readable group list means we cannot prove the
            # device's group belongs to the old network, and dropping it on
            # a guess would be worse than leaving membership untouched.
            groups = []
        if 0 < old_group_id < len(groups):
            grp = groups[old_group_id]
            grp_nid = str(getattr(grp, "network_id", "") or "")
            if grp_nid and grp_nid != new_nid:
                old_group_name = str(getattr(grp, "name", "") or "")
                dev.move_to_group(0)
                left_group = True

        dev.network_id = new_nid
        # The device is demonstrably running on this network's channel, so
        # the stored "where is it tuned" snapshot is stale by definition.
        new_cfg = None
        try:
            net = self.controller.network_repository.get_by_id(new_nid)
            raw = getattr(net, "rf_config", None) if net is not None else None
            new_cfg = dict(raw) if isinstance(raw, dict) else None
        except Exception:
            # swallow-ok: refreshing last_known_rf_config is opportunistic.
            # Keeping the previous snapshot is safe — the migration paths
            # re-read it from the device before acting on it.
            new_cfg = None
        if new_cfg:
            dev.last_known_rf_config = new_cfg

        from_name = self._network_name(old_nid) or old_nid
        to_name = self._network_name(new_nid) or new_nid
        dev.network_change_note = {
            "from_network_id": old_nid,
            "from_network_name": from_name,
            "to_network_id": new_nid,
            "to_network_name": to_name,
            "left_group_id": old_group_id if left_group else None,
            "left_group_name": old_group_name if left_group else None,
            "ts": time.time(),
        }
        if left_group:
            logger.warning(
                "RaceLink: %s answered on network %r (was %r) — moved it there "
                "and removed it from group %r, which belongs to the old network",
                mac, to_name, from_name, old_group_name,
            )
        else:
            logger.warning(
                "RaceLink: %s answered on network %r (was %r) — moved it there",
                mac, to_name, from_name,
            )
        # The group it left may now be empty (and therefore network-agnostic
        # again); the one it joins is reconciled by the caller.
        if left_group:
            try:
                self.controller.reconcile_group_network(old_group_id)
            except Exception:
                logger.debug(
                    "RaceLink: reconcile_group_network(%s) raised after relocate",
                    old_group_id, exc_info=True,
                )

    def _network_id_for_gateway_id(self, gateway_id) -> Optional[str]:
        """Resolve the bound ``network_id`` of the transport an event came in
        on (``gateway_id`` = the source transport's ``ident_mac``).

        RF gateways and Ethernet transports both carry their bound
        ``network_id`` (stamped at attach), so a lookup by ``ident_mac``
        covers both. ``"ETH:<network_id>"`` idents also encode the id inline,
        used as a fallback if the transport isn't in the list yet. Returns
        ``None`` when the gateway is unknown or unbound.
        """
        if not gateway_id:
            return None
        gid = str(gateway_id)
        for t in (getattr(self.controller, "transports", None) or []):
            if str(getattr(t, "ident_mac", "") or "") == gid:
                nid = str(getattr(t, "network_id", "") or "")
                return nid or None
        if gid.startswith("ETH:"):
            return gid[4:] or None
        return None

    def _restore_known_device_group(
        self,
        dev,
        *,
        reported_group,
        gateway_id: Optional[str] = None,
    ) -> None:
        """A node has said which group it is in. Send it the stored one if that
        is another.

        A number that no group has is left alone: the host cannot know what it
        stands for. The host remembers it (``foreign_group``), so the device
        list can show it and the node can still be addressed.
        """
        if not dev:
            return

        try:
            node_group = int(reported_group or 0) & 0xFF
        except Exception:
            # swallow-ok: malformed groupId in IDENTIFY reply -> treat as "unconfigured"
            node_group = 0

        with self._state_lock():
            if not self._group_exists(dev.groupId):
                dev.move_to_group(0)
            stored_group = int(dev.groupId) & 0xFF
            if stored_group == node_group:
                dev.group_confirmed()
                return
            if stored_group == 0:
                dev.foreign_group = node_group
                if not dev.group_pending and not self._group_exists(node_group):
                    return
            elif dev.foreign_group != node_group:
                dev.foreign_group = None
            if node_group != 0:
                dev.group_pending = True
            # else: it has just been switched on, the everyday case.
        self._queue_group_restore(dev, gateway_id)

    def _group_exists(self, number) -> bool:
        return group_exists(self.controller.group_repository.list(), number)

    def _may_join(self, dev, number, network_id) -> bool:
        """May a node that brings ``number`` along be shown in that group?

        Not when the group belongs to another network, and not when it is one
        of the host's own ("All WLED Nodes"). Then the number only happens to
        be the same, and the node is told that it is in no group: it would
        react to messages that are not meant for it.
        """
        groups = self.controller.group_repository.list()
        if not group_exists(groups, number):
            return False
        gid = int(number)
        if gid == 0:
            return True
        if getattr(groups[gid], "static_group", 0):
            return False
        group_nid = str(getattr(groups[gid], "network_id", "") or "")
        node_nid = str(network_id or getattr(dev, "network_id", "") or "")
        return not (group_nid and node_nid and group_nid != node_nid)

    def send_stored_group(self, dev) -> None:
        """Send ``dev`` the group the host has stored for it, in the background."""
        self._queue_group_restore(dev, None)

    def _queue_group_restore(self, dev, gateway_id: Optional[str]) -> None:
        """Send ``dev`` its stored group, now or when the search is over."""
        mac = str(getattr(dev, "addr", "") or "").upper()
        if not mac:
            return
        # A search is listening: sending now would drown the answers of the
        # other nodes. The node gets its group when the search has finished.
        with self._auto_reassign_lock:
            listening = self._holds_covering(gateway_id)
            if listening:
                for waiting in listening:
                    waiting[mac] = (dev, gateway_id)
                return
        self._start_group_restore(dev, mac, gateway_id)

    def _holds_covering(self, gateway_id) -> list[dict[str, tuple]]:
        """The searches that listen on ``gateway_id``. Needs
        ``_auto_reassign_lock``."""
        return [
            waiting for listens_on, waiting in self._group_restore_holds
            if listens_on is None or listens_on == gateway_id
        ]

    @contextmanager
    def hold_group_restores(self, gateway_id: Optional[str] = None):
        """Collect known nodes that are not in their group while a search or a
        status query listens on ``gateway_id``, or on all gateways.

        Yields a dict, keyed by MAC, of the nodes waiting for their group. They
        are sent it on exit, except those that were given a group meanwhile
        (:meth:`forget_group_restore`). When several searches listen on the same
        gateway, the last one to finish does that for all of them.
        """
        waiting: dict[str, tuple] = {}
        with self._auto_reassign_lock:
            self._group_restore_holds.append((gateway_id, waiting))
        try:
            yield waiting
        finally:
            with self._auto_reassign_lock:
                # By identity: two empty dicts are equal.
                self._group_restore_holds = [
                    h for h in self._group_restore_holds if h[1] is not waiting
                ]
                due = {}
                for mac, (dev, heard_on) in waiting.items():
                    listening = self._holds_covering(heard_on)
                    if listening:
                        listening[0].setdefault(mac, (dev, heard_on))
                    else:
                        due[mac] = (dev, heard_on)
            for mac, (dev, heard_on) in due.items():
                if dev.group_pending or dev.groupId:
                    self._start_group_restore(dev, mac, heard_on)

    def forget_group_restore(self, mac: str) -> None:
        """The search has given this node a group itself."""
        with self._auto_reassign_lock:
            for _listens_on, waiting in self._group_restore_holds:
                waiting.pop(str(mac or "").upper(), None)

    def _start_group_restore(self, dev, mac: str, gateway_id) -> None:
        # Stage 2 Part 3: cooldown keyed by (gateway_id, mac) so an
        # auto-restore on gateway-A doesn't suppress a parallel
        # restore on gateway-B for the same MAC (degenerate but
        # logically possible after a hardware swap). At N=1 the key
        # collapses to ``(None, mac)`` and is functionally identical
        # to the prior MAC-only key.
        if self._auto_reassign_suppressed(mac, gateway_id=gateway_id):
            return

        # Plan P2-6: wait for the ACK, but do it off the transport thread so
        # blocking here never stalls reply collection. A 3s timeout bounds
        # the worker; on failure we mark the device offline so the UI shows
        # the mismatch instead of silently masking it.
        self._mark_auto_reassign(mac, gateway_id=gateway_id)
        self._spawn_auto_reassign_worker(dev, stored_group=int(dev.groupId) & 0xFF)

    def _spawn_auto_reassign_worker(self, dev, *, stored_group: int) -> None:
        """Submit ``setNodeGroupId(wait_for_ack=True)`` to the bounded
        auto-restore executor. The executor caps concurrency at 8
        workers (see ``__init__``) and reuses threads across submits."""
        def _worker():
            was_pending = dev.group_pending
            try:
                ok = self.controller.setNodeGroupId(
                    dev, forceSet=True, wait_for_ack=True
                )
            except Exception:
                logger.exception(
                    "RaceLink: auto-restore SET_GROUP raised for %s (target group=%s)",
                    getattr(dev, "addr", "?"),
                    stored_group,
                )
                return
            if ok is False:
                logger.warning(
                    "RaceLink: auto-restore SET_GROUP not ACKed for %s (target group=%s)",
                    getattr(dev, "addr", "?"),
                    stored_group,
                )
                dev.group_pending = True
                try:
                    with self._state_lock():
                        dev.mark_offline("Auto-restore SET_GROUP timeout")
                except Exception:
                    logger.exception(
                        "RaceLink: failed to mark %s offline after auto-restore timeout",
                        getattr(dev, "addr", "?"),
                    )
            if dev.group_pending != was_pending:
                try:
                    self.controller.save_to_db({}, scopes={state_scope.NONE})
                except Exception:
                    # Only the flag is affected, and hearing from the node
                    # corrects it.
                    logger.warning("RaceLink: saving the group state failed", exc_info=True)

        mac_key = self._normalize_mac_key(getattr(dev, "addr", "") or "")
        with self._auto_reassign_lock:
            # Prune completed futures so the in-flight list stays
            # bounded between submits. The executor itself manages
            # the worker threads; this list is purely for the test
            # join-hook below.
            self._auto_restore_futures = [
                f for f in self._auto_restore_futures if not f.done()
            ]
            # Drop completed per-MAC entries by the same rule. A future
            # tied to a MAC stays under that key until a new worker for
            # the same MAC replaces it.
            stale = [m for m, f in self._auto_restore_futures_by_mac.items() if f.done()]
            for m in stale:
                self._auto_restore_futures_by_mac.pop(m, None)
            try:
                fut = self._auto_restore_executor.submit(_worker)
            except RuntimeError:
                # swallow-ok: executor was shut down (process is
                # exiting). Nothing else to do — the auto-restore
                # is best-effort.
                logger.debug(
                    "auto-restore executor refused submit (shut down?)",
                    exc_info=True,
                )
                return
            self._auto_restore_futures.append(fut)
            if mac_key:
                self._auto_restore_futures_by_mac[mac_key] = fut

    def _join_auto_restore_workers(self, timeout: float = 5.0) -> None:
        """Wait for in-flight auto-restore workers to complete.

        Test hook — production code never needs to join (the workers
        are best-effort). Iterates over a snapshot of the futures so
        a concurrent submit doesn't change what we're waiting on.
        """
        with self._auto_reassign_lock:
            futs = list(self._auto_restore_futures)
        for fut in futs:
            try:
                fut.result(timeout=timeout)
            except Exception:
                # swallow-ok: test hook just wants a deterministic
                # "all in-flight work has finished" barrier.
                # The worker itself logs any real failure.
                logger.debug(
                    "auto-restore worker future raised in test join",
                    exc_info=True,
                )

    @staticmethod
    def _normalize_mac_key(mac: str) -> str:
        return "".join(c for c in str(mac or "") if c.isalnum()).upper()

    def clear_identify(self, mac: str) -> None:
        """Forget any past IDENTIFY_REPLY for ``mac`` so a subsequent
        :meth:`wait_for_identify` only resolves on a *new* reply.

        Used by the OTA workflow before each AP-Open: we want the post-
        reboot identify to gate the next iteration, not a stale event
        from earlier in the session.
        """
        key = self._normalize_mac_key(mac)
        if not key:
            return
        with self._identify_events_lock:
            ev = self._identify_events.get(key)
        if ev is not None:
            ev.clear()

    def wait_for_identify(self, mac: str, timeout_s: float) -> bool:
        """Block until an IDENTIFY_REPLY for ``mac`` arrives or
        ``timeout_s`` elapses. Returns ``True`` on identify, ``False``
        on timeout. Safe to call after ``clear_identify`` or before any
        IDENTIFY has ever arrived — a fresh ``threading.Event`` is
        created on first use.
        """
        key = self._normalize_mac_key(mac)
        if not key:
            return False
        with self._identify_events_lock:
            ev = self._identify_events.get(key)
            if ev is None:
                ev = threading.Event()
                self._identify_events[key] = ev
        return ev.wait(timeout=timeout_s)

    def wait_for_auto_restore(self, mac: str, timeout_s: float) -> bool:
        """Block until the in-flight auto-restore worker for ``mac``
        completes, or ``timeout_s`` elapses. Returns ``True`` when the
        worker finished (regardless of ACK result — the worker itself
        logs failures), ``False`` on timeout, and ``True`` immediately
        if no worker is currently in-flight for that MAC.

        OTA uses this after :meth:`wait_for_identify` so the next
        device's AP-Open is not started while ``setNodeGroupId`` is
        still on the radio for the previous device.
        """
        key = self._normalize_mac_key(mac)
        if not key:
            return True
        with self._auto_reassign_lock:
            fut = self._auto_restore_futures_by_mac.get(key)
        if fut is None or fut.done():
            return True
        try:
            fut.result(timeout=timeout_s)
            return True
        except Exception:
            # swallow-ok: ``concurrent.futures.TimeoutError`` is the
            # timeout case; any other exception is a worker-side
            # failure that the worker itself already logged in
            # ``_spawn_auto_reassign_worker``. Either way the
            # caller's "is the radio still busy for this MAC?"
            # question is answered: ``False`` means still busy.
            return fut.done()

    def shutdown(self) -> None:
        """Release the auto-restore executor. Safe to call multiple
        times. Called from ``RaceLink_Host.shutdown``; tests can also
        invoke this to ensure the pool is gone before the test exits.
        """
        try:
            self._auto_restore_executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            # swallow-ok: shutdown is best-effort cleanup. ``shutdown``
            # raises only if the executor is already in a broken
            # state; nothing useful to do at that point.
            logger.debug("auto-restore executor shutdown raised", exc_info=True)

    def _auto_reassign_suppressed(self, mac: str, *, gateway_id: Optional[str] = None) -> bool:
        # Stage 2 Part 3: cooldown key is ``(gateway_id, mac)`` so the
        # same MAC tracked under two transports has independent
        # cooldowns. ``gateway_id=None`` at N=1 preserves Stage-2
        # behaviour byte-for-byte (all entries share the same first
        # tuple element).
        key = (gateway_id, mac)
        now = time.time()
        with self._auto_reassign_lock:
            self._prune_auto_reassign_cache_locked(now)
            last_ts = float(self._auto_reassign_recent.get(key, 0.0) or 0.0)
        return (now - last_ts) < float(self._auto_reassign_cooldown_s)

    def _mark_auto_reassign(self, mac: str, *, gateway_id: Optional[str] = None) -> None:
        key = (gateway_id, mac)
        with self._auto_reassign_lock:
            self._auto_reassign_recent[key] = time.time()

    def _prune_auto_reassign_cache(self, now: float | None = None) -> None:
        """Public variant (kept for backwards compatibility in tests)."""
        with self._auto_reassign_lock:
            self._prune_auto_reassign_cache_locked(now)

    def _prune_auto_reassign_cache_locked(self, now: float | None = None) -> None:
        now_ts = time.time() if now is None else float(now)
        expiry = max(float(self._auto_reassign_cooldown_s) * 4.0, 5.0)
        stale = [key for key, ts in self._auto_reassign_recent.items() if (now_ts - float(ts or 0.0)) >= expiry]
        for key in stale:
            self._auto_reassign_recent.pop(key, None)

    def schedule_reconnect(self, reason: str) -> None:
        now = time.time()
        if self.controller._reconnect_in_progress or (now - self.controller._last_reconnect_ts) < 5:
            return
        self.controller._last_reconnect_ts = now
        self.controller._reconnect_in_progress = True
        # Mark that the gateway link was lost during active use; if the next
        # ``discoverPort`` cannot find a matching device (e.g. user pulled the
        # USB cable), ``_record_gateway_error`` will upgrade the resulting
        # NOT_FOUND to LINK_LOST so the backoff timer keeps polling.
        self.controller._link_recovery_pending = True

        def _reconnect():
            try:
                logger.warning("RaceLink: attempting gateway transport reconnect after error: %s", reason)
                # Round 4 Task 3: graceful soft-rediscover path first.
                # When at least one transport is still attached (i.e.
                # only one of N died and per-transport cleanup already
                # removed it), ``soft_rediscover`` is enough — it
                # attaches the missing one(s) WITHOUT closing the live
                # transports. The nuclear ``_close_all_transports +
                # discoverPort`` path used to race the
                # MissingTransportTracker poll, tearing down freshly-
                # attached transports every 5s.
                attached = list(getattr(self.controller, "_transports", None) or ())
                soft = getattr(self.controller, "soft_rediscover", None)
                if attached and callable(soft):
                    try:
                        soft()
                    except Exception:
                        logger.exception(
                            "RaceLink: soft_rediscover during reconnect raised",
                        )
                    return

                # Zero attached transports — legacy nuclear path. Close
                # any lingering OS file-descriptor locks and re-run the
                # full discoverPort cycle.
                try:
                    closer = getattr(self.controller, "_close_all_transports", None)
                    if callable(closer):
                        closer()
                    else:
                        # Older fakes / tests may not have the helper —
                        # fall back to the legacy single-slot close.
                        if self.transport:
                            self.transport.close()
                        self.controller.transport = None
                except Exception:
                    logger.debug("RaceLink: error closing transports during reconnect", exc_info=True)
                # Transport-level disconnect is automatic by definition -- mark
                # the reconnect attempt accordingly so it does not escalate to
                # ERROR on the RotorHazard log bridge.
                self.controller.discoverPort({}, origin="auto")
            finally:
                self.controller._reconnect_in_progress = False

        # A8: named so threading.enumerate() / py-spy outputs are
        # legible during a reconnect storm.
        threading.Thread(target=_reconnect, daemon=True, name="rl-reconnect").start()

    def _detach_one_transport(self, ident_mac: str, reason: str) -> None:
        """Per-transport EV_ERROR cleanup when N>1 transports are
        attached and the dying transport carries a positively-known
        ident_mac. Closes the dead transport, drops it from
        ``controller._transports``, clears its entry in the
        per-transport hooks tracker, forgets the bind record, and
        broadcasts ``gateway_detached`` so the WebUI removes its pill
        without tearing down the surviving transports.

        Called from :meth:`on_transport_event` on the dying
        transport's read thread; the read thread itself is on its way
        out so calling ``close()`` from here is safe.
        """
        target = (ident_mac or "").upper()
        transports = list(getattr(self.controller, "_transports", None) or ())
        dead = None
        for t in transports:
            if str(getattr(t, "ident_mac", "") or "").upper() == target:
                dead = t
                break
        if dead is None:
            logger.warning(
                "GatewayService: EV_ERROR with gateway_id=%s but no "
                "matching transport in _transports — skipping detach",
                ident_mac,
            )
            return
        logger.warning(
            "GatewayService: transport ident_mac=%s detached after "
            "error: %s (per-transport cleanup; other transports stay "
            "online)", ident_mac, reason,
        )
        # close() joins the transport's rx thread — and the EV_ERROR
        # we are handling RIGHT NOW is delivered from that same thread.
        # Calling close() synchronously here raises ``RuntimeError:
        # cannot join current thread``. Spawn a daemon thread to do
        # the join + ser.close() out-of-band; the read thread is on
        # its way out already, so the OS FD will be released shortly.
        close = getattr(dead, "close", None)
        if callable(close):
            def _close_async(t=dead, label=ident_mac):
                try:
                    t.close()
                except Exception:
                    logger.warning(
                        "GatewayService: close raised on detached transport %s",
                        label, exc_info=True,
                    )
            threading.Thread(
                target=_close_async, daemon=True,
                name=f"rl-transport-close-{ident_mac}",
            ).start()
        try:
            self.controller._transports.remove(dead)
        except ValueError:
            pass
        # Forget the per-id hooks-installed marker so a future
        # re-attach (same MAC, fresh transport instance) reinstalls
        # the service listener via _install_transport_hooks.
        hooks_set = getattr(self.controller, "_transport_hooks_installed_for", None)
        if hooks_set is not None:
            try:
                hooks_set.discard(id(dead))
            except Exception:
                logger.debug(
                    "GatewayService: discarding hooks-set entry failed for %s",
                    ident_mac, exc_info=True,
                )
        bind_service = getattr(self.controller, "gateway_bind_service", None)
        if bind_service is not None:
            try:
                bind_service.forget(target)
                bind_service.broadcast_detached(target, reason)
            except Exception:
                logger.exception(
                    "GatewayService: bind_service forget/broadcast raised for %s",
                    ident_mac,
                )
        # Round 3: kick the reconnect tracker so the gateway_missing
        # banner picks up the freshly-vacated MAC. evaluate_and_arm is
        # idempotent — if the MAC is on the operator's cancel list or
        # not bound to any RL_Network, the tracker stays quiet.
        tracker = getattr(self.controller, "missing_transport_tracker", None)
        if tracker is not None:
            try:
                tracker.evaluate_and_arm()
            except Exception:
                logger.exception(
                    "GatewayService: missing_transport_tracker.evaluate_and_arm raised",
                )

    def pending_try_match(self, ev: dict) -> None:
        # A5: snapshot via the controller helper, then use compare-and-
        # clear semantics so a freshly-stamped expectation from the TX
        # thread cannot be silently wiped by our clear below.
        # Stage 2 Part 3: scope the lookup to the event's source gateway
        # so transport-B's window-closed cannot wipe transport-A's slot.
        p = self.controller.read_pending_expect(gateway_id=ev.get("gateway_id"))
        if not p:
            return

        try:
            sender3_hex = self.controller._to_hex_str(ev.get("sender3")).upper()
            if not sender3_hex:
                return
            if sender3_hex != (p.get("sender_last3") or "").upper():
                return

            opcode7 = int(p.get("opcode7", -1)) & 0x7F
            policy = int(response_policy(opcode7))

            matched = False
            if policy == int(protocol_rules.RESP_ACK):
                if int(ev.get("opc", -1)) == int(LP.OPC_ACK) and int(ev.get("ack_of", -2)) == opcode7:
                    matched = True
            elif policy == int(protocol_rules.RESP_SPECIFIC):
                rsp_opc = int(response_opcode(opcode7))
                if int(ev.get("opc", -1)) == rsp_opc:
                    matched = True

            if matched:
                dev = p.get("dev")
                with self._state_lock():
                    if dev:
                        dev.mark_online()
                # CAS-clear: only drops the expectation if it's still the
                # one we matched on. If the TX thread has stamped a new
                # one mid-flight, leave it alone.
                self.controller.clear_pending_expect_if(p)
        except Exception:
            logger.exception("RaceLink: pending match failed")

    def _answer_overdue(self, awaited: Optional[dict]) -> None:
        """The device has not answered ``awaited`` in time. Show it as offline.

        Nothing to do if it has answered, if a later request to a device of the
        same gateway has taken its place, or if the device was heard since, for
        example through another gateway.
        """
        if awaited is None or not self.controller.clear_pending_expect_if(awaited):
            return
        name = getattr(awaited["rule"], "name", f"opc=0x{awaited['opcode7']:02X}")
        dev = awaited["dev"]
        with self._state_lock():
            if not (dev.link_online and dev.link_ts >= awaited["ts"]):
                dev.mark_offline(f"Missing reply ({name})")
