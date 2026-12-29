"""The search for devices: who answers, what it changes, and what it reports.

As in ``test_stable_group_numbers``: the real routes on a real host with a
simulated radio, so each test looks at the host and at the node.
"""

import unittest

from racelink.domain import RL_DeviceGroup
from racelink.transport.gateway_serial import SendOutcome
from tests.test_group_restore import GW_B, NODE_1, NODE_2, NODE_3, wait_for
from tests.test_stable_group_numbers import StableGroupNumbers, StatusRadio


class SearchTests(StableGroupNumbers):
    def search(self, **body):
        self.ok("/api/discover", **body)
        return self.finished()["result"]

    def nodes(self, **body):
        """``{mac: (reported, group, outcome)}``"""
        return {
            n["addr"]: (n["reported"], n["group"], n["outcome"])
            for n in self.search(**body)["nodes"]
        }

    def row(self, mac):
        rows = self.bp.routes[("/api/devices", ("GET",))]()["devices"]
        return next(r for r in rows if r["addr"] == mac)

    def both(self, radio, mac):
        """The group in the host, and the number in the node."""
        return self.host.getDeviceFromAddress(mac).groupId, radio.nodes[mac]


class WhoAnswersTests(SearchTests):
    def test_all_groups_asks_every_node_with_the_same_message(self):
        self.device(NODE_1, 5)
        for everyone in ("all", 255):
            radio = self.attach({NODE_1: 5, NODE_2: 0, NODE_3: 40})
            result = self.search(discoveryGroup=everyone)
            self.assertEqual(set(radio.questions()), {("devices", 255)})
            self.assertEqual(
                (result["found"], result["discoveryGroup"], result["summary"]), (3, "all", "3 devices answered"),
            )
            self.host._transports.remove(radio)

    def test_a_group_or_none(self):
        # Kept, because the host knows a gateway by its id(), which a new
        # object may have again after this one is gone.
        radios = []
        for asked, sent in ((None, 0), (0, 0), (7, 7), ("x", 0), (256, 0), (-1, 0)):
            radio = self.attach({NODE_1: 0, NODE_2: 7})
            radios.append(radio)
            body = {} if asked is None else {"discoveryGroup": asked}
            result = self.search(**body)
            self.assertEqual(set(radio.questions()), {("devices", sent)}, asked)
            self.assertEqual([n["addr"] for n in result["nodes"]], [NODE_2 if sent else NODE_1])
            self.host._transports.remove(radio)


    def test_a_lost_answer_does_not_hide_a_node(self):
        radio = self.attach({NODE_1: 0, NODE_2: 0, NODE_3: 0})
        radio.lose_answers = 1
        result = self.search()
        self.assertEqual((result["found"], len(result["nodes"])), (3, 3))
        # The second round has brought one more, the third none.
        self.assertEqual(len(radio.questions()), 3)

    def test_every_round_counts(self):
        """A node heard in the first round only is a result like any other."""
        radio = self.attach({NODE_1: 0, NODE_2: 0})
        answer = radio.send_get_devices

        def heard_once(*args, **kwargs):
            outcome = answer(*args, **kwargs)
            radio.nodes.pop(NODE_1, None)
            return outcome

        radio.send_get_devices = heard_once
        result = self.search()
        self.assertEqual(len(radio.questions()), 2)
        self.assertEqual((result["found"], len(result["nodes"])), (2, 2))

    def test_it_stops_when_nobody_new_answers(self):
        radio = self.attach({NODE_1: 0, NODE_2: 7})
        self.search()
        self.assertEqual(len(radio.questions()), 2)
        radio.sent.clear()
        self.search(discoveryGroup=9)
        self.assertEqual(len(radio.questions()), 1)

    def test_a_restarted_node_gets_its_group_after_the_last_round(self):
        self.device(NODE_1, 5)
        radio = self.attach({NODE_1: 0, NODE_2: 0})
        self.search()
        self.assertEqual([m[0] for m in radio.sent], ["devices", "devices", "set_group"])


