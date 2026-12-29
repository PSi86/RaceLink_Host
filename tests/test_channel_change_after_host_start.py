"""A channel change asks who is there, instead of trusting what the host believes.

After its start the host knows of no node whether it is switched on: one that
has kept its group does not announce itself. These tests run a real
``RaceLink_Host`` with a simulated radio whose nodes behave like the firmware:
they hear only their own channel, and after a restart they accept nothing but a
search and a group.
"""

from __future__ import annotations

import types
import unittest
from unittest import mock

from racelink.integrations.standalone._sim import RF_CONFIG_MAIN
from racelink.services import rf_migration_service
from racelink.transport import LP
from racelink.transport.gateway_events import EV_RF_CHANGED, RF_CHANGE_OK

from .test_group_restore import GW_A, NODE_1, NODE_2, NODE_3, HostWithRadio, Radio, wait_for

OLD = dict(RF_CONFIG_MAIN)
NEW = dict(OLD, freq_hz=868_200_000)
STRANGER = "90706900009F"


class ChannelRadio(Radio):
    """``channel`` and ``bound`` map a MAC to the frequency the node is on and
    to whether it has learned its gateway. ``deaf_to_all``: how many answers of
    a node to a search get lost."""

    def __init__(self, ident, nodes, *, restarted=(), channels=None):
        super().__init__(ident, nodes)
        self.bound = {mac: mac not in restarted for mac in nodes}
        self.channel = {mac: OLD["freq_hz"] for mac in nodes} | dict(channels or {})
        self.lost = {}
        self.told = []

    def _in_range(self, mac):
        return self.channel[mac] == self._rf_config["freq_hz"]

    def send_get_devices(self, recv3=b"\xFF\xFF\xFF", group_id=0, flags=0):
        everyone = self.nodes
        lost = {m for m, n in self.lost.items() if n > 0}
        self.lost = {m: n - 1 for m, n in self.lost.items()}
        self.nodes = {m: g for m, g in everyone.items() if self._in_range(m) and m not in lost}
        try:
            return super().send_get_devices(recv3, group_id, flags)
        finally:
            self.nodes = everyone

    def _node(self, recv3):
        return next((m for m in self.nodes if bytes.fromhex(m)[-3:] == bytes(recv3) and self._in_range(m)), None)

    def send_set_group(self, recv3, group_id):
        mac = self._node(recv3)
        if mac is None:
            self.sent.append(("set_group", None, group_id))
            return self._ok()
        self.bound[mac] = True
        return super().send_set_group(recv3, group_id)

    def send_get_status(self, recv3=b"\xFF\xFF\xFF", group_id=255, flags=0):
        self.sent.append(("status", group_id))
        for mac, group in self.nodes.items():
            asked = bytes(recv3) in (b"\xFF\xFF\xFF", bytes.fromhex(mac)[-3:])
            if asked and self._in_range(mac) and self.bound[mac] and group_id in (group, 255):
                self._later({
                    "opc": LP.OPC_STATUS, "reply": "STATUS_REPLY", "sender3": bytes.fromhex(mac)[-3:],
                    "flags": 1, "configByte": 0, "presetId": 0, "brightness": 128, "vbat_mV": 7400,
                    "node_rssi": -40, "node_snr": 9, "host_rssi": -40, "host_snr": 9,
                })
        return self._ok()

    def send_rf_config(self, recv3, rf_config):
        mac = self._node(recv3)
        if mac and self.bound[mac]:
            self.told.append(mac)
            self._later({
                "opc": LP.OPC_ACK, "reply": "ACK", "ack_of": LP.OPC_RF_CONFIG, "ack_status": 0,
                "sender3": bytes(recv3),
            })
            # It restarts: no group, no gateway, and on the new channel.
            self.channel[mac] = rf_config["freq_hz"]
            self.nodes[mac], self.bound[mac] = 0, False
        return self._ok()

    def send_set_rf_config(self, rf_config, *, persist=True):
        self._rf_config = dict(rf_config)
        self._emit({"type": EV_RF_CHANGED, "rf_config": dict(rf_config), "reason": RF_CHANGE_OK, "reason_name": "ok"})
        return True

    def on(self, rf_config):
        return {m for m, f in self.channel.items() if f == rf_config["freq_hz"]}


