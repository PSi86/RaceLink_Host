"""Seat colours and track effects: what goes to which gateway."""

from __future__ import annotations

import types
import unittest

from racelink.domain.models import RL_DeviceGroup
from racelink.protocol.packets import build_seat_colors_body, build_track_fx_body
from racelink.services.track_effects_service import TrackEffectsService
from racelink.transport.gateway_events import LP
from racelink.transport.gateway_serial import GatewaySerialTransport, SendOutcome


class _Transport:
    def __init__(self, network_id="net-a", outcomes=()):
        self.network_id = network_id
        self.ident_mac = f"MAC-{network_id}"
        self.sent = []
        self.outcomes = list(outcomes)

    def _send(self, *packet):
        self.sent.append(packet)
        return self.outcomes.pop(0) if self.outcomes else SendOutcome.success()

    def send_seat_colors(self, *, table, first, colors):
        return self._send("colors", table, first, tuple(colors))

    def send_track_fx(self, *, seat, table, tag, from_group, to_group, style, level, duration_ms):
        return self._send("fx", seat, table, tag, from_group, to_group, style, level, duration_ms)


class _Controller:
    def __init__(self, transports, devices, groups=()):
        self.transports = list(transports)
        self.device_repository = types.SimpleNamespace(
            list=lambda: [types.SimpleNamespace(groupId=g, network_id=n) for g, n in devices]
        )
        self.group_repository = types.SimpleNamespace(list=lambda: list(groups))
        self.notices = []

    def transport_for_network(self, network_id):
        for t in self.transports:
            if t.network_id == network_id:
                return t
        return None

    def _notify(self, message):
        self.notices.append(message)


def _service(controller, **kw):
    return TrackEffectsService(controller, first_table=3, first_tag=10, retry_delay_s=0, **kw)


def _ranges(transport):
    return [(p[4], p[5]) for p in transport.sent if p[0] == "fx"]


COLORS = [0x110000 + i for i in range(8)]


class SeatColorTests(unittest.TestCase):
    def test_eight_seats_take_two_packets_on_every_gateway(self):
        a, b = _Transport("net-a"), _Transport("net-b")
        self.assertTrue(_service(_Controller([a, b], [])).send_seat_colors(COLORS))
        expected = [("colors", 4, 0, tuple(COLORS[:6])), ("colors", 4, 6, tuple(COLORS[6:]))]
        self.assertEqual(a.sent, expected)
        self.assertEqual(b.sent, expected)

    def test_table_number_changes_only_with_the_colours(self):
        a = _Transport()
        svc = _service(_Controller([a], []))
        svc.send_seat_colors(COLORS)
        svc.send_seat_colors(COLORS)
        svc.send_seat_colors(COLORS[::-1])
        self.assertEqual([p[1] for p in a.sent], [4, 4, 4, 4, 5, 5])

    def test_table_number_stays_within_four_bits(self):
        a = _Transport()
        svc = _service(_Controller([a], []))
        for i in range(20):
            svc.send_seat_colors([i])
        self.assertEqual({p[1] for p in a.sent}, set(range(16)))

    def test_busy_gateway_is_tried_again(self):
        busy = SendOutcome.rejected(LP.TX_REJECT_TXPENDING)
        a = _Transport(outcomes=[busy, SendOutcome.success(), busy])
        self.assertTrue(_service(_Controller([a], [])).send_seat_colors(COLORS))
        self.assertEqual([p[2] for p in a.sent], [0, 0, 6, 6])

    def test_only_the_gateways_of_the_groups_that_show_them(self):
        """The others would only lose time, 2 s each with old firmware."""
        a, b = _Transport("net-a"), _Transport("net-b", outcomes=[SendOutcome.timeout()])
        ctrl = _Controller([a, b], [(1, "net-a"), (2, "net-b")])
        self.assertTrue(_service(ctrl).send_seat_colors(COLORS, groups=[1]))
        self.assertEqual((len(a.sent), b.sent, ctrl.notices), (2, [], []))

    def test_no_gateway_for_the_group(self):
        a = _Transport("net-a")
        self.assertFalse(_service(_Controller([a], [(1, "net-a"), (2, "net-c")])).send_seat_colors(COLORS, groups=[2]))
        self.assertEqual(a.sent, [])

    def test_no_gateway_or_no_colours(self):
        self.assertFalse(_service(_Controller([], [])).send_seat_colors(COLORS))
        a = _Transport()
        self.assertFalse(_service(_Controller([a], [])).send_seat_colors([]))
        self.assertEqual(a.sent, [])


