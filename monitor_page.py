"""Native GTK4 monitoring page for Z13 Studio."""

from datetime import datetime
import threading
import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, GLib, Gtk, Pango

from monitor_backend import MISSING, read_monitor


STYLE = b"""
.monitor-page .monitor-metric { font-size: 26px; font-weight: 720; font-feature-settings: "tnum"; }
.monitor-page .monitor-value { font-weight: 600; font-feature-settings: "tnum"; }
.monitor-page .monitor-icon { opacity: 0.75; }
"""


def _box(vertical=False, spacing=0):
    return Gtk.Box(orientation=Gtk.Orientation.VERTICAL if vertical else Gtk.Orientation.HORIZONTAL, spacing=spacing)


def _pad(widget, vertical, horizontal):
    for side in ("top", "bottom"):
        getattr(widget, f"set_margin_{side}")(vertical)
    for side in ("start", "end"):
        getattr(widget, f"set_margin_{side}")(horizontal)
    return widget


def _label(text="", *styles, wrap=True, xalign=0.0, heading=None):
    kwargs = {"accessible_role": Gtk.AccessibleRole.HEADING} if heading is not None else {}
    widget = Gtk.Label(label=text, xalign=xalign, wrap=wrap, wrap_mode=Pango.WrapMode.WORD_CHAR, **kwargs)
    for style in styles:
        widget.add_css_class(style)
    if heading is not None:
        widget.update_property([Gtk.AccessibleProperty.LEVEL], [heading])
    return widget


def _panel(pad=14):
    frame = _box(True)
    frame.add_css_class("panel")
    body = _pad(_box(True, 9), pad, pad)
    frame.append(body)
    return frame, body