class ChannelChange(HostWithRadio):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(rf_migration_service, "_REBOOT_WAIT_S", 0)
        patch.start()
        self.addCleanup(patch.stop)

    def host_after_its_start(self, radio, *, restore=True):
        """The host has just started; the nodes were on all the time."""
        for mac, group in ((NODE_1, 1), (NODE_2, 2), (NODE_3, 0)):
            self.known(mac, group)
        service = self.host.group_restore_service
        with mock.patch.object(service, "start", wraps=service.start if restore else None):
            self.start_host(radio)
        self.assertTrue(service.join())

    def change(self, **more):
        result = self.host.rf_migration_service.migrate_network_to("net-a", NEW, **more)
        self.host.gateway_service._join_auto_restore_workers()
        return result

    def online(self):
        return {d.addr for d in self.host.device_repository.list() if d.link_online}


class WhoIsThereTests(ChannelChange):
    def test_all_nodes_move_with_the_gateway(self):
        """The case of the review: 0 of 5 nodes were told, and the result was ok."""
        radio = ChannelRadio(GW_A, {NODE_1: 1, NODE_2: 2, NODE_3: 0})
        self.host_after_its_start(radio, restore=False)
        self.assertEqual(self.online(), set())
        result = self.change()
        self.assertEqual(radio.on(NEW), {NODE_1, NODE_2, NODE_3})
        self.assertTrue(result["ok"])
        self.assertEqual(result["missing"], [])
        self.assertEqual(radio.nodes, {NODE_1: 1, NODE_2: 2, NODE_3: 0})
        self.assertEqual(self.online(), {NODE_1, NODE_2, NODE_3})

    def test_restarted_nodes_get_their_group_first(self):
        """Without it they ignore the new settings, also one that is in no group."""
        radio = ChannelRadio(GW_A, {NODE_1: 0, NODE_2: 2, NODE_3: 0}, restarted=(NODE_1, NODE_3))
        self.host_after_its_start(radio, restore=False)
        self.change()
        self.assertEqual(radio.on(NEW), {NODE_1, NODE_2, NODE_3})

    def test_an_answer_that_gets_lost(self):
        radio = ChannelRadio(GW_A, {NODE_1: 1, NODE_2: 2, NODE_3: 0})
        self.host_after_its_start(radio, restore=False)
        radio.lost = {NODE_2: 1}
        self.assertEqual(self.change()["missing"], [])
        self.assertEqual(radio.on(NEW), {NODE_1, NODE_2, NODE_3})

    def test_nothing_changes_while_a_node_is_missing(self):
        radio = ChannelRadio(GW_A, {NODE_1: 1, NODE_2: 2, NODE_3: 0}, channels={NODE_2: 0})
        self.host_after_its_start(radio)
        result = self.change(stop_if_missing=True)
        self.assertEqual((result["ok"], result["stage"], result["missing"]), (False, "missing", [NODE_2]))
        self.assertEqual(radio.told, [])
        self.assertEqual(radio._rf_config, OLD)
        self.assertEqual(self.net_a.rf_config, OLD)

        radio.channel[NODE_2] = OLD["freq_hz"]
        self.assertTrue(self.change(stop_if_missing=True)["ok"])
        self.assertEqual(radio.on(NEW), {NODE_1, NODE_2, NODE_3})

    def test_the_others_change_when_the_operator_says_so(self):
        radio = ChannelRadio(GW_A, {NODE_1: 1, NODE_2: 2, NODE_3: 0}, channels={NODE_2: 0})
        self.host_after_its_start(radio)
        result = self.change()
        self.assertEqual(radio.on(NEW), {NODE_1, NODE_3})
        self.assertEqual(result["summary"]["skipped_offline"], [NODE_2])
        self.assertEqual(self.online(), {NODE_1, NODE_3})

    def test_a_node_that_waits_on_the_new_channel(self):
        """The stored value is right there. It must not count as missing."""
        radio = ChannelRadio(GW_A, {NODE_1: 1, NODE_2: 2, NODE_3: 0}, channels={NODE_2: NEW["freq_hz"]})
        self.host_after_its_start(radio)
        self.host.getDeviceFromAddress(NODE_2).last_known_rf_config = dict(NEW)
        result = self.change(stop_if_missing=True)
        self.assertEqual(result["summary"]["skipped_already_target"], [NODE_2])
        self.assertTrue(result["ok"])
        self.assertEqual(self.online(), {NODE_1, NODE_2, NODE_3})

    def test_a_node_that_was_not_in_the_list_is_not_moved(self):
        """It may belong to somebody else and answers the search by accident."""
        radio = ChannelRadio(GW_A, {NODE_1: 1, NODE_2: 2, NODE_3: 0, STRANGER: 0}, restarted=(STRANGER,))
        self.host_after_its_start(radio, restore=False)
        self.change()
        self.assertNotIn(STRANGER, radio.told)
        self.assertEqual(radio.on(OLD), {STRANGER})
        self.assertNotIn(("set_group", STRANGER, 0), radio.sent)

    def test_the_group_of_another_host_is_left_alone(self):
        radio = ChannelRadio(GW_A, {NODE_1: 1, NODE_2: 2, NODE_3: 77})
        self.host_after_its_start(radio, restore=False)
        self.change()
        self.assertIn(NODE_3, radio.told)
        self.assertEqual([g for m, g in radio.set_groups() if m == NODE_3], [])


