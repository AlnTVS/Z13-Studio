"""Microphone UI contracts, without a live audio server."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from microphone_page import GLib, Gtk, MicrophonePage
from gi.repository import Gdk
from tray import MICROPHONE_ITEM, StudioTray


class TrayMicrophoneTests(unittest.TestCase):
    def test_tray_publishes_changes_to_a_checkable_microphone_item(self):
        connection = Mock()
        toggle = Mock()
        with patch("tray.Gio.bus_watch_name_on_connection"), patch("tray.icon_pixmap", return_value=[]):
            tray = StudioTray(connection, toggle_panel=Mock(), open_main=Mock(), quit_app=Mock(), toggle_mic=toggle)
        properties = tray.menu[MICROPHONE_ITEM]
        self.assertEqual(properties["toggle-type"].get_string(), "checkmark")
        self.assertEqual(properties["toggle-state"].get_int32(), 0)
        tray.actions[MICROPHONE_ITEM]()
        toggle.assert_called_once()
        tray.update_microphone(True)
        tray.update_microphone(True)
        tray.update_microphone(False)
        signals = [call.args[-1].unpack() for call in connection.emit_signal.call_args_list]
        self.assertEqual(signals, [
            ([(MICROPHONE_ITEM, {"toggle-state": 1})], []),
            ([(MICROPHONE_ITEM, {"toggle-state": 0})], []),
        ])


@unittest.skipUnless(os.environ.get("Z13_MIC_GTK_TEST") == "1", "requires an isolated GTK display")
class MicrophoneGtkTests(unittest.TestCase):
    def setUp(self):
        if not Gtk.init_check() or Gdk.Display.get_default() is None:
            self.skipTest("GTK display unavailable")

    def test_normal_application_window_and_quick_panel_share_settings(self):
        from z13_studio import StudioApp

        with tempfile.TemporaryDirectory(prefix="z13-mic-test-") as temp:
            app = StudioApp(dry_run=True, path=Path(temp) / "studio.json")
            failures = []

            def exercise():
                try:
                    window = app.window
                    window.nav["microphone"].emit("clicked")
                    page = window.extra_pages["microphone"]
                    self.assertIsInstance(page, MicrophonePage)
                    self.assertIs(page.controller, app.mic)
                    self.assertTrue(page.active)
                    self.assertEqual(window.stack.get_visible_child_name(), "microphone")
                    page.switches["enabled"].set_active(True)
                    self.assertTrue(app.mic.snapshot()["enabled"])
                    page.preset_buttons["office"].emit("clicked")
                    self.assertEqual(app.mic.snapshot()["preset"], "office")
                    office = app.mic.snapshot()
                    page.sliders["physical_volume"].set_value(63)
                    page.preset_name.set_text("Домашний USB")
                    page.save_button.emit("clicked")
                    saved = app.mic.snapshot()
                    self.assertEqual(saved["physical_volume"], 63)
                    self.assertEqual(saved["gain"], office["gain"])
                    self.assertEqual(list(saved["user_presets"].values()), ["Домашний USB"])
                    preset_id = next(iter(saved["user_presets"]))
                    page.preset_buttons["street"].emit("clicked")
                    page.choices["preset"].set_selected(1)
                    self.assertEqual(app.mic.snapshot()["preset"], preset_id)
                    self.assertEqual(app.mic.snapshot()["strength"], office["strength"])
                    page.calibration_buttons["start"].emit("clicked")
                    self.assertIn("режиме симуляции", page.calibration_status.get_label())
                    page.sliders["gain"].set_value(-6)
                    window.switch_page("light")
                    state = app.mic.snapshot()
                    self.assertEqual(state["gain"], -6)
                    self.assertEqual(state["calibration"]["stage"], "idle")
                    self.assertFalse(state["listen"])
                    self.assertFalse(page.active)
                    app.toggle_quick_panel()
                    panel = app.quick_panel
                    self.assertTrue(panel.microphone.get_active())
                    panel.microphone.emit("clicked")
                    self.assertFalse(app.mic.snapshot()["enabled"])
                    self.assertEqual(panel.microphone.get_label(), "Обход")
                except Exception as error:
                    failures.append(error)
                finally:
                    app.quit()
                return GLib.SOURCE_REMOVE

            GLib.timeout_add(200, exercise)
            self.assertEqual(app.run([]), 0)
            if failures:
                raise failures[0]

    def make_page(self, **fields):
        state = {
            "enabled": False, "source": "", "algorithm": "rnnoise", "compute": "auto",
            "strength": 70, "gain": 0, "threshold": 20, "agc": False, "echo": False,
            "autostart": False, "preset": "home", "default": True, "listen": False,
            "before": 0.4, "after": 0.2, "state": "running", "error": "", "actual": "RNNoise · CPU",
            "sources": {"external": "USB"}, "npu": False, "npu_reason": "NPU без модели",
            "deepfilter": False, "listen_available": True, "listen_reason": "",
        }
        state.update(fields)
        mic = Mock()
        mic.snapshot.side_effect = state.copy
        mic.update.side_effect = lambda **patch: state.update(patch)
        page = MicrophonePage(mic)
        page.set_active(True)
        self.addCleanup(page.stop)
        return page, mic, state

    def test_render_does_not_change_default_and_leaving_cancels_monitor(self):
        page, mic, state = self.make_page()
        mic.refresh.assert_called_once()
        mic.update.assert_not_called()
        self.assertTrue(page.switches["default"].get_active())
        self.assertNotIn(("npu", "NPU"), page.choices["compute"].options)
        self.assertIn("NPU без модели", page.compute_status.get_label())
        self.assertEqual(page.levels["before"][1].get_label(), "40%")
        page.monitor_button.emit("clicked")
        mic.update.assert_called_once_with(listen=True)
        page.set_active(False)
        self.assertFalse(state["listen"])
        self.assertEqual(page.poll_timer, 0)

    def test_physical_level_tracks_the_actual_source_and_debounces_changes(self):
        page, mic, state = self.make_page(physical_source="external", physical_volume=70)
        scale = page.sliders["physical_volume"]
        self.assertEqual(scale.get_value(), 70)
        state.update(physical_volume=82, overload=True)
        page.refresh()
        self.assertEqual(scale.get_value(), 82)
        self.assertIn("Перегрузка", page.input_status.get_label())
        scale.set_value(68)
        scale.set_value(56)
        mic.update.assert_not_called()
        loop = GLib.MainLoop()
        GLib.timeout_add(260, loop.quit)
        loop.run()
        mic.update.assert_called_once_with(physical_volume=56, physical_source="external", physical_id=None)
        self.assertEqual(state["gain"], 0)

        mic.update.reset_mock()
        scale.set_value(45)
        state.update(physical_source="replacement", physical_volume=32, overload=False)
        page.refresh()
        self.assertEqual(scale.get_value(), 32)
        page._flush_patch()
        mic.update.assert_not_called()
        state.update(physical_source="", physical_volume=None)
        page.refresh()
        self.assertFalse(scale.get_sensitive())
        self.assertEqual(page.scale_values["physical_volume"].get_label(), "—")

    def test_new_source_between_paints_is_never_an_action_target(self):
        page, mic, state = self.make_page(physical_source="usb", physical_id=[3,"jack"], physical_volume=110)
        self.assertEqual(page.sliders["physical_volume"].get_value(),110)
        state.update(physical_source="internal", physical_id=[4,"internal"], physical_volume=20)
        page.sliders["physical_volume"].set_value(60)
        page._flush_patch()
        mic.update.assert_not_called()
        page.calibration_buttons["start"].emit("clicked")
        mic.update.assert_called_once_with(calibrate="start", physical_source="usb", physical_id=[3,"jack"])

    def test_user_preset_selection_and_save_with_pending_edits(self):
        page, mic, state = self.make_page(user_presets={"user-first": "Мой профиль"})
        page.preset_name.set_text(" мОй профиль ")
        self.assertFalse(page.save_button.get_sensitive())
        page.preset_name.set_text(" Мой USB ")
        self.assertTrue(page.save_button.get_sensitive())
        page.sliders["gain"].set_value(4)
        page.save_button.emit("clicked")
        self.assertEqual([call.kwargs for call in mic.update.call_args_list],
                         [{"gain": 4}, {"save_preset": "Мой USB"}])
        state["user_presets"]["user-usb"] = "Мой USB"
        page.refresh()
        selector = page.choices["preset"]
        self.assertIn(("user-usb", "Мой USB"), selector.options)
        self.assertFalse(page.save_button.get_sensitive())
        selector.set_selected(2)
        mic.update.assert_called_with(preset="user-usb")
        self.assertFalse(page.preset_buttons["home"].get_active())

    def test_calibration_compares_settings_and_cancels_when_leaving(self):
        page, mic, state = self.make_page(physical_source="external", physical_volume=80)
        calibration = state["calibration"] = {"stage": "idle"}
        recommendation = {"physical_volume": 62, "strength": 65, "threshold": 31}

        def update(**fields):
            command = fields.pop("calibrate", None)
            if command == "start":
                calibration.update(stage="silence", message="Помолчите", progress=0.1)
            elif command == "preview":
                calibration.update(stage="playing")
            elif command == "apply":
                calibration.clear()
                state.update(recommendation)
            elif command == "cancel":
                calibration.clear()
            state.update(fields)

        mic.update.side_effect = update
        buttons = page.calibration_buttons
        mic.update.assert_not_called()
        buttons["start"].emit("clicked")
        mic.update.assert_called_once_with(calibrate="start", physical_source="external", physical_id=None)
        self.assertEqual(page.calibration_status.get_label(), "Помолчите")
        self.assertTrue(page.calibration_progress.get_visible())
        self.assertFalse(page.choices["source"].get_sensitive())
        self.assertFalse(page.sliders["physical_volume"].get_sensitive())
        self.assertFalse(page.monitor_button.get_sensitive())
        calibration.update(stage="speech", message="Говорите", progress=0.4)
        page.refresh()
        self.assertEqual(page.calibration_status.get_label(), "Говорите")
        calibration.update(stage="ready", message="", recommendation=recommendation)
        page.refresh()
        self.assertIn("80 % → 62 %", page.calibration_comparison.get_label())
        buttons["preview"].emit("clicked")
        mic.update.assert_called_with(calibrate="preview")
        self.assertFalse(buttons["apply"].get_sensitive())
        self.assertEqual(state["physical_volume"], 80)
        calibration.update(stage="ready")
        page.refresh()
        buttons["apply"].emit("clicked")
        mic.update.assert_called_with(calibrate="apply")
        self.assertEqual(page.sliders["physical_volume"].get_value(), 62)
        self.assertTrue(page.choices["source"].get_sensitive())
        buttons["start"].emit("clicked")
        calibration.update(stage="error", message="Речь не обнаружена. Повторите проверку.")
        page.refresh()
        self.assertIn("Речь не обнаружена", page.calibration_status.get_label())
        self.assertFalse(buttons["apply"].get_visible())
        self.assertTrue(buttons["start"].get_sensitive())
        buttons["start"].emit("clicked")
        page.set_active(False)
        mic.update.assert_called_with(listen=False, calibrate="cancel")
        self.assertEqual(state["physical_volume"], 62)
