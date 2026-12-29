"""Global fade: the message, who gets it, and what a scene is told about its fades."""

from __future__ import annotations

import types
import unittest

from racelink.domain import fade
from racelink.domain.flags import RL_FLAG_DIMMED
from racelink.domain.models import RL_Device, RL_DeviceGroup
from racelink.protocol.packets import build_fade_body
from racelink.services.fade_service import FadeService
from racelink.transport.broadcast_target import BroadcastTarget
from racelink.transport.gateway_events import LP
from racelink.transport.gateway_serial import SendOutcome

BUSY = SendOutcome.rejected(LP.TX_REJECT_TXPENDING)
UNKNOWN = SendOutcome.rejected(LP.TX_REJECT_UNKNOWN)


class _Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


class _Transport:
    """Every packet takes 50 ms."""

    def __init__(self, network_id, clock=None, outcomes=()):
        self.network_id = network_id
        self.clock = clock
        self.outcomes = list(outcomes)
        self.sent = []

    def send_fade(self, *, only, groups, fade_id, level, duration_ms):
        self.sent.append(("only" if only else "except", tuple(groups), fade_id, level, duration_ms))
        if self.clock is not None:
            self.clock.now += 0.05
        return self.outcomes.pop(0) if self.outcomes else SendOutcome.success()


class _Controller:
    """``devices`` are (group, network). Networks are "track", "start", ..."""

    def __init__(self, transports, devices, groups=()):
        self.transports = list(transports)
        self.device_repository = types.SimpleNamespace(
            list=lambda: [types.SimpleNamespace(groupId=g, network_id=n) for g, n in devices])
        self.group_repository = types.SimpleNamespace(list=lambda: list(groups))
        self.network_repository = types.SimpleNamespace(
            get_by_id=lambda nid: types.SimpleNamespace(name=str(nid).title()))

    def transport_for_network(self, network_id):
        return next((t for t in self.transports if t.network_id == network_id), None)


def _send(controller, *, only=False, groups=(), scope=None, duration_ms=2000, clock=None, level=0):
    service = FadeService(controller, first_id=6, retry_delay_s=0, **({"clock": clock} if clock else {}))
    return service.send_fade(only=only, groups=groups, level=level, duration_ms=duration_ms,
                             target=BroadcastTarget.from_ids(scope) if scope else None)


def _lists(transport):
    """What a transport sent, without the repetitions."""
    return sorted({(mode, groups) for mode, groups, *_rest in transport.sent})


DEVICES = [(1, "track"), (2, "track"), (3, "start")]


class MessageTests(unittest.TestCase):
    def test_body_follows_the_header_file(self):
        self.assertEqual(build_fade_body(True, [3, 7], 9, 128, 2000), bytes([0, 9, 128, 0xD0, 0x07, 3, 7]))
        self.assertEqual(build_fade_body(False, [], 1, 255, 0), bytes([1, 1, 255, 0, 0]))
        self.assertEqual(len(build_fade_body(True, range(17), 0, 0, 0)), LP.BODY_MAX)

    def test_lists_a_node_would_misread_are_refused(self):
        with self.assertRaises(ValueError):
            build_fade_body(True, [], 0, 0, 0)
        with self.assertRaises(ValueError):
            build_fade_body(True, range(18), 0, 0, 0)

    def test_percent(self):
        self.assertEqual([fade.level_to_byte(p) for p in (0, 0.1, 1, 50, 100)], [0, 1, 3, 128, 255])

    def test_long_list_of_groups_takes_several_messages(self):
        messages = fade.fade_messages(True, range(1, 21), ())
        self.assertEqual([len(groups) for _only, groups in messages], [17, 3])
        self.assertTrue(all(only for only, _groups in messages))

    def test_long_list_of_exceptions_names_the_others(self):
        # Two "all except" messages would each fade the exceptions of the other.
        messages = fade.fade_messages(False, range(1, 21), range(0, 25))
        self.assertEqual(messages, [(True, (0, 21, 22, 23, 24))])


