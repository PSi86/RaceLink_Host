"""Give nodes their group back when a network becomes reachable, and find out
which nodes are switched on.

A node does not keep its group over a restart. It announces itself about one
second and about four seconds after it is switched on, and the host answers
such an announcement with the stored group. A node that was switched on while
the host was not running, or while its gateway was not connected, has announced
itself to nobody: it stays in group 0 and ignores every message for its group.

This service closes that gap. Each time a gateway or an Ethernet network
becomes ready it asks that network for nodes without a group. The answers go
the usual way: :meth:`GatewayService.hold_group_restores` collects the known
ones and sends each its stored group.

Then it asks all known nodes of the network for their status. A node that has
kept its group has not said anything so far, and as long as the host does not
know that it is there, it would not repeat a message for it and skip it in a
channel change.

Asking changes nothing on a node. A node learns its gateway from ``SET_GROUP``,
not from ``OPC_DEVICES``, and a node that has learned another gateway does not
answer.
"""

from __future__ import annotations

import logging
import threading

logger = logging.getLogger(__name__)

#: Pause between "gateway ready" and the first question. The gateway has just
#: been opened, and nodes that are starting right now announce themselves.
SETTLE_S = 1.0

#: Questions without a new node in a row before the service stops. One is not
#: enough: a single message can get lost, and a gateway that has just been
#: given new radio settings restarts.
QUIET_ROUNDS = 2

#: Upper limit of questions. Nodes that answer at the same moment drown each
#: other, so a large fleet needs several rounds.
MAX_ROUNDS = 8

#: How often to look whether a running task (firmware update, search, channel
#: change) has finished. The service never sends into one.
BUSY_POLL_S = 0.5

#: Limit for one node to take its group, including the repeated attempts of
#: ``setNodeGroupId``.
RESTORE_WAIT_S = 10.0


class GroupRestoreService:
    def __init__(self, controller, discovery_service, gateway_service, status_service):
        self.controller = controller
        self.discovery_service = discovery_service
        self.gateway_service = gateway_service
        self.status_service = status_service
        self._broadcast = None
        self._lock = threading.Lock()
        self._started = False
        self._stop = threading.Event()
        # ident of the network -> transport to ask again, None if one pass is
        # running and no further request has come in.
        self._running: dict[str, object] = {}

    def start(self) -> None:
        """Accept requests from now on. Called once the devices are loaded;
        before that no node is known and there is nothing to restore."""
        self._started = True

    def stop(self) -> None:
        self._stop.set()

    def attach_broadcast(self, broadcast) -> None:
        """``broadcast(topic, payload)`` tells the page that devices have changed."""
        self._broadcast = broadcast

    def request_all(self) -> None:
        """Ask every network, after another configuration was loaded."""
        for transport in list(getattr(self.controller, "transports", None) or ()):
            self.request(transport)

    def request(self, transport) -> None:
        """Ask the network behind ``transport`` in the background.

        A request that arrives while the same network is being asked leads to
        one more pass, so a gateway that is reconnected meanwhile is not missed.
        """
        ident = str(getattr(transport, "ident_mac", None) or "")
        if not self._started or self._stop.is_set() or not ident:
            return
        with self._lock:
            if ident in self._running:
                self._running[ident] = transport
                return
            self._running[ident] = None
        threading.Thread(
            target=self._run, args=(ident, transport),
            name=f"rl-group-restore-{ident}", daemon=True,
        ).start()

    def join(self, timeout: float = 5.0) -> bool:
        """Wait until no network is being asked. For tests."""
        pause = threading.Event()
        waited = 0.0
        while waited < timeout:
            with self._lock:
                if not self._running:
                    return True
            pause.wait(0.01)
            waited += 0.01
        return False

    # ---- internals ----------------------------------------------------

    def _run(self, ident: str, transport) -> None:
        while True:
            try:
                self.restore(transport)
                self._refresh_status(transport)
            except Exception:
                logger.exception("RaceLink: group restore failed on %s", ident)
            with self._lock:
                transport = self._running.get(ident)
                if transport is None or self._stop.is_set():
                    self._running.pop(ident, None)
                    return
                self._running[ident] = None

    def _refresh_status(self, transport) -> None:
        done = False
        while not done and self._wait_until_free(transport):
            done = self.status_service.refresh_network(transport)
            if self._broadcast is not None:
                self._broadcast("refresh", {"what": ["devices"]})

    def restore(self, transport) -> set[str]:
        """Ask one network until no further known node answers. Returns the
        MACs of the nodes that reported no group although the host has one."""
        found: set[str] = set()
        quiet = 0
        if self._stop.wait(SETTLE_S):
            return found
        for _ in range(MAX_ROUNDS):
            if not self._wait_until_free(transport):
                break
            with self.gateway_service.hold_group_restores(transport.ident_mac) as waiting:
                stopped = self.discovery_service.discover_devices(
                    group_filter=0, transport=transport, stop=self.controller.race_active,
                ).get("stopped")
            new = set(waiting) - found
            for mac in waiting:
                self.gateway_service.wait_for_auto_restore(mac, RESTORE_WAIT_S)
            found |= new
            quiet = 0 if new or stopped else quiet + 1
            if quiet >= QUIET_ROUNDS:
                break
        if found:
            logger.info(
                "RaceLink: %d known node(s) on %s had no group and get theirs back: %s",
                len(found), getattr(transport, "ident_mac", "?"), ", ".join(sorted(found)),
            )
        return found

    def _wait_until_free(self, transport) -> bool:
        """Wait for a running task and a race to end. False when the transport
        is gone or the host shuts down."""
        while not self._stop.is_set():
            attached = getattr(self.controller, "transports", None) or []
            if not any(t is transport for t in attached):
                return False
            if not self.controller.is_task_running() and not self.controller.race_active():
                return True
            self._stop.wait(BUSY_POLL_S)
        return False
