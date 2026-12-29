"""Track effects: soft overlays in a pilot's colour on gates along the track.

The host decides everything: who, on which groups, how strong and how long. A
node only knows the pilots' colours, which it gets before the race, and checks
whether its group lies in the range of a packet. Nothing has to be ended or
repeated, because an effect ends by itself on the node.

Public API:

* ``send_seat_colors(colors, groups=...)`` -- the seats' colours, before a race,
  to the gateways of the groups that will show them.
* ``send_track_fx(seat, groups=... | lap_range=..., level=..., duration_ms=...)``
  -- one effect in the colour of ``seat``.

Both return ``True`` if at least one gateway sent the packets.

Gateways with older firmware drop unknown opcodes without an answer, and every
send would block until ``SEND_OUTCOME_TIMEOUT_S`` (since protocol 2.2 they
refuse them). The seat colours therefore
serve as a probe: a gateway that does not answer gets no track effects in this
race. After a second race without an answer it is not asked again until it has
been connected again, which it is after a firmware update.
"""

from __future__ import annotations

import logging
import random
import threading
import weakref
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from ..domain.track import GROUP_ID_MAX, GROUP_ID_MIN, group_runs, groups_between, lap_positions
from ..transport.broadcast_fanout import broadcast_fanout
from ..transport.gateway_events import LP
from ..transport.send_retry import RETRY_DELAY_S, send_when_free

logger = logging.getLogger(__name__)

#: How many races in a row a gateway is asked without an answer. Not only once:
#: the answer of a gateway that knows the messages can get lost, too.
_PROBES = 2


