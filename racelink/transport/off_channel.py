"""A gateway that is on another channel than its network for a moment.

A channel scan and the search for devices with earlier settings take the gateway
to other channels. It would report every message to its network as sent
meanwhile, and nobody would hear it. So they are refused, with a reason.
"""

from __future__ import annotations

import threading
from typing import Callable

from .gateway_events import LP

#: What does go out: the search on the other channel, and what brings the nodes
#: found there back.
_FOR_OTHER_CHANNELS = frozenset({
    int(LP.OPC_DEVICES), int(LP.OPC_SET_GROUP), int(LP.OPC_RF_CONFIG), int(LP.OPC_GET_RF_CONFIG),
})
#: How long a message waits for a gateway that is about to return.
RETURN_WAIT_S = 3.0
#: At most so long :meth:`OffChannel.leave_channel` waits for messages under way.
LAST_MESSAGES_S = 4.0


class OffChannel:
    """The part of a transport that knows whether its network can hear it."""

    def __init__(self) -> None:
        # While the gateway is away: says whether it is about to return.
        self._returning: Callable[[], bool] | None = None
        self._sending = 0  # messages that were let through and are not out yet
        self._channel_changed = threading.Condition()

    @property
    def is_off_channel(self) -> bool:
        return self._returning is not None

    def leave_channel(self, returning: Callable[[], bool] = lambda: False) -> None:
        """The gateway is about to go to another channel.

        Until :meth:`back_on_channel` the messages to its network are refused.
        While ``returning()`` says that the gateway is about to come back they
        wait for it instead, at most ``RETURN_WAIT_S``.

        Returns when the messages that are already under way are out.
        """
        with self._channel_changed:
            self._returning = returning
            self._channel_changed.wait_for(lambda: not self._sending, LAST_MESSAGES_S)

    def back_on_channel(self) -> None:
        with self._channel_changed:
            self._returning = None
            self._channel_changed.notify_all()

    def _wait_until_heard(self, opcode: int) -> bool:
        """Whether the nodes a message is for can hear the gateway."""
        with self._channel_changed:
            return self._heard(opcode)

    def _begin_send(self, opcode: int) -> bool:
        """Like :meth:`_wait_until_heard`. After ``True`` the gateway stays on
        its channel until :meth:`_end_send`."""
        with self._channel_changed:
            heard = self._heard(opcode)
            self._sending += heard
            return heard

    def _end_send(self) -> None:
        with self._channel_changed:
            self._sending -= 1
            self._channel_changed.notify_all()

    def _heard(self, opcode: int) -> bool:
        if self._returning is None or opcode in _FOR_OTHER_CHANNELS:
            return True
        return bool(self._returning()) and self._channel_changed.wait_for(
            lambda: self._returning is None, RETURN_WAIT_S)