class MonitorPage(Gtk.Box):
    """The main window activates polling only while the page is visible."""

    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.add_css_class("monitor-page")
        self._active = False
        self._stopped = False
        self._busy = False
        self._queued_full = False
        self._timer = None
        self._next_full = 0.0
        self._values = {}
        self._lists = {}
        self._last_lists = {}
        self._style = Gtk.CssProvider()
        self._style.load_from_data(STYLE)
        display = Gdk.Display.get_default()
        if display:
            Gtk.StyleContext.add_provider_for_display(display, self._style, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        header = _pad(_box(False, 12), 15, 22)
        title = _label("Мониторинг", "page-title", "headline", heading=1)
        title.set_hexpand(True)
        header.append(title)
        live = _box(False, 9)
        live.set_valign(Gtk.Align.CENTER)
        self._seen = _label("Ожидание данных", "caption", wrap=False)
        live.append(self._seen)
        refresh = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Обновить данные")
        refresh.update_property([Gtk.AccessibleProperty.LABEL], ["Обновить данные"])
        refresh.connect("clicked", self._refresh_clicked)
        live.append(refresh)
        header.append(live)
        self.append(header)

        self._issue = _pad(_label("", "warn"), 4, 22)
        self._issue.set_visible(False)
        self.append(self._issue)
        scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        page = _pad(_box(True, 12), 4, 22)
        page.set_margin_bottom(20)
        scroll.set_child(page)
        self.append(scroll)

        overview = _box(False, 12)
        overview.set_homogeneous(True)
        for key, name, icon_name in (
            ("temperature", "Температура APU", "temperature-symbolic"),
            ("rpm", "Вентилятор 1", "system-run-symbolic"),
            ("charge", "Заряд батареи", "battery-good-symbolic"),
        ):
            frame, body = _panel()
            top = _box(False, 8)
            icon = Gtk.Image.new_from_icon_name(icon_name)
            icon.add_css_class("monitor-icon")
            top.append(icon)
            top.append(_label(name, "caption"))
            body.append(top)
            value = _label("—", "monitor-metric")
            body.append(value)
            self._values.setdefault(key, []).append(value)
            overview.append(frame)
        page.append(overview)

        columns = _box(False, 12)
        columns.set_homogeneous(True)
        left, right = _box(True, 12), _box(True, 12)
        columns.append(left)
        columns.append(right)
        page.append(columns)

        power = self._section(left, "Лимиты мощности", (
            ("pl1", "PL1 · длительный"), ("pl2", "PL2 · кратковременный"), ("pl3", "PL3 · пиковый"),
        ))
        limits = self._expand(power, "Диапазоны и интерфейс")
        self._rows(limits, (
            ("tdp_backend", "Интерфейс ядра"), ("pl1_range", "Диапазон PL1"), ("pl2_range", "Диапазон PL2"),
            ("pl3_range", "Диапазон PL3"), ("tdp_safe_max", "Порог PL1 в z13ctl без --force"),
            ("apu_sppt", "APU sPPT"), ("platform_sppt", "Platform sPPT"),
        ))
        cooling = self._section(left, "Охлаждение", (("fan_mode", "Режим вентилятора 1"),))
        cooling.append(_label("z13ctl задаёт одну кривую для обоих вентиляторов.", "caption"))
        curve = self._expand(cooling, "Кривая вентиляторов")
        self._dynamic(curve, "curve", "Температура и PWM", "Точки кривой недоступны.")
        self._section(left, "Curve Optimizer", (
            ("co_state", "Состояние"), ("co_offset", "Смещение CPU"), ("co_profile", "Профиль смещения"),
        ))
        firmware = self._section(left, "Прошивка и экран")
        self._rows(firmware, (("boot_sound", "Звук при запуске (POST)"), ("panel_overdrive", "Разгон матрицы")))

        power_source = self._section(right, "Электропитание", (
            ("source", "Источник"), ("charge_limit", "Порог зарядки"),
        ))
        switching = self._expand(power_source, "Переключение профилей")
        self._rows(switching, (
            ("auto", "Автопереключение"), ("auto_ac", "От сети"), ("auto_battery", "От батареи"),
            ("auto_target", "Цель для текущего источника"),
        ))
        profiles = self._section(right, "Профили производительности", (
            ("profile", "Активный профиль"), ("firmware_profile", "Профиль прошивки"),
        ))
        saved = self._expand(profiles, "Сохранённые профили")
        saved.append(_label("Штатные профили — тихий, сбалансированный и производительный.", "caption"))
        self._dynamic(saved, "profiles", "", "Чтение сохранённых профилей…", "saved_profiles")

        devices = self._section(right, "Сохранённые эффекты z13ctl", (
            ("keyboard", "Клавиатура"), ("lightbar", "Задняя полоса"),
        ))
        interface = self._expand(devices, "Интерфейсы HID")
        self._dynamic(interface, "devices", "", "Чтение списка интерфейсов…", "device_list")
        self._section(right, "Источник данных", (("version", "Версия z13ctl"), ("daemon", "Служба z13ctl")))

    def _section(self, container, title, rows=()):
        frame, body = _panel()
        body.append(_label(title, "section-title", heading=2))
        self._rows(body, rows)
        container.append(frame)
        return body

    def _expand(self, body, title):
        detail = Gtk.Expander(label=title, margin_top=2)
        content = _box(True, 8)
        content.set_margin_top(9)
        detail.set_child(content)
        body.append(detail)
        return content

    def _row(self, key, value, *, vertical=False):
        row = _box(vertical, 3 if vertical else 12)
        title = _label(key, "caption")
        title.set_hexpand(True)
        title.set_valign(Gtk.Align.START)
        row.append(title)
        indicator = _label(value, "monitor-value", xalign=0.0 if vertical else 1.0)
        if not vertical:
            # Wrap long status messages while leaving room for the label.
            indicator.set_max_width_chars(32)
        row.append(indicator)
        return row, indicator

    def _rows(self, body, rows):
        for key, caption in rows:
            row, value = self._row(caption, "—")
            body.append(row)
            self._values.setdefault(key, []).append(value)

    def _dynamic(self, body, key, heading, placeholder, status_key=None):
        if heading:
            body.append(_label(heading, "caption"))
        rows = _box(True, 8)
        body.append(rows)
        self._lists[key] = (rows, placeholder, status_key)

    def _replace_list(self, key, items, values, failed):
        body, placeholder, status_key = self._lists[key]
        caption = "Данные недоступны." if failed else values.get(status_key, placeholder)
        if self._last_lists.get(key) == (items, caption):
            return
        self._last_lists[key] = (items, caption)
        while child := body.get_first_child():
            body.remove(child)
        if not items:
            body.append(_label(caption, "caption"))
            return
        for title, text in items:
            row, _ = self._row(title, text, vertical=(key != "curve"))
            body.append(row)

    def _refresh_clicked(self, _button):
        if self._busy:
            self._queued_full = True
        else:
            self._poll(force=True)

    def set_active(self, active):
        if self._stopped or active == self._active:
            return
        self._active = active
        if active:
            self._poll()
            self._timer = GLib.timeout_add_seconds(4, self._tick)
        else:
            self._queued_full = False
            if self._timer:
                GLib.source_remove(self._timer)
                self._timer = None

    def _tick(self):
        self._poll()
        return GLib.SOURCE_CONTINUE

    def _poll(self, force=False):
        if not self._active or self._busy:
            return
        full = force or time.monotonic() >= self._next_full
        self._busy = True

        def read():
            try:
                result = read_monitor(full=full)
            except Exception:
                # The next poll can recover from an invalid external response.
                result = None
            GLib.idle_add(self._update, result, full)

        threading.Thread(target=read, name="z13-monitor", daemon=True).start()

    def _update(self, result, full):
        self._busy = False
        if self._stopped or not self._active:
            return GLib.SOURCE_REMOVE
        if full:
            self._next_full = time.monotonic() + 14
        failed = result is None or result.failed
        values = result.values if result is not None else {}
        if failed:
            self._next_full = 0.0
        for key, widgets in self._values.items():
            value = MISSING if failed else values.get(key)
            if value is None and not full:
                continue
            for widget in widgets:
                widget.set_label(value or MISSING)
        if full or failed:
            for key in self._lists:
                items = result.lists.get(key, []) if result is not None else []
                self._replace_list(key, items, values, failed)
        issue = values.get("status_error") or "Не удалось получить данные z13ctl."
        self._issue.set_visible(failed)
        self._issue.set_label(issue if failed else "")
        self._seen.set_label("Нет данных" if failed else datetime.now().strftime("Обновлено в %H:%M:%S"))
        if self._queued_full:
            self._queued_full = False
            self._poll(force=True)
        return GLib.SOURCE_REMOVE

    def stop(self):
        self.set_active(False)
        self._stopped = True
        display = Gdk.Display.get_default()
        if display:
            Gtk.StyleContext.remove_provider_for_display(display, self._style)
