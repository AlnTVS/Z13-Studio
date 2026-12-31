"""Native GTK power and cooling controls for Z13 Studio."""

from concurrent.futures import ThreadPoolExecutor

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk

from power_backend import (Autoswitch, FAN_AUTO, FAN_CUSTOM, PowerBackend, PowerError,
                           STOCK, profile_name, validate_curve)


PROFILE_LABELS = {**STOCK, "custom": "Пользовательский (custom)"}
FAN_LABELS = {0: "Полная скорость", 1: "Своя кривая", 2: "Автоматический"}


def name_of(name):
    return PROFILE_LABELS.get(name, name) if name else "—"


def column(spacing=8):
    return Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=spacing)


def row(spacing=8):
    return Gtk.Box(spacing=spacing)


def padded(widget, size):
    widget.set_margin_start(size)
    widget.set_margin_end(size)
    widget.set_margin_top(size)
    widget.set_margin_bottom(size)
    return widget


def label(text="", css=None, *, wrap=False):
    widget = Gtk.Label(label=text, xalign=0, wrap=wrap)
    if css:
        widget.add_css_class(css)
    return widget


def name_widget(widget, name):
    widget.update_property([Gtk.AccessibleProperty.LABEL], [name])


def button(text, callback, *, primary=False):
    widget = Gtk.Button(label=text)
    if primary:
        widget.add_css_class("suggested-action")
    widget.connect("clicked", callback)
    return widget


def panel():
    frame = column()
    frame.add_css_class("panel")
    content = padded(column(10), 14)
    content.set_hexpand(True)
    frame.append(content)
    return frame, content


class ProfileChoice(Gtk.DropDown):
    def __init__(self, title):
        super().__init__(hexpand=True)
        name_widget(self, title)
        self.names = ()

    def fill(self, names, selected, *, empty_label=None):
        names = tuple(names)
        if names != self.names:
            self.names = names
            display = [name_of(name) if name else empty_label or "—" for name in names]
            self.set_model(Gtk.StringList.new(display))
        current = names.index(selected) if selected in names else Gtk.INVALID_LIST_POSITION
        if current != self.get_selected():
            self.set_selected(current)

    @property
    def value(self):
        index = self.get_selected()
        return self.names[index] if index < len(self.names) else ""


