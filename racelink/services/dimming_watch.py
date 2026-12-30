"""Keeps what the device list says about the light of a device true.

**Effect and brightness.** Colours and presets have no answer. The device keeps
track of what was sent and not reported since (``RL_Device.unconfirmed``); the
watch tells it about the SYNC that fires an armed colour, and tells the page. It
does not ask the devices for this.

**Dimmed.**

A global fade, a colour that ends the dimming, and the SYNC that fires an armed
one have no answer. After such a message the host does not know whether a node
is dimmed, so ``RL_Device.dimmed`` becomes ``None`` until the node has reported
its status, and the watch asks for that.

It asks when nobody needs the radio, because a node that is answering does not
hear the next message: not while a scene or a task runs, not right after another
message, not while a colour waits for its SYNC, and not during a race. And only
while somebody looks at the page.
The page learns at once that a state is unknown: until the answer there can be
a whole race.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Dict, Iterable, Tuple

from ..domain.flags import RL_FLAG_ARM_ON_SYNC, RL_FLAG_KEEP_DIMMING, RL_FLAG_OFFSET_MODE
from ..domain.offset_formula import evaluate_offset_ms
from ..transport import LP

logger = logging.getLogger(__name__)

#: After the change is over: time for the node to get there.
SETTLE_S = 1.0
#: No message on this gateway for so long.
QUIET_S = 2.0
#: No message of a race for so long, on any gateway. Between two passes at a gate
#: there can be many seconds.
RACE_QUIET_S = 60.0
POLL_S = 0.5

_RACE_MESSAGES = frozenset({int(LP.OPC_SEAT_COLORS), int(LP.OPC_TRACK_FX), int(LP.OPC_STREAM)})


class DimmingWatch:
    def __init__(self, controller, status_service, *, clock: Callable[[], float] = time.monotonic):
        self.controller = controller
        self.status_service = status_service
        self._clock = clock
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._due: Dict[str, float] = {}        # ident of the gateway -> when to ask
        self._last_sent: Dict[str, float] = {}  # ident of the gateway -> last message
        self._last_race = float("-inf")
        self._tell_page = False
        self._armed: Dict[str, bool] = {}       # MAC -> the armed colour waits for its offset
        self._armed_at = float("-inf")
        self._offset_s: Dict[str, float] = {}   # MAC -> its offset
        self._page_open: Callable[[], bool] = lambda: False
        self._broadcast: Callable[[str, dict], None] = lambda _topic, _payload: None

    def attach_page(self, is_open: Callable[[], bool], broadcast: Callable[[str, dict], None]) -> None:
        self._page_open, self._broadcast = is_open, broadcast

    def stop(self) -> None:
        self._stop.set()

    # ---- what was sent ------------------------------------------------

    def on_sent(self, ev: dict) -> None:
        """TX listener of the gateways: every message that goes out."""
        opcode, now = int(ev.get("opc", -1)), self._clock()
        if opcode == int(LP.OPC_STATUS):
            return
        self._last_sent[self._ident(ev.get("gateway_id"))] = now
        if opcode in _RACE_MESSAGES:
            self._last_race = now

    def fade_sent(self, transport, messages: Iterable[Tuple[bool, Tuple[int, ...]]], level: int, duration_ms: int) -> None:
        """``messages`` as in :func:`racelink.domain.fade.fade_messages`."""
        messages = list(messages)
        for dev in self._devices_on(transport):
            if not any((dev.groupId in gids) == only for only, gids in messages):
                continue
            if level < 255 or dev.dimmed is not False:
                self._unknown(dev, duration_ms / 1000)

    def colour_sent(self, dev, flags: int) -> None:
        """A colour went to this device, or lies armed there until the next SYNC.

        This and the next methods are about the dimming.
        """
        mac = str(dev.addr or "").upper()
        if flags & RL_FLAG_ARM_ON_SYNC:
            self._armed.pop(mac, None)
            self._armed_at = self._clock()
            if not flags & RL_FLAG_KEEP_DIMMING:
                self._armed[mac] = bool(flags & RL_FLAG_OFFSET_MODE)
        elif not flags & RL_FLAG_KEEP_DIMMING and dev.dimmed is not False:
            self._unknown(dev, 0)

    def offset_sent(self, dev, mode: Any, params: dict) -> None:
        try:
            ms = evaluate_offset_ms({"mode": mode, **params}, dev.groupId)
        except (AttributeError, ValueError):
            ms = 0  # a number instead of a name; no caller in the host does that
        self._offset_s[str(dev.addr or "").upper()] = ms / 1000

    def sync_sent(self, transport) -> None:
        """A SYNC went out that fires what is armed."""
        self._armed_at = float("-inf")
        for dev in self._devices_on(transport):
            mac = str(dev.addr or "").upper()
            if dev.armed_colour_fired(self._offset_s.get(mac, 0)):
                self.page_has_news()
            with_offset = self._armed.pop(mac, None)
            if with_offset is not None and dev.dimmed is not False:
                self._unknown(dev, self._offset_s.get(mac, 0) if with_offset else 0)

    # ---- telling the page and asking ------------------------------------

    def page_has_news(self) -> None:
        """The list of devices looks different. The page is told once for all
        devices of a message."""
        with self._lock:
            self._tell_page = True
            self._start()

    def _start(self) -> None:
        """``_lock`` must be held."""
        if self._thread is None and not self._stop.is_set():
            self._thread = threading.Thread(target=self._run, name="rl-dimming-watch", daemon=True)
            self._thread.start()

    def _unknown(self, dev, over_in_s: float) -> None:
        news, dev.dimmed = dev.dimmed is not None, None
        transport = self.controller.transport_for_device(dev.addr)
        ident = self._ident(getattr(transport, "ident_mac", None))
        if not ident or self._stop.is_set():
            return
        with self._lock:
            self._due[ident] = max(self._due.get(ident, 0), self._clock() + over_in_s + SETTLE_S)
            self._tell_page |= news
            self._start()

    def _run(self) -> None:
        while not self._stop.wait(POLL_S):
            try:
                self.tell_page()
                self.ask_if_free()
            except Exception:
                logger.exception("RaceLink: asking for the dimming failed")
            with self._lock:
                if not self._due and not self._tell_page:
                    self._thread = None
                    return

    def tell_page(self) -> None:
        """Once for all devices of a message."""
        with self._lock:
            news, self._tell_page = self._tell_page, False
        if news:
            self._broadcast("refresh", {"what": ["devices"]})

    def ask_if_free(self) -> None:
        """One look at the clock: ask the gateways whose time has come."""
        for ident, due in list(self._due.items()):
            now = self._clock()
            if now < due or not self._free(ident, now):
                continue
            with self._lock:
                self._due.pop(ident, None)
            transport = next((t for t in self.controller.transports if self._ident(t.ident_mac) == ident), None)
            if transport is None:
                continue
            go_on = lambda ident=ident: self._free(ident, self._clock())  # noqa: E731
            if not self.status_service.refresh_network(transport, go_on=go_on):
                with self._lock:
                    self._due[ident] = max(self._due.get(ident, 0), now)  # when it is free again
            self._broadcast("refresh", {"what": ["devices"]})

    def _free(self, ident: str, now: float) -> bool:
        return (
            self._page_open()
            and now - max(self._last_race, self._armed_at) >= RACE_QUIET_S
            and now - self._last_sent.get(ident, float("-inf")) >= QUIET_S
            and not self.controller.is_task_running()
            and not self.controller.race_active()
            and not self.controller.group_change_gate.is_busy()
        )

    def _devices_on(self, transport) -> list:
        return [
            dev for dev in self.controller.device_repository.list()
            if dev.addr and self.controller.transport_for_device(dev.addr) is transport
        ]

    @staticmethod
    def _ident(value) -> str:
        return str(value or "").upper()