class NothingIsMovedTests(SearchTests):
    def test_what_is_as_it_should_be_stays(self):
        self.device(NODE_1, 5)
        self.device(NODE_2, 0)
        radio = self.attach({NODE_1: 5, NODE_2: 7, NODE_3: 0})
        self.assertEqual(self.nodes(discoveryGroup="all", targetGroupId=0), {
            NODE_1: (5, 5, "unchanged"), NODE_2: (7, 7, "joined"), NODE_3: (0, 0, "joined"),
        })
        self.assertEqual(radio.nodes, {NODE_1: 5, NODE_2: 7, NODE_3: 0})
        self.assertEqual(radio.set_groups(), [])

    def test_a_restarted_node_has_its_group_back_when_the_result_is_there(self):
        self.device(NODE_1, 5)
        radio = self.attach({NODE_1: 0})
        self.assertEqual(self.nodes(), {NODE_1: (0, 5, "set")})
        self.assertEqual(self.both(radio, NODE_1), (5, 5))

    def test_what_the_node_has_not_confirmed_is_not_reported_as_done(self):
        self.device(NODE_1, 5)
        radio = self.attach({NODE_1: 0})
        radio.lose_set_group = 99
        self.assertEqual(self.nodes(), {NODE_1: (0, 5, "not_confirmed")})
        self.assertTrue(self.row(NODE_1)["group_pending"])
        radio.lose_set_group = 0
        self.host.gateway_service._auto_reassign_cooldown_s = 0
        self.host.getStatus(groupFilter=255)
        self.assertTrue(wait_for(lambda: radio.nodes[NODE_1] == 5), radio.sent)

    def test_a_group_that_was_sent_just_before_and_is_gone_again(self):
        """Restarted again within the pause between two attempts."""
        self.device(NODE_1, 5)
        radio = self.attach({NODE_1: 0})
        self.search()
        radio.nodes[NODE_1] = 0
        told = len(radio.set_groups())
        self.assertEqual(self.nodes(), {NODE_1: (0, 5, "not_sent")})
        self.assertEqual(len(radio.set_groups()), told)
        self.assertTrue(self.row(NODE_1)["group_pending"])

    def test_with_a_target_the_result_says_what_was_sent(self):
        self.device(NODE_1, 5)
        radio = self.attach({NODE_1: 5, NODE_2: 0})
        self.assertEqual(self.nodes(discoveryGroup="all", targetGroupId=8), {
            NODE_1: (5, 8, "set"), NODE_2: (0, 8, "set"),
        })
        self.assertEqual(radio.nodes, {NODE_1: 8, NODE_2: 8})

    def test_new_devices_are_saved(self):
        self.attach({NODE_1: 7})
        result = self.search(discoveryGroup=7)["nodes"][0]
        self.assertEqual((result["known"], result["group_before"], result["network_id"]), (False, None, "net-a"))
        self.reload()
        self.assertEqual(self.row(NODE_1)["groupId"], 7)


