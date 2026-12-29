"""What has to wait while a race is running.

From the staging of a race until it is stopped the radio belongs to the race:
scenes, presets, colours, fades and the start blocks. Those are messages without
an answer. What asks many devices for an answer keeps the radio busy for
seconds, and a device that is answering does not hear the next message. What
changes a channel cuts devices off.
"""

from __future__ import annotations

RACE_IS_RUNNING = "A race is running. This is possible again when it has been stopped."

#: End by themselves when a race is staged.
TASKS_THAT_GIVE_WAY = frozenset({"discover", "status", "channel_scan"})

#: For one device and over in a few seconds. Also possible during a race.
SHORT_TASKS = frozenset({"special_config", "forget_master"})

#: Cannot be stopped halfway without leaving devices behind that nobody
#: reaches any more. The operator is told when a race is staged meanwhile.
TASKS_THAT_GO_ON = {
    "bulk_set_group": "assigning devices to a group",
    "clear_master_persist": "changing a setting on the devices of a network",
    "force_groups": "sending the group numbers",
    "fwupdate": "a firmware update",
    "migrate_groups_to_network": "moving groups to another network",
    "onboarding_case_b": "moving devices to another channel",
    "onboarding_case_c": "changing the channel of a gateway",
    "presets_download": "downloading WLED presets",
    "rf_migration": "changing the channel of a network",
    "transfer_groups": "sending the group numbers",
}
