#!/usr/bin/env python3
"""Native controls for the Z13 lighting engine."""

from __future__ import annotations

import argparse
import colorsys
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import math
from ntpath import basename
import sys
import time
from uuid import uuid4

import cairo
import gi

from quick_panel import QuickPanel, audio_toggle_patch

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango

from power_backend import PowerBackend
from z13backend import BRIGHTNESS, MODES, SPEEDS, ZONES, Engine


APP_ID = "io.github.z13studio.Z13Studio"
MODE_NAMES = {
    "static": "Постоянный", "breathe": "Дыхание", "cycle": "Смена цветов",
    "rainbow": "Радуга", "strobe": "Стробоскоп", "off": "Выключено",
}
MODE_ICONS = {
    "static": "media-playback-stop-symbolic", "breathe": "view-refresh-symbolic",
    "cycle": "media-playlist-repeat-symbolic", "rainbow": "preferences-color-symbolic",
    "strobe": "weather-storm-symbolic", "off": "system-shutdown-symbolic",
}
TARGET_NAMES = {"all": "Обе зоны", "keyboard": "Клавиатура", "lightbar": "Задняя полоса"}
BRIGHTNESS_NAMES = {"off": "Выкл.", "low": "Низкая", "medium": "Средняя", "high": "Высокая"}
SPEED_NAMES = {"slow": "Медленно", "normal": "Обычно", "fast": "Быстро"}
SOURCE_NAMES = {"output": "Звук системы", "microphone": "Микрофон"}
AUDIO_MODES = {"reactive": "Цвет и яркость по звуку", "preset": "Пресет по порогу"}
STYLE = b"""
window.z13 { background: #10151b; color: #eef4f7; }
.z13 .topbar { background: #141b22; color: #eef4f7; border-bottom: 1px solid #29343d;
  padding: 8px 13px; box-shadow: none; }
.z13 .product { font-size: 15px; font-weight: 750; }
.z13 .hardware-name, .z13 .hint, .z13 .caption { color: #a7b5c3; }
.z13 .hardware-name, .z13 .caption, .z13 .device, .z13 .footer-note { font-size: 12px; }
.z13 .product-icon { color: #b7ed9f; }
.z13 .sidebar { background: #151d25; border-right: 1px solid #29343d; }
.z13 .sidebar button.nav, .z13 .sidebar button.preset { min-height: 34px; padding: 0 10px;
  border: 1px solid transparent; background: transparent; box-shadow: none; text-shadow: none; }
.z13 .sidebar button.nav label, .z13 .sidebar button.preset label { color: #c8d4de; }
.z13 .sidebar button.nav:hover, .z13 .sidebar button.preset:hover { background: #212d37; }
.z13 .sidebar button.nav:checked, .z13 .sidebar button.preset:checked {
  border-color: #3a5549; background: #22372e; color: #c5f6b3; }
.z13 .sidebar button.nav:checked label, .z13 .sidebar button.preset:checked label { color: #d3f8c7; }
.z13 .sidebar-title { color: #a7b5c3; font-size: 12px; font-weight: 720; }
.z13 .side-line { background: #2a3842; min-height: 1px; }
.z13 .auto-box { background: #121920; border-top: 1px solid #29343d; }
.z13 .auto-title, .z13 .field { font-weight: 670; }
.z13 .auto-status { color: #a7b5c3; font-size: 11px; }
.z13 .headline { font-size: 33px; font-weight: 740; color: #f0f7fa; }
.z13 .section-title { font-size: 18px; font-weight: 720; color: #edf5f7; }
.z13 .device { min-height: 20px; box-shadow: none; border: 1px solid #405161; border-radius: 6px; padding: 5px 8px;
  color: #d1dce3; background: #172029; }
.z13 .device:hover { background: #23313e; }
.z13 .device.online { color: #c5f6b3; border-color: #3c634b; background: #1d3128; }
.z13 .device.bad { color: #ffcbaa; border-color: #6b4a3e; background: #392b27; }
.z13 .panel { background: #172029; border: 1px solid #2d3a46; border-radius: 12px; }
.z13 .preview { background: #121b23; border: 1px solid #31434c; border-radius: 12px; }
.z13 .section-line { background: #2c3944; min-height: 1px; }
.z13 .mode { min-height: 45px; padding: 2px 6px; font-size: 11px; font-weight: 650;
  border: 1px solid #384752; background: #1b2630; box-shadow: none; }
.z13 .mode:hover { border-color: #739182; background: #26363d; }
.z13 .mode:checked { border-color: #6e9a73; background: #253e32; color: #d4f8c6; }
.z13 .mode.mic-preset { min-height: 34px; font-size: 13px; }
.z13 .zone-tabs button { min-height: 36px; padding: 1px 14px; background: #172029;
  border-color: #364650; box-shadow: none; }
.z13 .zone-tabs button:hover { background: #26363d; }
.z13 .zone-tabs button:checked { background: #253e32; border-color: #6e9a73; color: #d4f8c6; }
.z13 .suggested-action { background: #b7ed9f; color: #172816; border-color: #b7ed9f;
  box-shadow: none; text-shadow: none; font-weight: 760; }
.z13 .suggested-action:hover { background: #ccf5ba; border-color: #ccf5ba; }
.z13 .suggested-action:active { background: #a3d98c; }
.z13 button:focus-visible, .z13 dropdown:focus-visible, .z13 entry:focus-visible,
.z13 switch:focus-visible, .z13 scale:focus-visible { outline: 2px solid #b7ed9f; outline-offset: 2px; }
.z13 .footer { background: #151d25; border-top: 1px solid #29343d; }
.z13 .footer-note { color: #b6c4ce; }
.z13 .error, .z13 .warn { color: #ffd1b6; }
.z13 .success { color: #c5f6b3; }
.z13 .rule-match { color: #c5f6b3; }
.z13 trough > highlight, .z13 levelbar block.filled { background: #a1d58f; }
.z13 levelbar trough { min-height: 8px; border-radius: 6px; background: #263642; }
.z13 levelbar block { border-radius: 6px; }
.z13 levelbar.low-band block.filled { background: #ff542d; }
.z13 levelbar.mid-band block.filled { background: #71ee57; }
.z13 levelbar.high-band block.filled { background: #4891ff; }
.z13 label.value { font-feature-settings: "tnum"; font-weight: 710; color: #c9efbd; }
"""


def box(vertical=False, spacing=0):
    return Gtk.Box(orientation=Gtk.Orientation.VERTICAL if vertical else Gtk.Orientation.HORIZONTAL, spacing=spacing)


def margin(widget, top=0, right=0, bottom=0, left=0):
    widget.set_margin_top(top)
    widget.set_margin_end(right)
    widget.set_margin_bottom(bottom)
    widget.set_margin_start(left)
    return widget


def label(text="", style=None, wrap=False):
    widget = Gtk.Label(label=text, xalign=0, wrap=wrap)
    if style:
        widget.add_css_class(style)
    return widget


def icon(name, size=16):
    return Gtk.Image.new_from_icon_name(name) if size == 16 else Gtk.Image(icon_name=name, pixel_size=size)


def spacer():
    return Gtk.Box(hexpand=True)


def line(style="section-line"):
    widget = Gtk.Separator()
    widget.add_css_class(style)
    return widget


def accessible_name(widget, name):
    widget.update_property([Gtk.AccessibleProperty.LABEL], [name])


def button(text, signal=None, *, style=None, icon_name=None):
    widget = Gtk.Button()
    if icon_name:
        content = box(spacing=8)
        content.set_halign(Gtk.Align.CENTER)
        content.append(icon(icon_name))
        content.append(label(text))
        widget.set_child(content)
    else:
        widget.set_label(text)
    if style:
        widget.add_css_class(style)
    if signal:
        widget.connect("clicked", signal)
    return widget


def icon_button(icon_name, description, signal):
    widget = Gtk.Button(icon_name=icon_name, tooltip_text=description)
    accessible_name(widget, description)
    widget.connect("clicked", signal)
    return widget


def clear(container):
    while child := container.get_first_child():
        container.remove(child)


