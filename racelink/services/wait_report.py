"""What a running task waits for, for the bars on the page.

Whatever waits for the radio can take an ``on_wait`` and calls it as
``(transport, state)`` for every change, from the thread that waits. In a task
of the page this is ``TaskManager.wait_reporter``, which turns the reports into
``waits`` of the task. ``state`` has

* ``kind``: ``"search"`` (who is there?), ``"status"`` (the known devices of a
  gateway are asked), ``"reply"`` (one device has to answer) or ``"restart"``
  (nobody is asked, a restart gets its time);
* ``round`` of ``rounds``: how often the question has been sent, and how often
  it is sent at most;
* ``answered``: different devices so far, and ``expected``: how many of them
  are asked, ``None`` when nobody can know;
* ``window_s`` and ``deadline`` (monotonic time): the wait ends then unless an
  answer arrives. Both ``None`` while the question is being sent;
* ``done``: this gateway is finished.
"""

from __future__ import annotations

import logging
import time

logger = logging.getLogger(__name__)


def report_wait(on_wait, transport, kind, *, round=1, rounds=1, answered=0, expected=None,
                window_s=None, deadline=None, done=False) -> None:
    if on_wait is None:
        return
    try:
        on_wait(transport, {
            "kind": kind, "round": round, "rounds": rounds, "answered": answered,
            "expected": expected, "window_s": window_s, "deadline": deadline, "done": done,
        })
    except Exception:
        # swallow-ok: only for display, it must not end what is being shown
        logger.debug("on_wait raised", exc_info=True)


def wait_for_restart(seconds, on_wait, transport) -> None:
    """Give a gateway or devices the time to restart."""
    report_wait(on_wait, transport, "restart", window_s=seconds, deadline=time.monotonic() + seconds)
    time.sleep(seconds)
