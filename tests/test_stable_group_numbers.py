"""A group keeps its number until the operator gives it another one.

Runs the real routes on a real ``RaceLink_Host`` with a simulated radio, so
each test can look at both sides: what the host shows, and which number the
node itself goes by.
"""

import json
import os
import tempfile
import threading
import types
import unittest
from unittest import mock

from racelink.domain import RL_DeviceGroup
from racelink.services.scene_runner_service import SceneRunnerService
from racelink.services.scenes_service import SceneService
from racelink.state.persistence import dump_state
from racelink.transport import LP
from tests.test_group_restore import GW_A, NODE_1, NODE_2, NODE_3, HostWithRadio, Radio, wait_for
from tests.test_web_api_routes import _FakeBlueprint, _import_api_module


class StatusRadio(Radio):
    """Nodes that also answer status queries, for all groups or for their own."""

    def send_get_status(self, recv3=b"\xFF\xFF\xFF", group_id=255, flags=0):
        self.sent.append(("status", group_id))
        for mac, group in self.nodes.items():
            if group_id in (group, 255) and bytes(recv3) in (b"\xFF\xFF\xFF", bytes.fromhex(mac)[-3:]):
                self._later({
                    "opc": LP.OPC_STATUS, "reply": "STATUS_REPLY", "sender3": bytes.fromhex(mac)[-3:],
                    "flags": 1, "configByte": 0, "presetId": 0, "brightness": 128, "vbat_mV": 7400,
                    "node_rssi": -40, "node_snr": 9, "host_rssi": -40, "host_snr": 9,
                })
        return super().send_get_status()

    def out_of_reach(self, mac):
        return self.nodes.pop(mac)


class _Sse:
    def __init__(self):
        self.master = types.SimpleNamespace(snapshot=lambda: {}, set=lambda **_kw: None)

    def broadcast(self, *_a):
        pass

    def ensure_transport_hooked(self, _host):
        pass


def _step(*groups):
    return {"kind": "rl_preset", "target": {"kind": "groups", "value": list(groups)},
            "params": {"presetId": 1}}


class StableGroupNumbers(HostWithRadio):
    def setUp(self):
        super().setUp()
        self.api = _import_api_module()
        self.api.jsonify = lambda payload: payload
        import racelink.web.tasks as tasks_module
        patch = mock.patch.object(tasks_module, "jsonify", lambda payload: payload)
        patch.start()
        self.addCleanup(patch.stop)

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.scenes = SceneService(storage_path=os.path.join(tmp.name, "scenes.json"))
        self.scenes.create(label="show", actions=[_step(3), _step(5, 7)])

        self.host.group_repository.list()[0] = RL_DeviceGroup("All WLED Nodes", static_group=1)
        self.stored = {}
        self.host._option_set = self.stored.__setitem__
        self.host._option = lambda key, default=None: self.stored.get(key, default)

        self.tasks = tasks_module.TaskManager(
            broadcaster=lambda *_a: None, master_state=types.SimpleNamespace(set=lambda **_kw: None),
        )
        self.host.attach_task_manager(self.tasks)
        state = self.host.state_repository
        ctx = types.SimpleNamespace(
            rl_instance=self.host, rl_lock=state.lock,
            services={"scenes": self.scenes, "host_wifi": None, "ota": None, "presets": mock.Mock()},
            RL_DeviceGroup=RL_DeviceGroup, logger=None, log=lambda _msg: None,
            sse=_Sse(), tasks=self.tasks,
            device_repo=state.devices, group_repo=state.groups,
            devices=state.devices.list, groups=state.groups.list,
        )
        self.bp = _FakeBlueprint()
        self.api.register_api_routes(self.bp, ctx)

    # ---- helpers ---------------------------------------------------------

    def post(self, path, **body):
        """``(status, payload)``"""
        self.api.request.get_json = lambda silent=True: body
        answer = self.bp.routes[(path, ("POST",))]()
        return (answer[1], answer[0]) if isinstance(answer, tuple) else (200, answer)

    def ok(self, path, **body):
        status, payload = self.post(path, **body)
        self.assertEqual(status, 200, payload)
        return payload

    def refused(self, path, status, **body):
        before = self.numbers(), self.steps(), [d.groupId for d in self.host.device_repository.list()]
        got, payload = self.post(path, **body)
        self.assertEqual(got, status, payload)
        self.assertFalse(payload["ok"])
        after = self.numbers(), self.steps(), [d.groupId for d in self.host.device_repository.list()]
        self.assertEqual(after, before)
        return payload

    def listing(self):
        return self.bp.routes[("/api/groups", ("GET",))]()

    def numbers(self):
        """``{number: name}`` as the page sees it."""
        return {g["id"]: g["name"] for g in self.listing()["groups"] if g["id"]}

    def steps(self):
        return [a["target"]["value"] for a in self.scenes.get("show")["actions"]]

    def finished(self):
        self.assertTrue(wait_for(lambda: not self.tasks.is_running()))
        return self.tasks.snapshot()

    def attach(self, nodes):
        radio = StatusRadio(GW_A, nodes)
        self.host._attach_transport(radio)
        return radio

    def device(self, mac, group, online=True):
        dev = self.known(mac, group)
        dev.link_online = online
        return dev

    def layout(self, *delete):
        """The present numbers without ``delete``, for ``order``."""
        numbers = self.numbers()
        return [n if n in numbers and n not in delete else None for n in range(self.listing()["slots"])]

    def reload(self):
        """Restart the host with what it has saved."""
        for repo in (self.host.device_repository, self.host.group_repository):
            repo.replace_all([])
        self.host.load_from_db()


