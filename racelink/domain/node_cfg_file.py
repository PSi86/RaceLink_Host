"""May the ``cfg.json`` of one node be put on another one?

The file replaces everything WLED and the RaceLink usermod have stored,
including the pins of the radio. A node with the file of another type of board
starts without a radio, and only its WiFi or a cable reaches it then. The file
does not name the board, but each type has its own radio pins.
"""

from __future__ import annotations

import json
from typing import Optional, Tuple

_CHIPS = {"pins": "radio", "eth_pins": "Ethernet"}


def _node_settings(cfg) -> dict:
    usermods = cfg.get("um") if isinstance(cfg, dict) else None
    node = usermods.get("RaceLink") if isinstance(usermods, dict) else None
    return node if isinstance(node, dict) else {}


def _chip_pins(cfg) -> Optional[Tuple[str, dict]]:
    """``("pins" | "eth_pins", {name: gpio})``"""
    node = _node_settings(cfg)
    for key in _CHIPS:
        pins = node.get(key)
        if isinstance(pins, dict) and pins:
            return key, pins
    return None


def says_its_pins(cfg) -> bool:
    """False with firmware older than 0.1.4."""
    return _chip_pins(cfg) is not None


def load_node_cfg(path: str) -> dict:
    """Read an uploaded ``cfg.json``. ``ValueError`` if it cannot be told which
    board it is from."""
    try:
        with open(path, encoding="utf-8") as fh:
            cfg = json.load(fh)
    except ValueError as ex:
        raise ValueError(f"the cfg.json cannot be read: {ex}") from ex
    if _chip_pins(cfg) is None:
        raise ValueError(
            "this cfg.json is not from a RaceLink node, or from one with firmware older than 0.1.4: "
            "it does not say which pins the radio uses"
        )
    return cfg


def why_not_for_node(cfg: dict, present: dict, gateway_mac: str = "") -> Optional[str]:
    """The reason why ``cfg`` must not go to a node whose settings are
    ``present``, or ``None``. ``gateway_mac``: the gateway the node listens to,
    empty if there is none to compare with."""
    now = _chip_pins(present)
    if now is None:
        return "the device does not say which pins its radio uses, update its firmware first"
    new = _chip_pins(cfg)
    if new[0] != now[0]:
        return f"the cfg.json is from a node with {_CHIPS[new[0]]}, this one has {_CHIPS[now[0]]}"
    other = [name for name in sorted({*new[1], *now[1]}) if new[1].get(name) != now[1].get(name)]
    if other:
        pins = ", ".join(f"{name} {new[1].get(name, '-')} instead of {now[1].get(name, '-')}" for name in other)
        return f"the cfg.json is from another type of board ({_CHIPS[now[0]]} pins: {pins})"

    node = _node_settings(cfg)
    pinned = str(node.get("masterLast3") or "").upper()
    if node.get("macFilterPersist") and pinned.strip("0") and gateway_mac and pinned != gateway_mac[-6:].upper():
        return (
            f"the cfg.json pins the node to another gateway (…{pinned}), it would ignore this one. "
            "Disable MAC filter persist on the node the file is from, and save its cfg.json again"
        )
    return None
