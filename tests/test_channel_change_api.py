"""``POST /api/networks/<id>/migrate``: the stored network says what its gateway
runs on, at every moment and however the change ends."""

from __future__ import annotations

import unittest
from unittest import mock

from racelink.domain.rf_channels import channel_rf_config
from racelink.services import rf_migration_service

from .test_group_restore import GW_A, NODE_1, NODE_2, wait_for
from .test_progress import ProgressRadio
from .test_stable_group_numbers import StableGroupNumbers


class ChannelChangeApiTests(StableGroupNumbers):
    def setUp(self):
        super().setUp()
        self.net_a.region, self.net_a.channel_id = "EU868", 1
        self.net_a.rf_config = channel_rf_config("EU868", 1)
        self.net_b.rf_config = channel_rf_config("EU868", 2)
        self.gateway_takes_it = True
        for patch in (
            mock.patch.object(rf_migration_service, "_REBOOT_WAIT_S", 0.01),
            mock.patch.object(self.host.gateway_service, "set_gateway_rf_config",
                              lambda *_a, **_kw: {"ok": self.gateway_takes_it, "error": "timeout"}),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def attach(self, nodes):
        radio = ProgressRadio(GW_A, nodes)
        self.host._attach_transport(radio)
        self.host.gateway_bind_service.get(GW_A).rf_config_actual = dict(self.net_a.rf_config)
        return radio

    def migrate(self, network_id="net-a", **body):
        self.api.request.get_json = lambda silent=True: body
        answer = self.bp.routes[("/api/networks/<network_id>/migrate", ("POST",))](network_id)
        if not isinstance(answer, dict):
            return answer
        self.assertTrue(wait_for(lambda: not self.tasks.is_running(), 10))
        return self.tasks.snapshot()["result"]

    def of_the_network(self):
        return self.net_a.region, self.net_a.channel_id, self.net_a.rf_config["freq_hz"]

    def test_the_network_gets_the_channel_with_its_gateway(self):
        self.device(NODE_1, 3)
        self.attach({NODE_1: 3})
        self.net_a.channel_id = None  # "custom" until now
        self.assertTrue(self.migrate(channel_id=3)["ok"])
        self.assertEqual(self.of_the_network(), ("EU868", 3, 866_600_000))

    def test_nothing_is_stored_when_a_device_is_missing(self):
        self.device(NODE_1, 3)
        self.attach({})
        self.assertEqual(self.migrate(channel_id=3, stop_if_missing=True)["missing"], [NODE_1])
        self.assertEqual(self.of_the_network(), ("EU868", 1, 867_700_000))

    def test_the_gateway_does_not_take_it(self):
        """The devices that have moved are not asked about in the next attempt."""
        for mac in (NODE_1, NODE_2):
            self.device(mac, 3)
        radio = self.attach({NODE_1: 3, NODE_2: 3})
        self.gateway_takes_it = False
        self.assertEqual(self.migrate(channel_id=3)["stage"], "gateway-migration-failed")
        self.assertEqual(self.of_the_network(), ("EU868", 1, 867_700_000))
        radio.nodes.clear()  # on the new channel, out of reach
        self.gateway_takes_it = True
        again = self.migrate(channel_id=3, stop_if_missing=True)
        self.assertEqual((again["stage"], again["missing"]), ("done", []))
        self.assertEqual(self.of_the_network(), ("EU868", 3, 866_600_000))

    def test_what_is_refused_at_once(self):
        """The channel of another network was accepted here."""
        self.attach({})
        for status, network_id, body in (
            (400, "net-a", {"channel_id": 2}),
            (400, "net-a", {"target_rf_config": channel_rf_config("EU868", 2)}),
            (400, "net-a", {"channel_id": 99}),
            (400, "net-a", {}),
            (404, "no-such", {"channel_id": 3}),
        ):
            with self.subTest(body=body, network_id=network_id):
                answer, code = self.migrate(network_id, **body)
                self.assertEqual((answer["ok"], code), (False, status))
        self.assertEqual(self.of_the_network(), ("EU868", 1, 867_700_000))


if __name__ == "__main__":
    unittest.main()
