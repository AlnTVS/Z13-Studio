"""Optional GTK integration test. Commands run in simulation."""

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib
from z13_studio import StudioApp


failures = []
with tempfile.TemporaryDirectory(prefix="z13-gui-actions-") as tmp:
    app = StudioApp(dry_run=True, path=Path(tmp) / "config.json")

    def run_step():
        try:
            window = app.window
            if window is None or window.busy:
                return GLib.SOURCE_CONTINUE
            step = steps.pop(0)
            step(window)
            if steps:
                GLib.timeout_add(450, run_step)
            else:
                app.quit()
        except Exception as error:
            failures.append(error)
            app.quit()
        return GLib.SOURCE_REMOVE

    def edit_keyboard(window):
        window.mode_buttons["breathe"].set_active(True)
        window.brightness_choice.select_value("low")
        window.apply_zone.emit("clicked")

    def edit_lightbar(window):
        manual = window.engine.snapshot()["manual"]
        assert manual["keyboard"]["mode"] == "breathe"
        assert manual["lightbar"]["mode"] == "static"
        window.zone_tabs["lightbar"].set_active(True)
        window.mode_buttons["rainbow"].set_active(True)
        window.apply_zone.emit("clicked")

    def edit_rule(window):
        settings = window.engine.snapshot()
        assert settings["manual"]["keyboard"]["mode"] == "breathe"
        assert settings["manual"]["keyboard"]["brightness"] == "low"
        assert settings["manual"]["lightbar"]["mode"] == "rainbow"
        assert not settings["status"]["error"]
        window.switch_page("rules")
        window.process_entry.set_text("z13-qa-never")
        window.new_rule_preset.select_value("amber")
        window.add_rule_button.emit("clicked")

    def edit_audio(window):
        assert any(rule["process"] == "z13-qa-never" for rule in window.engine.snapshot()["rules"])
        window.switch_page("audio")
        assert window.audio_mode.value() == "reactive"
        assert window.audio_target_row.get_visible()
        assert not window.audio_preset_row.get_visible()
        window.audio_target.select_value("lightbar")

    def edit_threshold(window):
        assert window.engine.snapshot()["audio"]["target"] == "lightbar"
        window.threshold.set_value(70)

    def verify_threshold(window):
        assert window.engine.snapshot()["audio"]["threshold"] == 70
        window.audio_switch.set_active(True)

    def verify_audio(window):
        settings = window.engine.snapshot()
        assert settings["audio"]["enabled"] and settings["automation"]
        window.audio_switch.set_active(False)

    def verify_navigation(window):
        window.switch_page("monitor")
        assert window.stack.get_visible_child_name() == "monitor"
        window.switch_page("power")
        assert window.stack.get_visible_child_name() == "power"
        assert window.extra_pages["power"].backend.dry_run
        app.keep_visible(False)
        assert not window.get_visible()
        assert app.background
        app.activate()
        assert window.get_visible()
        assert not app.background
        window.switch_page("light")
        print("PASS: independent zone apply, process rule, reactive options, monitor/power navigation, hide/reactivate")

    steps = [
        edit_keyboard, edit_lightbar, edit_rule, edit_audio,
        edit_threshold, verify_threshold, verify_audio, verify_navigation,
    ]
    GLib.timeout_add(900, run_step)
    code = app.run([])
    if failures:
        raise failures[0]
    raise SystemExit(code)
