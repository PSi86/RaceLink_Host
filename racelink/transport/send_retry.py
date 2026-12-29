"""Send again when the gateway was busy.

A gateway holds one packet at a time. While that one is on the air (about 50 ms
at SF7) it refuses the next, for example because it is sending its own SYNC.
"""

from __future__ import annotations

import time
from typing import Any, Callable

from .gateway_events import LP

SEND_ATTEMPTS = 3
RETRY_DELAY_S = 0.06


def was_busy(outcome: Any) -> bool:
    """The gateway has refused the message because another one is on the air."""
    return (getattr(outcome, "code", ""), getattr(outcome, "reason", 0)) == ("REJECTED", LP.TX_REJECT_TXPENDING)


def send_when_free(send: Callable[[], Any], *, retry_delay_s: float = RETRY_DELAY_S) -> Any:
    """Call ``send`` up to three times while the gateway is busy; return the last outcome."""
    outcome = send()
    for _ in range(SEND_ATTEMPTS - 1):
        if not was_busy(outcome):
            break
        time.sleep(retry_delay_s)
        outcome = send()
    return outcome
