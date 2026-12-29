"""Sends the global fade (OPC_FADE): dims groups and brings them back.

The message names its groups, and a group belongs to one network. So every
gateway gets a message with only its own groups, all of them at the same time.
Neither the host nor a gateway remembers a level. A network that missed a fade
therefore has nothing to be brought back in line afterwards.

A fade has no answer from the nodes. It goes out three times in a row, and the
later ones carry the time that is left, so a node that only hears the last one
is at the new level together with the others.
"""

from __future__ import annotations

import logging
import random
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from ..domain import fade
from ..transport.broadcast_fanout import broadcast_fanout, serves_another_network
from ..transport.broadcast_target import BroadcastTarget
from ..transport.gateway_events import LP
from ..transport.send_retry import RETRY_DELAY_S, send_when_free

logger = logging.getLogger(__name__)

# Longest time for one packet, sending and waiting for its outcome included. It
# only limits how long a stuck gateway can hold up a scene.
_SEND_LIMIT_S = 4.0

NO_GATEWAY = "no gateway connected"


@dataclass(frozen=True)
class FadeResult:
    """``failed`` lists the networks that did not get the fade, as (name, reason)."""

    nobody: bool = False  # none of the groups has a node
    failed: Tuple[Tuple[str, str], ...] = ()

    @property
    def ok(self) -> bool:
        return not self.nobody and not self.failed

    @property
    def only_no_gateway(self) -> bool:
        """Every network that did not get it has no gateway."""
        return bool(self.failed) and all(reason == NO_GATEWAY for _name, reason in self.failed)

    @property
    def error(self) -> Optional[str]:
        if self.nobody:
            return "none of these groups has a device"
        if self.failed:
            return "fade not sent in " + ", ".join(f"{name} ({reason})" for name, reason in self.failed)
        return None


class FadeService:
    def __init__(self, controller, *, first_id: Optional[int] = None,
                 clock: Callable[[], float] = time.monotonic, retry_delay_s: float = RETRY_DELAY_S):
        self.controller = controller
        self._clock = clock
        self._retry_delay_s = retry_delay_s
        self._lock = threading.Lock()
        # Nodes remember the number of the last fade for a few seconds. A random
        # start keeps them from taking the first one after a restart for it.
        self._id = random.randrange(256) if first_id is None else first_id & 0xFF

    def send_fade(self, *, only: bool, groups: Iterable[int], level: int, duration_ms: int,
                  target: Optional[BroadcastTarget] = None) -> FadeResult:
        """Move groups to ``level`` (0..255 of their set brightness) in ``duration_ms``.

        ``only``: just these ``groups``; otherwise all except these, in the
        networks of ``target`` (without it, in all connected networks).
        """
        plan, failed = self._plan(only, {int(g) for g in groups}, target)
        if not plan and not failed:
            return FadeResult(nobody=True)
        with self._lock:
            self._id = fade_id = (self._id + 1) & 0xFF

        start = self._clock()
        abandoned = threading.Event()

        def _work(transport) -> Any:
            messages = plan[transport][1]
            sent: Set[int] = set()
            outcome = None
            for _ in range(fade.REPEATS):
                for number, (is_only, gids) in enumerate(messages):
                    if abandoned.is_set():
                        return outcome
                    left_ms = max(0, int(duration_ms) - round((self._clock() - start) * 1000))
                    outcome = send_when_free(lambda: transport.send_fade(
                        only=is_only, groups=gids, fade_id=fade_id, level=level, duration_ms=left_ms,
                    ), retry_delay_s=self._retry_delay_s)
                    if outcome:
                        sent.add(number)
                    elif number not in sent:
                        return outcome
            return None  # every message went out at least once

        packets = max((len(messages) for _name, messages in plan.values()), default=0) * fade.REPEATS
        results = broadcast_fanout(list(plan), _work, label="fade", timeout_s=_SEND_LIMIT_S * packets)
        # A straggler must not send after the next scene step has begun.
        abandoned.set()

        watch = getattr(self.controller, "dimming_watch", None)
        for result in results:
            if not result.ok:
                failed.append((plan[result.transport][0], self._reason(result)))
            elif watch is not None:
                watch.fade_sent(result.transport, plan[result.transport][1], level, duration_ms)
        outcome = FadeResult(failed=tuple(failed))
        if outcome.error:
            logger.warning("%s", outcome.error)
        return outcome

    # -- internals -----------------------------------------------------------

    @staticmethod
    def _reason(result) -> str:
        outcome = result.outcome
        code = getattr(outcome, "code", "")
        if code == "REJECTED" and outcome.reason == LP.TX_REJECT_UNKNOWN:
            return "the gateway does not know fades yet, its firmware needs an update"
        if code == "TIMEOUT" or result.timed_out:
            return "the gateway did not answer, its firmware may be too old for fades"
        if code == "OFF_CHANNEL":
            return outcome.detail
        return getattr(outcome, "reason_name", "") or code or "error, see the log"

    def _transport(self, network_id: Optional[str]) -> Any:
        if network_id:
            routed = self.controller.transport_for_network(network_id)
            if routed is not None:
                return routed
        transports = self.controller.transports
        if len(transports) != 1 or serves_another_network(self.controller, transports[0], network_id):
            return None
        return transports[0]

    def _network_name(self, network_id: Optional[str]) -> str:
        network = self.controller.network_repository.get_by_id(network_id) if network_id else None
        name = getattr(network, "name", None) or network_id
        return f"network {name}" if name else "devices without a network"

    def _plan(self, only: bool, wanted: Set[int], target: Optional[BroadcastTarget]):
        """``({transport: (network name, messages)}, [(network name, reason)])``."""
        present: Dict[Optional[str], Set[int]] = {}   # network -> groups with devices
        homes: Dict[int, Set[Optional[str]]] = {}     # group -> networks it is in
        for dev in self.controller.device_repository.list():
            net, gid = getattr(dev, "network_id", None) or None, int(getattr(dev, "groupId", 0) or 0)
            present.setdefault(net, set()).add(gid)
            homes.setdefault(gid, set()).add(net)
        for gid, group in enumerate(self.controller.group_repository.list()):
            if getattr(group, "network_id", None):
                homes.setdefault(gid, set()).add(group.network_id)

        if only:
            networks = sorted({net for gid in wanted for net in homes.get(gid, ())}, key=str)
        elif target is not None:
            networks = list(target.network_ids)
        else:
            networks = [getattr(t, "network_id", None) or None for t in self.controller.transports]

        by_gateway: Dict[Any, List[Optional[str]]] = {}
        failed: List[Tuple[str, str]] = []
        for net in networks:
            transport = self._transport(net)
            if transport is not None:
                by_gateway.setdefault(transport, []).append(net)
            elif present.get(net, set()) & wanted if only else present.get(net, set()) - wanted:
                failed.append((self._network_name(net), NO_GATEWAY))

        plan: Dict[Any, Tuple[str, List[Tuple[bool, Tuple[int, ...]]]]] = {}
        for transport, nets in by_gateway.items():
            if len(self.controller.transports) == 1:
                nets = [*nets, None]  # devices without a network can only be here
            here = {gid for net in nets for gid in present.get(net, ())}
            # A group that is in no network yet may turn up in any of them.
            named = {gid for gid in wanted if gid not in homes or homes[gid] & set(nets)}
            if (here & named if only else here - named or not here):
                plan[transport] = (self._network_name(nets[0]), fade.fade_messages(only, named, here))
        return plan, failed
