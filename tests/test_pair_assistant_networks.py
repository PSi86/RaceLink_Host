"""Fetching devices from earlier settings, with two gateways.

The gateway of the network does it. The other one, its channel and its devices
have nothing to do with it. Runs a real ``RaceLink_Host`` with simulated nodes
that behave like the firmware, see ``ChannelRadio``.
"""

from __future__ import annotations

import unittest
from unittest import mock

from racelink.domain import RL_Network
from racelink.integrations.standalone._sim import RF_CONFIG_MAIN
from racelink.services import channel_scan_service, onboarding_service
from racelink.transport.gateway_events import EV_RF_CHANGED

from .test_channel_change_after_host_start import STRANGER, ChannelRadio
from .test_group_restore import GW_A, GW_B, NODE_1, NODE_2, NODE_3, HostWithRadio

TRACK = dict(RF_CONFIG_MAIN, freq_hz=867_700_000)
START = dict(RF_CONFIG_MAIN, freq_hz=868_200_000)
RETIRED = dict(RF_CONFIG_MAIN, freq_hz=868_700_000)
FREE = dict(RF_CONFIG_MAIN, freq_hz=869_500_000)


class Gateway(ChannelRadio):
    """Remembers its channels. ``refuse``: settings it does not take for good."""

    def __init__(self, ident, nodes, rf_config, *, restarted=(), channels=None):
        super().__init__(ident, nodes, restarted=restarted,
                         channels={m: rf_config["freq_hz"] for m in nodes} | dict(channels or {}))
        self._rf_config = dict(rf_config)
        self.changes = []
        self.refuse = None

    def send_set_rf_config(self, rf_config, *, persist=True):
        if persist and self.refuse:
            self._emit({"type": EV_RF_CHANGED, "rf_config": self._rf_config, "reason": 2, "reason_name": self.refuse})
            return True
        self.changes.append((rf_config["freq_hz"], persist))
        return super().send_set_rf_config(rf_config, persist=persist)


