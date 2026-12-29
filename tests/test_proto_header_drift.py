"""Regression: the headers RaceLink shares between its repositories must
have the same content everywhere.

Each header has **one owner**. A change is made there and copied to the
other repositories:

* ``racelink_proto.h`` belongs to this repository. It is the wire format;
  ``gen_racelink_proto_py.py`` turns it into
  ``racelink/racelink_proto_auto.py``.
* The other shared headers belong to ``RaceLink_WLED``, the firmware that
  uses them: ``racelink_indicators.h``, ``racelink_headless.h``,
  ``racelink_transport_core.h`` and ``racelink_transport_common.h``.

This repository carries a copy of ``racelink_indicators.h``, because
``racelink/domain/indicators.py`` mirrors its ids. The other firmware
headers have no consumer here and must not appear.

``racelink_transport_eth.h`` and ``racelink_w5500_udp.h`` exist in
``RaceLink_WLED`` only and have no copy to compare.

Line endings are normalized to LF before the comparison, so a CRLF
checkout does not count as a difference.

The other repositories are expected next to this one. When one of them is
not there (a CI checkout of the Host alone), its comparisons are skipped.
"""

from __future__ import annotations

import pathlib
import re
import unittest

from racelink.domain.indicators import IndicatorType

ROOT = pathlib.Path(__file__).resolve().parents[1]

LOCATIONS = {
    "RaceLink_Host": ROOT,
    "RaceLink_WLED": ROOT.parent / "RaceLink_WLED",
    "RaceLink_Gateway": ROOT.parent / "RaceLink_Gateway" / "src",
}

# header -> (owner, repositories with a copy)
SHARED_HEADERS = {
    "racelink_proto.h": ("RaceLink_Host", ("RaceLink_WLED", "RaceLink_Gateway")),
    "racelink_indicators.h": ("RaceLink_WLED", ("RaceLink_Host", "RaceLink_Gateway")),
    "racelink_headless.h": ("RaceLink_WLED", ("RaceLink_Gateway",)),
    "racelink_transport_core.h": ("RaceLink_WLED", ("RaceLink_Gateway",)),
    "racelink_transport_common.h": ("RaceLink_WLED", ("RaceLink_Gateway",)),
}

# In RaceLink_WLED only. Listed so that a copy here is noticed.
WLED_ONLY_HEADERS = ("racelink_transport_eth.h", "racelink_w5500_udp.h")


def _content(path: pathlib.Path) -> bytes:
    return path.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")


class ProtoHeaderDriftTests(unittest.TestCase):

    def test_host_carries_exactly_its_headers(self):
        for header, (owner, copies) in SHARED_HEADERS.items():
            with self.subTest(header=header):
                expected = "RaceLink_Host" in (owner, *copies)
                self.assertEqual(
                    (ROOT / header).is_file(), expected,
                    f"{header} {'is missing' if expected else 'has no consumer'} "
                    f"in RaceLink_Host",
                )
        for header in WLED_ONLY_HEADERS:
            with self.subTest(header=header):
                self.assertFalse((ROOT / header).is_file())

    def test_copies_match_their_owner(self):
        compared = 0
        for header, (owner, copies) in SHARED_HEADERS.items():
            for repository in copies:
                source = LOCATIONS[owner] / header
                copy = LOCATIONS[repository] / header
                if not LOCATIONS[owner].is_dir() or not LOCATIONS[repository].is_dir():
                    continue
                with self.subTest(header=header, copy=repository):
                    self.assertTrue(source.is_file(), f"{owner} has no {header}")
                    self.assertTrue(copy.is_file(), f"{repository} has no {header}")
                    # Not assertEqual on the content: its message would be the
                    # whole file.
                    self.assertTrue(
                        _content(source) == _content(copy),
                        f"{header} in {repository} differs from {owner}, which "
                        f"owns it. Change it there and copy {source} to {copy}.",
                    )
                compared += 1
        if not compared:
            self.skipTest("no other RaceLink repository next to this one")

    def test_indicator_ids_match_the_header(self):
        header = (ROOT / "racelink_indicators.h").read_text(encoding="utf-8")
        ids = {
            name: int(value)
            for name, value in re.findall(r"^\s*IND_(\w+)\s*=\s*(\d+)\s*,", header, re.M)
        }
        self.assertTrue(ids)
        for indicator in IndicatorType:
            with self.subTest(indicator=indicator.name):
                self.assertEqual(ids.get(indicator.name), int(indicator))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
