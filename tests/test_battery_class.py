"""Which devices the low-battery warning is about."""

import unittest

from racelink.services.host_settings_service import HostSettingsService


class _Options:
    def _option(self, _key, default):
        return default


class BatteryClassTests(unittest.TestCase):
    def setUp(self):
        self.settings = HostSettingsService(_Options())

    def test_a_device_without_a_battery_has_no_low_one(self):
        # 784 mV: measured on an Ethernet node on USB.
        for voltage in (None, 0, 784, 3299):
            with self.subTest(voltage):
                self.assertEqual(self.settings.classify_voltage(voltage), "unknown")
                self.assertFalse(self.settings.is_low(voltage))

    def test_an_empty_pack_is_low(self):
        for voltage, pack in ((3300, "2s"), (5000, "2s"), (6799, "2s"), (12000, "6s"), (20399, "6s")):
            with self.subTest(voltage):
                self.assertEqual(self.settings.classify_voltage(voltage), pack)
                self.assertTrue(self.settings.is_low(voltage))

    def test_a_charged_pack_is_not_low(self):
        for voltage in (6800, 8400, 20400, 25200):
            with self.subTest(voltage):
                self.assertFalse(self.settings.is_low(voltage))


if __name__ == "__main__":
    unittest.main()