class Choice(Gtk.DropDown):
    def __init__(self, names, title, action=None):
        super().__init__()
        self.values = []
        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", self.setup_label)
        factory.connect("bind", self.bind_label)
        self.set_factory(factory)
        self.replace(names)
        accessible_name(self, title)
        if action:
            self.connect("notify::selected", lambda *_: action(self.value()))

    @staticmethod
    def setup_label(_factory, item):
        text = label()
        text.set_ellipsize(Pango.EllipsizeMode.END)
        text.set_max_width_chars(23)
        item.set_child(text)

    @staticmethod
    def bind_label(_factory, item):
        text = item.get_item().get_string()
        item.get_child().set_label(text)
        item.get_child().set_tooltip_text(text)

    def replace(self, names, selected=None):
        self.values = list(names)
        self.set_model(Gtk.StringList.new(list(names.values())))
        self.select_value(selected)

    def value(self):
        index = self.get_selected()
        return self.values[index] if index < len(self.values) else None

    def select_value(self, value):
        self.set_selected(self.values.index(value) if value in self.values else 0)


def rounded(cr, x, y, width, height, radius):
    cr.new_sub_path()
    for center, angle in (
        ((x + width - radius, y + radius), -90),
        ((x + width - radius, y + height - radius), 0),
        ((x + radius, y + height - radius), 90),
        ((x + radius, y + radius), 180),
    ):
        cr.arc(*center, radius, math.radians(angle), math.radians(angle + 90))
    cr.close_path()


def rgb(text):
    return tuple(int(text[index:index + 2], 16) / 255 for index in (1, 3, 5))


def mix(first, second, progress):
    return tuple(a + (b - a) * progress for a, b in zip(first, second))


def preview_color(effect, phase, offset=0):
    first = rgb(effect["color"]) if effect["color"] != "#000000" else (.39, .75, .91)
    second = rgb(effect["color2"]) if effect["color2"] != "#000000" else tuple(v * .11 for v in first)
    mode = effect["mode"]
    if mode == "breathe":
        return mix(first, second, (1 - math.cos(2 * math.pi * phase)) / 2)
    if mode in ("cycle", "rainbow"):
        hue = phase + (offset if mode == "rainbow" else 0)
        return colorsys.hsv_to_rgb(hue % 1, .71, 1)
    if mode == "strobe":
        return tuple(v * (.69 + .31 * math.cos(phase * 2 * math.pi)) for v in first)
    return first


def effect_level(effect):
    if effect["mode"] == "off":
        return 0
    return {"off": 0, "low": .37, "medium": .66, "high": 1}[effect["brightness"]]


