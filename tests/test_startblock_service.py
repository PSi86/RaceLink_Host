import unittest
from types import SimpleNamespace

from racelink.domain import RL_Device, RL_Dev_Type
from racelink.services.startblock_service import StartblockService


class FakeStreamService:
    def __init__(self, silent=lambda _call: ()):
        self.calls = []
        self.silent = silent  # addresses that do not answer the n-th message

    def send_stream(self, payload, groupId=None, device=None, expected_devices=None):
        self.calls.append(
            {
                "payload": payload,
                "groupId": groupId,
                "device": device,
                "expected_devices": expected_devices,
            }
        )
        asked = [device.addr] if device else [dev.addr for dev in expected_devices]
        silent = [addr for addr in asked if addr in self.silent(len(self.calls))]
        return {"expected": len(asked), "acked": len(asked) - len(silent), "silent": silent}


class FakeRepo:
    def __init__(self, items):
        self._items = items

    def list(self):
        return self._items


class FakeSource:
    def get_current_heat_slot_list(self):
        return [
            (0, "Alpha", "R1"),
            (1, "Bravo", "R2"),
            (2, "Charlie", "R3"),
        ]


class FakeController:
    def __init__(self, devices=None):
        self._host_api = SimpleNamespace(event_source=FakeSource())
        self.saved = []
        self.send_config_calls = []
        self._devices = devices or []

    @property
    def device_repository(self):
        return FakeRepo(self._devices)

    def _require_transport(self, _context):
        return True

    def sendConfig(self, **kwargs):
        self.send_config_calls.append(kwargs)
        return True

    def save_to_db(self, args, scopes=None):
        self.saved.append((args, scopes))