class NetworkTests(unittest.TestCase):
    def setUp(self):
        self.track, self.start = _Transport("track"), _Transport("start")
        self.controller = _Controller([self.track, self.start], DEVICES)

    def test_every_gateway_names_only_its_own_groups(self):
        self.assertTrue(_send(self.controller, only=True, groups=[1, 3]).ok)
        self.assertEqual(_lists(self.track), [("only", (1,))])
        self.assertEqual(_lists(self.start), [("only", (3,))])

    def test_network_without_a_named_group_gets_nothing(self):
        self.assertTrue(_send(self.controller, only=True, groups=[1]).ok)
        self.assertEqual(self.start.sent, [])

    def test_exceptions_of_one_network(self):
        self.assertTrue(_send(self.controller, groups=[2]).ok)
        self.assertEqual(_lists(self.track), [("except", (2,))])
        self.assertEqual(_lists(self.start), [("except", ())])

    def test_network_with_only_exceptions_gets_nothing(self):
        self.assertTrue(_send(self.controller, groups=[3]).ok)
        self.assertEqual(_lists(self.track), [("except", ())])
        self.assertEqual(self.start.sent, [])

    def test_all_follows_the_scope_of_the_scene(self):
        self.assertTrue(_send(self.controller, scope=["start"]).ok)
        self.assertEqual(self.track.sent, [])
        self.assertEqual(_lists(self.start), [("except", ())])

    def test_exception_nobody_belongs_to_yet_is_named_everywhere(self):
        self.assertTrue(_send(self.controller, groups=[9]).ok)
        self.assertEqual(_lists(self.track), [("except", (9,))])
        self.assertEqual(_lists(self.start), [("except", (9,))])

    def test_empty_group_counts_for_its_own_network(self):
        groups = [RL_DeviceGroup(name=str(i)) for i in range(10)]
        groups[9].network_id = "start"
        controller = _Controller([self.track, self.start], DEVICES, groups)
        self.assertTrue(_send(controller, groups=[9]).ok)
        self.assertEqual(_lists(self.track), [("except", ())])
        self.assertEqual(_lists(self.start), [("except", (9,))])

    def test_nobody_in_the_chosen_groups(self):
        result = _send(self.controller, only=True, groups=[8])
        self.assertTrue(result.nobody)
        self.assertFalse(result.ok)
        self.assertEqual(self.track.sent + self.start.sent, [])

    def test_unplugged_gateway_is_named_and_the_others_do_theirs(self):
        result = _send(_Controller([self.track], DEVICES), scope=["track", "start"])
        self.assertFalse(result.ok)
        self.assertEqual(result.error, "fade not sent in network Start (no gateway connected)")
        self.assertEqual(_lists(self.track), [("except", ())])

    def test_unplugged_gateway_without_a_device_to_fade_does_not_matter(self):
        controller = _Controller([self.track], DEVICES)
        self.assertTrue(_send(controller, scope=["track", "start", "unused"], groups=[3]).ok)
        self.assertTrue(_send(controller, only=True, groups=[1]).ok)

    def test_two_networks_on_one_gateway_do_not_undo_the_exception(self):
        # With a single gateway every network without a binding ends up on it.
        controller = _Controller([self.track], [(1, "track"), (2, "track")])
        controller.transport_for_network = lambda _nid: self.track
        self.assertTrue(_send(controller, scope=["track", "other"], groups=[1]).ok)
        self.assertEqual(_lists(self.track), [("except", (1,))])

    def test_devices_without_a_network(self):
        controller = _Controller([self.track], [(1, None), (2, None)])
        self.assertTrue(_send(controller, only=True, groups=[1]).ok)
        self.assertTrue(_send(controller, groups=[2]).ok)
        self.assertEqual(_lists(self.track), [("except", (2,)), ("only", (1,))])