class DeleteTests(StableGroupNumbers):
    def test_the_other_groups_keep_their_number(self):
        in_deleted, behind = self.device(NODE_1, 5), self.device(NODE_2, 7)
        radio = self.attach({NODE_1: 5, NODE_2: 7})
        before = self.numbers()
        payload = self.ok("/api/groups/delete", id=5)
        self.finished()
        del before[5]
        self.assertEqual(self.numbers(), before)
        self.assertEqual((in_deleted.groupId, behind.groupId), (0, 7))
        self.assertEqual(radio.set_groups(), [(NODE_1, 0)])
        self.assertEqual(self.steps(), [[3], [0, 7]])
        self.assertEqual((payload["mapping"], payload["deleted"], payload["devices_changed"]), ({"5": 0}, [5], 1))

    def test_nobody_to_tell_starts_no_task(self):
        self.assertIsNone(self.ok("/api/groups/delete", id=5)["task"])
        self.assertTrue(self.host.group_change_gate.enter_scene())

    def test_a_new_group_does_not_take_the_number(self):
        for number in (5, 11):
            self.ok("/api/groups/delete", id=number)
        self.assertEqual(self.ok("/api/groups/create", name="New")["id"], 12)
        self.assertEqual(self.numbers()[12], "New")

    def test_a_deleted_group_cannot_be_used(self):
        dev = self.device(NODE_1, 3)
        self.ok("/api/groups/delete", id=5)
        self.refused("/api/groups/delete", 400, id=5)
        self.refused("/api/groups/rename", 400, id=5, name="x")
        self.refused("/api/groups/lap-positions", 400, positions={"5": 10})
        self.refused("/api/devices/update-meta", 400, macs=[NODE_1], groupId=5)
        self.refused("/api/discover", 400, targetGroupId=5)
        self.assertEqual(dev.groupId, 3)

    def test_static_group_stays(self):
        self.refused("/api/groups/delete", 400, id=0)

    def test_gaps_are_still_there_after_a_restart(self):
        self.ok("/api/groups/delete", id=5)
        before = self.numbers()
        self.reload()
        self.assertEqual(self.numbers(), before)
        self.assertNotIn(5, before)
        self.assertEqual(self.host.group_repository.list()[5].name, "(deleted)")

    def test_no_number_beyond_254(self):
        groups = self.host.group_repository.list()
        groups.extend(RL_DeviceGroup(f"Group {i}") for i in range(len(groups), 254))
        self.assertEqual(self.ok("/api/groups/create", name="last")["id"], 254)
        self.assertIn("254", self.refused("/api/groups/create", 400, name="one more")["error"])

    def test_reserved_names(self):
        for name in ("Unconfigured", " all wled nodes", "ALL WLED DEVICES"):
            self.refused("/api/groups/create", 400, name=name)
            self.refused("/api/groups/rename", 400, id=3, name=name)
            self.refused("/api/discover", 400, newGroupName=name)


