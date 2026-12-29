"""A ``cfg.json`` goes only to a node of the same type of board."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock

from racelink.services.ota_service import OTAService
from racelink.services.ota_workflow_service import OTAWorkflowService

from .test_ota_workflow_service import FwUpdateMetaSurfaceTests, _ok_host_wifi, _ok_response, _RecordingTaskManager

# The defaults of the build profiles in RaceLink_WLED.
REV1 = {"SCK": 10, "MISO": 6, "MOSI": 7, "NSS": 8, "DIO1": 3, "BUSY": 4, "RST": 5}
REV4 = {"SCK": 6, "MISO": 5, "MOSI": 4, "NSS": 3, "DIO1": 8, "BUSY": 9, "RST": 7}
REV6 = {"SCK": 9, "MISO": 11, "MOSI": 10, "NSS": 8, "DIO1": 14, "BUSY": 13, "RST": 12}
REV5_ETH = {"SCLK": 13, "MOSI": 11, "MISO": 12, "CS": 14, "RST": 9, "INT": 10}
GATEWAY = "9C139E9E1C10"
FILE = {"id": "1", "name": "file.json", "size": 1, "sha256": "x"}


def cfg(pins=None, eth_pins=None, **settings):
    node = {"groupId": 0, "macFilterPersist": False, "masterLast3": "000000", **settings}
    if pins:
        node["pins"] = dict(pins)
    if eth_pins:
        node["eth_pins"] = dict(eth_pins)
    return {"hw": {"led": {"ins": [{"pin": [2]}]}}, "um": {"RaceLink": node}}


class CfgUploadTests(unittest.TestCase):
    def upload(self, file, node, kind="rf"):
        """Run the upload to one node. ``(error or None, names of the files it got)``"""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "cfg.json")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(file if isinstance(file, str) else json.dumps(file))
        ota = _ok_response()
        ota.wled_read_cfg.side_effect = [node] if isinstance(node, dict) else node
        host = mock.Mock()
        host.sendConfig.return_value = True
        host.transport_for_device.return_value = mock.Mock(ident_mac=GATEWAY, kind=kind)
        result = OTAWorkflowService(
            host_wifi_service=_ok_host_wifi(), ota_service=ota, presets_service=mock.Mock(),
        ).run_firmware_update(
            rl_instance=host, task_manager=_RecordingTaskManager(), devices_provider=lambda: [], macs=["AA:BB"],
            base_url="http://4.3.2.1", fw_info=None,
            presets_info={**FILE, "path": "p.json"}, cfg_info={**FILE, "path": path},
            retries=1, stop_on_error=False, wifi=FwUpdateMetaSurfaceTests.WIFI,
            host_wifi_enable=True, host_wifi_restore=False, skip_validation=False,
        )
        got = [c.kwargs["dest_name"] for c in ota.wled_upload_file.call_args_list]
        return (result["errors"] or [None])[0], got

    def test_same_type_of_board(self):
        for pins in ({"pins": REV4}, {"eth_pins": REV5_ETH}):
            self.assertEqual(self.upload(cfg(**pins, groupId=7), cfg(**pins)), (None, ["presets.json", "cfg.json"]))

    def test_another_type_of_board_gets_nothing(self):
        for file, node, says in (
            (cfg(REV4), cfg(REV6), "another type of board"),
            (cfg(REV6), cfg(REV4), "BUSY 13 instead of 9"),
            (cfg(REV1), cfg(REV4), "another type of board"),
            (cfg(eth_pins=REV5_ETH), cfg(REV4), "from a node with Ethernet, this one has radio"),
            (cfg(REV4), cfg(eth_pins=REV5_ETH), "from a node with radio, this one has Ethernet"),
        ):
            with self.subTest(says):
                error, got = self.upload(file, node)
                self.assertIn(says, error)
                self.assertEqual(got, [])

    def test_nothing_is_sent_when_it_cannot_be_compared(self):
        for node, says in (({"um": {"RaceLink": {}}}, "update its firmware first"), (OSError("timed out"), "timed out")):
            with self.subTest(says):
                error, got = self.upload(cfg(REV4), node)
                self.assertIn(says, error)
                self.assertEqual(got, [])

    def test_a_file_that_pins_the_node_to_another_gateway(self):
        file = cfg(REV4, macFilterPersist=True, masterLast3="A58F88")
        error, got = self.upload(file, cfg(REV4))
        self.assertIn("pins the node to another gateway", error)
        self.assertEqual(got, [])
        for harmless in (cfg(REV4, macFilterPersist=True, masterLast3="9E1C10"),
                         cfg(REV4, macFilterPersist=True), cfg(REV4, masterLast3="A58F88")):
            self.assertIsNone(self.upload(harmless, cfg(REV4))[0])


class CfgFileTests(unittest.TestCase):
    """Refused by ``/api/fw/start``, before a single device is touched."""

    def start(self, content):
        from .test_web_api_routes import _FakeBlueprint, _import_api_module

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "cfg.json")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)
        api = _import_api_module()
        api.jsonify = lambda payload: payload
        api.request.get_json = lambda silent=True: {"macs": ["AABBCC112233"], "doFirmware": False, "doCfg": True, "cfgId": "1"}
        ota = OTAService(host_wifi_service=mock.Mock(), presets_service=mock.Mock())
        ota._uploads["1"] = {"id": "1", "kind": "cfg", "path": path}
        ctx = mock.Mock(services={"ota": ota, "host_wifi": mock.Mock(), "presets": mock.Mock()})
        ctx.tasks.is_running.return_value = False
        ctx.tasks.start.return_value = {"id": 1}
        bp = _FakeBlueprint()
        api.register_api_routes(bp, ctx)
        return bp.routes[("/api/fw/start", ("POST",))](), ctx

    def test_a_file_that_is_not_from_a_racelink_node(self):
        for content in ("no json", "[]", "{}", json.dumps({"um": {}}), json.dumps(cfg())):
            with self.subTest(content):
                answer, ctx = self.start(content)
                self.assertEqual((answer[1], answer[0]["ok"]), (400, False))
                self.assertIn("cfg.json", answer[0]["error"])
                ctx.tasks.start.assert_not_called()

    def test_a_file_of_a_racelink_node(self):
        answer, _ctx = self.start(json.dumps(cfg(REV4)))
        self.assertTrue(answer["ok"])


class ReadCfgTests(unittest.TestCase):
    def test_asks_again_after_a_failure(self):
        ota = OTAService(host_wifi_service=mock.Mock(), presets_service=mock.Mock())
        with mock.patch.object(ota, "http_get_bytes", side_effect=[OSError("reset"), json.dumps(cfg(REV4)).encode()]) as get, \
                mock.patch("time.sleep"):
            self.assertEqual(ota.wled_read_cfg("http://4.3.2.1")["um"]["RaceLink"]["pins"], REV4)
        self.assertEqual(get.call_args_list[0].args[0], "http://4.3.2.1/json/cfg")

    def test_says_why_it_failed(self):
        ota = OTAService(host_wifi_service=mock.Mock(), presets_service=mock.Mock())
        for answers, says in (([OSError("reset")] * 3, "reset"), ([b"busy"] * 3, "settings of the device")):
            with self.subTest(says), mock.patch.object(ota, "http_get_bytes", side_effect=answers), \
                    mock.patch("time.sleep"), self.assertRaisesRegex(RuntimeError, says):
                ota.wled_read_cfg("http://4.3.2.1")
