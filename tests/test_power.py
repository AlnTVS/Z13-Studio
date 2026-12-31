from copy import deepcopy
import json
import unittest
from unittest.mock import call, patch

from power_backend import (Autoswitch, FAN_AUTO, FAN_CUSTOM, HIGH_TDP_CURVE, Limits, PowerBackend,
                           PowerError, _DesktopProfiles, floor_pwm, profile_name, validate_curve, validate_tdp)


class PowerValidation(unittest.TestCase):
    def test_tdp_uses_independent_ranges_and_stock_order(self):
        limits = Limits(((28, 80), (32, 92), (45, 93)), 75)
        validate_tdp((52, 71, 70), limits)
        validate_tdp((80, 32, 45), limits, force=True)
        with self.assertRaises(PowerError):
            validate_tdp((80, 71, 70), limits)
        with self.assertRaises(PowerError):
            validate_tdp((52, 71, 44), limits)

    def test_curve_rejects_repeated_temperature_falling_pwm_and_low_floor(self):
        validate_curve(HIGH_TDP_CURVE, 80)
        self.assertEqual(floor_pwm(55), 152)
        self.assertEqual(floor_pwm(100), 255)
        with self.assertRaises(PowerError):
            validate_curve(HIGH_TDP_CURVE[:1] + ((30, 127),) + HIGH_TDP_CURVE[2:])
        with self.assertRaises(PowerError):
            validate_curve(HIGH_TDP_CURVE[:1] + ((40, 126),) + HIGH_TDP_CURVE[2:])
        with self.assertRaises(PowerError):
            validate_curve(HIGH_TDP_CURVE[:-1] + ((80, 254),), 80)

    def test_profile_names(self):
        self.assertEqual(profile_name("  battery_20 "), "battery_20")
        for invalid in ("", "Тихий", "Gaming", "balanced", "custom", "a b", "a" * 33):
            with self.subTest(invalid=invalid), self.assertRaises(PowerError):
                profile_name(invalid)

    def test_exact_socket_commands(self):
        backend = PowerBackend()
        limits = Limits(((28, 80), (32, 92), (45, 93)), 75)
        with patch.object(backend, "_request") as request:
            backend.set_tdp("gaming", (75, 92, 82), limits, False)
            self.assertEqual(request.call_args_list, [
                call("profile-list"),
                call("tdp", profile="gaming", set="75", pl2="92", pl3="82", force=False),
            ])
        with patch.object(backend, "_request") as request:
            backend.set_curve("custom", HIGH_TDP_CURVE, 75, 75)
            self.assertEqual(request.call_args_list, [
                call("profile-list"),
                call("fancurve", profile="custom", set="30:127,40:127,50:140,60:165,65:190,70:215,75:235,80:255"),
            ])

    def test_scoped_write_never_reaches_a_daemon_without_profiles(self):
        backend = PowerBackend()
        with patch.object(backend, "_request", side_effect=PowerError("old daemon")) as request:
            with self.assertRaises(PowerError):
                backend.reset_tdp("gaming")
            request.assert_called_once_with("profile-list")


class PowerSimulation(unittest.TestCase):
    def test_manage_profiles_original_reset_and_no_external_connection(self):
        backend = PowerBackend(dry_run=True)
        with patch("power_backend.socket.socket", side_effect=AssertionError("dry-run connected to a socket")):
            initial = backend.read()
            backend.create("profile-one")
            backend.set_tdp("profile-one", (65, 72, 81), initial.limits, False)
            backend.set_curve("profile-one", HIGH_TDP_CURVE, 65, 75)
            unchanged = backend.read()
            self.assertEqual(unchanged.active, initial.active)
            self.assertEqual(unchanged.tdp, initial.tdp)
            backend.activate("profile-one")
            applied = backend.read()
            self.assertEqual(applied.tdp, (65, 72, 81))
            self.assertEqual(applied.curve, HIGH_TDP_CURVE)
            self.assertEqual(applied.fan_mode, FAN_CUSTOM)
            backend.create("backup", copy=True)
            self.assertEqual(backend.read().profiles["backup"], applied.profiles["profile-one"])
            backend.reset_curve("profile-one")
            self.assertEqual(backend.read().fan_mode, FAN_AUTO)
            self.assertEqual(backend.read().tdp, applied.tdp)
            backend.reset_tdp("profile-one")
            reset = backend.read()
            self.assertEqual(reset.active, "balanced")
            self.assertEqual(reset.tdp, initial.tdp)
            self.assertTrue(reset.profiles["profile-one"].empty)
            backend.set_autoswitch(Autoswitch(True, "balanced", "backup"))
            with self.assertRaises(PowerError):
                backend.delete("backup")
            backend.set_autoswitch(Autoswitch(False))
            backend.delete("backup")
            self.assertNotIn("backup", backend.read().profiles)

    def test_preserving_profiles_via_stock_mode_and_high_tdp_floor(self):
        backend = PowerBackend(dry_run=True)
        initial = backend.read()
        backend.set_tdp("custom", (79, 89, 91), initial.limits, True)
        backend.activate("custom")
        self.assertEqual(backend.read().curve, HIGH_TDP_CURVE)
        with self.assertRaises(PowerError):
            backend.reset_curve("custom")
        backend.activate("balanced")
        self.assertEqual(backend.read().profiles["custom"].tdp, (79, 89, 91))
        self.assertEqual(backend.read().fan_mode, FAN_AUTO)