class LayoutTests(StableGroupNumbers):
    def test_several_changes_with_one_message_per_node(self):
        """Delete 3 and 5, close the gaps, put the last group first."""
        self.device(NODE_1, 5), self.device(NODE_2, 7), self.device(NODE_3, 1)
        radio = self.attach({NODE_1: 5, NODE_2: 7, NODE_3: 1})
        payload = self.ok(
            "/api/groups/resort", order=[None, 11, 1, 2, 4, 6, 7, 8, 9, 10], delete=[3, 5],
            revision=self.listing()["revision"],
        )
        self.assertEqual(self.finished()["result"]["changed"], 3)
        self.assertEqual(list(self.numbers().items())[:3], [(1, "Group 11"), (2, "Group 1"), (3, "Group 2")])
        self.assertEqual(len(self.numbers()), 9)
        self.assertEqual(radio.nodes, {NODE_1: 0, NODE_2: 6, NODE_3: 2})
        self.assertEqual(len(radio.set_groups()), 3)
        self.assertEqual(self.steps(), [[0], [0, 6]])
        self.assertEqual((payload["devices_changed"], payload["scenes_changed"]), (3, 1))

    def test_an_order_without_gaps_keeps_working(self):
        """What a page or script sends that does not know gaps."""
        self.ok("/api/groups/resort", order=[0, 2, 1, *range(3, 12)], carry_scene_references=False)
        self.assertEqual(self.numbers()[1], "Group 2")
        self.assertEqual(self.steps(), [[3], [5, 7]])

    def test_the_position_on_the_lap_moves_along(self):
        self.ok("/api/groups/lap-positions", positions={"7": 40})
        self.ok("/api/groups/resort", order=self.layout(3)[:3] + self.layout(3)[4:], delete=[3])
        self.assertEqual({g["id"]: g["lap_pct"] for g in self.listing()["groups"] if g["lap_pct"]}, {6: 40.0})

    def test_refused_orders_change_nothing(self):
        full = list(range(12))
        bad = {
            "missing: 1": {"order": full[:1] + full[2:]},
            "appears twice": {"order": [*full, 3]},
            "unknown group 40": {"order": [*full, 40]},
            "to be deleted and kept": {"order": full, "delete": [3]},
            "unknown group 41": {"order": full, "delete": [41]},
            "static group": {"order": full, "delete": [0]},
            "must keep number 0": {"order": [1, 0, *full[2:]]},
            "254 is the last": {"order": [*full, *[None] * 250]},
            "must be integers": {"order": [0, "1", *full[2:]]},
            "entries must be integers": {"order": [0, True, *full[2:]]},
            "must be lists": {"order": "1"},
            "delete must be lists": {"order": full, "delete": 3},
        }
        for why, body in bad.items():
            with self.subTest(why):
                self.assertIn(why, self.refused("/api/groups/resort", 400, **body)["error"])
        self.ok("/api/groups/resort", order=full)

    def test_a_page_with_an_old_list_is_refused(self):
        old = self.listing()["revision"]
        self.ok("/api/groups/delete", id=9)
        for path, body in (("resort", {"order": self.layout()}), ("delete", {"id": 3})):
            payload = self.refused(f"/api/groups/{path}", 409, revision=old, **body)
            self.assertEqual(payload["detail"]["code"], "stale_revision")
        self.ok("/api/groups/delete", id=3, revision=self.listing()["revision"])

    def test_scenes_that_cannot_be_saved_stop_the_change(self):
        with mock.patch.object(self.scenes, "remap_group_ids", side_effect=OSError("disk full")):
            self.assertIn("disk full", self.refused("/api/groups/delete", 500, id=5)["error"])
        self.ok("/api/groups/delete", id=5)


