import unittest

from racelink.services import build_startblock_payload_v1


class StartblockPayloadTests(unittest.TestCase):
    def test_startblock_payload_encodes_header_and_name(self):
        payload = build_startblock_payload_v1(slot=3, channel_label="R1", pilot_name="Pilot 42")

        self.assertEqual(payload[0], 0x01)
        self.assertEqual(payload[1], 3)
        self.assertEqual(payload[2:4], b"R1")
        self.assertEqual(payload[4], len(payload[5:]))
        self.assertEqual(payload[5:], b"PILOT 42")

    def test_startblock_payload_normalizes_and_truncates_channel(self):
        payload = build_startblock_payload_v1(slot=255, channel_label="abc", pilot_name="pilot")

        self.assertEqual(payload[1], 255)
        self.assertEqual(payload[2:4], b"AB")
        self.assertEqual(payload[5:], b"PILOT")

    def test_letters_the_display_does_not_have(self):
        """The start block shows A to Z, digits and a few signs. No letter of a
        name may turn into a gap."""
        for name, shown in {
            "J\u00f6rg": "JOERG", "M\u00fcller": "MUELLER", "\u00c4nne Wei\u00df": "AENNE WEISS",
            "Jo\u0308rg": "JOERG",  # the same letter, written as o and two dots
            "Andr\u00e9": "ANDRE", "Fran\u00e7ois": "FRANCOIS", "\u00c5sa": "ASA",
            "S\u00f8ren": "SOREN", "\u0141ukasz": "LUKASZ", "\u00c6gir": "AEGIR",
            "Pilot_4-2.0+": "PILOT_4-2.0+", "a / b": "A B",
        }.items():
            payload = build_startblock_payload_v1(slot=1, channel_label="R1", pilot_name=name)
            self.assertEqual(payload[5:].decode("ascii"), shown, name)
            self.assertEqual(payload[4], len(shown), name)


if __name__ == "__main__":
    unittest.main()