class AfterTheHostStartTests(ChannelChange):
    def test_the_host_knows_who_is_switched_on(self):
        radio = ChannelRadio(GW_A, {NODE_1: 1, NODE_2: 0, NODE_3: 0}, restarted=(NODE_2,), channels={NODE_3: 0})
        told = []
        self.host.group_restore_service.attach_broadcast(lambda *a: told.append(a))
        self.host_after_its_start(radio)
        self.assertEqual(self.online(), {NODE_1, NODE_2})
        self.assertIs(self.host.getDeviceFromAddress(NODE_3).link_online, False)
        self.assertEqual(told, [("refresh", {"what": ["devices"]})])

    def test_asks_again_when_an_answer_was_lost(self):
        radio = ChannelRadio(GW_A, {NODE_1: 1, NODE_2: 2, NODE_3: 0})
        real, calls = radio.send_get_status, []

        def lose_the_first(*args, **kw):
            calls.append(kw)
            everyone = dict(radio.nodes)
            if len(calls) == 1:
                radio.nodes.pop(NODE_2)
            try:
                return real(*args, **kw)
            finally:
                radio.nodes = everyone

        radio.send_get_status = lose_the_first
        self.host_after_its_start(radio)
        self.assertEqual(self.online(), {NODE_1, NODE_2, NODE_3})

    def test_after_loading_a_snapshot(self):
        radio = ChannelRadio(GW_A, {NODE_1: 1, NODE_2: 2, NODE_3: 0})
        self.host_after_its_start(radio)
        service = self.host.config_backup_service
        with mock.patch.object(self.host, "load_from_db", side_effect=self._load_again), \
                mock.patch.object(self.host, "save_to_db"):
            service._swap_state("{}", why="test")
        self.assertTrue(wait_for(lambda: self.online() == {NODE_1, NODE_2, NODE_3}))

    def test_an_empty_configuration_asks_nobody(self):
        """The nodes would come back into the list at once."""
        radio = ChannelRadio(GW_A, {NODE_1: 0, NODE_2: 2, NODE_3: 0})
        self.host_after_its_start(radio)
        radio.sent.clear()
        with mock.patch.object(self.host, "load_from_db", side_effect=lambda: self.host.device_repository.replace_all([])), \
                mock.patch.object(self.host, "save_to_db"):
            self.host.config_backup_service._swap_state("{}", why="test")
        self.assertTrue(self.host.group_restore_service.join())
        self.assertEqual(radio.sent, [])

    def _load_again(self):
        self.host.device_repository.replace_all([])
        for mac, group in ((NODE_1, 1), (NODE_2, 2), (NODE_3, 0)):
            self.known(mac, group)


class RequestTests(unittest.TestCase):
    def test_every_network_is_asked(self):
        from racelink.services.group_restore_service import GroupRestoreService
        transports = [types.SimpleNamespace(ident_mac=m) for m in ("A", "B")]
        service = GroupRestoreService(types.SimpleNamespace(transports=transports), None, None, None)
        with mock.patch.object(service, "request") as request:
            service.request_all()
        self.assertEqual([c.args[0] for c in request.call_args_list], transports)


if __name__ == "__main__":
    unittest.main()