class NumberWithoutAGroupTests(SearchTests):
    """The node was set up by another host, or this host has lost its groups."""

    def found(self, number=40):
        radio = self.attach({NODE_1: number})
        self.assertEqual(
            self.nodes(discoveryGroup="all"), {NODE_1: (number, 0, "no_such_group")},
        )
        return radio, self.host.getDeviceFromAddress(NODE_1)

    def test_it_is_left_alone_and_shown(self):
        radio, dev = self.found()
        self.assertEqual((radio.nodes[NODE_1], radio.set_groups()), (40, []))
        self.assertEqual((self.row(NODE_1)["foreign_group"], dev.group_pending), (40, False))
        self.reload()
        self.assertEqual(self.row(NODE_1)["foreign_group"], 40)
        self.assertEqual(self.host.getDeviceFromAddress(NODE_1).group_pending, False)

    def test_it_can_still_be_addressed(self):
        """A node ignores a message with another number, also one for it alone."""
        radio, dev = self.found()
        self.assertEqual(self.host.getStatus(targetDevice=dev), 1)
        self.assertTrue(dev.link_online)
        sent = []
        radio.send_control = lambda **kw: sent.append(kw["group_id"])
        radio.send_offset = lambda **kw: sent.append(kw["group_id"])
        self.host.control_service.send_control(targetDevice=dev, params={"brightness": 1})
        self.host.control_service.send_offset(targetDevice=dev, mode="none")
        radio.send_preset = lambda **kw: sent.append(kw["group_id"])
        self.host.control_service.send_device_preset(dev, preset_id=1)
        self.host.getDevices(targetDevice=dev)
        self.assertEqual((sent, radio.sent[-1]), ([40, 40, 40], ("devices", 40)))

    def test_unconfigured_is_a_real_target(self):
        radio, dev = self.found()
        self.ok("/api/devices/update-meta", macs=[NODE_1], groupId=0)
        self.assertEqual(self.finished()["result"]["changed"], 1)
        self.assertEqual(self.both(radio, NODE_1), (0, 0))
        self.assertEqual((dev.foreign_group, dev.group_pending), (None, False))

    def test_out_of_reach_it_is_told_later(self):
        radio, dev = self.found()
        own = radio.out_of_reach(NODE_1)
        self.ok("/api/devices/update-meta", macs=[NODE_1], groupId=0)
        self.assertEqual(self.finished()["result"]["timed_out"], 1)
        self.assertEqual((dev.foreign_group, dev.group_pending), (40, True))
        radio.nodes[NODE_1] = own
        self.host.getStatus(groupFilter=255)
        self.assertTrue(wait_for(lambda: radio.nodes[NODE_1] == 0 and not dev.group_pending), radio.sent)
        self.assertIsNone(dev.foreign_group)

    def test_after_a_restart_it_has_no_number(self):
        radio, dev = self.found()
        radio.nodes[NODE_1] = 0
        radio.announce(NODE_1)
        self.assertIsNone(dev.foreign_group)
        self.assertEqual(self.host.getStatus(targetDevice=dev), 1)

    def test_restarted_before_it_was_told_its_group(self):
        radio, dev = self.found()
        radio.lose_set_group = 99
        self.ok("/api/devices/update-meta", macs=[NODE_1], groupId=5)
        self.finished()
        self.assertEqual((dev.groupId, dev.number_in_node), (5, 40))
        radio.nodes[NODE_1] = 0
        radio.announce(NODE_1)
        self.assertEqual((dev.number_in_node, dev.group_pending), (5, True))

    def test_one_number_at_a_time(self):
        """The node is told 0 in the background and put in the new group at once.

        The first message is lost. Its repetition must not come after the new
        number, or the node ends up without a group and the host does not know.
        """
        radio, dev = self.found(12)
        real, under_way = radio.send_set_group, []

        def first_one_is_lost(recv3, group_id):
            under_way.append(group_id)
            if len(under_way) == 1:
                return SendOutcome.success()
            return real(recv3, group_id)

        radio.send_set_group = first_one_is_lost
        gid = self.ok("/api/groups/create", name="New")["id"]
        self.assertTrue(wait_for(lambda: under_way))
        self.ok("/api/devices/update-meta", macs=[NODE_1], groupId=gid)
        self.finished()
        self.assertEqual((under_way, self.both(radio, NODE_1)), ([0, 0, 12], (12, 12)))

    def test_a_new_group_with_that_number_does_not_get_the_node(self):
        radio, dev = self.found(12)
        self.assertEqual(self.ok("/api/groups/create", name="New")["id"], 12)
        self.assertTrue(wait_for(lambda: radio.nodes[NODE_1] == 0 and not dev.group_pending), radio.sent)
        self.assertEqual(dev.groupId, 0)

    def test_a_new_group_with_that_number_while_the_node_is_away(self):
        radio, dev = self.found(12)
        dev.link_online = False
        self.ok("/api/groups/create", name="New")
        self.assertEqual((dev.group_pending, radio.set_groups()), (True, []))
        self.assertEqual(self.nodes(discoveryGroup="all"), {NODE_1: (12, 0, "set")})
        self.assertEqual(self.both(radio, NODE_1), (0, 0))

    def test_it_can_be_put_in_a_new_group_with_that_number(self):
        radio, dev = self.found(12)
        gid = self.ok("/api/groups/create", name="New")["id"]
        self.ok("/api/devices/update-meta", macs=[NODE_1], groupId=gid)
        self.assertEqual(self.finished()["result"]["changed"], 1)
        self.assertEqual(self.both(radio, NODE_1), (12, 12))
        self.assertEqual((dev.group_pending, dev.foreign_group), (False, None))

    def test_moving_a_group_to_that_number(self):
        self.ok("/api/groups/delete", id=5)
        radio, dev = self.found(5)
        order = [n for n in range(12) if n != 5]
        self.ok("/api/groups/resort", order=order)
        self.assertEqual(self.finished()["result"]["changed"], 1)
        self.assertEqual(self.both(radio, NODE_1), (0, 0))

    def test_a_backup_does_not_know_better_what_the_node_has(self):
        self.device(NODE_2, 0)
        self.host.save_to_db({})
        saved = dict(self.stored)
        radio = self.attach({NODE_1: 40, NODE_2: 41})
        self.search(discoveryGroup="all")
        self.stored.update(saved)
        self.host.load_from_db()
        dev = self.host.getDeviceFromAddress(NODE_2)
        self.assertEqual((dev.number_in_node, dev.group_pending), (41, False))
        self.assertEqual(self.host.getStatus(targetDevice=dev), 1)

        self.host.save_to_db({})
        radio.nodes[NODE_2] = 0
        radio.announce(NODE_2)
        self.host.load_from_db()
        dev = self.host.getDeviceFromAddress(NODE_2)
        self.assertEqual((dev.number_in_node, dev.group_pending), (0, False))

    def test_a_backup_does_not_make_up_for_a_missing_answer(self):
        self.device(NODE_1, 5)
        self.host.save_to_db({})
        self.host.getDeviceFromAddress(NODE_1).group_pending = True
        self.host.load_from_db()
        self.assertTrue(self.host.getDeviceFromAddress(NODE_1).group_pending)

    def test_loading_a_configuration_with_that_group(self):
        _radio, dev = self.found(12)
        self.host.group_repository.append(RL_DeviceGroup("From the backup"))
        self.host.save_to_db({})
        self.reload()
        self.assertTrue(self.host.getDeviceFromAddress(NODE_1).group_pending)


