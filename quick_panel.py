"""Touch controls and compact desktop placement for the Z13 quick panel."""

from concurrent.futures import ThreadPoolExecutor
import ctypes as C
import os

import gi

# The layer-shell Wayland hooks must be loaded before GTK loads libwayland-client.
try:
    C.CDLL("libgtk4-layer-shell.so.0", mode=C.RTLD_GLOBAL)
    gi.require_version("Gtk4LayerShell", "1.0")
    from gi.repository import Gtk4LayerShell as LayerShell
except (OSError, ValueError, ImportError):
    LayerShell = None

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
try:
    gi.require_version("GdkWayland", "4.0")
    from gi.repository import GdkWayland

    WaylandDisplay = GdkWayland.WaylandDisplay
except (ValueError, ImportError):
    WaylandDisplay = None
from gi.repository import Gdk, GLib, Gtk, Pango

from power_backend import STOCK
from z13backend import BRIGHTNESS, DEFAULT_EFFECT, ZONES


PANEL_WIDTH = 342
PANEL_HEIGHT = 570
EDGE_MARGIN = 12
POWER_REFRESH_SECONDS = 6
XA_CARDINAL = 6
PROP_MODE_REPLACE = 0
PANEL_TITLE = "Быстрые действия Z13"
ZONE_LABELS = {"keyboard": "Клавиатура", "lightbar": "Задняя полоса"}
LEVEL_LABELS = {"off": "Выкл.", "low": "Низкая", "medium": "Средняя", "high": "Высокая"}
PANEL_STYLE = b"""
window.z13.quick-panel { background: #151d25; color: #eef4f7; border-radius: 14px; }
.quick-panel .quick-frame { border: 1px solid #405161; border-radius: 14px; }
.quick-panel .quick-heading { font-size: 19px; font-weight: 750; }
.quick-panel .quick-label { font-weight: 690; }
.quick-panel .quick-divider { background: #30404c; min-height: 1px; }
.quick-panel .quick-level, .quick-panel .quick-audio, .quick-panel .quick-close,
.quick-panel .quick-choice > button, .quick-panel .quick-settings {
  min-height: 42px; border: 1px solid #405161; border-radius: 8px;
  background: #1d2832; color: #eef4f7; box-shadow: none;
}
.quick-panel .quick-level { padding: 0 3px; font-size: 12px; font-weight: 650; }
.quick-panel .quick-close { min-width: 42px; padding: 0; }
.quick-panel .quick-audio { min-width: 78px; font-weight: 680; }
.quick-panel .quick-level:hover, .quick-panel .quick-audio:hover, .quick-panel .quick-close:hover,
.quick-panel .quick-choice > button:hover { background: #2a3844; border-color: #728c9c; }
.quick-panel .quick-level:checked, .quick-panel .quick-audio:checked {
  background: #253e32; border-color: #80ae80; color: #dcf9d1;
}
.quick-panel .quick-level:disabled, .quick-panel .quick-audio:disabled,
.quick-panel .quick-choice:disabled > button { opacity: .63; }
.quick-panel .quick-choice popover > contents {
  background: #1d2832; color: #eef4f7; border: 1px solid #405161;
}
.quick-panel .quick-choice list { background: #1d2832; color: #eef4f7; }
.quick-panel .quick-choice row { min-height: 44px; padding: 2px 9px; border-radius: 6px; }
.quick-panel .quick-choice row:hover { background: #2a3844; }
.quick-panel .quick-choice row:selected { background: #253e32; color: #dcf9d1; }
.quick-panel .quick-choice row:focus-visible { outline: 2px solid #b7ed9f; outline-offset: -2px; }
.quick-panel .quick-settings { font-weight: 740; background: #b7ed9f; color: #172816; border-color: #b7ed9f; }
.quick-panel .quick-settings:hover { background: #ccf5ba; border-color: #ccf5ba; }
.quick-panel .quick-settings:active { background: #a3d98c; }
.quick-panel .quick-feedback { font-size: 12px; color: #aec0ce; }
.quick-panel .quick-feedback.error { color: #ffd1b6; }
"""