class PowerDesktopSync(unittest.TestCase):
    def setUp(self):
        self.backend = PowerBackend()
        self.events = []
        self.desktop = "power-saver"
        self.holds = []
        self.available = [{"Profile": "balanced", "PlatformDriver": "platform_profile"}]
        self.firmware = ["balanced"]
        fan = {"mode": 1, "points": [{"temp": temp, "pwm": pwm} for temp, pwm in HIGH_TDP_CURVE]}
        self.saved = {"tdp": {"pl1_spl": 40, "pl2_sppt": 75, "fppt": 90}, "fan_curve": fan}
        self.data = {
            "profile": "quiet", "custom_profiles": {"fixture-profile": self.saved, "empty": {}},
            "tdp_limits": {"pl1": {"min": 28, "max": 80}, "pl2": {"min": 32, "max": 92},
                           "pl3": {"min": 45, "max": 93}, "safe_max": 75},
        }
        self.actual_tdp = self.saved["tdp"]
        self.actual_fan = self.saved["fan_curve"]
        self.activation_error = None
        self.enterContext(patch.object(self.backend, "_request", side_effect=self.request))
        self.enterContext(patch.object(_DesktopProfiles, "find", side_effect=lambda: (self, self.properties())))
        self.enterContext(patch("power_backend.sleep"))

    def properties(self):
        self.events.append(("desktop-read", self.desktop))
        return {"ActiveProfile": self.desktop, "ActiveProfileHolds": self.holds, "Profiles": self.available}

    def set_balanced(self):
        self.events.append(("desktop-write", "balanced"))
        self.desktop = "balanced"

    def request(self, command, **fields):
        self.events.append((command, fields.get("set")))
        if command == "get-state":
            return {"state": deepcopy(self.data)}
        if command == "profile-get":
            value = self.firmware.pop(0) if len(self.firmware) > 1 else self.firmware[0]
            return {"value": value}
        if command == "tdp-get":
            return {"value": json.dumps(self.actual_tdp)}
        if command == "profile":
            if self.activation_error is not None:
                raise self.activation_error
            self.data["profile"] = fields["set"]
            self.data["fan_curve"] = self.actual_fan
            return {}
        self.fail(f"Unexpected z13ctl command {command}")

    def test_leaves_eco_and_waits_for_firmware_before_one_custom_activation(self):
        self.firmware.insert(0, "quiet")
        original = deepcopy(self.saved)
        self.backend.activate("fixture-profile")
        self.assertEqual(self.events, [
            ("get-state", None), ("desktop-read", "power-saver"), ("desktop-read", "power-saver"),
            ("desktop-write", "balanced"), ("desktop-read", "balanced"), ("profile-get", None),
            ("desktop-read", "balanced"), ("profile-get", None), ("profile", "fixture-profile"),
            ("get-state", None), ("desktop-read", "balanced"), ("tdp-get", None),
        ])
        self.assertEqual(self.saved, original)

    def test_leaves_already_selected_performance_or_balanced_intact(self):
        for desktop in ("performance", "balanced"):
            with self.subTest(desktop=desktop):
                self.desktop = desktop
                self.events.clear()
                self.backend.activate("fixture-profile")
                self.assertEqual(self.events, [("get-state", None), ("desktop-read", desktop), ("profile", "fixture-profile")])

    def test_stock_and_no_service_preserve_the_normal_z13ctl_path(self):
        self.backend.activate("quiet")
        self.assertEqual(self.events, [("profile", "quiet")])
        self.events.clear()
        with patch.object(_DesktopProfiles, "find", return_value=(None, {})):
            self.backend.activate("fixture-profile")
        self.assertEqual(self.events, [("get-state", None), ("profile", "fixture-profile")])

    def test_dry_run_never_connects_to_desktop_profiles(self):
        with patch.object(_DesktopProfiles, "find", side_effect=AssertionError("dry-run connected to D-Bus")):
            backend = PowerBackend(dry_run=True)
            backend.activate("quiet")
            backend.activate("custom")
            self.assertEqual(backend.read().active, "custom")

    def test_absent_or_empty_custom_profile_leaves_power_saver_untouched(self):
        for name in ("missing", "empty"):
            with self.subTest(name=name), self.assertRaises(PowerError):
                self.backend.activate(name)
        self.assertEqual(self.events, [("get-state", None)] * 2)

    def test_hold_and_unavailable_balanced_abort_before_any_write(self):
        for holds, profiles in (([{"ApplicationId": "external"}], self.available), ([], [])):
            with self.subTest(holds=holds, profiles=profiles):
                self.holds = holds
                self.available = profiles
                self.events.clear()
                with self.assertRaises(PowerError):
                    self.backend.activate("fixture-profile")
                self.assertNotIn(("desktop-write", "balanced"), self.events)
                self.assertNotIn(("profile", "fixture-profile"), self.events)

    def test_unconfirmed_platform_mode_does_not_activate_the_custom_profile(self):
        self.firmware = ["quiet"]
        with self.assertRaisesRegex(PowerError, "Сбалансированный системный режим не подтверждён"):
            self.backend.activate("fixture-profile")
        self.assertIn(("desktop-write", "balanced"), self.events)
        self.assertNotIn(("profile", "fixture-profile"), self.events)

    def test_failed_custom_activation_and_mismatched_readback_report_partial_success(self):
        expected = "Системный режим переключился. Применение профиля"
        self.activation_error = PowerError("z13ctl отклонил запрос.")
        with self.assertRaisesRegex(PowerError, expected):
            self.backend.activate("fixture-profile")
        self.assertEqual(self.desktop, "balanced")

        self.desktop = "power-saver"
        self.activation_error = None
        self.actual_tdp = {"pl1_spl": 52, "pl2_sppt": 71, "fppt": 70}
        with self.assertRaisesRegex(PowerError, expected):
            self.backend.activate("fixture-profile")
        self.assertEqual(self.desktop, "balanced")
        self.assertEqual(self.events.count(("profile", "fixture-profile")), 2)