class TwoGateways(HostWithRadio):
    """Track has NODE_1, Start has NODE_2 and NODE_3."""

    def setUp(self):
        super().setUp()
        for patch in (
            mock.patch.object(onboarding_service, "_REBOOT_WAIT_S", 0),
            mock.patch.object(channel_scan_service, "_SETTLE_S", 0),
            mock.patch.object(channel_scan_service, "MIN_DWELL_S", 0.1),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        # The restart takes longer than this limit, only not in the test.
        self.host.gateway_service._auto_reassign_cooldown_s = 0
        self.track = RL_Network(id="net-a", name="Track", gateway_mac=GW_A, rf_config=dict(TRACK))
        self.start = RL_Network(id="net-b", name="Start", gateway_mac=GW_B, rf_config=dict(START))
        self.host.network_repository.replace_all([self.track, self.start])
        self.known(NODE_1, 1)
        self.known(NODE_2, 2, net="net-b")
        self.known(NODE_3, 3, net="net-b")
        for number, network in ((1, "net-a"), (2, "net-b"), (3, "net-b")):
            self.host.group_repository.list()[number].network_id = network

    def switch_on(self, at_start, *, channels=None, restarted=(), track_restarted=()):
        self.a = Gateway(GW_A, {NODE_1: 1}, TRACK, restarted=track_restarted)
        self.b = Gateway(GW_B, at_start, START, channels={m: c["freq_hz"] for m, c in (channels or {}).items()},
                         restarted=restarted)
        self.start_host(self.a, self.b)
        self.assertTrue(self.host.group_restore_service.join())
        for radio in (self.a, self.b):
            radio.changes.clear()
            radio.sent.clear()

    def fetch(self, old=RETIRED, new=START, network_id="net-b"):
        result = self.host.onboarding_service.case_b_migrate(
            old_rf_config=old, new_rf_config=new, network_id=network_id)
        self.host.gateway_service._join_auto_restore_workers()
        return result

    def online(self):
        return {d.addr for d in self.host.device_repository.list() if d.link_online}

    def assert_track_untouched(self):
        self.assertEqual((self.a.changes, self.a.told, self.track.rf_config), ([], [], TRACK))

    def assert_nothing_happened(self, result, text):
        self.assertFalse(result["ok"])
        self.assertIn(text, result["error"])
        self.assertEqual((self.b.changes, self.b.told, self.start.rf_config), ([], [], START))
        self.assert_track_untouched()


class FetchTests(TwoGateways):
    def test_the_gateway_of_the_network_does_it(self):
        """The node has kept its group: it was on all the time."""
        self.switch_on({NODE_2: 2, NODE_3: 3}, channels={NODE_2: RETIRED})
        result = self.fetch()
        self.assertEqual(self.b.told, [NODE_2])
        self.assertEqual(self.b.on(START), {NODE_2, NODE_3})
        self.assertEqual(self.b.changes, [(868_700_000, False), (868_200_000, True)])
        self.assertTrue(result["ok"], result)
        self.assertEqual((result["stranded"], result["summary"]["requested"]), ([], 2))
        self.assertEqual(self.b.nodes, {NODE_2: 2, NODE_3: 3})
        self.assertEqual(self.online(), {NODE_1, NODE_2, NODE_3})
        self.assert_track_untouched()

    def test_a_node_that_was_restarted(self):
        self.switch_on({NODE_2: 0, NODE_3: 3}, channels={NODE_2: RETIRED}, restarted=(NODE_2,))
        self.assertTrue(self.fetch()["ok"])
        self.assertEqual(self.b.nodes[NODE_2], 2)

    def test_a_node_that_is_nowhere(self):
        self.switch_on({NODE_2: 2, NODE_3: 3}, channels={NODE_2: FREE})
        result = self.fetch()
        self.assertFalse(result["ok"])
        self.assertEqual(result["stranded"], [NODE_2])
        self.assertEqual(self.online(), {NODE_1, NODE_3})

    def test_a_node_the_host_does_not_know_is_left_alone(self):
        self.switch_on({NODE_2: 2, NODE_3: 3, STRANGER: 0}, channels={NODE_2: RETIRED, STRANGER: RETIRED},
                       restarted=(STRANGER,))
        result = self.fetch()
        self.assertEqual((self.b.told, result["unknown"]), ([NODE_2], [STRANGER]))
        self.assertTrue(result["ok"])
        self.assertNotIn(STRANGER, self.online())

    def test_a_network_without_devices_takes_what_it_finds(self):
        self.host.device_repository.replace_all(
            [d for d in self.host.device_repository.list() if d.network_id == "net-a"])
        self.switch_on({STRANGER: 0}, channels={STRANGER: RETIRED}, restarted=(STRANGER,))
        self.assertTrue(self.fetch()["ok"])
        self.assertEqual(self.b.on(START), {STRANGER})
        self.assertIn(STRANGER, self.online())

    def test_the_gateway_must_be_named(self):
        self.switch_on({NODE_2: 2, NODE_3: 3})
        self.assert_nothing_happened(self.fetch(network_id=None), "several gateways")

    def test_a_network_without_a_gateway(self):
        self.switch_on({NODE_2: 2, NODE_3: 3})
        self.host.network_repository.append(RL_Network(id="net-c", name="Pit", gateway_mac="AA11BB22CC09"))
        self.assert_nothing_happened(self.fetch(network_id="net-c"), "'Pit' has no gateway")

    def test_devices_that_would_stay_behind(self):
        """Taken over from the picker, a new channel would move the gateway only."""
        self.switch_on({NODE_2: 2, NODE_3: 3}, channels={NODE_2: RETIRED})
        self.assert_nothing_happened(self.fetch(new=FREE), "1 device(s) are on the gateway's present channel")

    def test_the_channel_of_another_network(self):
        self.switch_on({NODE_2: 2, NODE_3: 3})
        self.assert_nothing_happened(self.fetch(new=TRACK), 'used by network "Track"')
        self.assert_nothing_happened(self.fetch(old=TRACK), 'those of network "Track"')

    def test_from_the_present_channel_to_a_new_one(self):
        self.switch_on({NODE_2: 2, NODE_3: 3})
        result = self.fetch(old=START, new=FREE)
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.b.on(FREE), {NODE_2, NODE_3})
        self.assertEqual(self.start.rf_config["freq_hz"], FREE["freq_hz"])
        self.assertEqual(self.host.gateway_bind_service.get(GW_B).state.value, "bound")

    def test_the_gateway_does_not_take_the_new_settings(self):
        self.switch_on({NODE_2: 2, NODE_3: 3}, channels={NODE_2: RETIRED})
        self.b.refuse = "rejected_range"
        result = self.fetch()
        self.assertIn("rejected_range", result["error"])
        self.assertEqual(self.b._rf_config["freq_hz"], START["freq_hz"])
        self.assertEqual(self.host.gateway_service._off_channel, set())


