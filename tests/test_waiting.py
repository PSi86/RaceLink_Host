"""How long a search waits, and what it reports about it to the page.

The searches run through the real routes on a real host with a simulated
radio, as in ``test_search_results``.
"""

import threading
import time
import types
import unittest
from unittest import mock

from racelink.services import channel_scan_service, rf_timing
from racelink.services.pending_requests import PendingMatcher, PendingMatcherRegistry
from racelink.services.wait_report import wait_for_restart
from racelink.transport import LP
from racelink.web.tasks import TaskManager
from tests.test_group_restore import GW_A, GW_B, NODE_1, NODE_2, NODE_3, RF_CONFIG_MAIN, Radio
from tests.test_search_results import SearchTests

FAST = {"sf": 7, "bw_khz_x10": 1250}


class FirstAnswerWaitTests(unittest.TestCase):
    def test_slow_or_unknown_settings_get_the_whole_window(self):
        for kind, cfg, expected in (
            ("rf", FAST, 2.0),
            ("rf", {"sf": 8, "bw_khz_x10": 2500}, 2.0),
            ("ethernet", None, 2.0),
            ("rf", {"sf": 8, "bw_khz_x10": 1250}, 5.0),
            ("rf", {"sf": 7, "bw_khz_x10": 625}, 5.0),
            ("rf", None, 5.0),
            ("rf", {"sf": 7}, 5.0),
            ("rf", {"sf": 7, "bw_khz_x10": 0}, 5.0),
        ):
            self.assertEqual(rf_timing.first_answer_wait_s(kind, cfg), expected, (kind, cfg))


class MatcherWindowTests(unittest.TestCase):
    def matcher(self, **kwargs):
        kwargs = {"expected_opcode": int(LP.OPC_DEVICES), "expected_count": 99, "gateway_id": "gw", **kwargs}
        registry = PendingMatcherRegistry()
        matcher = registry.register(PendingMatcher(**kwargs))
        return matcher, lambda: registry.try_match({"opc": LP.OPC_DEVICES, "gateway_id": "gw"})

    def timed(self, matcher):
        start = time.monotonic()
        reason = matcher.wait()
        return reason, time.monotonic() - start

    def test_silence_ends_the_wait_early(self):
        matcher, _ = self.matcher(first_timeout_s=0.1, idle_timeout_s=0.05, max_timeout_s=2.0)
        reason, took = self.timed(matcher)
        self.assertEqual(reason, "no_reply")
        self.assertTrue(0.08 < took < 0.5, took)

    def test_after_an_answer_the_first_timeout_counts_no_more(self):
        matcher, answer = self.matcher(first_timeout_s=0.15, idle_timeout_s=0.12, max_timeout_s=2.0)
        for delay in (0.1, 0.2, 0.3):
            threading.Timer(delay, answer).start()
        reason, took = self.timed(matcher)
        self.assertEqual((reason, len(matcher.collected)), ("idle", 3))
        self.assertGreater(took, 0.35)

    def test_the_ceiling_ends_a_wait_with_answers(self):
        matcher, answer = self.matcher(first_timeout_s=0.1, idle_timeout_s=0.5, max_timeout_s=0.2)
        threading.Timer(0.02, answer).start()
        reason, took = self.timed(matcher)
        self.assertEqual(reason, "max_timeout")
        self.assertLess(took, 0.4)

    def test_every_window_is_reported_with_the_end_that_counts(self):
        seen = []
        matcher, answer = self.matcher(
            first_timeout_s=0.3, idle_timeout_s=0.1, max_timeout_s=2.0,
            on_window=lambda got, window_s, deadline: seen.append((len(got), round(window_s, 3), deadline)),
        )
        threading.Timer(0.03, answer).start()
        threading.Timer(0.08, answer).start()
        matcher.wait()
        end = time.monotonic()
        self.assertEqual([s[:2] for s in seen], [(0, 0.3), (1, 0.1), (2, 0.1)])
        self.assertAlmostEqual(seen[-1][2], end, delta=0.06)

    def test_a_faulty_display_does_not_end_the_wait(self):
        matcher, answer = self.matcher(
            idle_timeout_s=0.05, max_timeout_s=1.0, on_window=mock.Mock(side_effect=RuntimeError("page")),
        )
        threading.Timer(0.02, answer).start()
        self.assertEqual((matcher.wait(), len(matcher.collected)), ("idle", 1))


