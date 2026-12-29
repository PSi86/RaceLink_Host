"""Which requests are refused while a race is running, and why nothing else is.

Every route that changes something is listed here by the name of its function.
A test fails for one that is missing, so a new route needs a decision. See
:mod:`racelink.domain.race` for what the race needs the radio for.
"""

from __future__ import annotations

from typing import Callable, Mapping, Union

from flask import jsonify, request

from ..domain.race import RACE_IS_RUNNING

Rule = Union[bool, Callable[[Mapping], bool]]

ALLOWED: Rule = False
REFUSED: Rule = True


def _several(value) -> bool:
    return not isinstance(value, list) or len(value) != 1


def _status(body: Mapping) -> bool:
    """One device may be asked, all or a group not."""
    return _several(body.get("selection") or body.get("macs"))


def _device_data(body: Mapping) -> bool:
    """Names stay in the host. A group has to be sent, and to one device it may."""
    return body.get("groupId") is not None and _several(body.get("macs"))


def _network(body: Mapping) -> bool:
    """A name stays in the host, everything else is about the channel."""
    return bool(set(body) - {"name"})


def _gateway_question(body: Mapping) -> bool:
    """A gateway may be brought to the channel of its network, for example a
    replacement for a broken one. The network must not go anywhere."""
    params = body.get("params")
    on_mismatch = params.get("on_mismatch") if isinstance(params, Mapping) else None
    return not (body.get("action") == "retune_gateway" or (
        body.get("action") == "rebind" and on_mismatch != "accept_gateway"))


def _assistant(body: Mapping) -> bool:
    """One device may be paired again, without a search."""
    params = body.get("params")
    params = params if isinstance(params, Mapping) else {}
    return not (
        str(body.get("case") or "").strip().upper() == "A"
        and params.get("run_discover") is False
        and not _several(params.get("target_macs"))
    )


RULES: dict[str, Rule] = {
    # Messages without an answer, which is what the race itself sends.
    "api_devices_control": ALLOWED,
    "api_devices_indicate": ALLOWED,
    "api_scenes_run": ALLOWED,
    # One device.
    "api_config": ALLOWED,
    "api_specials_action": ALLOWED,
    "api_specials_config": ALLOWED,
    "api_specials_get": ALLOWED,
    # Asking many devices.
    "api_discover": REFUSED,
    "api_gateway_channel_scan": REFUSED,
    "api_status": _status,
    # Channels and networks.
    "api_device_rf_config_post": REFUSED,
    "api_gateway_resolve": _gateway_question,
    "api_gateway_rf_config_set": REFUSED,
    "api_gateway_rf_config_set_for": REFUSED,
    "api_network_clear_master_persist": REFUSED,
    "api_network_create": REFUSED,
    "api_network_delete": REFUSED,
    "api_network_migrate": REFUSED,
    "api_network_update": _network,
    "api_groups_migrate_network": REFUSED,
    "api_onboarding_repair": _assistant,
    # Group numbers.
    "api_devices_update_meta": _device_data,
    "api_groups_delete": REFUSED,
    "api_groups_force": REFUSED,
    "api_groups_resort": REFUSED,
    # Another configuration, with other groups and networks.
    "api_reload": REFUSED,
    "api_state_backup_restore": REFUSED,
    "api_state_clear": REFUSED,
    # Uses the WiFi of the host and restarts devices.
    "api_fw_start": REFUSED,
    "api_presets_download": REFUSED,
    # Bringing a gateway back, over USB.
    "api_gateway_cancel_reconnect": ALLOWED,
    "api_gateway_query_state": ALLOWED,
    "api_gateway_rediscover": ALLOWED,
    "api_gateway_retry": ALLOWED,
    "api_gateways_query_state": ALLOWED,
    # Stays in the host.
    "api_fw_upload": ALLOWED,
    "api_groups_create": ALLOWED,
    "api_groups_lap_positions": ALLOWED,
    "api_groups_rename": ALLOWED,
    "api_host_settings_post": ALLOWED,
    "api_presets_select": ALLOWED,
    "api_presets_upload": ALLOWED,
    "api_rl_presets_create": ALLOWED,
    "api_rl_presets_delete": ALLOWED,
    "api_rl_presets_duplicate": ALLOWED,
    "api_rl_presets_update": ALLOWED,
    "api_save": ALLOWED,
    "api_scenes_create": ALLOWED,
    "api_scenes_delete": ALLOWED,
    "api_scenes_duplicate": ALLOWED,
    "api_scenes_estimate_draft": ALLOWED,
    "api_scenes_update": ALLOWED,
    "api_specials_config_import": ALLOWED,
    "api_state_backup_create": ALLOWED,
    "api_state_backup_delete": ALLOWED,
    "api_task_cancel": ALLOWED,
}


def has_to_wait(function: str, body) -> bool:
    """Whether a race that is running keeps this request out."""
    rule = RULES.get(function, ALLOWED)
    return bool(rule(body if isinstance(body, Mapping) else {}) if callable(rule) else rule)


def register_race_rules(bp, race_active: Callable[[], bool]) -> None:
    @bp.before_request
    def refuse_during_a_race():
        if request.method in ("GET", "HEAD", "OPTIONS") or not race_active():
            return None
        function = str(request.endpoint or "").rpartition(".")[2]
        if not has_to_wait(function, request.get_json(silent=True)):
            return None
        return jsonify({"ok": False, "race": True, "error": RACE_IS_RUNNING}), 409