class Preview(Gtk.DrawingArea):
    def __init__(self, owner):
        super().__init__(hexpand=True, vexpand=True, content_width=330, content_height=291)
        self.owner = owner
        self.playing = Gtk.Settings.get_default().get_property("gtk-enable-animations")
        self.elapsed = 0.0
        self.last = time.monotonic()
        self.set_draw_func(self.draw)
        accessible_name(self, "Схема подсветки клавиатуры и задней полосы")
        self.add_tick_callback(self.tick)

    def tick(self, widget, clock):
        moment = time.monotonic()
        animated = any(effect["mode"] in ("breathe", "cycle", "rainbow", "strobe")
                       for effect in self.owner.draft.values())
        if self.playing and animated:
            self.elapsed += min(moment - self.last, .1)
            self.queue_draw()
        self.last = moment
        return GLib.SOURCE_CONTINUE

    def draw(self, area, cr, width, height):
        cr.set_source_rgb(.057, .082, .108)
        rounded(cr, 0, 0, width, height, 7)
        cr.fill()
        cr.rectangle(0, 0, width, height)
        cr.clip()
        cr.set_source_rgba(.34, .48, .55, .28)
        for x in range(13, width, 15):
            for y in range(14, height, 15):
                cr.rectangle(x, y, 1, 1)
        cr.fill()

        scale = max(.3, min((width - 31) / 465, (height - 15) / 282, 1.18))
        cr.translate((width - scale * 465) / 2, (height - scale * 282) / 2)
        cr.scale(scale, scale)
        keyboard, lightbar = (self.owner.draft[zone] for zone in ZONES)
        kb_level, bar_level = effect_level(keyboard), effect_level(lightbar)
        kb_phase, bar_phase = self.phase(keyboard), self.phase(lightbar)

        cr.select_font_face("sans-serif", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(13)
        cr.set_source_rgb(.70, .78, .83)
        cr.move_to(36, 24)
        cr.show_text("Задняя полоса")
        cr.move_to(36, 104)
        cr.show_text("Клавиатура")

        # Rear edge housing and the luminous strip in the same registered view.
        self.housing(cr, 34, 37, 397, 38, 9)
        for i in range(44):
            current = preview_color(lightbar, bar_phase, i / 55)
            x = 54 + i * 8.13
            if bar_level > 0:
                cr.set_source_rgba(*current, .22 * bar_level)
                rounded(cr, x - 1.5, 48, 9, 15, 3)
                cr.fill()
            cr.set_source_rgb(*mix((.15, .20, .25), current, bar_level))
            rounded(cr, x, 52, 5.7, 7, 1.5)
            cr.fill()

        # Key silhouettes preview the requested effect without promising per-key addressing.
        self.housing(cr, 34, 116, 397, 150, 12)
        for row, widths in enumerate((
            (29, 22, 22, 22, 22, 22, 22, 22, 22, 22, 22, 22, 22, 44),
            (38, 22, 22, 22, 22, 22, 22, 22, 22, 22, 22, 22, 22, 35),
            (45, 22, 22, 22, 22, 22, 22, 22, 22, 22, 22, 22, 49),
            (55, 22, 22, 22, 22, 22, 22, 22, 22, 22, 22, 67),
            (35, 29, 26, 142, 24, 24, 27, 24, 25),
        )):
            x = 48
            y = 128 + row * 25
            key_scale = (369 - (len(widths) - 1) * 4) / sum(widths)
            for original_width in widths:
                key_width = original_width * key_scale
                current = preview_color(keyboard, kb_phase, x / 565)
                cr.set_source_rgb(*mix((.12, .17, .22), current, .14 * kb_level))
                rounded(cr, x, y, key_width, 20, 3)
                cr.fill_preserve()
                cr.set_source_rgb(*mix((.22, .29, .35), current, .70 * kb_level))
                cr.set_line_width(.75)
                cr.stroke()
                cr.set_source_rgb(*mix((.31, .40, .46), current, .85 * kb_level))
                cr.rectangle(x + 5, y + 5, min(6, key_width - 8), 1.3)
                cr.fill()
                x += key_width + 4

    def phase(self, effect):
        speed = {"slow": .46, "normal": .75, "fast": 1.19}[effect["speed"]]
        return self.elapsed * speed / (1 if effect["mode"] == "strobe" else 3)

    @staticmethod
    def housing(cr, x, y, width, height, radius):
        cr.set_source_rgb(.086, .124, .162)
        rounded(cr, x, y, width, height, radius)
        cr.fill_preserve()
        cr.set_line_width(1)
        cr.set_source_rgb(.24, .33, .39)
        cr.stroke()


class StudioWindow(Gtk.ApplicationWindow):
    def __init__(self, app, engine):
        super().__init__(application=app, title="Z13 Studio", default_width=1170, default_height=765)
        self.add_css_class("z13")
        self.engine = engine
        self.state = engine.snapshot()
        self.draft = deepcopy(self.state["manual"])
        self.selected = None
        self.zone = "keyboard"
        self.preset_scope = "all"
        self.page = "light"
        self.rendering = False
        self.busy = False
        self.closing = False
        self.worker = app.worker
        self.threshold_timeout = 0
        self.process_names = []
        self.feedback = None
        self.last_device = None
        self.connect("close-request", self.close_request)

        self.set_titlebar(self.make_header())
        root = box()
        self.set_child(root)
        root.append(self.make_sidebar())

        workspace = box(True)
        workspace.set_hexpand(True)
        root.append(workspace)
        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, transition_duration=150)
        self.stack.set_vexpand(True)
        workspace.append(self.stack)
        for key, make_page in (
            ("light", self.make_editor), ("audio", self.make_audio), ("rules", self.make_rules),
        ):
            scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vscrollbar_policy=Gtk.PolicyType.AUTOMATIC)
            scroller.set_child(make_page())
            self.stack.add_named(scroller, key)
        from monitor_page import MonitorPage
        from microphone_page import MicrophonePage
        from power_page import PowerPage

        self.extra_pages = {
            "microphone": MicrophonePage(app.mic, dry_run=app.dry_run),
            "monitor": MonitorPage(),
            "power": PowerPage(dry_run=self.state["status"]["dry_run"]),
        }
        self.extra_pages["power"].backend = app.power_backend
        for key, child in self.extra_pages.items():
            self.stack.add_named(child, key)
        self.connect("notify::visible", lambda *_: self.activate_extra_pages())
        workspace.append(self.make_footer())

        self.refresh_controls()
        self.switch_page("light")
        self.refresh_status()
        self.status_timer = GLib.timeout_add(260, self.refresh_status)

    def make_header(self):
        header = Gtk.HeaderBar()
        header.add_css_class("topbar")
        header.set_title_widget(Gtk.Box())
        mark = icon("input-keyboard-symbolic", 22)
        mark.add_css_class("product-icon")
        header.pack_start(mark)
        header.pack_start(label("Z13 Studio", "product"))
        header.pack_start(label("ROG Flow Z13", "hardware-name"))

        self.device = button("Проверка подключения…", self.diagnostics, style="device")
        self.device.set_tooltip_text("Подключение и диагностика")
        header.pack_end(self.make_menu())
        header.pack_end(self.device)
        return header

    def make_menu(self):
        menu = Gio.Menu()
        menu.append("Подключение и диагностика", "app.diagnostics")
        menu.append("Выйти из Z13 Studio", "app.quit")
        drop = Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu, tooltip_text="Меню приложения")
        accessible_name(drop, "Меню приложения")
        return drop

    def make_sidebar(self):
        side = box(True)
        side.add_css_class("sidebar")
        side.set_hexpand(False)
        side.set_size_request(215, -1)

        self.nav = {}
        nav = margin(box(True, 3), 16, 12, 14, 12)
        for key, name, symbol in (
            ("light", "Подсветка", "display-brightness-symbolic"),
            ("audio", "Реакция на звук", "audio-volume-high-symbolic"),
            ("microphone", "Микрофон", "audio-input-microphone-symbolic"),
            ("rules", "Программы", "application-x-executable-symbolic"),
            ("monitor", "Мониторинг", "utilities-system-monitor-symbolic"),
            ("power", "Питание", "battery-good-symbolic"),
        ):
            content = box(spacing=10)
            content.append(icon(symbol))
            content.append(label(name))
            item = Gtk.ToggleButton(child=content)
            item.add_css_class("nav")
            accessible_name(item, name)
            item.connect("clicked", lambda _, page=key: self.switch_page(page))
            nav.append(item)
            self.nav[key] = item
        side.append(nav)
        side.append(margin(line("side-line"), 0, 18, 0, 18))

        preset_header = margin(box(spacing=8), 13, 14, 7, 22)
        preset_header.append(label("ПРЕСЕТЫ", "sidebar-title"))
        preset_header.append(spacer())
        add = icon_button("list-add-symbolic", "Создать пресет на основе текущих настроек", self.new_preset)
        add.add_css_class("flat")
        preset_header.append(add)
        side.append(preset_header)
        preset_scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vscrollbar_policy=Gtk.PolicyType.AUTOMATIC)
        preset_scroll.set_vexpand(True)
        self.presets = margin(box(True, 4), 0, 12, 12, 12)
        preset_scroll.set_child(self.presets)
        side.append(preset_scroll)

        auto_area = box(True, 5)
        auto_area.add_css_class("auto-box")
        auto_group = margin(box(True, 5), 14, 13, 15, 15)
        auto_area.append(auto_group)
        auto_top = box(spacing=5)
        auto_top.append(label("Автоматизация", "auto-title"))
        auto_top.append(spacer())
        self.automation = Gtk.Switch(valign=Gtk.Align.CENTER, tooltip_text="Запустить или приостановить отслеживание")
        accessible_name(self.automation, "Автоматизация")
        self.automation.connect("notify::active", self.toggle_automation)
        auto_top.append(self.automation)
        auto_group.append(auto_top)
        self.auto_status = label("На паузе", "auto-status", wrap=True)
        auto_group.append(self.auto_status)
        self.resume_zones = button("Возобновить для всех", lambda _: self.update(
            {"automation": True}, "Автоматизация действует в обеих зонах."), style="flat")
        auto_group.append(self.resume_zones)
        side.append(auto_area)
        return side

    def make_page(self, heading, subtitle):
        result = margin(box(True, 19), 23, 24, 21, 24)
        heading_box = box(True, 3)
        title = label(heading, "headline")
        heading_box.append(title)
        heading_box.append(label(subtitle, "hint", wrap=True))
        result.append(heading_box)
        return result, title

    def make_panel(self, outer_class="panel", pad=15):
        outer = box(True)
        outer.add_css_class(outer_class)
        inner = margin(box(True, 11), pad, pad, pad, pad)
        outer.append(inner)
        return outer, inner

    def make_editor(self):
        page, self.editor_title = self.make_page("Подсветка", "У каждой зоны свой эффект, цвет и яркость.")
        tabs = box(spacing=7)
        tabs.add_css_class("zone-tabs")
        tabs.set_halign(Gtk.Align.START)
        self.zone_tabs = {}
        for zone, symbol in (("keyboard", "input-keyboard-symbolic"), ("lightbar", "display-brightness-symbolic")):
            content = box(spacing=8)
            content.append(icon(symbol))
            content.append(label(TARGET_NAMES[zone]))
            tab = Gtk.ToggleButton(child=content)
            if self.zone_tabs:
                tab.set_group(self.zone_tabs["keyboard"])
            accessible_name(tab, TARGET_NAMES[zone])
            tab.connect("toggled", self.pick_zone, zone)
            self.zone_tabs[zone] = tab
            tabs.append(tab)
        page.append(tabs)
        self.editor_layout = box(spacing=13)
        page.append(self.editor_layout)

        frame, preview_panel = self.make_panel("preview", 15)
        frame.set_hexpand(True)
        self.editor_layout.append(frame)
        intro = box(spacing=8)
        intro.append(label("Предпросмотр", "section-title"))
        intro.append(spacer())
        self.preview = Preview(self)
        self.play_button = Gtk.ToggleButton(valign=Gtk.Align.CENTER)
        self.play_button.add_css_class("flat")
        self.play_button.set_active(not self.preview.playing)
        self.play_button.connect("toggled", self.toggle_preview)
        self.toggle_preview(self.play_button)
        intro.append(self.play_button)
        preview_panel.append(intro)
        preview_panel.append(self.preview)
        footer = box(spacing=6)
        self.preview_note = label("", "caption", wrap=True)
        footer.append(self.preview_note)
        preview_panel.append(footer)

        settings_frame, settings = self.make_panel()
        settings_frame.set_size_request(322, -1)
        settings_frame.set_valign(Gtk.Align.START)
        self.editor_layout.append(settings_frame)
        heading = box(spacing=4)
        self.zone_heading = label("Эффект клавиатуры", "section-title")
        heading.append(self.zone_heading)
        heading.append(spacer())
        self.preset_menu = Gtk.MenuButton(icon_name="view-more-symbolic", tooltip_text="Действия с пресетом")
        self.preset_menu.add_css_class("flat")
        accessible_name(self.preset_menu, "Действия с пресетом")
        heading.append(self.preset_menu)
        settings.append(heading)

        self.mode_buttons = {}
        modes = Gtk.Grid(column_homogeneous=True, column_spacing=5, row_spacing=5)
        group = None
        for index, value in enumerate(MODES):
            item = Gtk.ToggleButton()
            item.add_css_class("mode")
            if group:
                item.set_group(group)
            else:
                group = item
            contents = box(True, 3)
            contents.append(icon(MODE_ICONS[value]))
            name = label(MODE_NAMES[value])
            name.set_halign(Gtk.Align.CENTER)
            contents.append(name)
            item.set_child(contents)
            item.connect("toggled", self.change_mode, value)
            accessible_name(item, MODE_NAMES[value])
            modes.attach(item, index % 3, index // 3, 1, 1)
            self.mode_buttons[value] = item
        settings.append(modes)
        settings.append(line())

        self.primary = self.color_button("Основной цвет", "color")
        self.secondary = self.color_button("Второй цвет", "color2")
        self.primary_hex = label("", "caption")
        self.secondary_hex = label("", "caption")
        primary = box(spacing=8)
        primary.append(self.primary_hex)
        primary.append(self.primary)
        secondary = box(spacing=8)
        secondary.append(self.secondary_hex)
        secondary.append(self.secondary)
        self.primary_row = self.field_row("Цвет", primary)
        self.secondary_row = self.field_row("Второй цвет", secondary)
        settings.append(self.primary_row)
        settings.append(self.secondary_row)
        self.brightness_choice = Choice({key: BRIGHTNESS_NAMES[key] for key in BRIGHTNESS}, "Яркость", lambda v: self.change("brightness", v))
        self.speed_choice = Choice({key: SPEED_NAMES[key] for key in SPEEDS}, "Скорость", lambda v: self.change("speed", v))

        self.brightness_row = self.field_row("Яркость", self.brightness_choice)
        settings.append(self.brightness_row)
        self.speed_row = self.field_row("Скорость", self.speed_choice)
        settings.append(self.speed_row)
        self.scope_control = Choice(TARGET_NAMES, "Зоны пресета", self.change_scope)
        self.scope_row = self.field_row("Зоны пресета", self.scope_control)
        settings.append(self.scope_row)
        return page

    @staticmethod
    def field_row(title, widget):
        row = box(spacing=8)
        name = label(title, "field")
        name.set_hexpand(True)
        name.set_mnemonic_widget(widget)
        row.append(name)
        widget.set_valign(Gtk.Align.CENTER)
        row.append(widget)
        return row

    def color_button(self, title, field):
        dialog = Gtk.ColorDialog(title=title, with_alpha=False)
        widget = Gtk.ColorDialogButton(dialog=dialog)
        accessible_name(widget, title)
        widget.connect("notify::rgba", lambda item, _: self.color_changed(field, item.get_rgba()))
        return widget

    def make_audio(self):
        page, _ = self.make_page("Реакция на звук", "Управляйте подсветкой по музыке, системному звуку или микрофону.")
        panel, content = self.make_panel(pad=18)
        page.append(panel)

        self.audio_switch = Gtk.Switch(valign=Gtk.Align.CENTER)
        accessible_name(self.audio_switch, "Запустить звуковой режим")
        self.audio_switch.connect("notify::active", self.toggle_audio)
        content.append(self.field_row("Запустить звуковой режим", self.audio_switch))
        self.audio_mode = Choice(AUDIO_MODES, "Режим звука", lambda v: self.update_audio({"mode": v}))
        self.audio_source = Choice(SOURCE_NAMES, "Источник звука", lambda v: self.update_audio({"source": v}))
        self.audio_target = Choice(TARGET_NAMES, "Зоны звука", lambda v: self.update_audio({"target": v}))
        self.audio_preset = Choice({None: "Выберите пресет"}, "Пресет для звука", lambda v: self.update_audio({"preset": v}))
        self.audio_preset.set_enable_search(True)
        content.append(self.field_row("Режим", self.audio_mode))
        content.append(self.field_row("Источник", self.audio_source))
        self.audio_target_row = self.field_row("Зоны", self.audio_target)
        self.audio_preset_row = self.field_row("Пресет", self.audio_preset)
        content.append(self.audio_target_row)
        content.append(self.audio_preset_row)
        content.append(line())

        threshold_heading = box(spacing=5)
        self.threshold_label = label("Порог тишины", "field")
        threshold_heading.append(self.threshold_label)
        threshold_heading.append(spacer())
        self.threshold_value = label("", "value")
        threshold_heading.append(self.threshold_value)
        content.append(threshold_heading)
        self.threshold = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 1, 100, 1)
        accessible_name(self.threshold, "Порог уровня звука")
        self.threshold.connect("value-changed", self.threshold_changed)
        content.append(self.threshold)

        signal_panel, signal = self.make_panel(pad=18)
        page.append(signal_panel)
        signal_title = box(spacing=8)
        signal_title.append(label("Входной сигнал", "section-title"))
        signal_title.append(spacer())
        self.audio_swatch = Gtk.DrawingArea(content_width=18, content_height=16)
        self.audio_swatch.set_draw_func(self.draw_audio_swatch)
        self.audio_output = label("", "value")
        signal_title.append(self.audio_swatch)
        signal_title.append(self.audio_output)
        signal.append(signal_title)
        self.live_sound_effect = None

        meter_heading = box(spacing=8)
        meter_heading.append(label("Уровень сигнала", "field"))
        meter_heading.append(spacer())
        self.audio_level = label("Нет сигнала", "caption")
        meter_heading.append(self.audio_level)
        signal.append(meter_heading)
        self.audio_meter = Gtk.LevelBar(min_value=0, max_value=1)
        accessible_name(self.audio_meter, "Уровень сигнала")
        signal.append(self.audio_meter)
        self.audio_bands = box(spacing=13)
        self.band_meters = []
        for name, style in (("Низкие", "low-band"), ("Средние", "mid-band"), ("Высокие", "high-band")):
            column = box(True, 4)
            column.set_hexpand(True)
            column.append(label(name + " частоты", "caption"))
            meter = Gtk.LevelBar(min_value=0, max_value=1)
            meter.add_css_class(style)
            accessible_name(meter, name + " частоты")
            column.append(meter)
            self.audio_bands.append(column)
            self.band_meters.append(meter)
        signal.append(self.audio_bands)
        self.audio_issue = label("", "warn", wrap=True)
        signal.append(self.audio_issue)
        self.audio_note = label("", "caption", wrap=True)
        signal.append(self.audio_note)
        return page

    def make_rules(self):
        page, _ = self.make_page("Программы", "Назначьте программе пресет, который включится, пока она запущена.")
        panel, body = self.make_panel(pad=18)
        page.append(panel)
        body.append(label("Правила запуска", "section-title"))
        body.append(label("В каждой зоне действует верхнее совпавшее правило. В остальных зонах может работать звук.", "caption", wrap=True))

        self.rule_list = box(True, 9)
        body.append(self.rule_list)
        body.append(line())
        body.append(label("Добавить правило", "section-title"))

        heading = box(spacing=8)
        self.process_entry = Gtk.Entry(placeholder_text="Имя процесса, например firefox", hexpand=True)
        accessible_name(self.process_entry, "Имя процесса для нового правила")
        heading.append(self.process_entry)
        self.process_choice = Choice({None: "Запущенные процессы"}, "Подставить запущенный процесс", self.select_process)
        self.process_choice.set_enable_search(True)
        heading.append(self.process_choice)
        heading.append(icon_button("view-refresh-symbolic", "Обновить список процессов", lambda _: self.refresh_processes(force=True)))
        body.append(heading)

        actions = box(spacing=8)
        self.new_rule_preset = Choice({None: "Выберите пресет"}, "Пресет нового правила")
        self.new_rule_preset.set_enable_search(True)
        self.new_rule_preset.set_hexpand(True)
        actions.append(self.new_rule_preset)
        self.add_rule_button = button("Добавить правило", self.add_rule, style="suggested-action", icon_name="list-add-symbolic")
        actions.append(self.add_rule_button)
        body.append(actions)
        self.process_entry.connect("activate", self.add_rule)
        return page

    def make_footer(self):
        outer = box(True)
        outer.add_css_class("footer")
        footer = margin(box(spacing=9), 10, 23, 10, 23)
        outer.append(footer)
        self.footer_note = label("", "footer-note", wrap=True)
        self.footer_note.set_hexpand(True)
        self.footer_note.set_ellipsize(Pango.EllipsizeMode.END)
        footer.append(self.footer_note)
        self.editor_actions = box(spacing=8)
        self.save = button("Сохранить пресет", self.save_preset)
        self.apply_zone = button("Применить зону", self.apply_zone_effect)
        self.apply = button("Применить обе зоны", self.apply_manual, style="suggested-action")
        self.editor_actions.append(self.save)
        self.editor_actions.append(self.apply_zone)
        self.editor_actions.append(self.apply)
        footer.append(self.editor_actions)
        return outer

    def toggle_preview(self, widget):
        playing = not widget.get_active()
        self.preview.playing = playing
        message = "Приостановить анимацию" if playing else "Возобновить анимацию"
        widget.set_child(icon("media-playback-pause-symbolic" if playing else "media-playback-start-symbolic"))
        widget.set_tooltip_text(message)
        accessible_name(widget, message)

    def color_changed(self, field, color):
        value = "#{:02X}{:02X}{:02X}".format(*(round(getattr(color, key) * 255) for key in ("red", "green", "blue")))
        self.change(field, value)

    def change_mode(self, widget, value):
        if widget.get_active():
            self.change("mode", value)

    def change(self, field, value):
        if self.rendering or value is None:
            return
        self.draft[self.zone][field] = value
        self.feedback = None
        self.refresh_editor_state()
        self.render_feedback()

    def pick_zone(self, tab, zone):
        if not self.rendering and tab.get_active():
            self.zone = zone
            self.feedback = None
            self.refresh_controls()

    def change_scope(self, value):
        if not self.rendering and value:
            self.preset_scope = value
            self.feedback = None
            self.refresh_editor_state()
            self.render_feedback()

    def scope_zones(self):
        return ZONES if self.preset_scope == "all" else (self.preset_scope,)

    def refresh_editor_state(self):
        preset = self.current_preset()
        self.editor_title.set_label(preset["name"] if preset else "Подсветка")
        self.zone_heading.set_label("Эффект клавиатуры" if self.zone == "keyboard" else "Эффект задней полосы")
        effect = self.draft[self.zone]
        mode = effect["mode"]
        self.primary_row.set_visible(mode in ("static", "breathe", "strobe"))
        self.secondary_row.set_visible(mode == "breathe")
        self.speed_row.set_visible(mode in ("breathe", "cycle", "rainbow", "strobe"))
        self.brightness_row.set_visible(mode != "off")
        self.play_button.set_sensitive(any(item["mode"] in ("breathe", "cycle", "rainbow", "strobe")
                                           for item in self.draft.values()))
        self.primary_hex.set_label(effect["color"])
        self.secondary_hex.set_label(effect["color2"])
        self.scope_row.set_visible(preset is not None)
        self.apply.set_label("Применить пресет" if preset else "Применить обе зоны")
        self.apply.set_tooltip_text("Зоны применения: " + ", ".join(TARGET_NAMES[zone] for zone in self.scope_zones()))
        action = "Применить к клавиатуре" if self.zone == "keyboard" else "Применить к задней полосе"
        self.apply_zone.set_tooltip_text(action)
        accessible_name(self.apply_zone, action)
        preview_note = "На схеме показаны настройки обеих зон."
        if mode in ("static", "breathe", "strobe") and effect["color"] == "#000000":
            preview_note = "При #000000 цвет выбирает устройство. Для отключения выберите «Выключено»."
        if mode == "strobe":
            preview_note = "Предпросмотр стробоскопа смягчён. На устройстве эффект может резко мигать."
        self.preview_note.set_label(preview_note)
        self.preview.queue_draw()

    def current_preset(self):
        return next((preset for preset in self.state["presets"] if preset["id"] == self.selected), None)

    def saved_effects(self):
        preset = self.current_preset()
        return {**self.state["manual"], **(preset["effects"] if preset else {})}

    def draft_dirty(self):
        preset = self.current_preset()
        return self.draft != self.saved_effects() or bool(
            preset and set(self.scope_zones()) != set(preset["effects"])
        )

    def refresh_controls(self):
        self.rendering = True
        try:
            effect = self.draft[self.zone]
            self.zone_tabs[self.zone].set_active(True)
            self.scope_control.select_value(self.preset_scope)
            self.mode_buttons[effect["mode"]].set_active(True)
            for widget, field in ((self.primary, "color"), (self.secondary, "color2")):
                color = Gdk.RGBA()
                color.parse(effect[field])
                widget.set_rgba(color)
            self.brightness_choice.select_value(effect["brightness"])
            self.speed_choice.select_value(effect["speed"])

            self.automation.set_active(self.state["automation"])
            self.resume_zones.set_visible(bool(self.state["held_zones"]))
            audio = self.state["audio"]
            self.audio_switch.set_active(audio["enabled"] and self.state["automation"])
            self.audio_mode.select_value(audio["mode"])
            self.audio_source.select_value(audio["source"])
            self.audio_target.select_value(audio["target"])
            reactive = audio["mode"] == "reactive"
            self.audio_target_row.set_visible(reactive)
            self.audio_preset_row.set_visible(not reactive)
            self.audio_bands.set_visible(reactive)
            self.audio_swatch.set_visible(reactive)
            self.audio_output.set_visible(reactive)
            self.threshold_label.set_label("Порог тишины" if reactive else "Порог срабатывания")
            names = self.preset_choices()
            if self.audio_preset.values != list(names) or getattr(self, "preset_labels", {}) != names:
                self.preset_labels = names
                self.audio_preset.replace(names, audio["preset"])
                prior = self.new_rule_preset.value()
                self.new_rule_preset.replace(names, prior)
            self.audio_preset.select_value(audio["preset"])
            if not self.threshold_timeout:
                self.threshold.set_value(audio["threshold"])
            self.threshold_value.set_label(f"{round(self.threshold.get_value())}%")

            self.render_presets()
            self.render_rules()
            self.refresh_navigation()
            self.refresh_editor_state()
        finally:
            self.rendering = False
        self.render_feedback()

    def preset_choices(self):
        names = {None: "Выберите пресет"}
        names.update((preset["id"], preset["name"]) for preset in self.state["presets"])
        return names

    def render_presets(self):
        clear(self.presets)
        base = self.preset_row(None, "Ручной режим", self.state["manual"])
        self.presets.append(base)
        for preset in self.state["presets"]:
            self.presets.append(self.preset_row(preset["id"], preset["name"], preset["effects"]))
        menu = Gio.Menu()
        if self.selected:
            menu.append("Переименовать пресет", "win.rename-preset")
            menu.append("Удалить пресет", "win.delete-preset")
        menu.append("Сохранить новый пресет…", "win.new-preset")
        self.preset_menu.set_menu_model(menu)

    def preset_row(self, key, name, effects):
        item = Gtk.ToggleButton()
        item.add_css_class("preset")
        row = box(spacing=9)
        swatch = Gtk.DrawingArea(content_width=22, content_height=16)
        swatch.set_draw_func(self.draw_swatches, effects)
        row.append(swatch)
        name_label = label(name)
        name_label.set_ellipsize(Pango.EllipsizeMode.END)
        name_label.set_max_width_chars(17)
        row.append(name_label)
        item.set_child(row)
        item.set_active(self.selected == key and self.page == "light")
        accessible_name(item, name)
        item.set_tooltip_text(name + " · " + ", ".join(TARGET_NAMES[zone] for zone in ZONES if zone in effects))
        item.connect("clicked", lambda *_: self.pick_preset(key))
        return item

    @classmethod
    def draw_swatches(cls, widget, cr, width, height, effects):
        for index, zone in enumerate(ZONES):
            if zone in effects:
                cls.draw_swatch(cr, width * (index * 0.5 + 0.25), height / 2, 3.65, effects[zone])

    @staticmethod
    def draw_swatch(cr, x, y, radius, effect):
        cr.arc(x, y, radius, 0, 2 * math.pi)
        disabled = effect["mode"] == "off" or effect["brightness"] == "off"
        if disabled:
            cr.set_source_rgb(.50, .60, .65)
            cr.set_line_width(1)
            cr.stroke()
        else:
            cr.set_source_rgb(*preview_color(effect, .05))
            cr.fill()

    def draw_audio_swatch(self, widget, cr, width, height):
        if self.live_sound_effect:
            self.draw_swatch(cr, width / 2, height / 2, 6, self.live_sound_effect)

    def refresh_navigation(self):
        for key, item in self.nav.items():
            item.set_active(self.page == key)
        self.editor_actions.set_visible(self.page == "light")

    def switch_page(self, page):
        if self.closing:
            return
        self.page = page
        self.feedback = None
        self.stack.set_visible_child_name(page)
        self.activate_extra_pages()
        self.refresh_navigation()
        self.render_presets()
        self.render_feedback()
        if page == "rules" and not self.process_names:
            self.refresh_processes()

    def activate_extra_pages(self):
        for key, child in self.extra_pages.items():
            if hasattr(child, "set_active"):
                child.set_active(self.get_visible() and self.page == key and not self.closing)

    def pick_preset(self, key):
        if key == self.selected:
            self.switch_page("light")
            return

        def pick():
            self.load_draft(key)
            self.switch_page("light")
            self.refresh_controls()

        if not self.draft_dirty():
            pick()
        else:
            self.render_presets()
            self.choose("Есть несохранённые изменения", "Открыть другой пресет и сбросить изменения в редакторе?",
                        ["Продолжить редактирование", "Открыть"], 1, pick)

    def load_draft(self, key):
        self.selected = key
        preset = self.current_preset()
        self.draft = deepcopy(self.saved_effects())
        self.preset_scope = next(iter(preset["effects"])) if preset and len(preset["effects"]) == 1 else "all"
        if self.preset_scope != "all":
            self.zone = self.preset_scope

    def add_actions(self):
        for name, callback in (
            ("new-preset", self.new_preset), ("rename-preset", self.rename_preset),
            ("delete-preset", self.delete_preset), ("save-preset", self.save_preset),
            ("apply", self.apply_manual),
        ):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", lambda *_, cb=callback: cb(None))
            self.add_action(action)

    def choose(self, title, detail, buttons, index, callback):
        dialog = Gtk.AlertDialog(message=title, detail=detail, modal=True, buttons=buttons,
                                 default_button=0, cancel_button=0)

        def finish(dialog, result):
            try:
                response = dialog.choose_finish(result)
            except GLib.Error:
                return
            if response == index:
                callback()

        dialog.choose(self, None, finish)

    def name_entry(self, heading, initial, action, callback, *, scope=None):
        dialog = Gtk.Window(title=heading, transient_for=self, modal=True, resizable=False, default_width=360)
        dialog.add_css_class("z13")
        body = margin(box(True, 12), 21, 21, 21, 21)
        dialog.set_child(body)
        body.append(label("Название пресета", "field"))
        entry = Gtk.Entry(text=initial, placeholder_text="Название пресета", max_length=80)
        accessible_name(entry, "Название пресета")
        body.append(entry)
        scope_choice = None
        if scope:
            scope_choice = Choice(TARGET_NAMES, "Зоны пресета")
            scope_choice.select_value(scope)
            body.append(self.field_row("Зоны пресета", scope_choice))

        def submit(_widget):
            name = entry.get_text().strip()
            if name:
                selected_scope = scope_choice.value() if scope_choice else None
                dialog.destroy()
                if selected_scope:
                    callback(name, selected_scope)
                else:
                    callback(name)

        actions = box(spacing=8)
        actions.append(spacer())
        actions.append(button("Отмена", lambda _: dialog.destroy()))
        confirm = button(action, submit, style="suggested-action")
        actions.append(confirm)
        body.append(actions)
        entry.connect("changed", lambda item: confirm.set_sensitive(bool(item.get_text().strip())))
        entry.connect("activate", submit)
        confirm.set_sensitive(bool(initial.strip()))
        dialog.set_default_widget(confirm)
        dialog.present()
        entry.grab_focus()
        entry.select_region(0, -1)

    def new_preset(self, _widget):
        if self.busy or self.closing:
            return

        def save_new(name, scope):
            key = uuid4().hex
            zones = ZONES if scope == "all" else (scope,)
            effects = {zone: dict(self.draft[zone]) for zone in zones}
            presets = self.state["presets"] + [{"id": key, "name": name, "effects": effects}]
            self.update({"presets": presets}, "Пресет сохранён.", lambda: self.open_saved(key))

        self.name_entry("Новый пресет", "", "Создать", save_new, scope=self.preset_scope)

    def open_saved(self, key):
        self.load_draft(key)
        self.switch_page("light")

    def save_preset(self, _widget):
        if self.page != "light" or self.busy or self.closing:
            return
        if not self.selected:
            self.new_preset(None)
            return
        effects = {zone: dict(self.draft[zone]) for zone in self.scope_zones()}
        presets = [
            {**preset, "effects": effects} if preset["id"] == self.selected else preset
            for preset in self.state["presets"]
        ]
        self.update({"presets": presets}, "Пресет сохранён.")

    def rename_preset(self, _widget):
        preset = self.current_preset()
        if not preset or self.busy or self.closing:
            return

        def rename(name):
            presets = [
                {**item, "name": name} if item["id"] == preset["id"] else item
                for item in self.state["presets"]
            ]
            self.update({"presets": presets}, "Название изменено.")

        self.name_entry("Переименовать пресет", preset["name"], "Сохранить", rename)

    def delete_preset(self, _widget):
        preset = self.current_preset()
        if not preset or self.busy or self.closing:
            return
        key = preset["id"]
        rules = [rule for rule in self.state["rules"] if rule["preset"] != key]
        detail = f"Пресет «{preset['name']}» будет удалён."
        if len(rules) != len(self.state["rules"]):
            detail += " Удалятся и правила программ, которые используют этот пресет."
        patch = {"presets": [value for value in self.state["presets"] if value["id"] != key], "rules": rules}
        if self.state["audio"]["preset"] == key:
            patch["audio"] = {"preset": None}
            if self.state["audio"]["mode"] == "preset":
                patch["audio"]["enabled"] = False
                detail += " Реакция на звук приостановится."

        def deleted():
            self.load_draft(None)

        self.choose("Удалить пресет?", detail, ["Отмена", "Удалить"], 1,
                    lambda: self.update(patch, "Пресет удалён.", deleted))

    def apply_manual(self, _widget):
        self.apply_effects(self.scope_zones())

    def apply_zone_effect(self, _widget):
        self.apply_effects((self.zone,))

    def apply_effects(self, zones):
        if self.page != "light" or self.busy or self.closing:
            return
        effects = {zone: dict(self.draft[zone]) for zone in zones}
        confirmation = "Настройки подсветки применены."
        if self.state["automation"]:
            paused = len(set(zones) | set(self.state["held_zones"])) == len(ZONES)
            confirmation += " Автоматизация приостановлена." if paused else " Для выбранной зоны действует ручной режим."
        if self.state["status"]["dry_run"]:
            confirmation = "Настройки подсветки сохранены в симуляции."
        self.job(lambda: self.engine.apply(effects=effects), confirmation)

    def toggle_automation(self, widget, _property):
        if self.rendering or self.closing:
            return
        value = widget.get_active()
        self.update({"automation": value}, "Автоматизация запущена." if value else "Автоматизация приостановлена.")

    def update_audio(self, patch):
        if self.rendering or self.closing:
            return
        proposed = {**self.state["audio"], **patch}
        if proposed["mode"] == "preset" and proposed["preset"] is None:
            patch["enabled"] = False
        self.update({"audio": patch}, "Настройки звука сохранены.")

    def toggle_audio(self, widget, _property):
        if self.rendering or self.closing:
            return
        enabled = widget.get_active()
        try:
            patch = audio_toggle_patch(self.state, enabled)
        except ValueError as error:
            self.refresh_controls()
            self.notify(str(error), "warn")
            return
        self.update(patch, "Звуковой режим запущен." if enabled else "Звуковой режим остановлен.")
    def threshold_changed(self, widget):
        self.threshold_value.set_label(f"{round(widget.get_value())}%")
        if self.rendering or self.closing:
            return
        if self.threshold_timeout:
            GLib.source_remove(self.threshold_timeout)
        self.threshold_timeout = GLib.timeout_add(260, self.save_threshold)

    def save_threshold(self):
        if self.busy:
            return GLib.SOURCE_CONTINUE
        self.threshold_timeout = 0
        self.update_audio({"threshold": round(self.threshold.get_value())})
        return GLib.SOURCE_REMOVE

    def refresh_processes(self, force=False):
        if self.process_names and not force:
            return
        try:
            self.process_names = sorted(set(self.engine.process_names()), key=str.casefold)
        except (OSError, RuntimeError) as error:
            self.notify(f"Не удалось прочитать список процессов. {error}", "error")
            return
        names = {None: "Запущенные процессы"}
        names.update((value, value) for value in self.process_names)
        self.process_choice.replace(names)

    def select_process(self, value):
        if value:
            self.process_entry.set_text(value)
            self.process_choice.select_value(None)

    def render_rules(self):
        clear(self.rule_list)
        self.rule_status = {}
        names = self.preset_choices()
        if not self.state["rules"]:
            self.rule_list.append(margin(label("Правил пока нет. Выберите процесс и пресет ниже.", "hint", wrap=True), 8, 0, 8, 0))
            return
        rule_names = {key: value for key, value in names.items() if key is not None}
        for index, rule in enumerate(self.state["rules"]):
            if index:
                self.rule_list.append(line())
            row = box(spacing=7)
            identity = box(True, 2)
            identity.set_hexpand(True)
            process = label(rule["process"], "field")
            process.set_ellipsize(Pango.EllipsizeMode.END)
            process.set_max_width_chars(25)
            process.set_tooltip_text(rule["process"])
            identity.append(process)
            match = label("", "caption")
            identity.append(match)
            row.append(identity)
            key = rule["id"]
            self.rule_status[key] = (rule["process"], rule["enabled"], match)
            row_preset = Choice(rule_names, f"Пресет для {rule['process']}")
            row_preset.select_value(rule["preset"])
            row_preset.connect("notify::selected", lambda item, _, key=key: self.change_rule(key, {"preset": item.value()}))
            row.append(row_preset)
            switch = Gtk.Switch(active=rule["enabled"], valign=Gtk.Align.CENTER)
            accessible_name(switch, f"Правило для {rule['process']}")
            switch.connect("notify::active", lambda item, _, key=key: self.change_rule(key, {"enabled": item.get_active()}))
            row.append(switch)
            up = icon_button("go-up-symbolic", "Повысить приоритет правила", lambda _, index=index: self.move_rule(index, -1))
            down = icon_button("go-down-symbolic", "Понизить приоритет правила", lambda _, index=index: self.move_rule(index, 1))
            up.set_sensitive(index > 0)
            down.set_sensitive(index < len(self.state["rules"]) - 1)
            row.append(up)
            row.append(down)
            row.append(icon_button("user-trash-symbolic", "Удалить правило", lambda _, key=key: self.drop_rule(key)))
            self.rule_list.append(row)

    def add_rule(self, _widget):
        process = self.process_entry.get_text().strip()
        preset = self.new_rule_preset.value()
        if not process or not preset:
            self.notify("Укажите имя процесса и выберите пресет.", "warn")
            return
        rule = {"id": uuid4().hex, "enabled": True, "process": process, "preset": preset}
        self.update({"rules": self.state["rules"] + [rule]}, "Правило добавлено.",
                    lambda: self.process_entry.set_text(""))

    def change_rule(self, key, patch):
        if self.rendering:
            return
        rules = [{**rule, **patch} if rule["id"] == key else rule for rule in self.state["rules"]]
        self.update({"rules": rules}, "Правило обновлено.")

    def move_rule(self, index, delta):
        rules = self.state["rules"].copy()
        rules.insert(index + delta, rules.pop(index))
        self.update({"rules": rules}, "Приоритет изменён.")

    def drop_rule(self, key):
        self.update({"rules": [rule for rule in self.state["rules"] if rule["id"] != key]}, "Правило удалено.")

    def update(self, patch, message, done=None):
        self.job(lambda: self.engine.update(patch), message, done)

    def job(self, operation, message, callback=None):
        if self.busy or self.closing:
            return
        self.busy = True
        self.stack.set_sensitive(False)
        self.automation.set_sensitive(False)
        self.editor_actions.set_sensitive(False)
        self.notify("Выполняется…")
        future = self.worker.submit(operation)
        future.add_done_callback(lambda result: GLib.idle_add(self.job_finished, result, message, callback))

    def job_finished(self, result, message, callback):
        if self.closing:
            return GLib.SOURCE_REMOVE
        self.busy = False
        self.stack.set_sensitive(True)
        self.automation.set_sensitive(True)
        self.editor_actions.set_sensitive(True)
        try:
            self.state = result.result()
        except Exception as error:
            self.state = self.engine.snapshot()
            self.notify(f"Не удалось выполнить действие. {error}", "error")
        else:
            if callback:
                callback()
            self.notify(message, "success")
        self.refresh_controls()
        self.refresh_status()
        return GLib.SOURCE_REMOVE

    def notify(self, message, style=None):
        self.feedback = (message, style)
        self.render_feedback()

    def sync_lighting(self):
        if self.busy or self.closing:
            return
        prior = self.saved_effects()
        self.state = self.engine.snapshot()
        for zone, effect in self.saved_effects().items():
            edits = {field: value for field, value in self.draft[zone].items() if value != prior[zone][field]}
            self.draft[zone] = {**effect, **edits}
        self.refresh_controls()
        self.refresh_status()

    def render_feedback(self):
        if self.feedback:
            message, style = self.feedback
        else:
            status = self.engine.snapshot()["status"]
            issue = status["config_error"] or status["error"] or status["hardware_error"]
            if issue:
                message, style = issue, "warn"
            elif self.page == "light" and self.draft_dirty():
                message, style = "Изменения в редакторе", None
            elif self.page == "light" and self.state["automation"]:
                message, style = "Ручное применение приостановит автоматизацию в выбранных зонах.", None
            else:
                message, style = "", None
        for tag in ("error", "warn", "success"):
            self.footer_note.remove_css_class(tag)
        if style:
            self.footer_note.add_css_class(style)
        self.footer_note.set_label(message)
        self.footer_note.set_tooltip_text(message or None)

    def refresh_status(self):
        live = self.engine.snapshot()
        status = live["status"]
        device_info = status["devices"]
        device_key = (status["dry_run"], status["available"], tuple(device_info), status["hardware_error"])
        if self.last_device != device_key:
            self.last_device = device_key
            for tag in ("online", "bad"):
                self.device.remove_css_class(tag)
            if status["dry_run"]:
                detail, tooltip, tag = "Симуляция", "Команды к устройству отключены.", None
            elif status["available"]:
                zoned = "keyboard" in " ".join(device_info).lower() and "lightbar" in " ".join(device_info).lower()
                detail = "Устройство подключено" if zoned else "Подсветка доступна"
                tooltip = ", ".join(TARGET_NAMES.get(v, v) for v in device_info)
                tag = "online"
            elif device_info or status["hardware_error"]:
                detail, tooltip, tag = "Нет доступа", status["hardware_error"] or "\n".join(device_info), "bad"
            else:
                detail, tooltip, tag = "Устройство недоступно", "Подробности доступны в меню диагностики.", None
            self.device.set_label(detail)
            self.device.set_tooltip_text(tooltip)
            if tag:
                self.device.add_css_class(tag)

        active = status["active"]
        active_zones = status["active_zones"]
        current = next((p["name"] for p in live["presets"] if p["id"] == status["active_preset"]), None)
        if not live["automation"]:
            subtitle = "На паузе"
        elif live["held_zones"]:
            subtitle = "Ручной режим · " + ", ".join(TARGET_NAMES[zone].lower() for zone in live["held_zones"])
        elif current and active != "manual":
            subtitle = f"{'Звук' if active == 'audio' else 'Программа'} · {current}"
        elif active == "reactive":
            subtitle = "Цвет и яркость по звуку"
        else:
            subtitle = "Ожидает срабатывания"
        self.auto_status.set_label(subtitle)
        self.auto_status.set_tooltip_text(subtitle)

        level = status["level"]
        self.audio_meter.set_value(level / 100 if level is not None else 0)
        self.audio_level.set_label("Нет сигнала" if level is None else "Тишина" if not level else f"{round(level)}%")
        self.audio_level.set_tooltip_text(status["audio_device"])
        for meter, power in zip(self.band_meters, status["bands"] or (0, 0, 0)):
            meter.set_value(power)
        sound_effect = status["audio_effect"]
        if self.live_sound_effect != sound_effect:
            self.live_sound_effect = sound_effect
            self.audio_swatch.queue_draw()
        if sound_effect is None:
            self.audio_output.set_label("")
        elif sound_effect["brightness"] == "off":
            self.audio_output.set_label("Свет выключен")
        else:
            self.audio_output.set_label(f"{sound_effect['color']} · {BRIGHTNESS_NAMES[sound_effect['brightness']].lower()}")
        self.audio_issue.set_label(status["audio_error"] or "")
        self.audio_issue.set_visible(bool(status["audio_error"]))
        sound_zones = [TARGET_NAMES[zone].lower() for zone, info in active_zones.items()
                       if info["kind"] in ("audio", "reactive")]
        if not (live["audio"]["enabled"] and live["automation"]):
            audio_state = "Низкие, средние и высокие частоты смешивают цвет. Громкость задаёт ступень яркости."
            if live["audio"]["mode"] == "preset":
                audio_state = "Выбранный пресет включится, когда звук станет громче порога."
        elif sound_zones:
            audio_state = "Звук управляет подсветкой · " + ", ".join(sound_zones)
        elif status["audio_error"]:
            audio_state = "Захват возобновится, когда источник станет доступен."
        elif level is None:
            audio_state = "Подключаемся к источнику звука…"
        elif live["audio"]["mode"] == "preset":
            audio_state = "Ожидает сигнала выше порога или освобождения зоны."
        else:
            audio_state = "Сигнал анализируется. Проверьте доступность выбранных зон и правила программ."
        self.audio_note.set_label(audio_state)
        processes = {process.casefold() for process in status["processes"]}
        for key, (process, enabled, widget) in self.rule_status.items():
            applies = any(info["rule"] == key for info in active_zones.values())
            if applies:
                widget.add_css_class("rule-match")
                state = "Пресет действует"
            else:
                widget.remove_css_class("rule-match")
                if not enabled:
                    state = "Выключено"
                elif basename(process.strip()).casefold() in processes:
                    state = "Процесс запущен"
                else:
                    state = "Ожидание запуска" if live["automation"] else "Автоматизация на паузе"
            widget.set_label(state)
        if not self.feedback and not self.busy:
            self.render_feedback()
        narrow = 0 < self.get_width() < 985
        orientation = Gtk.Orientation.VERTICAL if narrow else Gtk.Orientation.HORIZONTAL
        if self.editor_layout.get_orientation() != orientation:
            self.editor_layout.set_orientation(orientation)
            self.preview.set_content_height(220 if narrow else 291)
        return GLib.SOURCE_CONTINUE

    def diagnostics(self, *_):
        status = self.engine.snapshot()["status"]
        if status["dry_run"]:
            summary = "Режим симуляции. Команды для устройства отключены."
        elif status["devices"]:
            summary = "Доступные зоны: " + ", ".join(TARGET_NAMES.get(v, v) for v in status["devices"]) + "."
        else:
            summary = "Доступных зон подсветки не найдено."
        details = [summary]
        for zone, effect in status.get("current", {}).items():
            if isinstance(effect, dict):
                mode = MODE_NAMES.get(effect.get("mode"))
                if mode:
                    details.append(f"{TARGET_NAMES.get(zone, zone)} — {mode.lower()}")
        details.extend(dict.fromkeys(status[key] for key in ("hardware_error", "config_error", "error", "audio_error") if status.get(key)))
        if not status["available"] and not status["dry_run"]:
            details.append("Проверьте доступ текущего пользователя командой z13ctl list.")
        Gtk.AlertDialog(message="Подключение и диагностика", detail="\n\n".join(details), modal=True).show(self)

    def close_request(self, _widget):
        if self.closing:
            return False
        if self.busy:
            self.notify("Дождитесь завершения текущего действия.", "warn")
            return True
        self.get_application().keep_visible(False)
        return True

    def stop(self):
        self.closing = True
        for page in self.extra_pages.values():
            if hasattr(page, "stop"):
                page.stop()
        GLib.source_remove(self.status_timer)
        if self.threshold_timeout:
            GLib.source_remove(self.threshold_timeout)