class PowerPage(Gtk.Box):
    def __init__(self, *, dry_run=False):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.backend = PowerBackend(dry_run=dry_run)
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="z13-power")
        self.snapshot = None
        self.active = False
        self.connected = False
        self.pending = False
        self.writing = False
        self.queued_write = None
        self.closed = False
        self.updating = False
        self.timer = 0
        self.tdp_dirty = self.curve_dirty = self.auto_dirty = False
        self.tdp_key = self.curve_key = None
        self.figure = None

        scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        self.append(scroller)
        body = padded(column(14), 20)
        scroller.set_child(body)
        heading = row()
        title = label("Питание", "page-title")
        title.add_css_class("headline")
        title.set_hexpand(True)
        heading.append(title)
        self.refresh = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Обновить состояние")
        self.refresh.set_valign(Gtk.Align.CENTER)
        name_widget(self.refresh, "Обновить состояние")
        self.refresh.connect("clicked", lambda *_: self._submit())
        heading.append(self.refresh)
        body.append(heading)
        if dry_run:
            body.append(label("Симуляция · изменения действуют до закрытия приложения", "hint", wrap=True))
        body.append(self._readouts())
        self.status = label("Читаем состояние z13ctl…", "hint", wrap=True)
        self.status.set_selectable(True)
        body.append(self.status)
        body.append(self._profiles())

        self.editors = Gtk.Stack(transition_type=Gtk.StackTransitionType.NONE, vhomogeneous=False)
        self.editors.add_titled(self._tdp_panel(), "tdp", "Лимиты мощности")
        self.editors.add_titled(self._curve_panel(), "curve", "Охлаждение")
        switcher = Gtk.StackSwitcher(stack=self.editors, halign=Gtk.Align.START)
        body.append(switcher)
        body.append(self.editors)
        body.append(self._autoswitch())
        self._sensitivity()

    def _readouts(self):
        frame, content = panel()
        overview = Gtk.Grid(column_homogeneous=True, column_spacing=12, row_spacing=3)
        content.append(overview)
        self.metrics = []
        for index, caption in enumerate(("Активный профиль", "Питание", "Температура APU", "Вентилятор")):
            title = label(caption, "caption", wrap=True)
            value = label("—", "value", wrap=True)
            value.add_css_class("numeric")
            overview.attach(title, index, 0, 1, 1)
            overview.attach(value, index, 1, 1, 1)
            self.metrics.append(value)
        return frame

    def _profiles(self):
        frame, content = panel()
        content.append(label("Профили", "section-title"))
        controls = row()
        self.profile_choice = ProfileChoice("Профиль для настройки")
        self.profile_choice.connect("notify::selected", self._profile_selected)
        self.activate_button = button("Активировать", self._activate, primary=True)
        controls.append(self.profile_choice)
        controls.append(self.activate_button)
        content.append(controls)
        self.profile_hint = label(css="hint", wrap=True)
        content.append(self.profile_hint)
        actions = row()
        self.create_button = button("Создать…", lambda *_: self._name_dialog(False))
        self.copy_button = button("Копировать активный…", lambda *_: self._name_dialog(True))
        self.delete_button = Gtk.Button(icon_name="user-trash-symbolic", tooltip_text="Удалить выбранный профиль")
        name_widget(self.delete_button, "Удалить выбранный профиль")
        self.delete_button.connect("clicked", self._delete)
        actions.append(self.create_button)
        actions.append(self.copy_button)
        actions.append(self.delete_button)
        content.append(actions)
        return frame

    def _tdp_panel(self):
        frame, content = panel()
        self.tdp_effective = label(css="hint", wrap=True)
        content.append(self.tdp_effective)
        grid = Gtk.Grid(column_spacing=12, row_spacing=8)
        self.tdp_grid = grid
        self.tdp_spins = []
        self.range_labels = []
        for index, (tag, explanation) in enumerate((("PL1", "Длительный"), ("PL2", "Короткий разгон"), ("PL3", "Пиковый разгон"))):
            tag_label = label(tag, "field")
            spin = Gtk.SpinButton.new_with_range(0, 100, 1)
            spin.set_numeric(True)
            spin.set_hexpand(True)
            spin.connect("value-changed", self._tdp_changed)
            name_widget(spin, f"{tag}. {explanation}, ватты")
            bounds = label(css="caption", wrap=True)
            grid.attach(tag_label, 0, index, 1, 1)
            grid.attach(label(explanation, wrap=True), 1, index, 1, 1)
            grid.attach(spin, 2, index, 1, 1)
            grid.attach(bounds, 3, index, 1, 1)
            self.tdp_spins.append(spin)
            self.range_labels.append(bounds)
        content.append(grid)
        self.high_tdp = Gtk.CheckButton()
        self.high_tdp.connect("toggled", self._high_tdp_toggled)
        content.append(self.high_tdp)
        actions = row()
        self.tdp_apply = button("Сохранить лимиты", self._apply_tdp, primary=True)
        self.tdp_reset = button("Убрать лимиты…", self._reset_tdp)
        actions.append(self.tdp_apply)
        actions.append(self.tdp_reset)
        content.append(actions)
        self.tdp_actions = actions
        return frame

    def _curve_panel(self):
        frame, content = panel()
        self.fan_effective = label(css="hint", wrap=True)
        content.append(self.fan_effective)
        layout = row(12)
        self.curve_layout = layout
        grid = Gtk.Grid(column_spacing=7, row_spacing=4)
        grid.set_valign(Gtk.Align.START)
        for index, heading in enumerate(("°C", "PWM", "%"), 1):
            grid.attach(label(heading, "caption"), index, 0, 1, 1)
        self.curve_spins = []
        self.curve_pcts = []
        for index in range(8):
            temp = Gtk.SpinButton.new_with_range(0, 120, 1)
            pwm = Gtk.SpinButton.new_with_range(0, 255, 1)
            for spin, axis in ((temp, "Температура, °C"), (pwm, "Скорость, PWM")):
                spin.set_numeric(True)
                spin.set_width_chars(3)
                spin.connect("value-changed", self._curve_changed)
                name_widget(spin, f"Точка {index + 1}. {axis}")
            pct = label("—", "caption")
            pct.set_width_chars(4)
            grid.attach(label(str(index + 1), "caption"), 0, index + 1, 1, 1)
            grid.attach(temp, 1, index + 1, 1, 1)
            grid.attach(pwm, 2, index + 1, 1, 1)
            grid.attach(pct, 3, index + 1, 1, 1)
            self.curve_spins.append((temp, pwm))
            self.curve_pcts.append(pct)
        self.figure = Gtk.DrawingArea(hexpand=True, vexpand=True, content_width=200, content_height=204)
        self.figure.set_draw_func(self._draw_curve)
        name_widget(self.figure, "График кривой охлаждения по точкам таблицы")
        layout.append(grid)
        layout.append(self.figure)
        content.append(layout)
        self.curve_hint = label(css="hint", wrap=True)
        content.append(self.curve_hint)
        actions = row()
        self.curve_apply = button("Сохранить кривую", self._apply_curve, primary=True)
        self.curve_reset = button("Вернуть авто…", self._reset_curve)
        actions.append(self.curve_apply)
        actions.append(self.curve_reset)
        content.append(actions)
        self.curve_actions = actions
        return frame

    def _autoswitch(self):
        self.auto = Gtk.Expander(label="Автопереключение от сети и батареи")
        frame, content = panel()
        self.auto_enabled = Gtk.CheckButton(label="Переключать профиль при подключении и отключении питания")
        self.auto_enabled.connect("toggled", self._auto_changed)
        content.append(self.auto_enabled)
        form = Gtk.Grid(column_spacing=12, row_spacing=8)
        self.auto_ac = ProfileChoice("Профиль от сети")
        self.auto_battery = ProfileChoice("Профиль от батареи")
        for index, (text, choice) in enumerate((("От сети", self.auto_ac), ("От батареи", self.auto_battery))):
            form.attach(label(text), 0, index, 1, 1)
            form.attach(choice, 1, index, 1, 1)
            choice.connect("notify::selected", self._auto_changed)
        content.append(form)
        self.auto_apply = button("Сохранить автопереключение", self._apply_auto, primary=True)
        self.auto_apply.set_halign(Gtk.Align.START)
        content.append(self.auto_apply)
        self.auto.set_child(frame)
        return self.auto

    def set_active(self, active):
        if active == self.active or self.closed:
            return
        self.active = active
        if active:
            self._submit()
            self.timer = GLib.timeout_add_seconds(6, self._poll)
        elif self.timer:
            GLib.source_remove(self.timer)
            self.timer = 0

    def _poll(self):
        if not self.pending:
            self._submit()
        return GLib.SOURCE_CONTINUE

    def stop(self):
        self.set_active(False)
        self.closed = True
        self.pool.shutdown(wait=False, cancel_futures=True)

    def _set_status(self, message, css=None):
        for style in ("success", "error", "warn"):
            self.status.remove_css_class(style)
        if css:
            self.status.add_css_class(css)
        self.status.set_text(message)
        self.status.set_visible(bool(message))

    def _show_write_in_progress(self):
        self._set_status("Сохраняем изменения…")
        root = self.get_root()
        focus = root.get_focus() if isinstance(root, Gtk.Window) else None
        if focus is not None and focus.is_ancestor(self):
            root.set_focus(None)

    def _submit(self, operation=None, *, message="", selected=None, editor=None, verify=None):
        if self.closed or self.writing:
            return
        if self.pending:
            if operation is not None:
                self.queued_write = (operation, message, selected, editor, verify)
                self.writing = True
                self._show_write_in_progress()
                self._sensitivity()
            return
        self.pending = True
        self.writing = operation is not None
        if operation is not None:
            self._show_write_in_progress()
        self._sensitivity()

        def run():
            write_error = None
            read_error = None
            if operation is not None:
                try:
                    operation()
                except PowerError as error:
                    write_error = str(error)
            try:
                state = self.backend.read()
            except PowerError as error:
                state, read_error = None, str(error)
            return state, write_error, read_error

        future = self.pool.submit(run)
        future.add_done_callback(lambda result: GLib.idle_add(
            self._finished, result, operation is not None, message, selected, editor, verify))

    def _finished(self, future, wrote, message, selected, editor, verify):
        self.pending = False
        if self.closed:
            return GLib.SOURCE_REMOVE
        try:
            state, write_error, read_error = future.result()
        except Exception as error:
            state, write_error, read_error = None, None, f"Не удалось обновить настройки питания. {error}"
        self.writing = False
        queued, self.queued_write = self.queued_write, None
        was_connected = self.connected
        self.connected = state is not None
        if state is not None:
            if not write_error and editor:
                setattr(self, f"{editor}_dirty", False)
            self._render(state, selected if not write_error else None)
        if write_error:
            self._set_status(write_error if not read_error else f"{write_error}\n{read_error}", "error")
        elif read_error:
            self._set_status(read_error, "error")
        elif wrote:
            discrepancy = verify(state) if verify else None
            self._set_status(discrepancy or message, "warn" if discrepancy else "success")
        elif not was_connected:
            self._set_status("")
        self._sensitivity()
        if queued:
            operation, message, selected, editor, verify = queued
            self._submit(operation, message=message, selected=selected, editor=editor, verify=verify)
        return GLib.SOURCE_REMOVE

    def _render(self, state, selected):
        previous = self.snapshot
        self.snapshot = state
        current = self.profile_choice.value
        if selected is None:
            selected = current or state.active
            if previous and current == previous.active and not (self.tdp_dirty or self.curve_dirty):
                selected = state.active
        self.updating = True
        names = (*STOCK, "custom", *(name for name in sorted(state.profiles) if name != "custom"))
        if state.active and state.active not in names:
            names = (*names, state.active)
        if selected not in names:
            selected = state.active if state.active in names else "balanced"
        self.profile_choice.fill(names, selected)
        self._render_editors(force=selected != current)
        valid_auto = tuple(name for name in names if name in STOCK or
                           (name in state.profiles and not state.profiles[name].empty))
        self._render_autoswitch(valid_auto)
        self.updating = False
        self._render_readouts()

    def _render_readouts(self):
        state = self.snapshot
        if not state or not self.connected:
            readings = ("—",) * 4
        else:
            source = ("От сети" if state.on_ac else "От батареи") if state.on_ac is not None else "—"
            readings = (name_of(state.active), source,
                        f"{state.temperature} °C" if state.temperature is not None else "—",
                        f"{state.rpm} об/мин" if state.rpm is not None else "—")
        for field, reading in zip(self.metrics, readings):
            field.set_text(reading)

    def _render_autoswitch(self, valid):
        settings = self.snapshot.autoswitch
        if self.auto_dirty:
            ac, battery = self.auto_ac.value, self.auto_battery.value
        else:
            self.auto_enabled.set_active(settings.enabled)
            ac, battery = settings.ac, settings.battery
        for dropdown, target, saved in ((self.auto_ac, ac, settings.ac), (self.auto_battery, battery, settings.battery)):
            names = tuple(dict.fromkeys(("", *valid, *([saved] if saved else []), *([target] if target else []))))
            dropdown.fill(names, target, empty_label="Оставить текущий")

    def _profile_selected(self, *_):
        if self.updating or self.snapshot is None:
            return
        self.updating = True
        self._render_editors(force=True)
        self.updating = False
        self._sensitivity()

    def _render_editors(self, *, force=False):
        state = self.snapshot
        name = self.profile_choice.value
        profile = state.profiles.get(name)
        active = state.active == name
        custom = self._custom_selected()
        if force:
            self.tdp_dirty = self.curve_dirty = False
        if custom:
            if active:
                hint = "Изменения активного профиля сразу применяются к устройству."
            elif profile and not profile.empty:
                hint = "Настройки сохранятся в этом профиле. Нажмите «Активировать», чтобы применить их."
            else:
                hint = "Добавьте лимиты мощности или кривую охлаждения, затем активируйте профиль."
        elif active:
            hint = "Мощностью и охлаждением управляет прошивка. Для ручной настройки выберите пользовательский профиль."
        else:
            hint = "Активируйте профиль прошивки, чтобы применить его настройки."
        self.profile_hint.set_text(hint)

        base_tdp = profile.tdp if profile and profile.tdp else state.tdp if active or custom else None
        tdp_key = name, base_tdp, state.limits
        if force or (not self.tdp_dirty and self.tdp_key != tdp_key):
            self.tdp_key = tdp_key
            self._load_tdp(base_tdp, state.limits)
        base_curve = profile.curve if profile and profile.curve else state.curve if active or custom else None
        curve_key = name, base_curve
        if force or (not self.curve_dirty and self.curve_key != curve_key):
            self.curve_key = curve_key
            for (temp, pwm), values in zip(self.curve_spins, base_curve or ((0, 0),) * 8):
                temp.set_value(values[0])
                pwm.set_value(values[1])
        limits_text = " / ".join(map(str, state.tdp)) + " Вт" if state.tdp and state.limits else "недоступны"
        if not custom and not active:
            tdp_note = "Лимиты профиля прошивки доступны после активации."
        elif custom and not active and profile and profile.tdp:
            tdp_note = "Лимиты сохранены в выбранном профиле."
        elif custom and not active:
            tdp_note = "В профиле пока нет лимитов. Текущие значения устройства можно использовать как основу."
        else:
            tdp_note = f"Текущие PL1 / PL2 / PL3 — {limits_text}."
        self.tdp_effective.set_text(tdp_note)
        self.tdp_grid.set_visible(bool(base_tdp or (custom and state.limits)))
        self.high_tdp.set_visible(bool(custom and state.limits and state.limits.ranges[0][1] > state.limits.safe_max))
        self.tdp_actions.set_visible(custom)

        fan_mode = FAN_LABELS.get(state.fan_mode, "Недоступен")
        if not custom and not active:
            fan_note = "Кривая профиля прошивки доступна после активации."
        elif custom and not active and profile and profile.curve:
            fan_note = "Общая кривая обоих вентиляторов сохранена в профиле."
        elif custom and not active:
            fan_note = "Общая кривая обоих вентиляторов. Для начала показаны текущие точки устройства."
        else:
            fan_note = f"Общая кривая обоих вентиляторов · {fan_mode}"
        self.fan_effective.set_text(fan_note)
        self.curve_layout.set_visible(base_curve is not None)
        self.curve_actions.set_visible(custom or (active and state.fan_mode in (0, FAN_CUSTOM)))
        self._curve_changed()

    def _load_tdp(self, values, limits):
        high_available = limits is not None and limits.ranges[0][1] > limits.safe_max
        current_high = bool(high_available and values and values[0] > limits.safe_max)
        self.high_tdp.set_visible(high_available)
        self.high_tdp.set_label(f"Разрешить PL1 выше {limits.safe_max} Вт" if limits else "")
        self.high_tdp.set_active(current_high)
        for index, (spin, bounds) in enumerate(zip(self.tdp_spins, self.range_labels)):
            if limits is None:
                spin.set_range(0, max(1, values[index]) if values else 1)
                spin.set_value(values[index] if values else 0)
                bounds.set_text("—")
                continue
            low, high = limits.ranges[index]
            if index == 0 and not current_high:
                high = max(low, min(high, limits.safe_max))
            spin.set_range(low, high)
            spin.set_value(values[index] if values else low)
            bounds.set_text(f"{low}–{high} Вт")

    def _high_tdp_toggled(self, *_):
        if self.updating or not self.snapshot or self.snapshot.limits is None:
            return
        limits = self.snapshot.limits
        low, high = limits.ranges[0]
        if not self.high_tdp.get_active():
            high = max(low, min(high, limits.safe_max))
        self.tdp_spins[0].set_range(low, high)
        self.range_labels[0].set_text(f"{low}–{high} Вт")
        self._tdp_changed()

    def _tdp_changed(self, *_):
        if not self.updating:
            self.tdp_dirty = True

    def _curve_values(self):
        return tuple((temp.get_value_as_int(), pwm.get_value_as_int()) for temp, pwm in self.curve_spins)

    def _curve_changed(self, *_):
        points = self._curve_values()
        for (_, pwm), field in zip(points, self.curve_pcts):
            field.set_text(f"{pwm / 255:.0%}" if self.curve_key and self.curve_key[1] else "—")
        if self.figure:
            self.figure.queue_draw()
        if not self.updating:
            self.curve_dirty = True
            self._sensitivity()

    def _validate_curve_draft(self):
        name = self.profile_choice.value
        pl1, safe = self._curve_tdp(name)
        if not self.curve_key or not self.curve_key[1]:
            self.curve_hint.set_text("Точки кривой недоступны." if self._custom_selected() else "")
            self.curve_hint.remove_css_class("warn")
            return False
        if not self._custom_selected():
            self.curve_hint.set_text("")
            self.curve_hint.remove_css_class("warn")
            return False
        try:
            validate_curve(self._curve_values(), pl1, safe)
        except PowerError as error:
            self.curve_hint.set_text(str(error))
            self.curve_hint.add_css_class("warn")
            self.curve_apply.set_sensitive(False)
            return False
        self.curve_hint.remove_css_class("warn")
        if pl1 is not None and pl1 > safe:
            self.curve_hint.set_text(f"Для PL1 выше {safe} Вт действует защитный минимум оборотов.")
        else:
            self.curve_hint.set_text("Температура растёт от точки к точке, PWM может оставаться прежним или расти.")
        return True

    def _curve_tdp(self, name):
        state = self.snapshot
        profile = state.profiles.get(name)
        tdp = state.tdp if state.active == name else profile.tdp if profile else None
        return tdp[0] if tdp else None, state.limits.safe_max if state.limits else 75

    def _draw_curve(self, _widget, cr, width, height):
        left, top, right, bottom = 38, 15, width - 18, height - 23
        if right <= left or bottom <= top:
            return
        cr.set_source_rgb(0.071, 0.102, 0.131)
        cr.rectangle(0, 0, width, height)
        cr.fill()
        cr.select_font_face("Sans")
        cr.set_font_size(10)
        major = (0.65, 0.72, 0.77)
        grid = (0.20, 0.28, 0.33)
        for value in (0, 25, 50, 75, 100):
            y = bottom - (bottom - top) * value / 100
            cr.set_source_rgb(*grid)
            cr.set_line_width(1)
            cr.move_to(left, y)
            cr.line_to(right, y)
            cr.stroke()
            cr.set_source_rgb(*major)
            cr.move_to(4, y + 3)
            cr.show_text(f"{value}%")
        for value in (0, 30, 60, 90, 120):
            x = left + (right - left) * value / 120
            cr.set_source_rgb(*grid)
            cr.move_to(x, top)
            cr.line_to(x, bottom)
            cr.stroke()
            cr.set_source_rgb(*major)
            text = f"{value}°" if value != 120 else "120°C"
            cr.move_to(x - cr.text_extents(text).width / 2, bottom + 14)
            cr.show_text(text)
        if not self.curve_key or self.curve_key[1] is None:
            return
        points = [(left + (right - left) * temp / 120, bottom - (bottom - top) * pwm / 255)
                  for temp, pwm in self._curve_values()]
        cr.set_source_rgba(0.71, 0.93, 0.62, 0.10)
        cr.move_to(points[0][0], bottom)
        for x, y in points:
            cr.line_to(x, y)
        cr.line_to(points[-1][0], bottom)
        cr.close_path()
        cr.fill()
        cr.set_source_rgb(0.72, 0.93, 0.63)
        cr.set_line_width(2)
        cr.move_to(*points[0])
        for point in points[1:]:
            cr.line_to(*point)
        cr.stroke()
        for x, y in points:
            cr.arc(x, y, 3, 0, 6.283185307)
            cr.fill()

    def _custom_selected(self):
        name = self.profile_choice.value
        return name == "custom" or bool(self.snapshot and name in self.snapshot.profiles)

    def _sensitivity(self):
        writable = self.connected and not self.writing
        self.refresh.set_sensitive(not self.pending)
        self.profile_choice.set_sensitive(writable)
        self.create_button.set_sensitive(writable)
        self._render_readouts()
        if not self.snapshot:
            self.tdp_grid.set_visible(False)
            self.tdp_actions.set_visible(False)
            self.high_tdp.set_visible(False)
            self.curve_layout.set_visible(False)
            self.curve_actions.set_visible(False)
            self.copy_button.set_sensitive(False)
            self.activate_button.set_sensitive(False)
            self.delete_button.set_sensitive(False)
            self._editor_sensitivity(False, False, None, False)
            self.auto.set_sensitive(False)
            return
        state = self.snapshot
        name = self.profile_choice.value
        active = state.active == name
        profile = state.profiles.get(name)
        active_profile = state.profiles.get(state.active)
        usable = name in STOCK or (profile is not None and not profile.empty)
        self.activate_button.set_sensitive(writable and usable and not active)
        self.copy_button.set_sensitive(writable and active_profile is not None and not active_profile.empty)
        protected = name in (state.autoswitch.ac, state.autoswitch.battery)
        self.delete_button.set_sensitive(writable and profile is not None and not (active or protected))
        if profile and active:
            delete_hint = "Перед удалением активируйте другой профиль"
        elif profile and protected:
            delete_hint = "Перед удалением выберите другой профиль для автопереключения"
        else:
            delete_hint = "Удалить выбранный профиль"
        self.delete_button.set_tooltip_text(delete_hint)
        self.auto.set_sensitive(writable)
        self.auto_apply.set_sensitive(writable and self.auto_dirty)
        self._editor_sensitivity(writable and self._custom_selected(), active, profile, writable)

    def _editor_sensitivity(self, custom, active, profile, writable):
        limits = bool(self.snapshot and self.snapshot.limits)
        for spin in self.tdp_spins:
            spin.set_sensitive(custom and limits)
        self.high_tdp.set_sensitive(custom and limits)
        self.tdp_apply.set_sensitive(custom and limits)
        self.tdp_reset.set_sensitive(custom and limits and profile is not None and profile.tdp is not None)
        available_curve = bool(self.curve_key and self.curve_key[1])
        for spins in self.curve_spins:
            for spin in spins:
                spin.set_sensitive(custom and available_curve)
        valid_curve = bool(self.snapshot and self._validate_curve_draft())
        self.curve_apply.set_sensitive(custom and available_curve and valid_curve)
        curve_saved = bool(profile and profile.curve is not None)
        live_manual = bool(self.snapshot and active and self.snapshot.fan_mode in (0, FAN_CUSTOM))
        pl1, safe = self._curve_tdp(self.profile_choice.value) if self.snapshot else (None, 75)
        self.curve_reset.set_sensitive(writable and (curve_saved or live_manual) and (pl1 is None or pl1 <= safe))
        self.tdp_apply.set_label("Применить лимиты" if active else "Сохранить лимиты")
        self.curve_apply.set_label("Применить кривую" if active else "Сохранить кривую")
        self.curve_reset.set_label("Вернуть авто…" if active else "Убрать кривую…")
        self.tdp_reset.set_label("Сбросить TDP и кривую…" if active else "Убрать лимиты…")

    def _activate(self, *_):
        name = self.profile_choice.value
        profile = self.snapshot.profiles.get(name)
        safe = self.snapshot.limits.safe_max if self.snapshot.limits else 75

        def send():
            def verify(state):
                if state.active != name:
                    return "Профиль не стал активным. Проверьте текущий режим."
                if profile and profile.tdp and (state.limits is None or state.tdp != profile.tdp):
                    return "Профиль выбран. Текущие лимиты пока не совпадают с сохранёнными."
                if profile and (profile.curve or (profile.tdp and profile.tdp[0] > safe)) and state.fan_mode != FAN_CUSTOM:
                    return "Профиль выбран. Контроллер пока не подтвердил пользовательскую кривую."
                return None
            self._submit(lambda: self.backend.activate(name), message=f"Активен профиль «{name_of(name)}».",
                         selected=name, verify=verify)

        if profile and profile.tdp and profile.tdp[0] > safe:
            self._confirm("Активировать повышенный PL1?", self._high_tdp_note(safe), "Активировать", send)
        else:
            send()

    def _apply_tdp(self, *_):
        for field in self.tdp_spins:
            field.update()
        state = self.snapshot
        name = self.profile_choice.value
        values = tuple(spin.get_value_as_int() for spin in self.tdp_spins)
        force = self.high_tdp.get_active()
        active = state.active == name
        safe = state.limits.safe_max
        profile = state.profiles.get(name)
        if not active and profile and profile.curve:
            try:
                validate_curve(profile.curve, values[0], safe)
            except PowerError as error:
                self._set_status(f"Сначала обновите кривую охлаждения. {error}", "error")
                return

        def send():
            def verify(updated):
                if updated.active == name and (updated.limits is None or updated.tdp != values):
                    return "Лимиты сохранены. Устройство пока не подтвердило все три значения."
                return None
            self._submit(lambda: self.backend.set_tdp(name, values, state.limits, force), editor="tdp",
                         message="Лимиты применены." if active else "Лимиты сохранены в профиле.", verify=verify)

        if active and values[0] > safe:
            self._confirm("Применить повышенный PL1?", self._high_tdp_note(safe), "Применить", send)
        else:
            send()

    @staticmethod
    def _high_tdp_note(safe):
        return (f"При PL1 выше {safe} Вт z13ctl сначала включает защитную кривую. "
                "Скорость вентиляторов поднимется примерно до 50% даже при низкой температуре и до 100% при 80 °C.")

    def _reset_tdp(self, *_):
        name = self.profile_choice.value
        active = self.snapshot.active == name
        if active:
            detail = "z13ctl переключит устройство на сбалансированный профиль и удалит лимиты и кривую из текущего пользовательского профиля."
        else:
            detail = ("Лимиты будут удалены из выбранного профиля. Если профиль станет активным до сброса, "
                      "z13ctl также удалит его кривую и включит сбалансированный профиль.")
        def send():
            self._submit(lambda: self.backend.reset_tdp(name), editor="tdp",
                         message="Лимиты сброшены.", selected="balanced" if active else name)
        self._confirm("Сбросить лимиты мощности?", detail, "Сбросить", send)

    def _apply_curve(self, *_):
        for fields in self.curve_spins:
            for field in fields:
                field.update()
        name = self.profile_choice.value
        points = self._curve_values()
        pl1, safe = self._curve_tdp(name)
        active = self.snapshot.active == name
        def verify(state):
            if state.active == name and (state.fan_mode != FAN_CUSTOM or state.curve != points):
                return "Кривая сохранена. Контроллер пока не подтвердил все точки."
            return None
        self._submit(lambda: self.backend.set_curve(name, points, pl1, safe), editor="curve",
                     message="Кривая применена." if active else "Кривая сохранена в профиле.", verify=verify)

    def _reset_curve(self, *_):
        name = self.profile_choice.value
        active = self.snapshot.active == name
        target = "" if name in STOCK else name
        detail = ("Управление вентиляторами вернётся к прошивке. Сохранённая кривая активного профиля будет удалена."
                  if active and target else "Кривая выбранного профиля будет удалена." if target
                  else "Управление вентиляторами вернётся к прошивке.")
        def send():
            self._submit(lambda: self.backend.reset_curve(target), editor="curve", message="Кривая сброшена.",
                         verify=lambda state: "Сброс выполнен. Контроллер пока не подтвердил авторежим."
                         if state.active == name and state.fan_mode != FAN_AUTO else None)
        self._confirm("Сбросить пользовательскую кривую?", detail, "Сбросить", send)

    def _name_dialog(self, copy):
        dialog = Gtk.Dialog(title="Копировать активный профиль" if copy else "Создать профиль",
                            transient_for=self.get_root(), modal=True)
        dialog.add_button("Отмена", Gtk.ResponseType.CANCEL)
        submit = dialog.add_button("Копировать" if copy else "Создать", Gtk.ResponseType.ACCEPT)
        submit.add_css_class("suggested-action")
        form = padded(column(), 14)
        form.append(label("Имя профиля", "field"))
        entry = Gtk.Entry(activates_default=True, width_chars=32)
        name_widget(entry, "Имя профиля")
        form.append(entry)
        note = label("До 32 символов · латиница в нижнем регистре, цифры, дефис и подчёркивание", "hint", wrap=True)
        note.set_max_width_chars(46)
        form.append(note)
        dialog.get_content_area().append(form)
        dialog.set_default_response(Gtk.ResponseType.ACCEPT)
        submit.set_sensitive(False)
        error = label(css="error", wrap=True)
        form.append(error)
        error.set_visible(False)

        def candidate():
            name = profile_name(entry.get_text())
            if name in self.snapshot.profiles:
                raise PowerError("Профиль с таким именем уже существует.")
            return name

        def changed(*_):
            try:
                candidate()
            except PowerError as issue:
                error.set_text(str(issue))
                error.set_visible(bool(entry.get_text()))
                submit.set_sensitive(False)
            else:
                error.set_visible(False)
                submit.set_sensitive(True)

        def respond(_dialog, response):
            name = None
            if response == Gtk.ResponseType.ACCEPT:
                try:
                    name = candidate()
                except PowerError:
                    return
            dialog.set_focus(None)
            dialog.close()
            if name:
                self._submit(lambda: self.backend.create(name, copy=copy), selected=name,
                             message=f"Создан профиль «{name}».")

        entry.connect("changed", changed)
        dialog.connect("response", respond)
        dialog.present()
        entry.grab_focus()

    def _delete(self, *_):
        name = self.profile_choice.value
        def send():
            self._submit(lambda: self.backend.delete(name), message=f"Профиль «{name_of(name)}» удалён.")
        self._confirm(f"Удалить профиль «{name_of(name)}»?", "Его сохранённые лимиты и кривая будут удалены.",
                      "Удалить", send, destructive=True)

    def _auto_changed(self, *_):
        if not self.updating:
            self.auto_dirty = True
            self.auto_apply.set_sensitive(self.connected and not self.writing)

    def _apply_auto(self, *_):
        state = Autoswitch(self.auto_enabled.get_active(), self.auto_ac.value, self.auto_battery.value)
        if state.enabled and not (state.ac or state.battery):
            self._set_status("Выберите хотя бы один профиль для автопереключения.", "error")
            return
        self._submit(lambda: self.backend.set_autoswitch(state), editor="auto", message="Автопереключение сохранено.")

    def _confirm(self, message, detail, action, callback, *, destructive=False):
        dialog = Gtk.MessageDialog(transient_for=self.get_root(), modal=True, text=message,
                                   secondary_text=detail, buttons=Gtk.ButtonsType.NONE)
        dialog.add_button("Отмена", Gtk.ResponseType.CANCEL)
        commit = dialog.add_button(action, Gtk.ResponseType.ACCEPT)
        if destructive:
            commit.add_css_class("destructive-action")
        dialog.set_default_response(Gtk.ResponseType.CANCEL)

        def respond(_dialog, response):
            dialog.close()
            if response == Gtk.ResponseType.ACCEPT:
                callback()

        dialog.connect("response", respond)
        dialog.present()