class RepetitionTests(unittest.TestCase):
    def test_three_times_with_the_time_that_is_left(self):
        clock = _Clock()
        track = _Transport("track", clock)
        self.assertTrue(_send(_Controller([track], DEVICES[:2]), clock=clock, level=40).ok)
        self.assertEqual(track.sent, [
            ("except", (), 7, 40, 2000), ("except", (), 7, 40, 1950), ("except", (), 7, 40, 1900)])

    def test_time_left_does_not_go_below_zero(self):
        clock = _Clock()
        track = _Transport("track", clock)
        _send(_Controller([track], DEVICES[:2]), clock=clock, duration_ms=60)
        self.assertEqual([packet[4] for packet in track.sent], [60, 10, 0])

    def test_every_fade_has_its_own_number(self):
        track = _Transport("track")
        service = FadeService(_Controller([track], DEVICES[:2]), first_id=254)
        for _ in range(3):
            service.send_fade(only=False, groups=[], level=0, duration_ms=0)
        self.assertEqual([packet[2] for packet in track.sent], [255] * 3 + [0] * 3 + [1] * 3)

    def test_busy_gateway_is_asked_again(self):
        track = _Transport("track", outcomes=[BUSY, BUSY])
        self.assertTrue(_send(_Controller([track], DEVICES[:2])).ok)
        self.assertEqual(len(track.sent), 5)

    def test_a_lost_repetition_is_no_failure(self):
        track = _Transport("track", outcomes=[SendOutcome.success(), SendOutcome.timeout()])
        self.assertTrue(_send(_Controller([track], DEVICES[:2])).ok)

    def test_old_gateway_is_asked_once_and_named(self):
        for outcome, text in ((UNKNOWN, "firmware needs an update"), (SendOutcome.timeout(), "did not answer")):
            track, start = _Transport("track"), _Transport("start", outcomes=[outcome])
            result = _send(_Controller([track, start], DEVICES))
            self.assertFalse(result.ok)
            self.assertIn("network Start", result.error)
            self.assertIn(text, result.error)
            self.assertNotIn("Track", result.error)
            self.assertEqual((len(track.sent), len(start.sent)), (3, 1))


class DeviceStateTests(unittest.TestCase):
    def _device(self):
        dev = RL_Device("AABBCCDDEEFF", 0, "n")
        dev.update_from_status(0x07 | RL_FLAG_DIMMED, 0, 0, 128, 0, 0, 0)
        return dev

    def test_dimmed_is_what_the_node_reports(self):
        dev = self._device()
        self.assertTrue(dev.dimmed)
        self.assertEqual(dev.flags, 0x07)
        dev.update_from_status(0x07, 0, 0, 128, 0, 0, 0)
        self.assertFalse(dev.dimmed)

    def test_a_status_without_flags_changes_nothing(self):
        dev = self._device()
        dev.update_from_status(None, 0, 0, 128, 0, 0, 0)
        self.assertTrue(dev.dimmed)


NAMES = {1: "Gate 1", 2: "Gate 2", 3: "Start"}


def _fade(level, duration_ms, kind="broadcast", *groups):
    return {"kind": "fade", "target": {"kind": kind, **({"value": list(groups)} if groups else {})},
            "params": {"level": level, "duration_ms": duration_ms}}


def _colour(kind="broadcast", *groups, step="rl_preset", **flags):
    return {"kind": step, "target": {"kind": kind, **({"value": list(groups)} if groups else {})},
            "flags_override": flags}


def _delay(ms):
    return {"kind": "delay", "duration_ms": ms}


SYNC = {"kind": "sync"}


def _notes(*actions, group_of_device=lambda _addr: 1):
    ms = [a["duration_ms"] if a["kind"] == "delay" else 100 for a in actions]
    return [(n["index"], n["level"], n["text"]) for n in fade.scene_notes(
        actions, group_names=NAMES, step_ms=ms, group_of_device=group_of_device)]