class SceneAndChangeTests(StableGroupNumbers):
    """A scene must not run while some nodes still have their old number."""

    def setUp(self):
        super().setUp()
        self.runner = SceneRunnerService(
            controller=self.host, scenes_service=self.scenes, control_service=mock.Mock(),
            sync_service=mock.Mock(),
        )

    def test_no_scene_while_the_nodes_are_told(self):
        self.device(NODE_1, 5)
        radio = self.attach({NODE_1: 5})
        during = []
        real = radio.send_set_group

        def send_set_group(*args):
            during.append(self.runner.run("show"))
            return real(*args)

        radio.send_set_group = send_set_group
        self.ok("/api/groups/delete", id=5)
        self.finished()
        self.assertEqual([(r.ok, bool(r.error)) for r in during], [(False, True)])
        self.assertIsNone(self.runner.run("show").error)

    def test_no_change_while_a_scene_runs(self):
        started, go_on = threading.Event(), threading.Event()
        self.addCleanup(go_on.set)

        def slow(*_a, **_kw):
            started.set()
            go_on.wait(3)
            return mock.Mock(ok=True)

        with mock.patch.object(self.runner, "_run", side_effect=slow):
            scene = threading.Thread(target=self.runner.run, args=("show",))
            scene.start()
            self.assertTrue(started.wait(3))
            self.refused("/api/groups/delete", 409, id=5)
            go_on.set()
            scene.join(3)
        self.ok("/api/groups/delete", id=5)

    def test_a_draft_with_old_numbers_is_refused_once(self):
        """Another browser has given the groups new numbers in the meantime."""
        draft = {"label": "show", "actions": [_step(5)], "group_names": {"5": "Group 5", "0": "Unconfigured"}}
        put = self.bp.routes[("/api/scenes/<key>", ("PUT",))]

        def save():
            self.api.request.get_json = lambda silent=True: draft
            answer = put("show")
            return answer[1] if isinstance(answer, tuple) else 200

        self.assertEqual(save(), 200)
        self.ok("/api/groups/resort", order=[n for n in range(12) if n != 3], delete=[3])
        self.assertEqual(self.steps(), [[4]])
        self.assertEqual(save(), 409)
        self.assertEqual(self.steps(), [[4]])
        self.refused("/api/scenes", 409, **draft)
        draft["group_names"] = {"5": "Group 6"}
        self.assertEqual(save(), 200)
        self.ok("/api/groups/delete", id=5)
        self.assertEqual(save(), 409)

    def test_no_change_while_a_task_runs(self):
        go_on = threading.Event()
        self.addCleanup(go_on.set)
        self.tasks.start("discover", lambda: go_on.wait(3))
        self.assertTrue(self.refused("/api/groups/delete", 409, id=5)["busy"])