class TrackFxTests(unittest.TestCase):
    def test_one_group(self):
        a = _Transport()
        svc = _service(_Controller([a], [(1, "net-a"), (2, "net-a"), (3, "net-a")]))
        svc.send_seat_colors(COLORS)
        a.sent.clear()
        self.assertTrue(svc.send_track_fx(5, groups=[2], level=102, duration_ms=1600))
        self.assertEqual(a.sent, [("fx", 5, 4, 11, 2, 2, 0, 102, 1600)])

    def test_each_seat_has_its_own_counter_that_wraps(self):
        a = _Transport()
        svc = TrackEffectsService(_Controller([a], [(1, "net-a")]), first_table=0, first_tag=254)
        for seat in (0, 0, 1, 0):
            svc.send_track_fx(seat, groups=[1], level=50, duration_ms=1000)
        self.assertEqual([(p[1], p[3]) for p in a.sent], [(0, 255), (0, 0), (1, 255), (0, 1)])

    def test_groups_out_of_order_share_one_tag(self):
        a = _Transport()
        devices = [(g, "net-a") for g in (1, 2, 3, 4, 5)]
        _service(_Controller([a], devices)).send_track_fx(0, groups=[2, 4], level=50, duration_ms=1000)
        self.assertEqual(_ranges(a), [(2, 2), (4, 4)])
        self.assertEqual(len({p[3] for p in a.sent}), 1)

    def test_every_network_gets_only_its_groups(self):
        a, b, c = _Transport("net-a"), _Transport("net-b"), _Transport("net-c")
        devices = [(1, "net-a"), (2, "net-b"), (3, "net-a"), (4, "net-c")]
        ctrl = _Controller([a, b, c], devices)
        _service(ctrl).send_track_fx(0, groups=[1, 2, 3], level=50, duration_ms=1000)
        # Group 2 is on another radio, so it may lie inside the range on net-a.
        self.assertEqual(_ranges(a), [(1, 3)])
        self.assertEqual(_ranges(b), [(2, 2)])
        self.assertEqual(c.sent, [])

    def test_devices_without_a_network_use_the_only_gateway(self):
        a = _Transport()
        svc = _service(_Controller([a], [(1, None)]))
        self.assertTrue(svc.send_track_fx(0, groups=[1], level=50, duration_ms=1000))
        self.assertEqual(_ranges(a), [(1, 1)])

    def test_nothing_is_sent_without_a_device_to_show_it(self):
        a = _Transport()
        svc = _service(_Controller([a], [(1, "net-a"), (0, "net-a")]))
        self.assertFalse(svc.send_track_fx(0, groups=[7], level=50, duration_ms=1000))
        self.assertFalse(svc.send_track_fx(0, groups=[0], level=50, duration_ms=1000))
        self.assertFalse(svc.send_track_fx(0, groups=[1], level=0, duration_ms=1000))
        self.assertFalse(svc.send_track_fx(16, groups=[1], level=50, duration_ms=1000))
        self.assertEqual(a.sent, [])

    def test_lap_range_uses_the_positions_of_the_groups(self):
        a = _Transport()
        groups = [RL_DeviceGroup("All WLED Nodes", static_group=1),
                  RL_DeviceGroup("Gate A", lap_pct=0), RL_DeviceGroup("Gate B", lap_pct=60),
                  RL_DeviceGroup("Pit lights"), RL_DeviceGroup("Gate C", lap_pct=30)]
        devices = [(g, "net-a") for g in (1, 2, 3, 4)]
        svc = _service(_Controller([a], devices, groups))
        svc.send_track_fx(0, lap_range=(10, 70), level=50, duration_ms=1000)
        self.assertEqual(_ranges(a), [(2, 2), (4, 4)])

    def test_lap_range_without_positions_spaces_the_groups_evenly(self):
        a = _Transport()
        groups = [RL_DeviceGroup("All WLED Nodes", static_group=1)] + [
            RL_DeviceGroup(f"Gate {i}") for i in range(1, 6)]
        # Group 5 has no devices and takes no place on the track.
        devices = [(g, "net-a") for g in (1, 2, 3, 4)]
        svc = _service(_Controller([a], devices, groups))
        svc.send_track_fx(0, lap_range=(20, 55), level=50, duration_ms=1000)
        self.assertEqual(_ranges(a), [(2, 3)])