class RestartTests(unittest.TestCase):
    def test_a_restart_gets_its_time_and_says_so(self):
        seen = []
        start = time.monotonic()
        wait_for_restart(0.1, lambda transport, state: seen.append((transport, state)), "gw")
        self.assertGreaterEqual(time.monotonic() - start, 0.09)
        [(transport, state)] = seen
        self.assertEqual((transport, state["kind"], state["window_s"], state["done"]), ("gw", "restart", 0.1, False))
        self.assertAlmostEqual(state["deadline"], start + 0.1, delta=0.03)


class TaskWaitTests(unittest.TestCase):
    def setUp(self):
        self.sent = []
        self.tasks = TaskManager(
            broadcaster=lambda _name, payload: self.sent.append(payload),
            master_state=types.SimpleNamespace(set=lambda **_kw: None),
        )
        self.gate = threading.Event()
        self.addCleanup(self.gate.set)

    def run_task(self):
        gate = self.gate
        self.tasks.start("discover", lambda: gate.wait(2) and {})
        return self.tasks.wait_reporter()

    def finish(self):
        self.gate.set()
        while self.tasks.is_running():
            time.sleep(0.005)

    @staticmethod
    def state(**kwargs):
        return {"round": 1, "rounds": 3, "answered": 0, "window_s": 2.0,
                "deadline": time.monotonic() + 2.0, "done": False, **kwargs}

    def test_the_time_left_is_worked_out_for_every_snapshot(self):
        report = self.run_task()
        report(types.SimpleNamespace(ident_mac="AA"), self.state())
        time.sleep(0.1)
        [wait] = self.tasks.snapshot()["waits"]
        self.assertAlmostEqual(wait.pop("remaining_s"), 1.9, delta=0.05)
        self.assertEqual(
            wait, {"gateway_id": "AA", "round": 1, "rounds": 3, "answered": 0, "window_s": 2.0, "done": False},
        )
        report(types.SimpleNamespace(ident_mac="AA"), self.state(window_s=None, deadline=None, done=True))
        self.assertIsNone(self.tasks.snapshot()["waits"][0]["remaining_s"])

    def test_a_late_report_does_not_touch_the_next_task(self):
        late = self.run_task()
        self.finish()
        late(types.SimpleNamespace(ident_mac="AA"), self.state())
        self.assertEqual(self.tasks.snapshot()["waits"], [])
        self.gate = threading.Event()
        self.addCleanup(self.gate.set)
        self.run_task()
        late(types.SimpleNamespace(ident_mac="AA"), self.state())
        self.assertEqual(self.tasks.snapshot()["waits"], [])

    def test_the_page_never_gets_an_older_state_after_a_newer_one(self):
        report = self.run_task()
        slow = threading.Event()

        def broadcaster(_name, payload):
            if payload["waits"] and payload["waits"][0]["answered"] == 1:
                slow.set()
                time.sleep(0.1)
            self.sent.append(payload)

        self.tasks._broadcast = broadcaster
        gw = types.SimpleNamespace(ident_mac="AA")
        first = threading.Thread(target=report, args=(gw, self.state(answered=1)))
        first.start()
        slow.wait(1)
        report(gw, self.state(answered=2))
        first.join()
        self.assertEqual([p["waits"][0]["answered"] for p in self.sent[-2:]], [1, 2])


class Reported(SearchTests):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(rf_timing, "FIRST_ANSWER_WAIT_S", 0.08)
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(rf_timing, "COLLECT_MAX_CEILING_S", 0.6)
        patch.start()
        self.addCleanup(patch.stop)
        self.sent = []
        self.tasks._broadcast = lambda name, payload: name == "task" and self.sent.append(payload)

    def know(self, ident, cfg):
        """The gateway has reported these radio settings."""
        self.host.gateway_bind_service.get(ident).rf_config_actual = cfg

    def reports(self, ident):
        """The different states of a gateway: (round, answered, window, done)"""
        out = []
        for payload in self.sent:
            for w in payload["waits"]:
                state = (w["round"], w["answered"], w["window_s"] and round(w["window_s"], 2), w["done"])
                if w["gateway_id"] == ident and (not out or out[-1] != state):
                    out.append(state)
        return out