class TrackEffectsService:
    def __init__(self, controller, *, first_table: Optional[int] = None,
                 first_tag: Optional[int] = None, retry_delay_s: float = RETRY_DELAY_S):
        self.controller = controller
        self._retry_delay_s = retry_delay_s
        self._lock = threading.Lock()
        self._colors: Optional[Tuple[int, ...]] = None
        # Nodes remember the last table number and the last tag of each seat.
        # Random starting values keep them from mistaking the first packets
        # after a host restart for ones they already know.
        self._table = random.randrange(16) if first_table is None else first_table & 0x0F
        tag = random.randrange(256) if first_tag is None else first_tag & 0xFF
        self._tags = [tag] * LP.TRACK_FX_MAX_SEATS
        self._silent: "weakref.WeakSet[Any]" = weakref.WeakSet()
        self._probes_lost: "weakref.WeakKeyDictionary[Any, int]" = weakref.WeakKeyDictionary()
        self._reported: "weakref.WeakSet[Any]" = weakref.WeakSet()

    # -- public API ----------------------------------------------------------

    def send_seat_colors(self, colors: Sequence[int], *, groups: Optional[Iterable[int]] = None) -> bool:
        """Send the seats' colours (``0xRRGGBB``, index = seat).

        ``groups``: which groups will play effects in this race. Only their
        gateways send the colours; ``None`` = all gateways.
        """
        table_colors = tuple(int(c) & 0xFFFFFF for c in colors)[:LP.TRACK_FX_MAX_SEATS]
        if not table_colors:
            return False
        with self._lock:
            if table_colors != self._colors:
                self._colors = table_colors
                self._table = (self._table + 1) & 0x0F
            table = self._table

        if groups is None:
            transports = list(getattr(self.controller, "transports", None) or [])
        else:
            transports = list(self._ranges_by_transport({int(g) for g in groups}))
        transports = [t for t in transports if self._probes_lost.get(t, 0) < _PROBES]
        for transport in transports:
            self._silent.discard(transport)

        step = LP.SEAT_COLORS_PER_PACKET
        sends = [
            lambda t, first=first: t.send_seat_colors(
                table=table, first=first, colors=table_colors[first:first + step])
            for first in range(0, len(table_colors), step)
        ]
        sent = self._run({t: sends for t in transports}, label="seat colours")
        for transport in transports:
            self._probes_lost[transport] = (
                self._probes_lost.get(transport, 0) + 1 if transport in self._silent else 0)
        return sent

    def send_track_fx(
        self,
        seat: int,
        *,
        groups: Optional[Iterable[int]] = None,
        lap_range: Optional[Tuple[float, float]] = None,
        level: int,
        duration_ms: int,
        style: int = LP.TRACK_FX_TINT,
    ) -> bool:
        """Play an effect in the colour of ``seat``.

        Pass either ``groups`` or ``lap_range`` (from, to in percent of the
        lap, see :func:`racelink.domain.track.groups_between`). ``level`` is
        the peak strength 0..255. Nodes enforce minimum fade times, so a short
        ``duration_ms`` does not become a flash.
        """
        if (groups is None) == (lap_range is None):
            raise ValueError("pass either groups or lap_range")
        seat = int(seat)
        if not 0 <= seat < LP.TRACK_FX_MAX_SEATS or level <= 0:
            return False
        if lap_range is not None:
            groups = groups_between(self.positions(), *lap_range)
        wanted = {int(g) for g in groups or ()}

        plan = {
            transport: runs for transport, runs in self._ranges_by_transport(wanted).items()
            if transport not in self._silent
        }
        if not plan:
            return False
        with self._lock:
            self._tags[seat] = tag = (self._tags[seat] + 1) & 0xFF
            table = self._table

        def _send(first: int, last: int) -> Callable[[Any], Any]:
            return lambda t: t.send_track_fx(
                seat=seat, table=table, tag=tag, from_group=first, to_group=last,
                style=int(style), level=min(int(level), 255), duration_ms=int(duration_ms))

        return self._run(
            {t: [_send(first, last) for first, last in runs] for t, runs in plan.items()},
            label="track effect",
        )

    def positions(self) -> Dict[int, float]:
        """Position of every group on the lap in percent."""
        used = {gid for gid, _net in self._device_groups()}
        entries = {}
        for gid, group in enumerate(self.controller.group_repository.list()):
            if gid in used and not getattr(group, "static_group", 0):
                entries[gid] = getattr(group, "lap_pct", None)
        return lap_positions(entries)

    # -- internals -----------------------------------------------------------

    def _device_groups(self) -> Set[Tuple[int, Optional[str]]]:
        """``(group id, network id)`` of all devices in a real group."""
        out = set()
        for dev in self.controller.device_repository.list():
            gid = int(getattr(dev, "groupId", 0) or 0)
            if GROUP_ID_MIN <= gid <= GROUP_ID_MAX:
                out.add((gid, getattr(dev, "network_id", None)))
        return out

    def _ranges_by_transport(self, wanted: Set[int]) -> Dict[Any, List[Tuple[int, int]]]:
        """Split the wanted groups by radio.

        Every network has its own gateway, so a range only has to avoid the
        other groups of the same network.
        """
        present: Dict[Any, Set[int]] = {}
        for gid, network_id in self._device_groups():
            transport = self.controller.transport_for_network(network_id)
            if transport is None and not network_id and len(self.controller.transports) == 1:
                transport = self.controller.transports[0]
            if transport is not None:
                present.setdefault(transport, set()).add(gid)
        return {
            transport: group_runs(gids & wanted, gids - wanted)
            for transport, gids in present.items() if gids & wanted
        }

    def _run(self, plan: Dict[Any, List[Callable[[Any], Any]]], *, label: str) -> bool:
        """Send each gateway its packets, all gateways at the same time."""
        def _work(transport):
            for send in plan[transport]:
                if not self._send(transport, send):
                    return False
            return True

        results = broadcast_fanout(list(plan), _work, label=label)
        return any(r.outcome for r in results)

    def _send(self, transport, send: Callable[[Any], Any]) -> bool:
        outcome = send_when_free(lambda: send(transport), retry_delay_s=self._retry_delay_s)
        if outcome.code == "TIMEOUT" or outcome.reason == LP.TX_REJECT_UNKNOWN:
            self._mark_silent(transport)
        return bool(outcome)

    def _mark_silent(self, transport) -> None:
        self._silent.add(transport)
        gateway = getattr(transport, "ident_mac", None) or "?"
        logger.warning(
            "Gateway %s did not answer a track effect packet. It gets no track "
            "effects in this race. Its firmware may be too old.", gateway,
        )
        if transport not in self._reported:
            self._reported.add(transport)
            self.controller._notify(
                f"RaceLink gateway {gateway} did not answer: no track effects "
                "for this race. Its firmware may need an update."
            )