class GatewayFollowsTests(TwoGateways):
    def follow(self, rf_config, network_id="net-b"):
        result = self.host.onboarding_service.case_c_align_gateway(device_rf_config=rf_config, network_id=network_id)
        self.host.gateway_service._join_auto_restore_workers()
        return result

    def test_the_network_has_the_settings_of_its_gateway(self):
        self.switch_on({NODE_2: 2, NODE_3: 3}, channels={NODE_2: FREE, NODE_3: FREE})
        result = self.follow(FREE)
        self.assertEqual((result["ok"], result["stranded"], result["summary"]["discovered"]), (True, [], 2))
        self.assertEqual(self.start.rf_config["freq_hz"], FREE["freq_hz"])
        self.assertEqual(self.host.gateway_bind_service.get(GW_B).state.value, "bound")
        self.assertEqual(self.online(), {NODE_1, NODE_2, NODE_3})
        self.assert_track_untouched()

    def test_not_when_devices_would_stay_behind(self):
        self.switch_on({NODE_2: 2, NODE_3: 3}, channels={NODE_2: FREE})
        self.assert_nothing_happened(self.follow(FREE), "1 device(s)")

    def test_the_gateway_must_be_named(self):
        self.switch_on({NODE_2: 2, NODE_3: 3})
        self.assert_nothing_happened(self.follow(FREE, network_id=None), "several gateways")


class ScanTests(TwoGateways):
    def test_a_scan_does_not_move_devices_of_another_network(self):
        """NODE_1 has just been switched on and answers every gateway."""
        self.switch_on({NODE_2: 2, NODE_3: 3})
        self.b.nodes[NODE_1], self.b.bound[NODE_1], self.b.channel[NODE_1] = 0, False, TRACK["freq_hz"]
        result = self.host.channel_scan_service.scan_region(GW_B, "EU868", channel_ids=[1], identify_dwell_s=0.1)
        self.assertEqual([d["mac"] for d in result["all_known"]], [NODE_1], result)
        dev = self.host.getDeviceFromAddress(NODE_1)
        self.assertEqual((dev.network_id, dev.groupId), ("net-a", 1))

    def test_a_device_that_was_carried_over_is_followed(self):
        """On the gateway's own channel the answer does say where it is."""
        self.switch_on({NODE_2: 2, NODE_3: 3})
        self.b.nodes[NODE_1], self.b.bound[NODE_1], self.b.channel[NODE_1] = 0, False, START["freq_hz"]
        self.host.discovery_service.discover_devices(group_filter=255, transport=self.b)
        self.assertEqual(self.host.getDeviceFromAddress(NODE_1).network_id, "net-b")


if __name__ == "__main__":
    unittest.main()
