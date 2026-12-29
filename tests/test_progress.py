"""What the tasks report about their steps and about what they wait for.

The routes run on a real host with a simulated radio, as in
``test_search_results``. The display of the page depends on it: a step begins
without the wait of the one before, and "done" is said when it is done.
"""

import time
import unittest
from unittest import mock

from racelink.domain.rf_channels import channel_rf_config
from racelink.services import onboarding_service, rf_migration_service, rf_timing
from racelink.transport import LP
from racelink.transport.gateway_serial import SendOutcome
from tests.test_group_restore import GW_A, NODE_1, NODE_2, NODE_3
from tests.test_stable_group_numbers import StableGroupNumbers, StatusRadio


class ProgressRadio(StatusRadio):
    """Nodes that also confirm settings. ``deaf``: how many messages of this
    kind go unanswered."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.deaf = 0

    def _confirm(self, recv3, opcode, name):
        self.sent.append((name, bytes(recv3).hex().upper()))
        if self.deaf:
            self.deaf -= 1
        elif any(bytes.fromhex(m)[-3:] == bytes(recv3) for m in self.nodes):
            self._later({
                "opc": LP.OPC_ACK, "reply": "ACK", "ack_of": opcode, "ack_status": 0, "sender3": bytes(recv3),
            })
        return SendOutcome.success()

    def send_config(self, recv3, option, **_data):
        return self._confirm(recv3, LP.OPC_CONFIG, "config")

    def send_rf_config(self, recv3, rf_config):
        return self._confirm(recv3, LP.OPC_RF_CONFIG, "rf_config")


class ProgressTests(StableGroupNumbers):
    def setUp(self):
        super().setUp()
        self.sent = []
        self.tasks._broadcast = lambda name, payload: name == "task" and self.sent.append(payload)

    def attach(self, nodes):
        radio = ProgressRadio(GW_A, nodes)
        self.host._attach_transport(radio)
        return radio

    def run_task(self, path, **body):
        self.ok(path, **body)
        return self.finished()

    def steps_of(self):
        """``[(meta, [waits while this step ran])]`` of the running task"""
        out = []
        for p in self.sent:
            if p["state"] != "running":
                continue
            if not out or out[-1][0] != p["meta"]:
                out.append((p["meta"], []))
            out[-1][1].append(p["waits"])
        return out

    def attempts(self, waits):
        return [(w[0]["kind"], w[0]["round"], w[0]["rounds"], round(w[0]["window_s"], 3)) for w in waits if w]

    # ---- steps -----------------------------------------------------------

    def check_steps(self, order, silent):
        """One step per device, counted from 1. Only the silent device needs
        more than one attempt, and no step begins with the wait of the one
        before."""
        steps = [(m, w) for m, w in self.steps_of() if m["index"]]
        self.assertEqual([(m["index"], m["total"], m["addr"]) for m, _ in steps],
                         [(i, len(order), mac) for i, mac in enumerate(order, 1)])
        for meta, waits in steps:
            self.assertEqual(waits[0], [], meta)
            attempts = 3 if meta["addr"] == silent else 1
            self.assertEqual(self.attempts(waits), [("reply", n, 3, 0.1) for n in range(1, attempts + 1)])

    def test_resync(self):
        for mac in (NODE_1, NODE_2, NODE_3):
            self.device(mac, 3)
        self.attach({NODE_1: 3, NODE_3: 3})
        task = self.run_task("/api/groups/force")
        self.assertEqual((task["result"]["changed"], task["result"]["timed_out"]), (2, 1))
        self.check_steps([NODE_1, NODE_2, NODE_3], silent=NODE_2)

    def test_move_devices(self):
        for mac in (NODE_1, NODE_2):
            self.device(mac, 3)
        self.attach({NODE_2: 3})
        self.run_task("/api/devices/update-meta", macs=[NODE_1, NODE_2], groupId=5)
        self.check_steps([NODE_1, NODE_2], silent=NODE_1)

    def test_new_group_numbers(self):
        for mac in (NODE_1, NODE_2):
            self.device(mac, 11)
        self.attach({NODE_1: 11})
        self.run_task("/api/groups/resort", order=[0, 11, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10], delete=[],
                      revision=self.listing()["revision"])
        self.check_steps([NODE_1, NODE_2], silent=NODE_2)

    def test_release_devices(self):
        for mac in (NODE_1, NODE_2):
            self.device(mac, 3)
        self.attach({NODE_1: 3, NODE_2: 3})
        route = self.bp.routes[("/api/networks/<network_id>/clear-master-persist", ("POST",))]
        self.api.request.get_json = lambda silent=True: {}
        self.assertTrue(route("net-a")["ok"])
        self.assertEqual(self.finished()["result"]["cleared"], [NODE_1, NODE_2])
        self.assertEqual([(m["index"], m["total"], m["mac"]) for m, _ in self.steps_of() if "index" in m],
                         [(1, 2, NODE_1), (2, 2, NODE_2)])

    # ---- a setting of a node ---------------------------------------------

    def save_setting(self):
        info = {"key": "bri", "option": 0x05}
        payload = {"mac_str": NODE_1, "key": "bri", "recv3": bytes.fromhex(NODE_1)[-3:], "option": 5,
                   "option_info": info, "value": 30, "data0": 30, "data1": 0, "data2": 0, "data3": 0}
        with mock.patch.object(self.api, "_resolve_special_config_request", lambda *_a: (True, payload, 200)):
            return self.run_task("/api/specials/config")

    def test_a_setting_reports_every_attempt(self):
        self.device(NODE_1, 3)
        radio = self.attach({NODE_1: 3})
        radio.deaf = 1
        with self.setting_window(0.1):
            task = self.save_setting()
        self.assertEqual(self.attempts([p["waits"] for p in self.sent if p["state"] == "running"]),
                         [("reply", 1, 3, 0.1), ("reply", 2, 3, 0.1)])
        self.assertEqual((task["state"], radio.sent), ("done", [("config", NODE_1[-6:])] * 2))

    def setting_window(self, seconds):
        """The time that every message to one node gets, only shorter."""
        return mock.patch.object(rf_timing, "UNICAST_ATTEMPT_TIMEOUT_S", seconds)

    def test_an_unconfirmed_setting_is_an_error_and_not_stored(self):
        dev = self.device(NODE_1, 3)
        self.attach({})
        before = dict(dev.specials)
        with self.setting_window(0.05):
            task = self.save_setting()
        self.assertEqual((task["state"], dev.specials), ("error", before))

    # ---- status ----------------------------------------------------------

    def status_waits(self):
        out = []
        for p in self.sent:
            for w in p["waits"]:
                self.assertEqual((w["kind"], w["gateway_id"], w["expected"]), ("status", GW_A, 3))
                state = (w["round"], w["answered"], w["window_s"] is not None, w["done"])
                if not out or out[-1] != state:
                    out.append(state)
        return out

    def test_status_counts_the_devices_it_has_asked(self):
        for mac in (NODE_1, NODE_2, NODE_3):
            self.device(mac, 3)
        self.attach({NODE_1: 3, NODE_2: 3, NODE_3: 3})
        self.assertEqual(self.run_task("/api/status")["result"]["updated"], 3)
        states = self.status_waits()
        self.assertEqual((states[0], states[1], states[-1]),
                         ((1, 0, False, False), (1, 0, True, False), (1, 3, False, True)))

    def test_status_asks_the_missing_ones_again(self):
        for mac in (NODE_1, NODE_2, NODE_3):
            self.device(mac, 3)
        self.attach({NODE_1: 3, NODE_2: 3})
        result = self.run_task("/api/status")["result"]
        self.assertEqual((result["updated"], result["retried"]), (2, 1))
        self.assertEqual(self.status_waits()[-2:], [(2, 2, True, False), (2, 2, False, True)])

    def test_status_of_many_silent_devices_keeps_the_answers(self):
        """The result was dropped when asking the missing ones took longer than
        the limit for a stuck thread: "0 online", while the gateway was still
        asking."""
        macs = [f"9070690001{i:02X}" for i in range(24)]
        for mac in macs:
            self.device(mac, 3)
        radio = self.attach({m: 3 for m in macs[:4]})
        result = self.run_task("/api/status")["result"]
        asked = len(radio.sent)
        self.assertEqual((result["updated"], result["retried"]), (4, 20))
        self.assertEqual([self.host.getDeviceFromAddress(m).link_online for m in macs], [True] * 4 + [False] * 20)
        self.assertEqual(len(radio.sent), asked)

    def test_status_of_a_selection_counts_its_devices(self):
        for mac in (NODE_1, NODE_2):
            self.device(mac, 3)
        self.attach({NODE_1: 3, NODE_2: 3})
        self.run_task("/api/status", selection=[NODE_2, NODE_1])
        self.assertEqual([(m["index"], m["total"], m["addr"]) for m, _ in self.steps_of() if "index" in m],
                         [(1, 2, NODE_2), (2, 2, NODE_1)])

    # ---- channel change --------------------------------------------------

    def migrate(self, radio):
        def gateway_changes(*_a, **_kw):
            radio.lose_answers = 1
            return {"ok": True}

        self.host.gateway_bind_service.get(GW_A).rf_config_actual = dict(self.net_a.rf_config)
        route = self.bp.routes[("/api/networks/<network_id>/migrate", ("POST",))]
        self.api.request.get_json = lambda silent=True: {"target_rf_config": channel_rf_config("EU868", 3)}
        with mock.patch.object(rf_migration_service, "_REBOOT_WAIT_S", 0.15), \
                mock.patch.object(self.host.gateway_service, "set_gateway_rf_config", gateway_changes):
            self.assertTrue(route("net-a")["ok"])
            return self.finished()

    def test_channel_change(self):
        for mac in (NODE_1, NODE_2):
            self.device(mac, 3)
        radio = self.attach({NODE_1: 0, NODE_2: 0})
        radio.lose_answers = 1
        start = time.monotonic()
        self.migrate(radio)
        self.assertGreater(time.monotonic() - start, 0.15)
        steps = [(m, w) for m, w in self.steps_of() if "index" in m]
        self.assertEqual(
            [(m["stage"], m["index"], m["total"], m.get("found"), m.get("wanted")) for m, _ in steps],
            [("pre-check", 0, 0, None, None), ("pre-check", 0, 0, 0, 2), ("pre-check", 0, 0, 1, 2),
             ("pre-check", 0, 5, None, None),
             ("device-migration", 1, 5, None, None), ("device-migration", 2, 5, None, None),
             ("gateway-migration", 3, 5, None, None), ("gateway-restart", 4, 5, None, None),
             ("verification", 5, 5, 0, 2), ("verification", 5, 5, 1, 2)],
        )
        for meta, waits in steps:
            self.assertEqual(waits[0], [], meta)
        by_stage = {m["stage"]: [w[0] for w in waits if w] for m, waits in steps}
        [restart] = by_stage["gateway-restart"]
        self.assertEqual((restart["kind"], restart["gateway_id"], round(restart["window_s"], 3)), ("restart", GW_A, 0.15))
        self.assertAlmostEqual(restart["remaining_s"], 0.15, delta=0.05)
        self.assertEqual({w["kind"] for w in by_stage["device-migration"]}, {"reply"})
        self.assertEqual({w["kind"] for w in by_stage["gateway-migration"]}, set())
        self.assertLessEqual({w["kind"] for w in by_stage["verification"]}, {"search", "reply"})

    def test_devices_to_another_network(self):
        """Without an ACK the devices get time to restart, then they are looked
        for on the other network."""
        dev = self.device(NODE_1, 3)
        dev.network_id = "net-b"
        progress, waits = [], []
        radio = self.attach({NODE_1: 0})
        radio.deaf = 10
        with mock.patch.object(rf_migration_service, "_REBOOT_WAIT_S", 0.02):
            result = self.host.rf_migration_service.migrate_devices_to(
                "net-a", [NODE_1], progress_cb=progress.append, on_wait=lambda _t, s: waits.append(s["kind"]),
            )
        self.assertEqual(result["stranded"], [], result)
        self.assertEqual([(p["stage"], p["index"], p["total"]) for p in progress],
                         [("pre-check", 0, 3), ("device-migration", 1, 3),
                          ("device-restart", 2, 3), ("verification", 3, 3)])
        self.assertEqual(waits[:4], ["reply", "reply", "reply", "restart"])
        self.assertEqual(set(waits[4:]), {"search"})

    def test_pair_assistant(self):
        self.device(NODE_1, 3)
        cfg = dict(self.attach({NODE_1: 0})._rf_config)  # other settings are refused, the node is here
        for case, params, expected in (
            ("B", {"old_rf_config": cfg, "new_rf_config": cfg},
             ["gw-volatile-old", "discover-old", "push", "gw-persist-new", "wait-reboot", "verification"]),
            ("C", {"device_rf_config": cfg}, ["gw-persist", "wait-reboot", "verification"]),
        ):
            self.sent.clear()
            with mock.patch.object(onboarding_service, "_REBOOT_WAIT_S", 0.02), \
                    mock.patch.object(self.host.gateway_service, "set_gateway_rf_config",
                                      lambda *_a, **_kw: {"ok": True}):
                self.run_task("/api/onboarding/repair", case=case, params=params)
            steps = [(m, w) for m, w in self.steps_of() if "index" in m]
            self.assertEqual([(m["stage"], m["index"], m["total"]) for m, _ in steps],
                             [(stage, i, len(expected)) for i, stage in enumerate(["pre-check", *expected])])
            kinds = {m["stage"]: {w[0]["kind"] for w in waits if w} for m, waits in steps}
            self.assertEqual(kinds["wait-reboot"], {"restart"})
            if case == "B":
                self.assertEqual((kinds["discover-old"], kinds["push"]), ({"search"}, {"reply"}))
            # Asked directly if it has its group back and ignores the search.
            self.assertIn("search", kinds["verification"])


del StableGroupNumbers


if __name__ == "__main__":
    unittest.main()
