"""A search that puts the devices it finds into a group.

A group is in one network: its messages go out on the gateway of that network
only. So devices of another network must not be put into it.
"""

import unittest

from racelink.domain import RL_DeviceGroup
from racelink.domain.group_numbers import GROUP_NUMBER_MAX
from racelink.transport.gateway_serial import SendOutcome
from tests import test_search_results as search_tests
from tests.test_group_restore import GW_A, GW_B, NODE_1, NODE_2, NODE_3, wait_for
from tests.test_stable_group_numbers import StatusRadio

COLOUR = {"mode": 3, "brightness": 90}


class TwoNetworks(search_tests.SearchTests):
    def setUp(self):
        super().setUp()
        self.told = []
        self.host._notify = self.told.append

    def attach_both(self, in_a, in_b):
        self.a = StatusRadio(GW_A, in_a, network_id="net-a")
        self.b = StatusRadio(GW_B, in_b, network_id="net-b")
        for radio in (self.a, self.b):
            self.host._attach_transport(radio)

    def groups(self):
        """``{mac: group}`` in the host, and that every node agrees."""
        in_host = {d.addr: d.groupId for d in self.host.device_repository.list()}
        self.assertEqual(in_host, {**self.a.nodes, **self.b.nodes})
        return in_host

    def network_of(self, number):
        return self.host.group_repository.list()[number].network_id

    def names(self):
        return [g.name for g in self.host.group_repository.list()]


class ApiTests(TwoNetworks):
    def test_a_group_takes_only_devices_of_its_network(self):
        self.known("AABBCC000009", 5, net="net-b")
        self.host.reconcile_group_network(5)
        self.attach_both({NODE_1: 0}, {NODE_2: 0, "AABBCC000009": 5})
        result = self.search(targetGroupId=5)
        self.assertEqual(self.groups(), {"AABBCC000009": 5, NODE_1: 0, NODE_2: 5})
        self.assertEqual({n["addr"]: n["left_out"] for n in result["nodes"]}, {NODE_1: True, NODE_2: False})
        self.assertEqual(result["summary"], "2 devices answered, 1 is in another network than the group")

    def test_a_known_device_that_is_left_out_gets_its_own_group_back(self):
        self.known("AABBCC000009", 5, net="net-b")
        self.host.reconcile_group_network(5)
        self.known(NODE_1, 3)
        self.attach_both({NODE_1: 0}, {"AABBCC000009": 5})
        self.search(targetGroupId=5)
        self.assertTrue(wait_for(lambda: self.a.nodes[NODE_1] == 3), self.a.sent)
        self.assertEqual(self.groups()[NODE_1], 3)

    def test_an_empty_group_and_devices_of_one_network(self):
        self.attach_both({}, {NODE_1: 0, NODE_2: 0})
        self.search(targetGroupId=8)
        self.assertEqual((self.groups(), self.network_of(8)), ({NODE_1: 8, NODE_2: 8}, "net-b"))

    def test_an_empty_group_and_devices_of_several_networks(self):
        """Which network it should be cannot be known, so none."""
        self.attach_both({NODE_1: 0}, {NODE_2: 0})
        result = self.search(targetGroupId=8)
        self.assertEqual((self.groups(), self.network_of(8)), ({NODE_1: 0, NODE_2: 0}, None))
        self.assertTrue(all(n["left_out"] for n in result["nodes"]))
        self.assertEqual(result["summary"], "2 devices answered from several networks, the group can only be in one")

    def test_a_new_group_for_every_network(self):
        self.attach_both({NODE_1: 0}, {NODE_2: 0, NODE_3: 0})
        result = self.search(newGroupName="Gate")
        self.assertEqual(self.groups(), {NODE_1: 12, NODE_2: 13, NODE_3: 13})
        self.assertEqual(self.names()[12:], ["Gate", "Gate (B)"])
        self.assertEqual((self.network_of(12), self.network_of(13)), ("net-a", "net-b"))
        self.assertEqual((result["createdGroupId"], result["createdGroupIds"]), (12, [12, 13]))
        self.host.control_service.send_control(targetGroup=13, params=COLOUR)

    def test_without_a_target_nothing_is_left_out(self):
        self.attach_both({NODE_1: 0}, {NODE_2: 0})
        self.assertEqual({n["left_out"] for n in self.search()["nodes"]}, {False})

    def test_a_gateway_that_belongs_to_no_network_yet(self):
        """Just swapped in. The host has no way to its devices before the
        gateway is assigned, so it could not tell them the number."""
        self.known("AABBCC000009", 5, net="net-b")
        self.host.reconcile_group_network(5)
        radio = StatusRadio("AA11BB22CC09", {NODE_1: 0})
        self.host._attach_transport(radio)
        self.assertIsNone(radio.network_id)
        self.assertTrue(self.search(targetGroupId=5)["nodes"][0]["left_out"])
        self.assertEqual((radio.nodes, self.host.getDeviceFromAddress(NODE_1).groupId), ({NODE_1: 0}, 0))


