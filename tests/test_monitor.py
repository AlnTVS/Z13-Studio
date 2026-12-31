import unittest
from unittest.mock import patch

from monitor_backend import MISSING, read_monitor


STATUS = """APU:     45°C
Fans:    0 RPM, mode: auto
Profile: custom (platform: balanced)
Power:   AC
TDP:     52W (PL1) / 71W (PL2) / 70W (PL3)
Battery: 79% (limit: 80%)
"""


class MonitorTests(unittest.TestCase):
    def test_summary_keeps_zero_rpm_and_separates_profile_names(self):
        with patch("monitor_backend._command", return_value=STATUS) as command, patch(
            "monitor_backend._daemon_state", side_effect=FileNotFoundError
        ):
            result = read_monitor(full=False)
        command.assert_called_once_with(["z13ctl", "status"], timeout=2)
        self.assertEqual(result.values["rpm"], "0\u00a0об/мин")
        self.assertEqual(result.values["profile"], "custom")
        self.assertEqual(result.values["firmware_profile"], "Сбалансированный")
        self.assertEqual(result.values["pl2"], "71\u00a0Вт")

    def test_optional_details_keep_disabled_distinct_from_unavailable(self):
        outputs = {
            "--version": "z13ctl version 1.4.4",
            "list": "/dev/hidraw4 keyboard [Aura/0x5d confirmed]",
        }
        socket_outputs = {
            "autoswitch-get": ('{"enabled":false,"on_ac":true,"source_known":true,"battery":"gaming"}', ""),
            "profile-get": ("balanced", ""),
            "batterylimit-get": ("80", ""),
            "bootsound-get": ("0", ""),
            "paneloverdrive-get": ("1", ""),
        }

        def command(args, *, timeout):
            if args[1] == "undervolt":
                raise RuntimeError("Curve Optimizer not available")
            return outputs[args[1]]

        state = {
            "profile": "custom",
            "custom_profiles": {"custom": {"undervolt": {"cpu_co": -20}}},
            "fan_curve": {"mode": 2, "points": [{"temp": 48, "pwm": 2}]},
            "tdp_limits": {"backend": "asus-armoury", "pl1": {"min": 28, "max": 80}, "safe_max": 75},
            "tdp": {"apu_sppt": 0, "platform_sppt": 0},
            "lighting": {"enabled": False},
        }
        with patch("monitor_backend._command", side_effect=command), patch(
            "monitor_backend._daemon_state", return_value=state
        ), patch("monitor_backend._daemon_value", side_effect=socket_outputs.__getitem__), patch(
            "monitor_backend._charge", return_value=79
        ):
            result = read_monitor(full=True)
        self.assertFalse(result.failed)
        self.assertEqual(result.values["boot_sound"], "Выключено")
        self.assertEqual(result.values["auto"], "Выключено")
        self.assertEqual(result.values["auto_battery"], "gaming")
        self.assertEqual(result.values["apu_sppt"], "Драйвер не предоставляет")
        self.assertEqual(result.values["keyboard"], "Выключена")
        self.assertEqual(result.values["lightbar"], "Зона Aura недоступна.")
        self.assertEqual(result.values["co_state"].split()[1], "ryzen_smu")
        self.assertEqual(result.lists["curve"], [("1.  48\u00a0°C", "2\u00a0/\u00a0255   ·   0\u00a0%")])
        self.assertEqual(result.lists["profiles"], [("custom · активен", "Curve Optimizer -20")])

    def test_command_error_leaves_a_localized_message(self):
        with patch("monitor_backend._command", side_effect=RuntimeError("Команда z13ctl не установлена.")), patch(
            "monitor_backend._daemon_state", side_effect=FileNotFoundError
        ):
            result = read_monitor(full=True)
        self.assertTrue(result.failed)
        self.assertEqual(result.values, {"status_error": "z13ctl не установлен."})
        self.assertNotIn("charge", result.values)

    def test_na_fields_and_missing_power_source(self):
        status = "APU: N/A\nFans: N/A\nProfile: unknown\nTDP: N/A\nBattery: N/A\n"
        with patch("monitor_backend._command", return_value=status), patch(
            "monitor_backend._daemon_state", side_effect=FileNotFoundError
        ):
            result = read_monitor(full=False)
        for key in ("temperature", "rpm", "profile", "firmware_profile", "source", "pl1", "charge"):
            self.assertEqual(result.values[key], MISSING)

    def test_controller_guard_suppresses_stale_tdp_and_direct_battery_read(self):
        state = {"temperature": 42, "profile": "balanced", "tdp": {"pl1_spl": 80}, "battery_limit": 80}
        responses = {
            "autoswitch-get": ('{"enabled":false,"source_known":false}', ""),
            "profile-get": ("balanced", ""),
        }
        with patch("monitor_backend._daemon_state", return_value=state), patch(
            "monitor_backend._daemon_value", side_effect=responses.__getitem__
        ), patch("monitor_backend._charge") as charge, patch("monitor_backend._command") as command:
            result = read_monitor(full=False)
        charge.assert_not_called()
        command.assert_not_called()
        for key in ("charge", "charge_limit", "pl1", "source", "rpm"):
            self.assertEqual(result.values[key], MISSING)
        self.assertEqual(result.values["temperature"], "42\u00a0°C")

    def test_daemon_timeout_never_falls_back_to_direct_cli(self):
        with patch("monitor_backend._daemon_state", side_effect=TimeoutError), patch(
            "monitor_backend._command"
        ) as command:
            result = read_monitor(full=True)
        command.assert_not_called()
        self.assertTrue(result.failed)
        self.assertIn("не ответила", result.values["status_error"])
