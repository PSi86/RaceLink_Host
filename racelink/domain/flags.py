"""Canonical RaceLink flag definitions.

The seven behaviour flags are carried at the same bit positions in both
``OPC_PRESET`` (0x04) and ``OPC_CONTROL`` (0x08) packets. This module is
the single source of truth for:

- the bit values (matching ``RACELINK_FLAG_*`` in the WLED usermod),
- which flags the user may persist on an RL preset
  (``USER_FLAG_KEYS``; the two derived flags POWER_ON / HAS_BRI are
  computed host-side from brightness and are excluded),
- the wire-byte builder used by every emission path
  (``build_flags_byte``),
- a loose-dict normalizer used by persistence + ``params`` input paths
  (``flags_from_mapping``).
"""

from __future__ import annotations

from typing import Any, Mapping

RL_FLAG_POWER_ON = 0x01
RL_FLAG_ARM_ON_SYNC = 0x02
RL_FLAG_HAS_BRI = 0x04
RL_FLAG_FORCE_TT0 = 0x08
RL_FLAG_FORCE_REAPPLY = 0x10
RL_FLAG_OFFSET_MODE = 0x20
# A colour ends the dimming of a global fade, unless it carries this.
RL_FLAG_KEEP_DIMMING = 0x40
# STATUS_REPLY only: the node's output is dimmed by a global fade.
RL_FLAG_DIMMED = 0x80

# What is kept as the state of a device. The two bits above belong to a single
# message and must not come back with the next one.
RL_FLAGS_STATE_MASK = 0x3F

FLAG_BITS: dict[str, int] = {
    "power_on":       RL_FLAG_POWER_ON,
    "arm_on_sync":    RL_FLAG_ARM_ON_SYNC,
    "has_bri":        RL_FLAG_HAS_BRI,
    "force_tt0":      RL_FLAG_FORCE_TT0,
    "force_reapply":  RL_FLAG_FORCE_REAPPLY,
    "offset_mode":    RL_FLAG_OFFSET_MODE,
    "keep_dimming":   RL_FLAG_KEEP_DIMMING,
}

# The four user-intent flags that are persisted on an RL preset and
# surfaced in the editor UI. POWER_ON and HAS_BRI are derived host-side
# from the brightness value and never stored.
#
# ``USER_FLAG_DEFS`` carries the display label alongside each key so
# both schema endpoints (``/api/rl-presets/schema`` for the preset
# editor, ``/api/scenes/editor-schema`` for the per-action override
# block) serve the same ``[{key, label}]`` shape from a single source
# — see frontend/POST_MIGRATION_CLEANUP.md §13 for the prior split.
USER_FLAG_DEFS: tuple[dict[str, str], ...] = (
    {"key": "arm_on_sync",   "label": "Arm on SYNC"},
    {"key": "force_tt0",     "label": "Force TT=0"},
    {"key": "force_reapply", "label": "Force reapply"},
    {"key": "offset_mode",   "label": "Offset mode"},
)

# Derived from USER_FLAG_DEFS so the two stay in lockstep automatically.
USER_FLAG_KEYS: tuple[str, ...] = tuple(d["key"] for d in USER_FLAG_DEFS)

# A scene step has one more: whether its colour keeps the dimming of a global
# fade. It is a plain yes or no of the step and no property of a preset, so it
# is not part of the overrides above.
SCENE_FLAG_KEYS: tuple[str, ...] = USER_FLAG_KEYS + ("keep_dimming",)


def build_flags_byte(
    *,
    power_on: bool = False,
    has_bri: bool = False,
    arm_on_sync: bool = False,
    force_tt0: bool = False,
    force_reapply: bool = False,
    offset_mode: bool = False,
    keep_dimming: bool = False,
) -> int:
    """Compose the 1-byte flags value used by OPC_PRESET and OPC_CONTROL.

    Identical for both opcodes by protocol contract — bit positions are
    fixed in ``racelink_proto.h``. Bit 7 is only used by the nodes, in their
    status reply.
    """
    out = 0
    if power_on:      out |= RL_FLAG_POWER_ON
    if arm_on_sync:   out |= RL_FLAG_ARM_ON_SYNC
    if has_bri:       out |= RL_FLAG_HAS_BRI
    if force_tt0:     out |= RL_FLAG_FORCE_TT0
    if force_reapply: out |= RL_FLAG_FORCE_REAPPLY
    if offset_mode:   out |= RL_FLAG_OFFSET_MODE
    if keep_dimming:  out |= RL_FLAG_KEEP_DIMMING
    return out & 0xFF


def flags_from_mapping(src: Mapping[str, Any] | None) -> dict[str, bool]:
    """Normalize the four user-intent flags from a loose mapping.

    Unknown keys are ignored. Missing keys default to ``False``. Values
    are coerced to ``bool`` (accepts ``0``/``1``/``"true"`` etc. — the
    JSON shape on disk is strictly bool, but this is forgiving toward
    REST clients).
    """
    src = src or {}
    return {k: bool(src.get(k, False)) for k in USER_FLAG_KEYS}


__all__ = [
    "RL_FLAG_POWER_ON",
    "RL_FLAG_ARM_ON_SYNC",
    "RL_FLAG_HAS_BRI",
    "RL_FLAG_FORCE_TT0",
    "RL_FLAG_FORCE_REAPPLY",
    "RL_FLAG_OFFSET_MODE",
    "RL_FLAG_KEEP_DIMMING",
    "RL_FLAG_DIMMED",
    "RL_FLAGS_STATE_MASK",
    "SCENE_FLAG_KEYS",
    "FLAG_BITS",
    "USER_FLAG_DEFS",
    "USER_FLAG_KEYS",
    "build_flags_byte",
    "flags_from_mapping",
]
