"""Scenes and changes of the group numbers exclude each other.

A scene reads its group numbers when it starts, and while new numbers are being
sent some nodes still react to the old ones. A scene that runs meanwhile would
address the wrong nodes.
"""

from __future__ import annotations

import threading

SCENE_REFUSED = "The groups are being updated. Try again in a moment."
CHANGE_REFUSED = "A scene is running. Try again when it has finished."


class GroupChangeGate:
    def __init__(self):
        self._lock = threading.Lock()
        self._scenes = 0
        self._changing = False

    def enter_scene(self) -> bool:
        """False while the groups are being changed."""
        with self._lock:
            if self._changing:
                return False
            self._scenes += 1
            return True

    def leave_scene(self) -> None:
        with self._lock:
            self._scenes -= 1

    def is_busy(self) -> bool:
        with self._lock:
            return self._changing or bool(self._scenes)

    def begin_change(self) -> bool:
        """False while a scene runs or another change is under way."""
        with self._lock:
            if self._changing or self._scenes:
                return False
            self._changing = True
            return True

    def end_change(self) -> None:
        with self._lock:
            self._changing = False
