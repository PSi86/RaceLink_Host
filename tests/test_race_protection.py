"""A race comes first, and a gateway that is on another channel sends nothing.

The race state is that of a stand-in for the timing system. Search, status and
scan run on a real host with simulated gateways, as in
``test_pair_assistant_networks``; what a gateway lets through is tested on the
real serial transport with a simulated port, as in ``test_synchronous_send``.
"""

from __future__ import annotations

import re
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

try:
    import flask
except ImportError:
    from tests._flask_stub import install_flask

    flask = install_flask()

from racelink.core import NullSource
from racelink.domain import RL_DeviceGroup, race
from racelink.domain.rf_channels import channel_rf_config
from racelink.services import rf_timing
from racelink.transport import LP
from racelink.transport.gateway_events import OFF_CHANNEL_TEXT
from racelink.transport.gateway_serial import SendOutcome
from racelink.web import RaceLinkWebRuntime, race_rules, register_racelink_web
from tests.test_group_restore import GW_B, NODE_1, NODE_2, NODE_3, wait_for
from tests.test_pair_assistant_networks import START, TwoGateways
from tests.test_synchronous_send import _BusyGateway, _new_transport

ROOT = Path(__file__).resolve().parents[1]


class Race:
    """The timing system."""

    def __init__(self):
        self.on = False

    def race_active(self):
        return self.on


class Ui:
    def __init__(self):
        self.notices, self.alerts = [], []

    def message_notify(self, text):
        self.notices.append(text)

    def message_alert(self, text):
        self.alerts.append(text)


class RulesTests(unittest.TestCase):
    def test_every_task_is_known(self):
        source = (ROOT / "racelink" / "web" / "api.py").read_text(encoding="utf-8")
        names = set(re.findall(r"tasks\.start\(\s*\"(\w+)\"", source))
        self.assertGreater(len(names), 10)
        self.assertEqual(names, race.TASKS_THAT_GIVE_WAY | race.SHORT_TASKS | set(race.TASKS_THAT_GO_ON))

    def test_what_depends_on_the_request(self):
        for function, body, refused in (
            ("api_status", {}, True),
            ("api_status", {"groupId": 3}, True),
            ("api_status", {"selection": ["A", "B"]}, True),
            ("api_status", {"selection": ["A"]}, False),
            ("api_devices_update_meta", {"macs": ["A", "B"], "name": "x"}, False),
            ("api_devices_update_meta", {"macs": ["A", "B"], "groupId": 0}, True),
            ("api_devices_update_meta", {"macs": ["A"], "groupId": 4}, False),
            ("api_network_update", {"name": "Track"}, False),
            ("api_network_update", {"name": "Track", "channel_id": 2}, True),
            ("api_gateway_resolve", {"action": "retune_gateway"}, False),
            ("api_gateway_resolve", {"action": "rebind", "params": {"network_id": "n"}}, False),
            ("api_gateway_resolve", {"action": "rebind", "params": {"on_mismatch": "accept_gateway"}}, True),
            ("api_gateway_resolve", {"action": "accept_gateway"}, True),
            ("api_gateway_resolve", {"action": "accept_host"}, True),
            ("api_gateway_resolve", {"action": "create_network"}, True),
            ("api_onboarding_repair", {"case": "A", "params": {"target_macs": ["A"], "run_discover": False}}, False),
            ("api_onboarding_repair", {"case": "A", "params": {"target_macs": ["A"]}}, True),
            ("api_onboarding_repair", {"case": "A", "params": {"run_discover": False}}, True),
            ("api_onboarding_repair", {"case": "B", "params": {"target_macs": ["A"], "run_discover": False}}, True),
            ("api_scenes_run", {}, False),
            ("api_fw_start", {"macs": ["A"]}, True),
            ("api_status", None, True),
        ):
            with self.subTest(function=function, body=body):
                self.assertEqual(race_rules.has_to_wait(function, body), refused)