class PanelTests(TwoNetworks):
    """``searchIntoGroup``, the button in the RaceLink panel of RotorHazard."""

    def test_into_a_group(self):
        self.known("AABBCC000009", 5, net="net-b").name = "Old"
        self.host.reconcile_group_network(5)
        self.attach_both({NODE_1: 0}, {NODE_2: 0, "AABBCC000009": 5})
        self.host.searchIntoGroup(5)
        self.assertEqual(self.groups(), {"AABBCC000009": 5, NODE_1: 0, NODE_2: 5})
        text, = self.told
        name = self.host.getDeviceFromAddress(NODE_1).name
        self.assertEqual(text, "Search finished, 2 devices found. 1 is now in group 'Group 5'. "
                               f"Not in it, because it is in another network: {name} (network A).")
        self.reload()
        self.assertEqual(self.host.getDeviceFromAddress(NODE_2).groupId, 5)

    def test_into_new_groups(self):
        self.attach_both({NODE_1: 0}, {NODE_2: 0})
        self.host.searchIntoGroup(None, "Gate")
        self.assertEqual(self.groups(), {NODE_1: 12, NODE_2: 13})
        self.assertEqual(self.names()[12:], ["Gate (A)", "Gate (B)"])
        self.assertEqual(self.told, [
            "Search finished, 2 devices found. 1 is now in the new group 'Gate (A)'. "
            "1 is now in the new group 'Gate (B)'."])

    def test_into_a_new_group_of_one_network(self):
        self.attach_both({NODE_1: 0}, {})
        self.host.searchIntoGroup(None, "Gate")
        self.assertEqual(self.names()[12:], ["Gate"])

    def test_the_group_is_there_before_a_device_is_told_its_number(self):
        self.attach_both({NODE_1: 0}, {})
        lengths = []
        send = self.a.send_set_group
        self.a.send_set_group = lambda *a, **kw: (lengths.append(len(self.names())), send(*a, **kw))[1]
        self.host.searchIntoGroup(None, "Gate")
        self.assertEqual(lengths, [13])

    def test_nothing_found_creates_nothing(self):
        self.attach_both({}, {})
        self.host.searchIntoGroup(None, "Gate")
        self.assertEqual((len(self.names()), self.told), (12, ["Search finished, no device found."]))

    def test_a_device_that_does_not_confirm(self):
        self.attach_both({NODE_1: 0}, {})
        self.a.send_set_group = lambda *_a, **_kw: SendOutcome.success()
        self.host.searchIntoGroup(4)
        device = self.host.getDeviceFromAddress(NODE_1)
        self.assertEqual(self.told, [
            f"Search finished, 1 device found. Not confirmed by {device.name}, it is told again when it answers next."])
        self.assertEqual((device.groupId, device.group_pending), (4, True))

    def test_no_number_left(self):
        while len(self.names()) <= GROUP_NUMBER_MAX:
            self.host.group_repository.append(RL_DeviceGroup("x"))
        self.attach_both({NODE_1: 0}, {})
        self.host.searchIntoGroup(None, "Gate")
        self.assertEqual(self.a.questions(), [])
        self.assertIn("no free group number", self.told[0])

    def test_a_number_for_only_one_of_two_networks(self):
        while len(self.names()) < GROUP_NUMBER_MAX:
            self.host.group_repository.append(RL_DeviceGroup("x"))
        self.attach_both({NODE_1: 0}, {NODE_2: 0})
        self.host.searchIntoGroup(None, "Gate")
        self.assertEqual(self.groups(), {NODE_1: GROUP_NUMBER_MAX, NODE_2: 0})
        self.assertIn("no free group number", self.told[0])

    def test_a_group_that_is_gone(self):
        self.ok("/api/groups/delete", id=5)
        self.finished()
        self.attach_both({NODE_1: 0}, {})
        self.host.searchIntoGroup(5)
        self.assertEqual(self.a.questions(), [])
        self.assertIn("does not exist", self.told[0])

    def test_not_while_something_else_is_running(self):
        import threading
        self.attach_both({NODE_1: 0}, {})
        done = threading.Event()
        self.tasks.start("status", done.wait)
        try:
            self.host.searchIntoGroup(4)
        finally:
            done.set()
        self.finished()
        self.assertEqual(self.a.questions(), [])
        self.assertIn("busy", self.told[0])


if __name__ == "__main__":
    unittest.main()