class StartblockServiceTests(unittest.TestCase):
    def test_send_startblock_config_updates_specials_and_persists(self):
        device = RL_Device(
            "AABBCCDDEEFF",
            RL_Dev_Type.NODE_WLED_STARTBLOCK_REV3,
            "SB",
            caps=RL_Dev_Type.NODE_WLED_STARTBLOCK_REV3,
        )
        controller = FakeController([device])
        stream_service = FakeStreamService()
        service = StartblockService(controller, stream_service)

        result = service.send_startblock_config(
            target_device=device,
            params={"startblock_slots": 3, "startblock_first_slot": 2},
        )

        self.assertTrue(result)
        self.assertEqual(len(controller.send_config_calls), 2)
        self.assertEqual(device.specials["startblock_slots"], 3)
        self.assertEqual(device.specials["startblock_first_slot"], 2)
        from racelink.domain import state_scope

        self.assertEqual(len(controller.saved), 1)
        args, scopes = controller.saved[0]
        self.assertEqual(args, {"manual": True})
        self.assertEqual(set(scopes or set()), {state_scope.DEVICE_SPECIALS})

    def _sb_device(self, addr, name, *, group, slots=None, first=None):
        dev = RL_Device(
            addr,
            RL_Dev_Type.NODE_WLED_STARTBLOCK_REV3,
            name,
            caps=RL_Dev_Type.NODE_WLED_STARTBLOCK_REV3,
        )
        dev.groupId = group
        if slots is not None:
            dev.specials["startblock_slots"] = slots
        if first is not None:
            dev.specials["startblock_first_slot"] = first
        return dev

    def test_send_startblock_control_group_mode_default_specials_sends_all_slots(self):
        # A startblock device with no slot config defaults to all 8 slots —
        # historical behaviour preserved.
        dev = self._sb_device("AABBCCDDEEFF", "SB", group=7)
        controller = FakeController([dev])
        stream_service = FakeStreamService()
        service = StartblockService(controller, stream_service)

        result = service.send_startblock_control(target_group=7)

        self.assertEqual(result["mode"], "group")
        self.assertEqual(result["groupId"], 7)
        self.assertEqual(len(stream_service.calls), 8)
        # Each slot is broadcast to the group (groupId set, no unicast device),
        # with the lone covering device as the expected-ACK set.
        self.assertTrue(all(call["groupId"] == 7 for call in stream_service.calls))
        self.assertTrue(all(call["device"] is None for call in stream_service.calls))
        self.assertTrue(all(call["expected_devices"] == [dev] for call in stream_service.calls))
        self.assertEqual(stream_service.calls[0]["payload"][5:], b"ALPHA")
        self.assertEqual(stream_service.calls[1]["payload"][5:], b"BRAVO")

    def test_send_startblock_control_group_mode_broadcasts_with_per_slot_expected_set(self):
        # Two devices cover slots 1-2 and 3-4 → those 4 slots broadcast to the
        # group, each expecting an ACK only from the device(s) covering it.
        dev_a = self._sb_device("AABBCCDDEEFF", "SB-A", group=7, slots=2, first=1)
        dev_b = self._sb_device("001122334455", "SB-B", group=7, slots=2, first=3)
        controller = FakeController([dev_a, dev_b])
        stream_service = FakeStreamService()
        service = StartblockService(controller, stream_service)

        result = service.send_startblock_control(target_group=7)

        self.assertEqual(result["mode"], "group")
        self.assertEqual([c["payload"][1] for c in stream_service.calls], [1, 2, 3, 4])
        self.assertEqual(len(stream_service.calls), 4)
        self.assertTrue(all(call["groupId"] == 7 for call in stream_service.calls))
        # slots 1-2 expect dev_a, slots 3-4 expect dev_b.
        self.assertEqual(
            [c["expected_devices"] for c in stream_service.calls],
            [[dev_a], [dev_a], [dev_b], [dev_b]],
        )

    def test_send_startblock_control_group_mode_shared_slot_range_broadcasts_once_per_slot(self):
        # Four devices ALL configured slots=4/first=1 (each shows slots 1-4):
        # each slot is broadcast ONCE (not unicast 4x), and every covering
        # device is in that slot's expected-ACK set.
        devs = [
            self._sb_device(mac, name, group=7, slots=4, first=1)
            for mac, name in (
                ("AABBCCDDEE01", "SB1"), ("AABBCCDDEE02", "SB2"),
                ("AABBCCDDEE03", "SB3"), ("AABBCCDDEE04", "SB4"),
            )
        ]
        controller = FakeController(devs)
        stream_service = FakeStreamService()
        service = StartblockService(controller, stream_service)

        result = service.send_startblock_control(target_group=7)

        self.assertEqual(result["mode"], "group")
        # 4 covered slots → 4 broadcasts, NOT 16 unicasts.
        self.assertEqual(len(stream_service.calls), 4)
        self.assertEqual([c["payload"][1] for c in stream_service.calls], [1, 2, 3, 4])
        self.assertTrue(all(call["groupId"] == 7 for call in stream_service.calls))
        self.assertTrue(all(call["device"] is None for call in stream_service.calls))
        for call in stream_service.calls:
            self.assertEqual(call["expected_devices"], devs)

    def test_send_startblock_control_group_mode_no_startblock_device_sends_nothing(self):
        # A device in the group that isn't STARTBLOCK-capable doesn't drive
        # any slots → nothing streams (no blind 8-slot fan-out).
        plain = RL_Device("AABBCCDDEEFF", RL_Dev_Type.NODE_WLED_REV5, "WLED")
        plain.groupId = 7
        controller = FakeController([plain])
        stream_service = FakeStreamService()
        service = StartblockService(controller, stream_service)

        result = service.send_startblock_control(target_group=7)

        self.assertEqual(result["mode"], "group")
        self.assertEqual(stream_service.calls, [])

    def test_send_startblock_control_maps_slots_to_matching_devices(self):
        dev_a = RL_Device(
            "AABBCCDDEEFF",
            RL_Dev_Type.NODE_WLED_STARTBLOCK_REV3,
            "SB-A",
            caps=RL_Dev_Type.NODE_WLED_STARTBLOCK_REV3,
        )
        dev_b = RL_Device(
            "001122334455",
            RL_Dev_Type.NODE_WLED_STARTBLOCK_REV3,
            "SB-B",
            caps=RL_Dev_Type.NODE_WLED_STARTBLOCK_REV3,
        )
        dev_a.specials["startblock_slots"] = 2
        dev_a.specials["startblock_first_slot"] = 1
        dev_b.specials["startblock_slots"] = 2
        dev_b.specials["startblock_first_slot"] = 3

        controller = FakeController([dev_a, dev_b])
        stream_service = FakeStreamService()
        service = StartblockService(controller, stream_service)

        result = service.send_startblock_control()

        self.assertEqual(result["mode"], "unicast")
        self.assertEqual(len(stream_service.calls), 4)
        self.assertIs(stream_service.calls[0]["device"], dev_a)
        self.assertIs(stream_service.calls[1]["device"], dev_a)
        self.assertIs(stream_service.calls[2]["device"], dev_b)
        self.assertIs(stream_service.calls[3]["device"], dev_b)
        self.assertEqual([d["device"] for d in result["devices"]], [dev_a.addr, dev_b.addr])
        self.assertEqual(result["devices"][0]["first"], 1)
        self.assertEqual(result["devices"][1]["first"], 3)

    def test_normalize_slot_list_accepts_tuples_and_dicts(self):
        controller = FakeController()
        stream_service = FakeStreamService()
        service = StartblockService(controller, stream_service)

        result = service.normalize_slot_list(
            [
                (1, "Pilot A", "R1"),
                {"slot": 2, "callsign": "Pilot B", "racechannel": "R2"},
            ]
        )

        self.assertEqual(
            result,
            [
                (1, "Pilot A", "R1"),
                (2, "Pilot B", "R2"),
            ],
        )

    def _control(self, stream, *, slots=8, count=1, **target):
        blocks = []
        for number in range(count):
            block = RL_Device(
                f"AABBCCDDEE{number:02X}", RL_Dev_Type.NODE_WLED_STARTBLOCK_REV3, f"SB {number}",
                caps=RL_Dev_Type.NODE_WLED_STARTBLOCK_REV3,
            )
            block.groupId = 7
            block.specials = {"startblock_slots": slots, "startblock_first_slot": 1}
            blocks.append(block)
        return StartblockService(FakeController(blocks), stream).send_startblock_control(**target)

    def test_a_confirmed_control_has_no_problem(self):
        for target in ({"target_group": 7}, {}):
            with self.subTest(target):
                self.assertIsNone(self._control(FakeStreamService(), **target)["problem"])

    def test_a_missing_confirmation_names_start_block_and_slots(self):
        stream = FakeStreamService(lambda call: ["AABBCCDDEE00"] if call in (2, 3) else [])
        for target in ({"target_group": 7}, {}):
            with self.subTest(target):
                stream.calls.clear()
                self.assertEqual(
                    self._control(stream, slots=4, **target)["problem"], "no confirmation from SB 0 for slots 2, 3")

    def test_only_the_silent_one_of_several_is_named(self):
        stream = FakeStreamService(lambda _call: ["AABBCCDDEE01"])
        self.assertEqual(self._control(stream, slots=1, count=2, target_group=7)["problem"],
                         "no confirmation from SB 1 for slot 1")
        stream = FakeStreamService(lambda call: ["AABBCCDDEE00"] if call == 1 else ["AABBCCDDEE00", "AABBCCDDEE01"])
        self.assertEqual(self._control(stream, slots=2, count=2, target_group=7)["problem"],
                         "no confirmation from SB 0 for slots 1, 2, from SB 1 for slot 2")

    def test_without_a_start_block_nothing_arrives(self):
        self.assertEqual(self._control(FakeStreamService(), count=0, target_group=7)["problem"], "there is no start block")

    def test_without_a_gateway_there_are_no_details(self):
        service = StartblockService(FakeController(), FakeStreamService())
        service.controller._require_transport = lambda _context: False
        self.assertEqual(service.send_startblock_control(target_group=7), {})


if __name__ == "__main__":
    unittest.main()