class NoteTests(unittest.TestCase):
    def test_colour_before_the_end_of_the_fade(self):
        self.assertEqual(_notes(_fade(0, 2000), _colour()), [(
            1, "warning",
            "Ends the fade of step 1 after 0.1 s, before it is over (all groups). "
            "A delay of 1.9 s before this step lets it finish.")])

    def test_the_suggested_delay_is_enough(self):
        self.assertEqual(_notes(_fade(0, 2000), _delay(1900), _colour()), [])

    def test_only_the_groups_that_both_steps_reach(self):
        self.assertEqual(_notes(_fade(100, 2000, "groups", 1), _colour("groups", 2, 3)), [])
        (_i, level, text), = _notes(_fade(100, 2000, "except", 3), _colour("groups", 2, 3))
        self.assertEqual(level, "warning")
        self.assertIn("(Gate 2)", text)

    def test_keep_dimming_cuts_nothing_short(self):
        self.assertEqual(_notes(_fade(0, 2000), _colour(keep_dimming=True), _fade(100, 2000)), [])

    def test_armed_colour_counts_when_the_trigger_comes(self):
        notes = _notes(_fade(100, 2000), _colour(arm_on_sync=True), _delay(500), SYNC)
        self.assertEqual([(i, level) for i, level, _text in notes], [(3, "warning")])
        self.assertIn("after 0.7 s", notes[0][2])
        self.assertEqual(_notes(_fade(100, 2000), _colour(arm_on_sync=True)), [])
        self.assertEqual(
            _notes(_fade(100, 2000), _colour(arm_on_sync=True, keep_dimming=True), SYNC), [])

    def test_wled_preset_cannot_be_armed(self):
        notes = _notes(_fade(100, 2000), _colour(step="wled_preset", arm_on_sync=True))
        self.assertEqual([i for i, _level, _text in notes], [1])

    def test_offset_group(self):
        def container(offset, *flags):
            return {"kind": "offset_group", "target": {"kind": "groups", "value": [1, 2]},
                    "offset": offset, "actions": [_colour(**dict.fromkeys(flags, True))]}
        late = {"mode": "explicit", "values": [{"id": 1, "offset_ms": 100}, {"id": 2, "offset_ms": 5000}]}
        self.assertEqual([n[0] for n in _notes(_fade(100, 2000), container({"mode": "none"}))], [1])
        (index, _level, text), = _notes(_fade(100, 2000), container(late, "arm_on_sync"), SYNC)
        self.assertEqual(index, 2)
        self.assertIn("(Gate 1)", text)

    def test_colour_for_one_device_leaves_the_rest_of_its_group_dimmed(self):
        notes = _notes(_fade(0, 2000, "groups", 1), _colour("device"))
        self.assertEqual([(i, level) for i, level, _text in notes], [(1, "warning"), (0, "info")])
        self.assertEqual(_notes(_fade(100, 2000), _colour("device"), group_of_device=lambda _a: None), [])

    def test_what_stays_dimmed(self):
        self.assertEqual(_notes(_fade(0, 0, "groups", 1, 2), _colour("groups", 1)), [
            (0, "info", "Still at 0 % when the scene is over: Gate 2. Their next colour ends that.")])
        self.assertEqual(_notes(_fade(0, 0), _delay(500), _fade(100, 0)), [])

    def test_a_fade_may_turn_round_another(self):
        self.assertEqual(_notes(_fade(0, 10000), _delay(4000), _fade(100, 2000)), [])


class NobodyLeftTests(unittest.TestCase):
    def test_all_groups_excepted(self):
        def spared(*groups, known=(0, 1, 2)):
            return fade.nobody_left({"kind": "except", "value": list(groups)}, known)
        self.assertTrue(spared(1, 2))
        self.assertTrue(spared(0, 1, 2))
        self.assertFalse(spared(1))
        self.assertFalse(spared(1, known=()))
        self.assertFalse(fade.nobody_left({"kind": "groups", "value": [1, 2]}, (1, 2)))


if __name__ == "__main__":
    unittest.main()