class WhatStopsTests(TwoGateways):
    def setUp(self):
        super().setUp()
        self.race = Race()
        self.ui = Ui()
        self.host._host_api.event_source = self.race
        self.host._host_api.ui = self.ui
        self.switch_on({NODE_2: 2, NODE_3: 3})

    def long_waits(self):
        """As long as on a real radio."""
        for name, value in (("COLLECT_IDLE_TIMEOUT_S", 5.0), ("COLLECT_MAX_CEILING_S", 8.0)):
            patch = mock.patch.object(rf_timing, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def begins_with(self, *radios):
        for radio in radios:
            radio.on_question = lambda: threading.Timer(0.15, setattr, (self.race, "on", True)).start()

    def timed(self, call):
        start = time.monotonic()
        result = call()
        return result, time.monotonic() - start

    def test_without_a_timing_system_there_is_no_race(self):
        for source in (NullSource(), None, types.SimpleNamespace()):
            self.host._host_api.event_source = source
            self.assertIs(self.host.race_active(), False)

    def test_a_search_ends_and_changes_no_group(self):
        self.long_waits()
        self.begins_with(self.a, self.b)
        result, took = self.timed(lambda: self.host.searchDevices(255, addToGroup=3))
        self.assertLess(took, 1.0)
        self.assertTrue(result["stopped"])
        self.assertEqual(result["responders"], {NODE_1, NODE_2, NODE_3})
        self.assertEqual((result["put_into"], self.a.set_groups(), self.b.set_groups()), ({}, [], []))
        self.assertEqual([self.host.getDeviceFromAddress(m).groupId for m in (NODE_1, NODE_2, NODE_3)], [1, 2, 3])
        self.assertIn("stopped because a race has begun", self.ui.notices[-1])

    def test_devices_that_are_put_into_a_group_when_the_race_begins(self):
        """Those that were not told are marked, so they get the number when they answer next."""
        tell = self.host.setNodeGroupId

        def tell_one(dev, **kwargs):
            self.race.on = True
            return tell(dev, **kwargs)

        with mock.patch.object(self.host, "setNodeGroupId", tell_one):
            self.host.group_repository.list()[6].network_id = "net-b"
            result = self.host.searchDevices(255, addToGroup=6)
        self.assertTrue(result["stopped"])
        told, left = (self.host.getDeviceFromAddress(m) for m in (NODE_2, NODE_3))
        self.assertEqual((told.groupId, left.groupId), (6, 6))
        self.assertEqual((bool(told.group_pending), bool(left.group_pending)), (False, True))
        self.assertIn("Not confirmed by", self.ui.notices[-1])

    def test_a_status_query_does_not_call_the_others_offline(self):
        self.long_waits()
        for mac in (NODE_1, NODE_2, NODE_3):
            self.host.getDeviceFromAddress(mac).link_online = True
        del self.a.nodes[NODE_1], self.b.nodes[NODE_2]
        threading.Timer(0.15, setattr, (self.race, "on", True)).start()
        result, took = self.timed(lambda: self.host.status_service.get_status(stop=self.host.race_active))
        self.assertLess(took, 1.0)
        self.assertTrue(result["stopped"])
        self.assertEqual(self.online(), {NODE_1, NODE_2, NODE_3})

    def test_a_status_query_without_a_race_does(self):
        self.host.getDeviceFromAddress(NODE_1).link_online = True
        del self.a.nodes[NODE_1]
        result = self.host.status_service.get_status(stop=self.host.race_active)
        self.assertFalse(result["stopped"])
        self.assertNotIn(NODE_1, self.online())

    def scan(self, **kwargs):
        return self.host.channel_scan_service.scan_region(
            GW_B, "EU868", channel_ids=[1, 3, 4, 5], identify_dwell_s=5, stop=self.host.race_active, **kwargs)

    def test_a_scan_returns_to_the_channel(self):
        self.long_waits()
        self.begins_with(self.b)
        result, took = self.timed(self.scan)
        self.assertLess(took, 1.0)
        self.assertEqual((result["ok"], result["stopped"]), (True, True))
        self.assertEqual(self.b._rf_config["freq_hz"], START["freq_hz"])
        self.assertFalse(self.b.is_off_channel)
        self.assertEqual(result["channels_scanned"], [1])
        # Nobody has answered, but it was not listened to the end either.
        self.assertEqual(result["channels_result"][0]["error"], "not finished")

    def test_a_scan_during_the_time_the_radio_needs(self):
        with mock.patch("racelink.services.channel_scan_service._SETTLE_S", 5.0):
            threading.Timer(0.15, setattr, (self.race, "on", True)).start()
            result, took = self.timed(self.scan)
        self.assertLess(took, 1.0)
        self.assertEqual((result["stopped"], self.b.questions(), self.b.is_off_channel), (True, [], False))

    def test_the_gateway_is_away_only_on_other_channels(self):
        away = {}
        self.b._rf_config = channel_rf_config("EU868", 2)
        self.b.on_question = lambda: away.setdefault(self.b._rf_config["freq_hz"], self.b.is_off_channel)
        self.host.channel_scan_service.scan_region(GW_B, "EU868", channel_ids=[1, 2, 3], identify_dwell_s=0.1)
        self.assertEqual({freq == START["freq_hz"]: off for freq, off in away.items()}, {True: False, False: True})
        self.assertEqual(len(away), 3)
        self.assertFalse(self.b.is_off_channel)

    def test_a_gateway_that_does_not_confirm_its_return(self):
        set_config, refusals = self.b.send_set_rf_config, []

        def deaf(rf_config, *, persist=True):
            if rf_config["freq_hz"] == START["freq_hz"]:
                refusals.append(persist)
                return False
            return set_config(rf_config, persist=persist)

        self.b.send_set_rf_config = deaf
        result = self.host.channel_scan_service.scan_region(GW_B, "EU868", channel_ids=[1], identify_dwell_s=0.1)
        self.assertFalse(result["ok"])
        self.assertIn("Unplug it", result["error"])
        self.assertEqual(len(refusals), 3)
        self.assertTrue(self.b.is_off_channel)
        # New settings for good are a way back, too.
        self.b.send_set_rf_config = set_config
        self.host.gateway_service.set_gateway_rf_config(START, persist=True, transport=self.b)
        self.assertFalse(self.b.is_off_channel)

    def test_the_assistant_says_so_too(self):
        self.b.refuse = "rejected_range"
        set_config = self.b.send_set_rf_config
        self.b.send_set_rf_config = lambda cfg, *, persist=True: (
            (persist or cfg["freq_hz"] != START["freq_hz"]) and set_config(cfg, persist=persist))
        result = self.fetch()
        self.assertFalse(result["ok"])
        self.assertIn("rejected_range. The gateway has not confirmed", result["error"])
        self.assertTrue(self.b.is_off_channel)

    def test_nobody_asks_by_itself_during_a_race(self):
        self.race.on = True
        self.host.group_restore_service.request(self.b)
        self.assertFalse(self.host.group_restore_service.join(0.3))
        self.assertEqual(self.b.questions(), [])
        self.race.on = False
        self.assertTrue(self.host.group_restore_service.join())
        self.assertTrue(self.b.questions())

    def test_the_question_after_connecting_gives_way_too(self):
        self.long_waits()
        del self.b.nodes[NODE_2]
        self.host.getDeviceFromAddress(NODE_2).link_online = True
        threading.Timer(0.15, setattr, (self.race, "on", True)).start()
        done, took = self.timed(lambda: self.host.status_service.refresh_network(self.b))
        self.assertLess(took, 1.0)
        self.assertFalse(done)
        self.assertIn(NODE_2, self.online())

    def test_devices_are_fetched_from_another_channel(self):
        """The assistant goes there too. A message to the network would be lost meanwhile."""
        away = set()
        self.b.on_question = lambda: away.add((self.b._rf_config["freq_hz"] == START["freq_hz"], self.b.is_off_channel))
        self.assertIn("stranded", self.fetch())
        self.assertEqual(away, {(False, True), (True, False)})

    def test_the_panel_in_rotorhazard(self):
        self.race.on = True
        self.assertIsNone(self.host.searchIntoGroup(2))
        self.assertEqual((self.a.questions(), self.b.questions()), ([], []))
        self.assertEqual(self.ui.notices, [f"No search: {race.RACE_IS_RUNNING}"])

    def test_the_other_button_in_rotorhazard(self):
        """Set all Groups sends every device a message, without the web page and its rules."""
        with mock.patch.object(self.host, "setNodeGroupId") as send:
            self.race.on = True
            self.host.forceGroups({"manual": True})
            send.assert_not_called()
            self.assertEqual(self.ui.notices, [f"Groups not sent: {race.RACE_IS_RUNNING}"])
            self.race.on = False
            self.host.forceGroups({"manual": True})
            self.assertEqual(send.call_count, len(self.host.device_repository.list()))

    def test_the_operator_learns_what_goes_on(self):
        for name, told in (("rf_migration", True), ("fwupdate", True), ("discover", False),
                           ("channel_scan", False), ("special_config", False), (None, False)):
            self.ui.alerts.clear()
            self.host.attach_task_manager(types.SimpleNamespace(
                is_running=lambda name=name: name is not None, snapshot=lambda name=name: {"name": name}))
            self.host.onRaceStage({})
            self.assertEqual(len(self.ui.alerts), int(told), name)
        self.host.attach_task_manager(None)
        self.host.onRaceStage({})


@unittest.skipUnless(hasattr(flask.Flask, "test_client"), "Flask is not installed")
class WebTests(TwoGateways):
    """The real web application, asked over HTTP."""

    def setUp(self):
        super().setUp()
        self.race = self.host._host_api.event_source = Race()
        self.switch_on({NODE_2: 2, NODE_3: 3})
        app = flask.Flask("test")
        register_racelink_web(app, RaceLinkWebRuntime(
            rl_instance=self.host, state_repository=self.host.state_repository, RL_DeviceGroup=RL_DeviceGroup,
            services={name: mock.MagicMock() for name in (
                "host_wifi", "presets", "rl_presets", "scenes", "scene_runner", "ota")},
        ))
        self.rules = [rule for rule in app.url_map.iter_rules() if rule.methods & {"POST", "PUT", "DELETE"}]
        self.client = app.test_client()

    def post(self, path, **body):
        return self.client.post(f"/racelink/api/{path}", json=body)

    def test_every_route_that_changes_something_has_a_rule(self):
        self.assertEqual({rule.endpoint.rpartition(".")[2] for rule in self.rules}, set(race_rules.RULES))

    def test_nothing_that_is_refused_reaches_the_radio(self):
        self.race.on = True
        for rule in self.rules:
            if race_rules.RULES[rule.endpoint.rpartition(".")[2]] is not race_rules.REFUSED:
                continue
            path = re.sub("<[^>]+>", "net-b", rule.rule)
            method = next(iter(rule.methods & {"POST", "PUT", "DELETE"}))
            answer = self.client.open(path, method=method, json={})
            self.assertEqual(answer.status_code, 409, path)
            self.assertEqual(answer.get_json(), {"ok": False, "race": True, "error": race.RACE_IS_RUNNING})
        self.assertEqual((self.a.sent, self.b.sent), ([], []))
        self.assertFalse(self.host.is_task_running())

    def test_asking_devices(self):
        self.race.on = True
        self.assertEqual(self.post("status").status_code, 409)
        self.assertEqual(self.post("status", selection=[NODE_2, NODE_3]).status_code, 409)
        self.assertEqual(self.client.get("/racelink/api/devices").status_code, 200)
        self.assertEqual(self.post("status", selection=[NODE_2]).status_code, 200)
        self.race.on = False
        wait_for(lambda: not self.host.is_task_running())
        self.assertEqual(self.post("discover").status_code, 200)

    def test_a_race_that_begins_during_a_search(self):
        for name, value in (("COLLECT_IDLE_TIMEOUT_S", 5.0), ("COLLECT_MAX_CEILING_S", 8.0)):
            patch = mock.patch.object(rf_timing, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.assertEqual(self.post("discover", discoveryGroup="all").status_code, 200)
        self.race.on = True
        self.assertTrue(wait_for(lambda: not self.host.is_task_running()))
        task = self.host._task_manager.snapshot()
        self.assertEqual((task["state"], task["result"]["stopped"]), ("done", True))


class OffChannelTests(unittest.TestCase):
    """The real transport, with a gateway behind it that sends everything at once."""

    def setUp(self):
        self.transport = _new_transport()
        self.port = self.transport.ser = _BusyGateway(self.transport, airtime_s=0.01)
        self.addCleanup(self.transport.close)

    def test_nobody_hears_it_so_it_is_not_sent(self):
        outcomes = []
        self.transport.add_tx_listener(lambda ev: outcomes.append(ev))
        self.transport.leave_channel()
        start = time.monotonic()
        outcome = self.transport.send_preset(b"\xFF\xFF\xFF", 1, 1, 2, 3)
        self.assertLess(time.monotonic() - start, 0.1)
        self.assertEqual((bool(outcome), outcome.code, outcome.detail), (False, "OFF_CHANNEL", OFF_CHANNEL_TEXT))
        self.assertEqual(bytes(self.port.written), b"")
        self.assertEqual([(e["type"], e["outcome"]) for e in outcomes], [("TX_OUTCOME", "OFF_CHANNEL")])
        self.assertEqual(self.transport.send_sync().code, "OFF_CHANNEL")

    def test_the_search_there_is_sent(self):
        self.transport.leave_channel()
        self.assertTrue(self.transport.send_get_devices(group_id=255))
        self.assertTrue(self.transport.send_set_group(b"\x01\x02\x03", 4))

    def test_back_again(self):
        self.transport.leave_channel()
        self.transport.back_on_channel()
        self.assertTrue(self.transport.send_preset(b"\xFF\xFF\xFF", 1, 1, 2, 3))

    def test_during_a_race_it_waits_for_the_gateway(self):
        self.transport.leave_channel(returning=lambda: True)
        threading.Timer(0.3, self.transport.back_on_channel).start()
        start = time.monotonic()
        self.assertTrue(self.transport.send_preset(b"\xFF\xFF\xFF", 1, 1, 2, 3))
        self.assertAlmostEqual(time.monotonic() - start, 0.3, delta=0.15)

    def test_not_for_ever(self):
        with mock.patch("racelink.transport.off_channel.RETURN_WAIT_S", 0.2):
            self.transport.leave_channel(returning=lambda: True)
            start = time.monotonic()
            self.assertEqual(self.transport.send_sync().code, "OFF_CHANNEL")
        self.assertAlmostEqual(time.monotonic() - start, 0.2, delta=0.15)

    def test_the_time_in_a_sync_that_had_to_wait(self):
        self.transport.leave_channel(returning=lambda: True)
        threading.Timer(0.3, self.transport.back_on_channel).start()
        self.transport.send_sync(ts24=1000)
        frame = bytes(self.port.written)
        at = frame.index(bytes([LP.make_type(LP.DIR_M2N, LP.OPC_SYNC)])) + 4
        self.assertAlmostEqual(int.from_bytes(frame[at:at + 3], "little"), 1300, delta=150)

    def test_what_is_under_way_leaves_first(self):
        self.port._airtime_s = 0.3
        done = []
        sender = threading.Thread(target=lambda: done.append(
            (self.transport.send_preset(b"\xFF\xFF\xFF", 1, 1, 2, 3).code, time.monotonic())))
        sender.start()
        time.sleep(0.05)
        self.transport.leave_channel()
        left = time.monotonic()
        sender.join()
        self.assertEqual(done[0][0], "SUCCESS")
        self.assertGreaterEqual(left + 0.02, done[0][1])


class SceneTests(TwoGateways):
    def test_a_step_says_which_gateway_is_away(self):
        self.switch_on({NODE_2: 2, NODE_3: 3})
        for radio in (self.a, self.b):
            radio.send_preset = lambda *_a, _radio=radio, **_kw: (
                SendOutcome.off_channel() if _radio.is_off_channel else SendOutcome.success())
        from racelink.services.scene_runner_service import SceneRunnerService
        step = {"kind": "wled_preset", "target": {"kind": "broadcast"},
                "params": {"presetId": 1, "brightness": 100}, "flags_override": {}}
        scene = {"key": "s", "label": "S", "actions": [step], "stop_on_error": True}
        runner = SceneRunnerService(
            controller=self.host, scenes_service=types.SimpleNamespace(get=lambda _key: scene),
            control_service=self.host.control_service, sync_service=self.host.sync_service,
            rl_presets_service=None,
        )
        self.assertEqual([(a.ok, a.error) for a in runner.run("s").actions], [(True, None)])
        self.b.leave_channel()
        self.assertEqual(
            [(a.ok, a.error) for a in runner.run("s").actions],
            [(False, f"not sent in network Start ({OFF_CHANNEL_TEXT})")])


if __name__ == "__main__":
    sys.exit(unittest.main())