class SearchReportTests(Reported):
    def test_each_gateway_reports_what_it_waits_for(self):
        self.attach({NODE_1: 0})
        quiet = Radio(GW_B, {})
        self.host._attach_transport(quiet)
        for ident in (GW_A, GW_B):
            self.know(ident, FAST)
        self.search()
        self.assertEqual(self.reports(GW_B), [
            (1, 0, None, False), (1, 0, 0.08, False), (1, 0, None, True),
        ])
        self.assertEqual(self.reports(GW_A), [
            (1, 0, None, False), (1, 0, 0.08, False), (1, 1, 0.05, False),
            (2, 1, None, False), (2, 1, 0.08, False), (2, 1, 0.05, False), (2, 1, None, True),
        ])

    def test_the_count_is_devices_and_not_answers(self):
        radio = self.attach({NODE_1: 0, NODE_2: 0, NODE_3: 0})
        radio.lose_answers = 1
        self.search()
        counts = [r[1] for r in self.reports(GW_A)]
        self.assertEqual((max(counts), counts), (3, sorted(counts)))

    def test_a_faulty_display_does_not_end_the_search(self):
        self.attach({NODE_1: 0, NODE_2: 0})
        result = self.host.searchDevices(groupFilter=255, on_wait=mock.Mock(side_effect=RuntimeError("page")))
        self.assertEqual(result["found"], 2)

    def test_the_settings_of_the_gateway_decide_how_long_it_waits(self):
        self.attach({})
        for cfg, expected in ((FAST, 0.08), ({"sf": 9, "bw_khz_x10": 1250}, 0.6), (None, 0.6)):
            self.know(GW_A, cfg)
            self.sent.clear()
            self.search()
            self.assertEqual({r[2] for r in self.reports(GW_A) if r[2]}, {expected}, cfg)


class ChannelScanWaitTests(Reported):
    def scan(self, **body):
        route = self.bp.routes[("/api/gateways/<ident_mac>/channel-scan", ("POST",))]
        self.api.request.get_json = lambda silent=True: {"region": "EU868", "channel_ids": [2], **body}
        answer = route(GW_A)
        if isinstance(answer, tuple):
            return answer[1]
        self.finished()
        return {w["window_s"] for p in self.sent for w in p["waits"] if w["window_s"]}

    def setUp(self):
        super().setUp()
        for target, name, value in (
            (channel_scan_service, "_SETTLE_S", 0.0),
            (self.host.gateway_service, "query_gateway_rf_config",
             lambda **_kw: {"ok": True, "rf_config": dict(RF_CONFIG_MAIN)}),
            (self.host.gateway_service, "set_gateway_rf_config", lambda *_a, **_kw: {"ok": True}),
        ):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def test_the_dwell_is_how_long_it_waits_for_the_first_answer(self):
        self.attach({})
        start = time.monotonic()
        windows = self.scan(identify_dwell_s=1.3)
        self.assertEqual({round(w, 3) for w in windows}, {1.3})
        self.assertAlmostEqual(time.monotonic() - start, 1.3, delta=0.25)

    def test_a_channel_with_answers_is_done_earlier(self):
        self.attach({NODE_1: 5})
        start = time.monotonic()
        self.scan(identify_dwell_s=2)
        self.assertLess(time.monotonic() - start, 0.5)
        self.assertEqual(self.tasks.snapshot()["result"]["channels_result"][0]["responders"], [NODE_1])

    def test_odd_values(self):
        self.attach({NODE_1: 5})
        for value, window in ((0, 1.0), (-4, 1.0), (60, 10.0)):
            self.sent.clear()
            self.assertIn(window, {round(w, 3) for w in self.scan(identify_dwell_s=value)}, value)
        for value in ("x", float("nan"), float("inf")):
            self.assertEqual(self.scan(identify_dwell_s=value), 400, value)

    def test_a_channel_does_not_start_with_the_result_of_the_one_before(self):
        self.attach({NODE_1: 5})
        self.scan(channel_ids=[1, 2])
        started = {}
        for payload in self.sent:
            meta = payload["meta"]
            if meta.get("stage") == "dwell" and payload["waits"]:
                started.setdefault(meta["channel_id"], payload["waits"][0])
        self.assertEqual({c: (w["answered"], w["done"]) for c, w in started.items()}, {1: (0, False), 2: (0, False)})

    def test_the_name_of_the_channel_stays_while_it_listens(self):
        self.attach({NODE_1: 5})
        self.scan()
        listening = [p["meta"] for p in self.sent if p["meta"].get("stage") == "dwell"]
        self.assertTrue(listening)
        self.assertTrue(all(m["name"] for m in listening), listening[:1])


del Reported, SearchTests


if __name__ == "__main__":
    unittest.main()