class OldGatewayTests(unittest.TestCase):
    """Gateway firmware that does not know the opcodes never answers. Every
    send would then block for the whole timeout, in the middle of a race."""

    def test_gateway_that_does_not_answer_is_left_alone_until_the_next_race(self):
        old = _Transport("net-a", outcomes=[SendOutcome.timeout()])
        new = _Transport("net-b")
        ctrl = _Controller([old, new], [(1, "net-a"), (2, "net-b")])
        svc = _service(ctrl)
        self.assertTrue(svc.send_seat_colors(COLORS))
        self.assertEqual(len(old.sent), 1, "the second packet is not tried")
        self.assertEqual(len(new.sent), 2)

        svc.send_track_fx(0, groups=[1, 2], level=50, duration_ms=1000)
        self.assertEqual(len(old.sent), 1)
        self.assertEqual(_ranges(new), [(2, 2)])

        svc.send_seat_colors(COLORS)  # next race: gateway updated meanwhile
        svc.send_track_fx(0, groups=[1], level=50, duration_ms=1000)
        self.assertEqual(_ranges(old), [(1, 1)])

    def test_an_old_gateway_is_not_asked_before_every_race(self):
        old = _Transport("net-a", outcomes=[SendOutcome.timeout()] * 9)
        ctrl = _Controller([old], [(1, "net-a")])
        svc = _service(ctrl)
        for _race in range(5):
            self.assertFalse(svc.send_seat_colors(COLORS))
            self.assertFalse(svc.send_track_fx(0, groups=[1], level=50, duration_ms=1000))
        self.assertEqual(len(old.sent), 2)
        # Connected again, for example after a firmware update.
        ctrl.transports[0] = again = _Transport("net-a")
        self.assertTrue(svc.send_seat_colors(COLORS))
        self.assertEqual(len(again.sent), 2)

    def test_lost_answers_with_a_good_race_between_them(self):
        lost, ok = SendOutcome.timeout(), SendOutcome.success()
        a = _Transport("net-a", outcomes=[lost, ok, ok, lost, ok, ok])
        svc = _service(_Controller([a], [(1, "net-a")]))
        self.assertEqual([svc.send_seat_colors(COLORS) for _race in range(4)], [False, True, False, True])

    def test_operator_is_told_once(self):
        old = _Transport("net-a", outcomes=[SendOutcome.timeout(), SendOutcome.timeout()])
        ctrl = _Controller([old], [(1, "net-a")])
        svc = _service(ctrl)
        self.assertFalse(svc.send_seat_colors(COLORS))
        self.assertFalse(svc.send_seat_colors(COLORS))
        self.assertEqual(len(ctrl.notices), 1)
        self.assertIn("MAC-net-a", ctrl.notices[0])

    def test_effect_without_answer_also_stops_further_effects(self):
        old = _Transport("net-a", outcomes=[SendOutcome.timeout()])
        svc = _service(_Controller([old], [(1, "net-a"), (2, "net-a"), (3, "net-a")]))
        self.assertFalse(svc.send_track_fx(0, groups=[1, 3], level=50, duration_ms=1000))
        self.assertFalse(svc.send_track_fx(1, groups=[1], level=50, duration_ms=1000))
        self.assertEqual(len(old.sent), 1)


class PacketTests(unittest.TestCase):
    def test_seat_colors_body(self):
        self.assertEqual(
            build_seat_colors_body(table=4, first=6, colors=[0x112233, 0xAABBCC]),
            bytes([4, 6, 2, 0x11, 0x22, 0x33, 0xAA, 0xBB, 0xCC]),
        )
        self.assertEqual(len(build_seat_colors_body(0, 0, [0] * 6)), LP.MAX_P_SEAT_COLORS)
        for bad in ((16, 0, [0]), (0, 0, []), (0, 0, [0] * 7), (0, 15, [0, 0])):
            with self.assertRaises(ValueError):
                build_seat_colors_body(*bad)

    def test_track_fx_body(self):
        body = build_track_fx_body(seat=5, table=4, tag=300, from_group=8, to_group=2,
                                   style=0, level=102, duration_ms=1600)
        self.assertEqual(body, bytes([0x45, 44, 8, 2, 0, 102, 32]))
        self.assertEqual(len(body), LP.SZ_P_TrackFx)
        longest = build_track_fx_body(0, 0, 0, 1, 1, 0, 1, 60000)
        self.assertEqual(longest[6], 255)

    def test_transport_frames(self):
        sent = []
        t = GatewaySerialTransport.__new__(GatewaySerialTransport)
        t._send_m2n = lambda type_full, recv3, body: sent.append((type_full, recv3, body))
        t.send_seat_colors(table=1, first=0, colors=[1])
        t.send_track_fx(seat=1, table=1, tag=1, from_group=1, to_group=1, style=0, level=1, duration_ms=50)
        self.assertEqual([(s[0], s[1]) for s in sent],
                         [(LP.OPC_SEAT_COLORS, b"\xff" * 3), (LP.OPC_TRACK_FX, b"\xff" * 3)])


if __name__ == "__main__":
    unittest.main()