def audio_toggle_patch(state, enabled):
    audio = state["audio"]
    patch = {"audio": {"enabled": enabled}}
    if not enabled:
        return patch
    if audio["mode"] == "preset":
        preset = next((preset for preset in state["presets"] if preset["id"] == audio["preset"]), None)
        if preset is None:
            raise ValueError("Выберите пресет для режима по порогу.")
        zones = preset["effects"]
    else:
        zones = ZONES if audio["target"] == "all" else (audio["target"],)
    return {**patch, "automation": True,
            "held_zones": [zone for zone in state["held_zones"] if zone not in zones]}


def brightness_effect(effect, brightness):
    mode = effect["mode"]
    if mode == "off" and brightness != "off":
        mode = DEFAULT_EFFECT["mode"]
    return {**effect, "mode": mode, "brightness": brightness}


def panel_geometry(workarea, width, height):
    """Place the compact panel on the right, vertically centered in this work area."""
    width = min(width, max(1, workarea.width - EDGE_MARGIN * 2))
    height = min(height, max(1, workarea.height - EDGE_MARGIN * 2))
    return (workarea.x + workarea.width - width - EDGE_MARGIN,
            workarea.y + (workarea.height - height) // 2, width, height)


def touchscreen_monitor(display):
    # The internal eDP panel is the screen in reach of the Z13's hardware button.
    return next((monitor for monitor in display.get_monitors()
                 if (monitor.get_connector() or "").lower().startswith(("edp", "lvds", "dsi"))), None)


class _ClientMessage(C.Structure):
    _fields_ = [("type", C.c_int), ("serial", C.c_ulong), ("send_event", C.c_int),
                ("display", C.c_void_p), ("window", C.c_ulong), ("message_type", C.c_ulong),
                ("format", C.c_int), ("data", C.c_long * 5)]


class _XEvent(C.Union):
    _fields_ = [("client", _ClientMessage), ("pad", C.c_long * 24)]


class X11Placement:
    """Set placement and stacking for a compact X11 toplevel using EWMH."""

    def __init__(self, display):
        lib = C.CDLL("libX11.so.6")
        ptr, window, integer, atom = C.c_void_p, C.c_ulong, C.c_int, C.c_ulong
        for name, result, arguments in (
            ("XOpenDisplay", ptr, [C.c_char_p]), ("XCloseDisplay", integer, [ptr]),
            ("XDefaultRootWindow", window, [ptr]), ("XFlush", integer, [ptr]),
            ("XSync", integer, [ptr, integer]),
            ("XInternAtom", atom, [ptr, C.c_char_p, integer]),
            ("XChangeProperty", integer, [ptr, window, atom, atom, integer, integer, ptr, integer]),
            ("XDeleteProperty", integer, [ptr, window, atom]),
            ("XMoveWindow", integer, [ptr, window, integer, integer]),
            ("XSendEvent", integer, [ptr, window, integer, C.c_long, C.POINTER(_XEvent)]),
            ("XTranslateCoordinates", integer, [ptr, window, window, integer, integer,
                                                C.POINTER(integer), C.POINTER(integer), C.POINTER(window)]),
            ("XQueryPointer", integer, [ptr, window, C.POINTER(window), C.POINTER(window),
                                        *([C.POINTER(integer)] * 4), C.POINTER(C.c_uint)]),
        ):
            function = getattr(lib, name)
            function.restype = result
            function.argtypes = arguments
        self.lib = lib
        self.connection = lib.XOpenDisplay(os.fsencode(display.get_name()))
        if not self.connection:
            raise OSError("Не удалось открыть дисплей X11.")
        self.root = lib.XDefaultRootWindow(self.connection)
        self.move_atom = self.atom(b"_NET_MOVERESIZE_WINDOW")
        self.state_atom = self.atom(b"_NET_WM_STATE")
        self.above_atom = self.atom(b"_NET_WM_STATE_ABOVE")
        self.opacity_atom = self.atom(b"_NET_WM_WINDOW_OPACITY")

    def atom(self, name):
        return self.lib.XInternAtom(self.connection, name, False)

    def monitor(self, display):
        internal = touchscreen_monitor(display)
        if internal:
            return internal
        root, child = C.c_ulong(), C.c_ulong()
        x, y, win_x, win_y, mask = C.c_int(), C.c_int(), C.c_int(), C.c_int(), C.c_uint()
        if self.lib.XQueryPointer(self.connection, self.root, C.byref(root), C.byref(child),
                                  C.byref(x), C.byref(y), C.byref(win_x), C.byref(win_y), C.byref(mask)):
            for monitor in display.get_monitors():
                geo = monitor.get_geometry()
                scale = monitor.get_scale_factor()
                if (geo.x * scale <= x.value < (geo.x + geo.width) * scale
                        and geo.y * scale <= y.value < (geo.y + geo.height) * scale):
                    return monitor
        return display.get_primary_monitor() or display.get_monitors().get_item(0)

    def configure(self, surface):
        surface.set_skip_taskbar_hint(True)
        surface.set_skip_pager_hint(True)
        # Conceal the positioning in the compositor while GTK renders a full frame.
        # Gtk.Widget opacity zero can produce an empty frame on an XWayland remap.
        surface.get_display().sync()
        opacity = C.c_ulong(0)
        self.lib.XChangeProperty(self.connection, surface.get_xid(), self.opacity_atom, XA_CARDINAL, 32,
                                 PROP_MODE_REPLACE, C.byref(opacity), 1)
        self.lib.XSync(self.connection, False)

    def reveal(self, surface):
        self.lib.XDeleteProperty(self.connection, surface.get_xid(), self.opacity_atom)
        self.lib.XFlush(self.connection)

    def _send(self, xid, atom, fields):
        event = _XEvent()
        event.client = _ClientMessage(33, 0, True, self.connection, xid, atom, 32, (C.c_long * 5)(*fields))
        self.lib.XSendEvent(self.connection, self.root, False, (1 << 19) | (1 << 20), C.byref(event))

    def place(self, surface, monitor, width, height, *, mapped):
        area = monitor.get_workarea()
        x, y, _, _ = panel_geometry(area, width, height)
        scale = surface.get_scale_factor()
        xid = surface.get_xid()
        if not mapped:
            self.lib.XMoveWindow(self.connection, xid, x * scale, y * scale)
        else:
            # Static gravity, x/y supplied, source=application, per the EWMH spec.
            self._send(xid, self.move_atom, (10 | (3 << 8) | (1 << 12), x * scale, y * scale, 0, 0))
            self._send(xid, self.state_atom, (1, self.above_atom, 0, 1, 0))
        self.lib.XFlush(self.connection)
        return x * scale, y * scale

    def at_position(self, surface, expected):
        x, y, child = C.c_int(), C.c_int(), C.c_ulong()
        translated = self.lib.XTranslateCoordinates(self.connection, surface.get_xid(), self.root, 0, 0,
                                                    C.byref(x), C.byref(y), C.byref(child))
        return translated and (x.value, y.value) == expected

    def close(self):
        self.lib.XCloseDisplay(self.connection)


class PanelPlacement:
    def __init__(self, window):
        self.window = window
        self.display = window.get_display()
        self.layer = None
        self.x11 = None
        self.monitor = None
        self.x_display = None
        self.position_request = 0
        self.reveal_request = 0
        self.first_paint = None
        if self._supports_layer_shell():
            self.layer = LayerShell
            self.layer.init_for_window(window)
            self.layer.set_namespace(window, "z13-studio-quick-panel")
            self.layer.set_layer(window, self.layer.Layer.OVERLAY)
            self.layer.set_anchor(window, self.layer.Edge.RIGHT, True)
            self.layer.set_margin(window, self.layer.Edge.RIGHT, EDGE_MARGIN)
            self.layer.set_keyboard_mode(window, self.layer.KeyboardMode.ON_DEMAND)
        else:
            self._set_up_x11()

    def _supports_layer_shell(self):
        if self.display.__gtype__.name != "GdkWaylandDisplay" or not LayerShell:
            return False
        if WaylandDisplay and hasattr(self.display, "query_registry"):
            if not self.display.query_registry("zwlr_layer_shell_v1"):
                return False
        return LayerShell.is_supported()

    def _set_up_x11(self):
        try:
            gi.require_version("GdkX11", "4.0")
            from gi.repository import GdkX11
            display = self.display
            if not isinstance(display, GdkX11.X11Display) and os.environ.get("DISPLAY"):
                self.x_display = GdkX11.X11Display.open(os.environ["DISPLAY"])
                display = self.x_display
            if isinstance(display, GdkX11.X11Display):
                self.x11 = X11Placement(display)
                self.display = display
                self.window.set_display(display)
        except (ValueError, ImportError, OSError):
            pass  # A Wayland compositor with neither layer-shell nor XWayland places a normal window.

    def prepare(self):
        if self.x11:
            self.monitor = self.x11.monitor(self.display)
        else:
            preferred = touchscreen_monitor(self.display)
            if self.layer:
                self.layer.set_monitor(self.window, preferred)
            self.monitor = preferred or self.display.get_monitors().get_item(0)
        if self.monitor:
            workarea = self.monitor.get_workarea() if self.x11 else self.monitor.get_geometry()
            _, _, width, height = panel_geometry(workarea, PANEL_WIDTH, PANEL_HEIGHT)
            self.window.set_default_size(width, height)
        if self.x11:
            self.cancel_positioning()
            self.window.realize()
            surface = self.window.get_surface()
            self.x11.configure(surface)
            self._place_x11(mapped=False)
            clock = surface.get_frame_clock()
            self.first_paint = clock, clock.connect_after("after-paint", self._frame_painted)

    def after_present(self):
        if self.x11 and not self.position_request:
            self.window.get_surface().queue_render()
            self.position_request = GLib.idle_add(self._after_map)

    def _after_map(self):
        self.position_request = 0
        if self.window.get_visible():
            expected = self._place_x11(mapped=True)
            deadline = GLib.get_monotonic_time() + 150_000
            self.reveal_request = GLib.timeout_add(16, self._reveal_positioned, expected, deadline)
        return GLib.SOURCE_REMOVE

    def _reveal_positioned(self, expected, deadline):
        surface = self.window.get_surface()
        if GLib.get_monotonic_time() < deadline:
            if self.first_paint or (expected is not None and not self.x11.at_position(surface, expected)):
                return GLib.SOURCE_CONTINUE
        self.reveal_request = 0
        self._stop_waiting_for_frame()
        self.x11.reveal(surface)
        return GLib.SOURCE_REMOVE

    def _frame_painted(self, _clock):
        if self.window.get_mapped():
            self._stop_waiting_for_frame()

    def _stop_waiting_for_frame(self):
        if self.first_paint:
            clock, handler = self.first_paint
            self.first_paint = None
            clock.disconnect(handler)

    def _place_x11(self, *, mapped):
        if self.monitor and self.monitor.is_valid():
            surface = self.window.get_surface()
            width, height = self.window.get_default_size()
            if mapped and surface.get_width() > 1 and surface.get_height() > 1:
                width, height = surface.get_width(), surface.get_height()
            return self.x11.place(surface, self.monitor, width, height, mapped=mapped)
        return None

    def cancel_positioning(self):
        self._stop_waiting_for_frame()
        for request in (self.position_request, self.reveal_request):
            if request:
                GLib.source_remove(request)
        self.position_request = self.reveal_request = 0

    def close(self):
        self.cancel_positioning()
        if self.x11:
            self.x11.close()


class QuickChoice(Gtk.MenuButton):
    def __init__(self, title, action):
        super().__init__(hexpand=True, direction=Gtk.ArrowType.DOWN, always_show_arrow=True)
        self.add_css_class("quick-choice")
        self.action = action
        self.entries = ()
        self.selected = None
        self.current = Gtk.Label(xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END, max_width_chars=24)
        self.set_child(self.current)
        self.update_property([Gtk.AccessibleProperty.LABEL], [title])

        self.rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE, activate_on_single_click=True)
        self.rows.connect("row-activated", self._activate_row)
        scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, max_content_height=250,
                                      propagate_natural_height=True)
        scroller.set_child(self.rows)
        # A non-modal popover lets the next button handle the press that closes this list.
        self.menu = Gtk.Popover(autohide=False, has_arrow=False, child=scroller)
        self.menu.connect("map", self._list_opened)
        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._menu_key)
        self.menu.add_controller(keys)
        self.set_popover(self.menu)

    def update(self, choices, selected):
        self.selected = selected
        text = choices.get(selected, choices[None])
        if self.current.get_label() != text:
            self.current.set_label(text)
            self.current.set_tooltip_text(text)
            self.update_property([Gtk.AccessibleProperty.DESCRIPTION], [text])
        entries = tuple((key, title) for key, title in choices.items() if key is not None)
        if entries == self.entries:
            return
        self.entries = entries
        while row := self.rows.get_first_child():
            self.rows.remove(row)
        for _, title in entries:
            self.rows.append(Gtk.Label(label=title, xalign=0, ellipsize=Pango.EllipsizeMode.END,
                                       max_width_chars=24, tooltip_text=title))
        if not entries:
            self.popdown()

    def _list_opened(self, _popover):
        self.menu.set_size_request(self.get_width(), -1)
        current = next((i for i, (key, _) in enumerate(self.entries) if key == self.selected), None)
        row = self.rows.get_row_at_index(current if current is not None else 0)
        if row:
            self.rows.select_row(row if current is not None else None)
            row.grab_focus()

    def _activate_row(self, _listbox, row):
        key, _ = self.entries[row.get_index()]
        self.dismiss(restore_focus=True)
        self.action(key)

    def _menu_key(self, _controller, key, *_args):
        if key == Gdk.KEY_Escape:
            self.dismiss(restore_focus=True)
            return True
        return False

    def dismiss(self, *, restore_focus=False):
        if not self.menu.get_visible():
            return False
        self.popdown()
        if restore_focus:
            self.grab_focus()
        return True