class StudioApp(Gtk.Application):
    def __init__(self, *, dry_run=False, path=None):
        super().__init__(application_id=APP_ID + (".Preview" if dry_run else ""),
                         flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self.dry_run = dry_run
        self.path = path
        self.window = None
        self.quick_panel = None
        self.tray = None
        self.engine = None
        self.power_backend = PowerBackend(dry_run=dry_run)
        from microphone import Microphone

        self.mic = Microphone(dry_run=dry_run)
        self.mic_tray_timer = 0
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="z13-ui")
        self.background = True

    def do_startup(self):
        Gtk.Application.do_startup(self)
        self.hold()
        GLib.set_application_name("Z13 Studio")
        Gtk.Window.set_default_icon_name(APP_ID)
        settings = Gtk.Settings.get_default()
        if settings and hasattr(Gtk, "InterfaceColorScheme"):
            settings.set_property("gtk-interface-color-scheme", Gtk.InterfaceColorScheme.DARK)
        elif settings:
            settings.set_property("gtk-application-prefer-dark-theme", True)
        provider = Gtk.CssProvider()
        provider.load_from_data(STYLE)
        display = Gdk.Display.get_default()
        if display:
            Gtk.StyleContext.add_provider_for_display(display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        quit_action = Gio.SimpleAction.new("quit", None)
        quit_action.connect("activate", lambda *_: self.quit())
        self.add_action(quit_action)
        diagnostics = Gio.SimpleAction.new("diagnostics", None)
        diagnostics.connect("activate", lambda *_: self.window.diagnostics() if self.window else None)
        self.add_action(diagnostics)
        self.set_accels_for_action("app.quit", ["<Primary>q"])
        self.set_accels_for_action("win.save-preset", ["<Primary>s"])
        self.set_accels_for_action("win.apply", ["<Primary>Return"])
        if not self.dry_run:
            from tray import StudioTray

            self.tray = StudioTray(self.get_dbus_connection(), toggle_panel=self.toggle_quick_panel,
                                   open_main=self.activate, quit_app=self.quit,
                                   toggle_mic=self.toggle_microphone)
            self.refresh_microphone_tray()
            self.mic_tray_timer = GLib.timeout_add(500, self.refresh_microphone_tray)

    def do_command_line(self, command):
        action = command.get_arguments()[1:]
        if action == ["quit"]:
            self.quit()
        elif action == ["quick-panel"]:
            self.toggle_quick_panel()
        elif action == ["microphone"]:
            self.activate()
            self.window.switch_page("microphone")
        elif action == ["background"]:
            self.get_engine()
        else:
            self.activate()
        return 0

    def get_engine(self):
        if self.engine is None:
            self.engine = Engine(path=self.path, dry_run=self.dry_run)
        return self.engine

    def toggle_quick_panel(self):
        if self.quick_panel is None:
            self.quick_panel = QuickPanel(self, self.get_engine(), self.power_backend, self.worker)
        self.quick_panel.toggle()

    def toggle_microphone(self):
        self.mic.toggle()
        self.refresh_microphone_tray()

    def refresh_microphone_tray(self):
        if self.tray:
            self.tray.update_microphone(self.mic.snapshot()["enabled"])
        return GLib.SOURCE_CONTINUE

    def do_activate(self):
        if self.quick_panel is not None:
            self.quick_panel.hide()
        if self.window is None:
            self.window = StudioWindow(self, self.get_engine())
            self.window.add_actions()
        self.keep_visible(True)

    def keep_visible(self, visible):
        self.background = not visible
        if visible:
            self.window.present()
        else:
            self.window.hide()

    def sync_lighting(self):
        if self.window is not None:
            self.window.sync_lighting()

    def do_shutdown(self):
        if self.mic_tray_timer:
            GLib.source_remove(self.mic_tray_timer)
        if self.tray:
            self.tray.close()
        if self.quick_panel:
            self.quick_panel.stop()
        if self.window:
            self.window.stop()
        self.mic.close()
        self.worker.shutdown(wait=True, cancel_futures=True)
        if self.engine:
            self.engine.close()
        self.release()
        Gtk.Application.do_shutdown(self)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Z13 Studio — подсветка, питание и мониторинг ROG Flow Z13")
    parser.add_argument("--dry-run", action="store_true", help="показать интерфейс без отправки команд устройству")
    parser.add_argument("--config", metavar="ФАЙЛ", help="использовать другой файл настроек")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--quick-panel", "--toggle-panel", dest="action", action="store_const", const="quick-panel",
                         help="открыть или закрыть панель быстрых действий")
    actions.add_argument("--microphone", dest="action", action="store_const", const="microphone",
                         help="открыть настройки микрофона")
    actions.add_argument("--background", dest="action", action="store_const", const="background",
                         help="запустить в фоне без окон")
    actions.add_argument("--quit", dest="action", action="store_const", const="quit",
                         help="завершить работающий экземпляр")
    options = parser.parse_args(argv)
    app = StudioApp(dry_run=options.dry_run, path=options.config)
    return app.run([sys.argv[0], *([options.action] if options.action else [])])


if __name__ == "__main__":
    raise SystemExit(main())
