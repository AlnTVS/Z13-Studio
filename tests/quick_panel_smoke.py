"""Optional GTK integration test. Runs in simulation on a graphical desktop."""

from pathlib import Path
import sys
import tempfile
from time import monotonic

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from z13_studio import StudioApp
from gi.repository import Gdk, GLib
from power_backend import PowerBackend, PowerError
import quick_panel


def choose(choice, value):
    index = next(i for i, (key, _) in enumerate(choice.entries) if key == value)
    choice.popup()
    assert choice.menu.get_visible()
    choice.rows.emit("row-activated", choice.rows.get_row_at_index(index))
    assert not choice.menu.get_visible()


class RecoveringPower(PowerBackend):
    def __init__(self):
        super().__init__(dry_run=True)
        self.ready = False
        self.read_calls = 0

    def read(self):
        self.read_calls += 1
        if not self.ready:
            raise PowerError("Временный отказ тестового демона.")
        return super().read()


with tempfile.TemporaryDirectory(prefix="z13-quick-panel-") as temp:
    app = StudioApp(dry_run=True, path=Path(temp) / "studio.json")
    power = RecoveringPower()
    app.power_backend = power
    quick_panel.POWER_REFRESH_SECONDS = 1
    failures = []
    hidden = None
    remap = None

    def first_open(panel):
        assert app.window is None and panel.get_visible()
        assert len(app.get_windows()) == 1
        assert panel.power_state is None and not panel.profiles.get_sensitive()
        assert power.read_calls >= 1
        power.ready = True
        panel.levels["keyboard"]["off"].emit("clicked")

    def change_lightbar(panel):
        state = app.engine.snapshot()
        assert state["manual"]["keyboard"]["brightness"] == "off"
        assert state["manual"]["lightbar"]["brightness"] == "medium"
        panel.levels["lightbar"]["high"].emit("clicked")

    def enable_audio(panel):
        state = app.engine.snapshot()
        assert state["manual"]["keyboard"]["brightness"] == "off"
        assert state["manual"]["lightbar"]["brightness"] == "high"
        panel.audio.emit("clicked")

    def disable_audio(panel):
        state = app.engine.snapshot()
        assert state["audio"]["enabled"] and state["automation"]
        panel.audio.emit("clicked")

    def use_preset(panel):
        assert not app.engine.snapshot()["audio"]["enabled"]
        choose(panel.presets, "aurora")

    def use_profile(panel):
        if panel.power_state is None:
            return False
        assert panel.get_visible() and panel.profiles.get_sensitive()
        assert panel.power_state.active == "balanced"
        assert all(effect["mode"] == "breathe" for effect in app.engine.snapshot()["manual"].values())
        choose(panel.profiles, "quiet")

    def cancel_lists(panel):
        manual = app.engine.snapshot()["manual"]
        for choice in panel.choices:
            assert choice.entries
            choice.popup()
            assert choice.menu.get_visible()
            choice.rows.select_row(choice.rows.get_row_at_index(0))
            assert panel._key_pressed(None, Gdk.KEY_Escape)
            assert panel.get_visible() and not choice.menu.get_visible()
        assert not panel.light_pending and not panel.power_writing
        assert app.engine.snapshot()["manual"] == manual
        assert panel.power_state.active == "quiet"

    def external_profile_change(panel):
        assert panel.power_state.active == "quiet"
        power.activate("performance")

    def check_external_profile(panel):
        if panel.power_state.active != "performance":
            return False
        assert app.window is None
        app.toggle_quick_panel()
        assert not panel.get_visible()

    def wait_hidden(panel):
        global hidden
        assert not panel.get_visible()
        if hidden is None:
            hidden = monotonic(), power.read_calls
        if monotonic() - hidden[0] < 1.25:
            return False
        assert power.read_calls == hidden[1]
        app.toggle_quick_panel()
        assert app.quick_panel is panel and panel.get_visible()
        panel.settings.emit("clicked")
        assert app.window.get_visible() and not panel.get_visible()
        assert app.window.engine is app.engine
        assert app.window.extra_pages["power"].backend.read().active == "performance"

    def preserve_editor_draft(panel):
        app.window.change("color", "#FF0000")
        app.toggle_quick_panel()
        assert app.window.get_visible() and panel.get_visible()
        panel.levels["keyboard"]["high"].emit("clicked")

    def validate_shared_state(panel):
        assert app.window.draft["keyboard"]["color"] == "#FF0000"
        assert app.window.draft["keyboard"]["brightness"] == "high"
        assert app.window.state["manual"]["keyboard"]["brightness"] == "high"
        app.toggle_quick_panel()
        assert not panel.get_visible() and app.window.get_visible()
        app.window.close()
        assert not app.window.get_visible()
        app.toggle_quick_panel()
        assert panel.get_visible() and not app.window.get_visible()

    def reopen_before_first_paint(panel):
        global remap
        if not panel.placement.x11:
            return
        surface = panel.get_surface()
        remap = surface, surface.get_frame_clock().get_frame_counter()
        for _ in range(3):
            app.toggle_quick_panel()
            assert not panel.get_visible()
            assert panel.placement.first_paint is None
            assert not panel.placement.position_request and not panel.placement.reveal_request
            app.toggle_quick_panel()
            assert panel.get_visible()
            assert panel.get_surface() == surface
            assert panel.get_opacity() == 1.0

    def wait_for_repaint(panel):
        if remap is None:
            return
        placement = panel.placement
        if placement.position_request or placement.reveal_request:
            return False
        surface, frame = remap
        assert panel.get_visible() and panel.get_surface() == surface
        assert surface.get_frame_clock().get_frame_counter() > frame
        assert placement.first_paint is None

    def minimize_panel(panel):
        if panel.placement.x11 and panel.find_property("suspended") is not None:
            panel.presets.popup()
            assert panel.presets.menu.get_visible()
            panel.minimize()

    def reopen_after_minimize(panel):
        if not panel.placement.x11 or panel.find_property("suspended") is None:
            return
        if panel.get_visible():
            return False
        assert not panel.presets.menu.get_visible()
        app.toggle_quick_panel()
        assert panel.get_visible()

    steps = [first_open, change_lightbar, enable_audio, disable_audio, use_preset, use_profile,
             cancel_lists, external_profile_change, check_external_profile, wait_hidden, preserve_editor_draft,
             validate_shared_state, reopen_before_first_paint, wait_for_repaint,
             minimize_panel, reopen_after_minimize]

    def advance():
        panel = app.quick_panel
        if panel is None or panel.light_pending or panel.power_pending:
            return GLib.SOURCE_CONTINUE
        if not steps:
            print("PASS: quick-only launch, independent zone levels, sound, preset, profile, power daemon recovery, "
                  "external profile updates, hidden idle, shared editor with draft preservation, rapid X11 remap, "
                  "uncommitted menu dismissal")
            app.quit()
            return GLib.SOURCE_REMOVE
        try:
            if steps[0](panel) is not False:
                steps.pop(0)
        except Exception as error:
            failures.append(error)
            app.quit()
            return GLib.SOURCE_REMOVE
        return GLib.SOURCE_CONTINUE

    def timed_out():
        failures.append(TimeoutError("Quick panel did not finish its smoke test"))
        app.quit()
        return GLib.SOURCE_REMOVE

    GLib.timeout_add(200, advance)
    GLib.timeout_add_seconds(12, timed_out)
    code = app.run([sys.argv[0], "quick-panel"])
    if failures:
        raise failures[0]
    raise SystemExit(code)