class MissedChangeTests(StableGroupNumbers):
    """Nodes that were off or out of reach when their number changed."""

    def test_a_node_out_of_reach_is_marked_and_told_when_it_answers(self):
        dev = self.device(NODE_1, 7)
        radio = self.attach({NODE_1: 7})
        own = radio.out_of_reach(NODE_1)
        self.ok("/api/groups/resort", order=self.layout(3)[:3] + self.layout(3)[4:], delete=[3])
        self.assertEqual(self.finished()["result"]["timed_out"], 1)
        self.assertEqual((dev.groupId, dev.group_pending), (6, True))

        radio.nodes[NODE_1] = own
        self.host.getStatus(groupFilter=255)
        self.assertTrue(wait_for(lambda: radio.nodes[NODE_1] == 6 and not dev.group_pending), radio.sent)

    def test_a_switched_off_node_is_not_waited_for(self):
        dev = self.device(NODE_1, 5, online=False)
        radio = self.attach({NODE_1: 5})
        payload = self.ok("/api/groups/delete", id=5)
        self.assertEqual((payload["devices_offline"], payload["task"]), (1, None))
        self.assertEqual((dev.groupId, dev.group_pending, radio.set_groups()), (0, True, []))

    def test_the_page_and_a_restart_know_about_it(self):
        self.device(NODE_1, 5, online=False)
        self.ok("/api/groups/delete", id=5)
        self.reload()
        dev = self.host.getDeviceFromAddress(NODE_1)
        self.assertTrue(dev.group_pending)
        row = self.bp.routes[("/api/devices", ("GET",))]()["devices"][0]
        self.assertTrue(row["group_pending"])

    def _found_with_the_number_of_a_deleted_group(self, order):
        dev = self.device(NODE_1, 5, online=False)
        radio = self.attach({NODE_1: 5})
        self.ok("/api/groups/resort", order=order, delete=[5])
        self.host.getDevices(groupFilter=255)
        self.assertTrue(wait_for(lambda: radio.nodes[NODE_1] == 0), radio.sent)
        self.assertEqual(dev.groupId, 0)
        self.assertTrue(wait_for(lambda: not dev.group_pending))

    def test_its_old_number_is_not_taken_over_from_the_node(self):
        self._found_with_the_number_of_a_deleted_group(self.layout(5))

    def test_nor_when_another_group_has_that_number_now(self):
        """The search used to put the node into that group."""
        self._found_with_the_number_of_a_deleted_group([n for n in range(12) if n != 5])

    def test_a_number_without_a_group_is_not_taken_over(self):
        self.ok("/api/groups/delete", id=5)
        self.attach({NODE_1: 5, NODE_2: 40, NODE_3: 7})
        self.host.getDevices(groupFilter=255)
        groups = {d.addr: d.groupId for d in self.host.device_repository.list()}
        self.assertEqual(groups, {NODE_1: 0, NODE_2: 0, NODE_3: 7})

    def test_a_node_with_another_number_is_corrected(self):
        dev = self.device(NODE_1, 5)
        radio = self.attach({NODE_1: 9})
        radio.announce(NODE_1)
        self.assertTrue(wait_for(lambda: radio.nodes[NODE_1] == 5), radio.sent)
        self.assertTrue(wait_for(lambda: not dev.group_pending))

    def test_nodes_in_their_group_get_no_message(self):
        self.device(NODE_1, 5)
        radio = self.attach({NODE_1: 5})
        radio.announce(NODE_1)
        self.host.getStatus(groupFilter=255)
        self.assertFalse(wait_for(radio.set_groups, 0.1))

    def test_a_number_confirmed_too_late_does_not_count(self):
        """Moved again while the answer to the first message was under way."""
        dev = self.device(NODE_1, 5)
        radio = self.attach({NODE_1: 5})
        real = radio.send_set_group

        def send_set_group(recv3, group_id):
            dev.move_to_group(8)
            return real(recv3, group_id)

        radio.send_set_group = send_set_group
        dev.move_to_group(7)
        dev.foreign_group = 40
        self.host.setNodeGroupId(dev)
        self.assertEqual((dev.groupId, dev.group_pending, dev.foreign_group), (8, True, None))

    def test_another_configuration(self):
        """Loading a backup: the nodes still have the numbers of before."""
        self.device(NODE_1, 5), self.device(NODE_2, 6)
        state = json.loads(dump_state(
            self.host.device_repository.list(), self.host.group_repository.list(),
            self.host.network_repository.list(),
        ))
        for dev in state["devices"]:
            if dev["addr"] == NODE_1:
                dev["groupId"] = 9
        self.stored["rl_state_v1"] = json.dumps(state)
        self.host.load_from_db()
        got = {d.addr: (d.groupId, d.group_pending) for d in self.host.device_repository.list()}
        self.assertEqual(got, {NODE_1: (9, True), NODE_2: (6, False)})


if __name__ == "__main__":
    unittest.main()
