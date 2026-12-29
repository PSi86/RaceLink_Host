"""Known nodes get their group back, whenever they were switched on.

A node starts without a group and announces itself twice within a few seconds.
The host answers an announcement with the stored group. These tests cover the
nodes whose announcement nobody heard, on a real ``RaceLink_Host`` with a
simulated radio.
"""

import threading
import time
import unittest
from unittest import mock

from racelink.controller import RaceLink_Host
from racelink.domain import RL_Device, RL_DeviceGroup, RL_Network
from racelink.integrations.standalone._sim import RF_CONFIG_CHICANE, RF_CONFIG_MAIN, FakeRfTransport
from racelink.services import rf_timing
from racelink.transport import LP
from racelink.transport.gateway_serial import SendOutcome

GW_A, GW_B = "AA11BB22CC01", "AA11BB22CC02"
NODE_1, NODE_2, NODE_3 = "90706900001A", "90706900002B", "90706900003C"


class Radio(FakeRfTransport):
    """A gateway with nodes in range. ``nodes`` maps MAC to the group the node
    itself believes to be in."""

    def __init__(self, ident, nodes, rf_config=RF_CONFIG_MAIN, kind="rf", network_id=None):
        super().__init__(ident, rf_config)
        self.ident_mac = ident
        self.kind = kind
        self.network_id = network_id
        self.nodes = dict(nodes)
        self.sent = []
        self.lose_answers = 0
        self.lose_set_group = 0
        self.on_question = None

    def _later(self, ev):
        threading.Timer(0.01, self._emit, [ev]).start()

    def announce(self, mac):
        self._emit(self._identify(mac))

    def _identify(self, mac):
        return {
            "opc": LP.OPC_DEVICES, "reply": "IDENTIFY_REPLY", "caps": 4, "version": 2,
            "mac6": bytes.fromhex(mac), "sender3": bytes.fromhex(mac)[-3:],
            "groupId": self.nodes[mac], "host_rssi": -40, "host_snr": 9,
        }

    def send_get_devices(self, recv3=b"\xFF\xFF\xFF", group_id=0, flags=0):
        self.sent.append(("devices", group_id))
        if self.on_question:
            self.on_question()
        for mac, group in self.nodes.items():
            if group_id not in (group, 255):
                continue
            if self.lose_answers:
                self.lose_answers -= 1
                continue
            self._later(self._identify(mac))
        return SendOutcome.success()

    def send_set_group(self, recv3, group_id):
        mac = next((m for m in self.nodes if bytes.fromhex(m)[-3:] == bytes(recv3)), None)
        self.sent.append(("set_group", mac, group_id))
        if self.lose_set_group:
            self.lose_set_group -= 1
        elif mac:
            self.nodes[mac] = group_id
            self._later({
                "opc": LP.OPC_ACK, "reply": "ACK", "ack_of": LP.OPC_SET_GROUP,
                "ack_status": 0, "sender3": bytes(recv3),
            })
        return SendOutcome.success()

    def questions(self):
        return [m for m in self.sent if m[0] == "devices"]

    def set_groups(self):
        return [m[1:] for m in self.sent if m[0] == "set_group"]


class _Db:
    def option(self, key, default=None):
        return default

    def option_set(self, key, value):
        pass


class _HostApi:
    def __init__(self):
        self.db = _Db()

    def fire_event(self, *_a, **_kw):
        pass

    def log(self, *_a, **_kw):
        pass


class _Tasks:
    def __init__(self, running=None):
        self.name = running

    def is_running(self):
        return self.name is not None

    def snapshot(self):
        return {"state": "running", "name": self.name} if self.name else None


def wait_for(predicate, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.005)
    return False