class QuickPanel(Gtk.ApplicationWindow):
    def __init__(self, app, engine, power, worker):
        super().__init__(application=app, title=PANEL_TITLE, decorated=False, resizable=False,
                         default_width=PANEL_WIDTH, default_height=PANEL_HEIGHT)
        self.engine = engine
        self.power = power
        self.worker = worker
        self.power_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="z13-quick-power")
        self.power_state = None
        self.power_pending = False
        self.power_writing = False
        self.queued_profile = None
        self.light_pending = False
        self.rendering = False
        self.stopped = False
        self.dismiss_timer = 0
        self.refresh_timer = 0
        self.power_timer = 0
        self.message = ("", False)
        self.placement = PanelPlacement(self)
        provider = Gtk.CssProvider()
        provider.load_from_data(PANEL_STYLE)
        Gtk.StyleContext.add_provider_for_display(self.get_display(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.add_css_class("z13")
        self.add_css_class("quick-panel")
        self.connect("close-request", self._close_request)
        self.connect("notify::is-active", self._focus_changed)
        if self.find_property("suspended") is not None:
            self.connect("notify::suspended", self._suspension_changed)
        self.connect("notify::visible", self._visibility_changed)
        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._key_pressed)
        self.add_controller(keys)
        click = Gtk.GestureClick(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        click.connect("pressed", self._panel_pressed)
        self.add_controller(click)
        self._build()
        self.refresh()

    def _build(self):
        frame = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        frame.add_css_class("quick-frame")
        self.set_child(frame)

        header = Gtk.Box(spacing=8, margin_top=12, margin_bottom=12, margin_start=15, margin_end=15)
        heading = Gtk.Label(label="Быстрые действия", xalign=0, hexpand=True)
        heading.add_css_class("quick-heading")
        header.append(heading)
        close = Gtk.Button(icon_name="window-close-symbolic", tooltip_text="Закрыть панель")
        close.update_property([Gtk.AccessibleProperty.LABEL], ["Закрыть панель"])
        close.add_css_class("quick-close")
        close.connect("clicked", lambda *_: self.hide())
        header.append(close)
        frame.append(header)
        divider = Gtk.Separator(margin_start=15, margin_end=15)
        divider.add_css_class("quick-divider")
        frame.append(divider)

        scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        frame.append(scroll)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                          margin_top=12, margin_start=15, margin_end=15)
        scroll.set_child(content)

        self.levels = {}
        for zone, title in ZONE_LABELS.items():
            section = self._section(content, title)
            levels = Gtk.Box(homogeneous=True, spacing=5)
            section.append(levels)
            self.levels[zone] = {}
            for brightness in BRIGHTNESS:
                name = LEVEL_LABELS[brightness]
                button = Gtk.ToggleButton(label=name)
                button.update_property([Gtk.AccessibleProperty.LABEL], [f"{title}, яркость: {name.lower()}"])
                button.add_css_class("quick-level")
                button.connect("clicked", self._choose_brightness, zone, brightness)
                levels.append(button)
                self.levels[zone][brightness] = button

        sound = Gtk.Box(spacing=8)
        title = Gtk.Label(label="Светомузыка", xalign=0, hexpand=True)
        title.add_css_class("quick-label")
        sound.append(title)
        self.audio = Gtk.ToggleButton()
        self.audio.add_css_class("quick-audio")
        self.audio.update_property([Gtk.AccessibleProperty.LABEL], ["Светомузыка"])
        self.audio.connect("clicked", self._choose_audio)
        sound.append(self.audio)
        content.append(sound)

        microphone = Gtk.Box(spacing=8)
        mic_title = Gtk.Label(label="Шумоподавление микрофона", xalign=0, hexpand=True, wrap=True)
        mic_title.add_css_class("quick-label")
        microphone.append(mic_title)
        self.microphone = Gtk.ToggleButton()
        self.microphone.add_css_class("quick-audio")
        self.microphone.update_property([Gtk.AccessibleProperty.LABEL], ["Шумоподавление микрофона"])
        self.microphone.connect("clicked", self._choose_microphone)
        microphone.append(self.microphone)
        content.append(microphone)

        self.presets = QuickChoice("Пресет подсветки", self._choose_preset)
        self._section(content, "Пресет подсветки").append(self.presets)
        self.profiles = QuickChoice("Профиль питания", self._choose_profile)
        self._section(content, "Профиль питания").append(self.profiles)
        self.choices = (self.presets, self.profiles)

        self.feedback = Gtk.Label(xalign=0, wrap=True, lines=2, ellipsize=Pango.EllipsizeMode.END,
                                  max_width_chars=36)
        self.feedback.add_css_class("quick-feedback")
        content.append(self.feedback)
        self.settings = Gtk.Button(label="Открыть Z13 Studio", margin_top=12, margin_bottom=12,
                                   margin_start=15, margin_end=15)
        self.settings.add_css_class("quick-settings")
        self.settings.connect("clicked", self._open_settings)
        frame.append(self.settings)

    @staticmethod
    def _section(parent, title):
        section = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        label = Gtk.Label(label=title, xalign=0)
        label.add_css_class("quick-label")
        section.append(label)
        parent.append(section)
        return section

    def toggle(self):
        if self.get_visible():
            self.hide()
            return
        self.message = ("", False)
        self.refresh()
        self.placement.prepare()
        self.present()
        self.placement.after_present()
        self._power_job()

    def _open_settings(self, _button):
        self.hide()
        self.get_application().activate()

    def _close_request(self, _window):
        self.hide()
        return True

    def _key_pressed(self, _controller, key, *_args):
        if key == Gdk.KEY_Escape:
            if not any(choice.dismiss(restore_focus=True) for choice in self.choices):
                self.hide()
            return True
        return False

    def _panel_pressed(self, gesture, _count, x, y):
        event = gesture.get_current_event()
        if event is not None and event.get_surface() != self.get_surface():
            return
        target = self.pick(x, y, Gtk.PickFlags.DEFAULT)
        for choice in self.choices:
            if target != choice and (target is None or not target.is_ancestor(choice)):
                choice.dismiss()

    def _focus_changed(self, *_):
        if self.is_active():
            if self.dismiss_timer:
                GLib.source_remove(self.dismiss_timer)
                self.dismiss_timer = 0
        elif self.get_visible() and not self.dismiss_timer:
            self.dismiss_timer = GLib.timeout_add(180, self._dismiss_if_inactive)

    def _dismiss_if_inactive(self):
        self.dismiss_timer = 0
        if self.get_visible() and not self.is_active():
            self.hide()
        return GLib.SOURCE_REMOVE

    def _suspension_changed(self, *_):
        if self.get_visible() and self.is_suspended():
            self.hide()

    def _visibility_changed(self, *_):
        if self.get_visible():
            self.refresh_timer = GLib.timeout_add(400, self.refresh)
            self.power_timer = GLib.timeout_add_seconds(POWER_REFRESH_SECONDS, self._poll_power)
        else:
            for choice in self.choices:
                choice.dismiss()
            self.placement.cancel_positioning()
            if self.refresh_timer:
                GLib.source_remove(self.refresh_timer)
                self.refresh_timer = 0
            if self.dismiss_timer:
                GLib.source_remove(self.dismiss_timer)
                self.dismiss_timer = 0
            if self.power_timer:
                GLib.source_remove(self.power_timer)
                self.power_timer = 0

    def _poll_power(self):
        self._power_job()
        return GLib.SOURCE_CONTINUE

    def refresh(self):
        state = self.engine.snapshot()
        status = state["status"]
        self.rendering = True
        try:
            for zone, buttons in self.levels.items():
                effect = status["current"].get(zone, state["manual"][zone])
                level = "off" if effect["mode"] == "off" else effect["brightness"]
                for key, button in buttons.items():
                    button.set_active(key == level)
                    present = status["dry_run"] or zone in status["devices"]
                    button.set_sensitive(present and not self.light_pending)
            running = state["audio"]["enabled"] and state["automation"]
            self.audio.set_active(running)
            self.audio.set_label("Вкл." if running else "Выкл.")
            self.audio.set_sensitive(not self.light_pending)
            mic = self.get_application().mic.snapshot()
            self.microphone.set_active(mic["enabled"])
            self.microphone.set_label("Вкл." if mic["enabled"] else "Обход")
            self.microphone.set_tooltip_text(mic["error"] or None)
            names = {None: "Выбрать пресет…", **{preset["id"]: preset["name"] for preset in state["presets"]}}
            self.presets.update(names, None)
            self.presets.set_sensitive(bool(state["presets"]) and not self.light_pending)
            if self.power_state is None:
                self.profiles.update({None: "Загрузка…" if self.power_pending else "Профили недоступны"}, None)
            else:
                profiles = {**STOCK, **{name: name for name, profile in self.power_state.profiles.items()
                                       if name not in STOCK and not profile.empty}}
                if self.power_state.active and self.power_state.active not in profiles:
                    profiles[self.power_state.active] = self.power_state.active
                self.profiles.update({None: "Выбрать профиль…", **profiles}, self.power_state.active)
            self.profiles.set_sensitive(self.power_state is not None and not self.power_writing)
        finally:
            self.rendering = False
        message, error = self.message
        if not message:
            message = "Симуляция" if status["dry_run"] else status["hardware_error"] or ""
            error = bool(status["hardware_error"] and not status["dry_run"])
        self.feedback.set_label(message.split("\n", 1)[0])
        self.feedback.set_tooltip_text(message or None)
        self.feedback.set_visible(bool(message))
        if error:
            self.feedback.add_css_class("error")
        else:
            self.feedback.remove_css_class("error")
        return GLib.SOURCE_CONTINUE

    def _choose_brightness(self, _button, zone, brightness):
        def apply():
            state = self.engine.snapshot()
            effect = state["status"]["current"].get(zone, state["manual"][zone])
            # An off hardware reading may have no effect metadata. Use the saved effect to turn it back on.
            if effect["mode"] == "off":
                effect = state["manual"][zone]
            return self.engine.apply(effects={zone: brightness_effect(effect, brightness)})

        self._light_job(apply, f"{ZONE_LABELS[zone]} · {LEVEL_LABELS[brightness].lower()}")

    def _choose_audio(self, button):
        enabled = button.get_active()
        self._light_job(lambda: self.engine.update(audio_toggle_patch(self.engine.snapshot(), enabled)),
                        "Светомузыка включена" if enabled else "Светомузыка выключена")

    def _choose_microphone(self, _button):
        if not self.rendering:
            self.get_application().toggle_microphone()
            self.refresh()

    def _choose_preset(self, preset):
        self._light_job(lambda: self.engine.apply(preset_id=preset), "Пресет применён")

    def _choose_profile(self, profile):
        if self.power_state is not None and profile != self.power_state.active:
            self._power_job(profile)

    def _light_job(self, operation, message):
        if self.rendering or self.light_pending or self.stopped:
            return
        self.light_pending = True
        self.message = ("Применяем…", False)
        self.refresh()
        future = self.worker.submit(operation)
        future.add_done_callback(lambda result: GLib.idle_add(self._light_complete, result, message))

    def _light_complete(self, result, message):
        if not self.stopped:
            self.light_pending = False
            try:
                result.result()
            except Exception as error:
                self.message = (str(error), True)
            else:
                self.message = (message, False)
            self.get_application().sync_lighting()
            self.refresh()
        return GLib.SOURCE_REMOVE

    def _power_job(self, profile=None):
        if self.stopped:
            return
        if self.power_pending:
            if profile is not None:
                self.queued_profile = profile
                self.power_writing = True
                self.message = ("Переключаем профиль…", False)
                self.refresh()
            return
        self.power_pending = True
        if profile:
            self.power_writing = True
            self.message = ("Переключаем профиль…", False)
        self.refresh()

        def run():
            if profile:
                self.power.activate(profile)
            return self.power.read()

        future = self.power_worker.submit(run)
        future.add_done_callback(lambda result: GLib.idle_add(self._power_complete, result, profile))

    def _power_complete(self, result, profile):
        if not self.stopped:
            self.power_pending = False
            self.power_writing = False
            try:
                self.power_state = result.result()
            except Exception as error:
                if profile is None:
                    self.power_state = None
                    self.profiles.set_tooltip_text(str(error))
                else:
                    self.message = (str(error), True)
            else:
                self.profiles.set_tooltip_text(None)
                if profile:
                    self.message = ("Профиль питания переключён", False)
            queued, self.queued_profile = self.queued_profile, None
            if queued is not None:
                self._power_job(queued)
            else:
                self.refresh()
        return GLib.SOURCE_REMOVE

    def stop(self):
        self.stopped = True
        self.hide()
        self.placement.close()
        self.power_worker.shutdown(wait=False, cancel_futures=True)
