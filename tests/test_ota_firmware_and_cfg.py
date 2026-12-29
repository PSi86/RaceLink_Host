"""Firmware and ``cfg.json`` in one update.

WLED restarts after either of them, and its access point is gone then. The
simulated node does the same.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock

from racelink.services.ota_workflow_service import OTAWorkflowService

from .test_node_cfg_file import FILE, GATEWAY, REV4, REV6, cfg
from . import test_ota_workflow_service as workflow_tests

BSSID = "90:70:69:21:E4:15"


class Node:
    """Its access point answers only between switching it on and the next restart."""

    def __init__(self, settings, after_firmware=None):
        self.settings = settings
        self.after_firmware = after_firmware or settings
        self.ap = self.announced = self.dead = False
        self.log = []

    def restart(self):
        self.ap = False
        self.announced = not self.dead

    def need_ap(self, *_args, **_kwargs):
        if not self.ap:
            raise OSError("connection refused")

    def firmware(self, *_args, **_kwargs):
        self.need_ap()
        self.log.append("firmware")
        self.settings = self.after_firmware
        self.restart()

    def file(self, _url, _path, *, timeout_s, dest_name):
        self.need_ap()
        self.log.append(dest_name)
        if dest_name == "cfg.json":
            self.restart()

    def send_config(self, option, data0=0, **_kwargs):
        if self.dead:
            return False
        self.ap = bool(data0)
        self.log.append("AP on" if data0 else "AP off")
        return True

    def read(self, _url):
        self.need_ap()
        return self.settings

    def identify(self, _mac, timeout_s):
        self.log.append("back")
        return self.announced

    def forget_identify(self, _mac):
        self.announced = False


class FirmwareAndCfgTests(unittest.TestCase):
    def update(self, node, file, *, firmware=True, presets=False, macs=("AA:BB",), bssids=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "cfg.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(file, fh)
        ota = mock.Mock()
        ota.expected_mac_hex.side_effect = str
        ota.expected_softap_bssid.return_value = ""
        ota.wait_for_expected_node.side_effect = lambda *_a, **_kw: {"mac": "x"} if node.ap else None
        ota.wled_read_cfg.side_effect = node.read
        ota.wled_upload_file.side_effect = node.file
        ota.wled_upload_firmware.side_effect = node.firmware
        host = mock.Mock()
        host.sendConfig.side_effect = node.send_config
        host.transport_for_device.return_value = mock.Mock(ident_mac=GATEWAY, kind="rf")
        host.gateway_service.wait_for_identify.side_effect = node.identify
        host.gateway_service.clear_identify.side_effect = node.forget_identify
        self.wifi = workflow_tests._ok_host_wifi()
        self.wifi.active_bssid.side_effect = bssids or [BSSID] * 4
        self.tasks = workflow_tests._RecordingTaskManager()
        self.result = OTAWorkflowService(
            host_wifi_service=self.wifi, ota_service=ota, presets_service=mock.Mock(),
        ).run_firmware_update(
            rl_instance=host, task_manager=self.tasks, devices_provider=lambda: [], macs=list(macs),
            base_url="http://4.3.2.1", fw_info={**FILE, "path": "f.bin"} if firmware else None,
            presets_info={**FILE, "path": "p.json"} if presets else None, cfg_info={**FILE, "path": path},
            retries=1, stop_on_error=False, wifi=workflow_tests.FwUpdateMetaSurfaceTests.WIFI,
            host_wifi_enable=True, host_wifi_restore=False, skip_validation=False,
        )
        return (self.result["errors"] or [None])[0]

    def test_both_arrive(self):
        """The firmware first: an older one may drop settings it does not know."""
        node = Node(cfg(REV4))
        self.assertIsNone(self.update(node, cfg(REV4), presets=True))
        self.assertEqual(node.log, [
            "AP on", "presets.json", "firmware", "back", "AP on", "cfg.json", "back"])
        self.assertTrue(self.result["devices"][0]["ok"])

    def test_the_second_time_it_looks_for_the_same_access_point(self):
        node = Node(cfg(REV4))
        self.update(node, cfg(REV4))
        first, second = self.wifi.connect_ap.call_args_list
        self.assertEqual((second.kwargs["bssid"], second.kwargs["avoid_bssid"]), (BSSID, ""))
        self.assertEqual(first.kwargs["avoid_bssid"], "")
        self.assertEqual(self.wifi.disconnect_iface_fast.call_count, 2)

    def test_never_the_access_point_of_the_device_before(self):
        node = Node(cfg(REV4))
        self.update(node, cfg(REV4), macs=("AA:BB", "CC:DD"), bssids=[BSSID, BSSID, "", ""])
        again = self.wifi.connect_ap.call_args_list[3]
        self.assertNotEqual(again.kwargs["bssid"], BSSID)
        self.assertEqual(again.kwargs["avoid_bssid"], BSSID)

    def test_a_cfg_alone_needs_one_connection(self):
        node = Node(cfg(REV4))
        self.assertIsNone(self.update(node, cfg(REV4), firmware=False))
        self.assertEqual(node.log, ["AP on", "cfg.json", "back"])

    def test_the_wrong_cfg_stops_it_before_the_firmware(self):
        node = Node(cfg(REV4))
        self.assertIn("nothing was uploaded", self.update(node, cfg(REV6)))
        self.assertEqual(node.log, ["AP on", "AP off"])

    def test_a_node_that_tells_its_pins_only_with_the_new_firmware(self):
        old = {"um": {"RaceLink": {}}}
        node = Node(old, after_firmware=cfg(REV4))
        self.assertIsNone(self.update(node, cfg(REV4)))
        self.assertIn("cfg.json", node.log)
        node = Node(old, after_firmware=cfg(REV4))
        error = self.update(node, cfg(REV6))
        self.assertIn("the firmware is installed, the cfg.json is not", error)
        self.assertIn("another type of board", error)
        self.assertNotIn("nothing was uploaded", error)
        self.assertNotIn("cfg.json", node.log)
        self.assertEqual(node.log[-1], "AP off")

    def test_a_failed_firmware_leaves_the_settings_alone(self):
        node = Node(cfg(REV4))
        with mock.patch.object(node, "firmware", side_effect=OSError("HTTP 500")):
            error = self.update(node, cfg(REV4))
        self.assertIn("HTTP 500", error)
        self.assertIn("the cfg.json was not uploaded", error)
        self.assertEqual(node.log, ["AP on", "AP off"])

    def test_a_node_that_does_not_come_back(self):
        node = Node(cfg(REV4))
        restart = node.restart

        def die():
            node.dead = True
            restart()

        with mock.patch.object(node, "restart", die):
            error = self.update(node, cfg(REV4))
        self.assertIn("the firmware is installed, the cfg.json is not", error)
        self.assertFalse(self.result["devices"][0]["ok"])
        self.assertNotIn("ok", [m["deviceState"]["AA:BB"] for m in self.tasks.metas if "deviceState" in m])


if __name__ == "__main__":
    unittest.main()