class HostWithRadio(unittest.TestCase):
    """A real host with two networks, twelve groups and short radio times."""

    def setUp(self):
        for name, value in (
            ("COLLECT_IDLE_TIMEOUT_S", 0.05), ("COLLECT_MAX_CEILING_S", 0.12),
            ("UNICAST_ATTEMPT_TIMEOUT_S", 0.1), ("UNICAST_RETRY_DELAY_S", 0.01),
        ):
            patch = mock.patch.object(rf_timing, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        try:
            from racelink.services import group_restore_service as grs
        except ImportError:
            pass
        else:
            for name, value in (("SETTLE_S", 0.01), ("BUSY_POLL_S", 0.01)):
                patch = mock.patch.object(grs, name, value)
                patch.start()
                self.addCleanup(patch.stop)

        self.host = RaceLink_Host(_HostApi(), "test", "Test")
        self.addCleanup(self.host.shutdown)
        self.net_a = RL_Network(id="net-a", name="A", gateway_mac=GW_A, rf_config=dict(RF_CONFIG_MAIN))
        self.net_b = RL_Network(id="net-b", name="B", gateway_mac=GW_B, rf_config=dict(RF_CONFIG_CHICANE))
        # The repositories are shared by all host instances of a process.
        self.host.device_repository.replace_all([])
        self.addCleanup(self.host.group_repository.replace_all, list(self.host.group_repository.list()))
        self.addCleanup(self.host.device_repository.replace_all, [])
        self.addCleanup(self.host.network_repository.replace_all, list(self.host.network_repository.list()))
        self.host.network_repository.replace_all([self.net_a, self.net_b])
        self.host.group_repository.replace_all(
            [RL_DeviceGroup(name=f"Group {i}", static_group=0, dev_type=0) for i in range(12)]
        )

    def known(self, mac, group, net="net-a"):
        dev = RL_Device(addr=mac, dev_type=4, name=mac, groupId=group, network_id=net)
        self.host.device_repository.append(dev)
        return dev

    def start_host(self, *radios):
        """Start the host with these gateways already connected."""
        def attach(*_a, **_kw):
            for radio in radios:
                self.host._attach_transport(radio)

        with mock.patch.object(self.host, "load_from_db"), \
                mock.patch.object(self.host, "discoverPort", side_effect=attach):
            self.host.onStartup({})


class GroupRestoreTests(HostWithRadio):
    # ---- on their own --------------------------------------------------

    def test_node_switched_on_before_the_host(self):
        self.known(NODE_1, 5)
        radio = Radio(GW_A, {NODE_1: 0})
        self.start_host(radio)
        self.assertTrue(wait_for(lambda: radio.nodes[NODE_1] == 5), radio.sent)

    def test_node_switched_on_before_its_gateway_was_connected(self):
        self.known(NODE_1, 5)
        self.known(NODE_2, 7, net="net-b")
        first, second = Radio(GW_A, {NODE_1: 0}), Radio(GW_B, {NODE_2: 0}, RF_CONFIG_CHICANE)
        self.start_host(first)
        self.host._attach_transport(second)
        self.assertTrue(wait_for(lambda: second.nodes[NODE_2] == 7), second.sent)
        self.assertTrue(wait_for(lambda: first.nodes[NODE_1] == 5), first.sent)

    def test_ethernet_network(self):
        self.host.network_repository.append(RL_Network(id="net-e", name="E", kind="ethernet"))
        self.known(NODE_1, 5, net="net-e")
        radio = Radio("ETH:net-e", {NODE_1: 0}, kind="ethernet", network_id="net-e")
        self.start_host(radio)
        self.assertTrue(wait_for(lambda: radio.nodes[NODE_1] == 5), radio.sent)

    def test_asks_again_when_an_answer_was_lost(self):
        self.known(NODE_1, 5)
        self.known(NODE_2, 6)
        radio = Radio(GW_A, {NODE_1: 0, NODE_2: 0})
        radio.lose_answers = 3
        self.start_host(radio)
        self.assertTrue(
            wait_for(lambda: radio.nodes == {NODE_1: 5, NODE_2: 6}), (radio.nodes, radio.sent),
        )

    def test_stops_asking_when_nobody_needs_a_group(self):
        self.known(NODE_1, 5)
        radio = Radio(GW_A, {NODE_1: 5})
        self.start_host(radio)
        self.assertTrue(self.host.group_restore_service.join())
        self.assertEqual(radio.questions(), [("devices", 0), ("devices", 0)])
        self.assertEqual(radio.set_groups(), [])

    def test_a_node_that_never_takes_its_group_does_not_keep_the_host_asking(self):
        self.known(NODE_1, 5)
        radio = Radio(GW_A, {NODE_1: 0})
        radio.lose_set_group = 10**6
        self.start_host(radio)
        self.assertTrue(self.host.group_restore_service.join())
        self.assertEqual(len(radio.questions()), 3)

    def test_a_silent_network_does_not_delay_the_others(self):
        self.known(NODE_1, 5)
        first, silent = Radio(GW_A, {NODE_1: 0}), Radio(GW_B, {}, RF_CONFIG_CHICANE)
        still_listening = threading.Event()
        self.addCleanup(still_listening.set)
        silent.on_question = lambda: still_listening.wait(5)
        with self.assertLogs("racelink.services.group_restore_service", "INFO") as logs:
            self.start_host(silent, first)
            self.assertTrue(wait_for(lambda: first.nodes[NODE_1] == 5), first.sent)
            still_listening.set()
            self.assertTrue(self.host.group_restore_service.join())
        self.assertEqual(len(logs.output), 1, logs.output)
        self.assertIn(GW_A, logs.output[0])

    def test_unknown_node_is_listed_but_gets_no_group(self):
        radio = Radio(GW_A, {NODE_3: 0})
        self.start_host(radio)
        self.assertTrue(self.host.group_restore_service.join())
        self.assertIsNotNone(self.host.getDeviceFromAddress(NODE_3))
        self.assertEqual(radio.set_groups(), [])

    def test_waits_for_a_running_task(self):
        self.known(NODE_1, 5)
        tasks = _Tasks("fwupdate")
        self.host.attach_task_manager(tasks)
        radio = Radio(GW_A, {NODE_1: 0})
        self.start_host(radio)
        time.sleep(0.1)
        self.assertEqual(radio.questions(), [])
        tasks.name = None
        self.assertTrue(wait_for(lambda: radio.nodes[NODE_1] == 5), radio.sent)

    def test_gateway_on_another_channel_is_not_asked_until_it_is_settled(self):
        self.known(NODE_1, 5)
        radio = Radio(GW_A, {NODE_1: 0}, rf_config=RF_CONFIG_CHICANE)
        self.start_host(radio)
        self.assertTrue(self.host.group_restore_service.join())
        self.assertEqual(radio.questions(), [])
        radio._rf_config = dict(RF_CONFIG_MAIN)
        self.host.gateway_bind_service.re_evaluate(GW_A)
        self.assertTrue(wait_for(lambda: radio.nodes[NODE_1] == 5), radio.sent)

    def test_gateway_that_is_gone_again_is_not_asked(self):
        self.known(NODE_1, 5)
        self.host.attach_task_manager(_Tasks("fwupdate"))
        radio = Radio(GW_A, {NODE_1: 0})
        self.start_host(radio)
        self.host._transports.remove(radio)
        self.assertTrue(self.host.group_restore_service.join())
        self.assertEqual(radio.questions(), [])

    def test_nothing_is_sent_before_the_devices_are_loaded(self):
        radio = Radio(GW_A, {NODE_1: 0})
        self.host._attach_transport(radio)
        self.assertTrue(self.host.group_restore_service.join())
        self.assertEqual(radio.questions(), [])

    # ---- operator search -------------------------------------------------

    def attached(self, nodes):
        radio = Radio(GW_A, nodes)
        self.host._attach_transport(radio)
        self.host.attach_task_manager(_Tasks("discover"))
        return radio

    def test_search_gives_known_nodes_their_group_back(self):
        self.known(NODE_1, 5)
        self.known(NODE_2, 6)
        radio = self.attached({NODE_1: 0, NODE_2: 0})
        self.assertEqual(self.host.getDevices(groupFilter=0), 2)
        self.assertTrue(
            wait_for(lambda: radio.nodes == {NODE_1: 5, NODE_2: 6}), (radio.nodes, radio.sent),
        )

    def test_search_with_a_target_group_sends_only_that_group(self):
        self.known(NODE_1, 5)
        radio = self.attached({NODE_1: 0})
        self.host.getDevices(groupFilter=0, addToGroup=8)
        time.sleep(0.1)
        self.assertEqual(radio.set_groups(), [(NODE_1, 8)])

    def test_search_in_all_groups_counts_a_restored_node_once(self):
        self.known(NODE_1, 5)
        radio = self.attached({NODE_1: 0})
        self.assertEqual(self.host.getDevices(groupFilter=255), 1)
        self.assertTrue(wait_for(lambda: radio.nodes[NODE_1] == 5), radio.sent)

    def test_node_switched_on_during_a_search_is_not_forgotten(self):
        """The search used to drop such an announcement."""
        self.known(NODE_1, 5)
        radio = self.attached({})

        def switch_on():
            radio.nodes[NODE_1] = 0
            radio.announce(NODE_1)

        radio.on_question = lambda: threading.Timer(0.02, switch_on).start()
        with mock.patch.object(rf_timing, "COLLECT_IDLE_TIMEOUT_S", 0.1):
            self.host.getDevices(groupFilter=0)
        self.assertTrue(wait_for(lambda: radio.nodes[NODE_1] == 5), radio.sent)

    def test_overlapping_searches_send_the_group_after_the_last_one(self):
        dev = self.known(NODE_1, 5)
        radio = self.attached({NODE_1: 0})
        gateway = self.host.gateway_service
        first, second = gateway.hold_group_restores(), gateway.hold_group_restores()
        first.__enter__()
        radio.announce(NODE_1)
        second.__enter__()
        first.__exit__(None, None, None)
        time.sleep(0.05)
        self.assertEqual(radio.set_groups(), [])
        second.__exit__(None, None, None)
        self.assertTrue(wait_for(lambda: radio.nodes[NODE_1] == dev.groupId), radio.sent)


if __name__ == "__main__":
    unittest.main()