class NumberOfAnotherGroupTests(SearchTests):
    """The number is in use here, but the node cannot be in that group."""

    def test_the_group_belongs_to_another_network(self):
        member = self.known(NODE_2, 5, net="net-b")
        self.host.reconcile_group_network(5)
        radio = self.attach({NODE_1: 5})
        radio.network_id = "net-a"
        self.assertEqual(self.nodes(discoveryGroup="all"), {NODE_1: (5, 0, "set")})
        self.assertEqual(self.both(radio, NODE_1), (0, 0))
        self.assertEqual(member.groupId, 5)
        self.assertEqual(self.host.group_repository.list()[5].network_id, "net-b")

    def test_the_group_is_in_the_same_network(self):
        self.known(NODE_2, 5, net="net-b")
        self.host.reconcile_group_network(5)
        radio = StatusRadio(GW_B, {NODE_1: 5}, network_id="net-b")
        self.host._attach_transport(radio)
        self.assertEqual(self.nodes(discoveryGroup="all"), {NODE_1: (5, 5, "joined")})
        self.assertEqual(radio.set_groups(), [])

    def test_the_group_of_all_nodes_has_no_members(self):
        self.host.group_repository.append(RL_DeviceGroup("All WLED Nodes", static_group=1))
        radio = self.attach({NODE_1: 12})
        self.assertEqual(self.nodes(discoveryGroup="all"), {NODE_1: (12, 0, "set")})
        self.assertEqual(self.both(radio, NODE_1), (0, 0))


class NotConfirmedTests(SearchTests):
    def test_a_node_that_still_has_its_old_number_answers_when_asked_alone(self):
        """It used to be shown as offline: the question carried the new number."""
        dev = self.device(NODE_1, 5)
        radio = self.attach({NODE_1: 5})
        dev.move_to_group(7)
        self.assertEqual(self.host.getStatus(targetDevice=dev), 1)
        self.assertTrue(dev.link_online)
        self.assertTrue(wait_for(lambda: radio.nodes[NODE_1] == 7), radio.sent)


if __name__ == "__main__":
    unittest.main()
