"""GTK controls for the virtual microphone."""

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk, Pango


ALGORITHMS = {"rnnoise": "RNNoise", "deepfilter": "DeepFilterNet 3"}
COMPUTE = {"auto": "Авто", "cpu": "CPU", "npu": "NPU"}
PRESETS = {"home": "Дом", "office": "Офис", "street": "Улица", "cafe": "Кафе"}
CALIBRATING = {"silence", "speech", "ready", "playing"}
CALIBRATION_STEPS = {
    "silence": "Тишина · 3 секунды",
    "speech": "Речь · 5 секунд. Говорите как обычно.",
    "ready": "Рекомендации готовы.",
    "playing": "Воспроизведение примера…",
    "error": "Калибровка прервана. Можно повторить.",
}


def label(text="", style=None, *, wrap=False, heading=None):
    props = {"accessible_role": Gtk.AccessibleRole.HEADING} if heading else {}
    result = Gtk.Label(label=text, xalign=0, wrap=wrap, **props)
    if style:
        result.add_css_class(style)
    if heading:
        result.update_property([Gtk.AccessibleProperty.LEVEL], [heading])
    return result


def name_widget(widget, name):
    widget.update_property([Gtk.AccessibleProperty.LABEL], [name])
    return widget


def column(spacing=8, *, padding=0):
    return Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=spacing,
                   margin_top=padding, margin_bottom=padding, margin_start=padding, margin_end=padding)


class MicChoice(Gtk.DropDown):
    def __init__(self, title):
        super().__init__(hexpand=True)
        name_widget(self, title)
        self.options = ()
        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", self._setup)
        factory.connect("bind", self._bind)
        self.set_factory(factory)

    @staticmethod
    def _setup(_factory, item):
        text = label()
        text.set_max_width_chars(28)
        text.set_ellipsize(Pango.EllipsizeMode.END)
        item.set_child(text)

    @staticmethod
    def _bind(_factory, item):
        name = item.get_item().get_string()
        item.get_child().set_label(name)
        item.get_child().set_tooltip_text(name)

    def fill(self, names, selection):
        options = tuple(names.items())
        if self.options != options:
            self.options = options
            self.set_model(Gtk.StringList.new(list(names.values())))
        keys = tuple(names)
        target = keys.index(selection) if selection in names else Gtk.INVALID_LIST_POSITION
        if self.get_selected() != target:
            self.set_selected(target)

    @property
    def value(self):
        index = self.get_selected()
        return self.options[index][0] if index < len(self.options) else None


class MicrophonePage(Gtk.ScrolledWindow):
    def __init__(self, controller, *, dry_run=False):
        super().__init__(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        self.controller = controller
        self.body = column(14, padding=20)
        self.set_child(self.body)
        self.rendering = False
        self.active = False
        self.poll_timer = 0
        self.patch_timer = 0
        self.pending = {}
        self.sliders = {}
        self.scale_values = {}
        self.switches = {}
        self.choices = {}
        self.levels = {}
        self.preset_buttons = {}
        self.shown_input = {}

        title = column(3)
        title.append(label("Микрофон", "headline", heading=1))
        title.append(label("Шумоподавление для звонков, записи и стрима.", "caption", wrap=True))
        if dry_run:
            title.append(label("Симуляция", "caption"))
        self.body.append(title)

        signal = self._card()
        self._switch(signal, "enabled", "Шумоподавление", "В обходе виртуальный микрофон передаёт исходный звук.")
        self.status = label("Проверка аудиосистемы…", "caption", wrap=True)
        signal.append(self.status)
        signal.append(Gtk.Separator())
        self._choice(signal, "source", "Физический микрофон")
        self.choices["source"].set_enable_search(True)
        self._scale(signal, "physical_volume", "Уровень входа до обработки", 0, 100, "%")
        self.input_status = label("", "caption", wrap=True)
        signal.append(self.input_status)
        meters = Gtk.Box(homogeneous=True, spacing=20)
        for key, title in (("before", "До обработки"), ("after", "После обработки")):
            group = column(5)
            head = Gtk.Box(spacing=6)
            text = label(title, "caption")
            text.set_hexpand(True)
            head.append(text)
            readout = label("—", "value")
            head.append(readout)
            group.append(head)
            meter = name_widget(Gtk.LevelBar(min_value=0, max_value=1), title)
            group.append(meter)
            self.levels[key] = meter, readout
            meters.append(group)
        signal.append(meters)

        self._calibration_card()

        processing = self._card("Обработка")
        preset_row = Gtk.Box(spacing=6, homogeneous=True)
        for key, title in PRESETS.items():
            widget = Gtk.ToggleButton(label=title)
            widget.add_css_class("mode")
            widget.add_css_class("mic-preset")
            widget.connect("clicked", self._preset, key)
            preset_row.append(widget)
            self.preset_buttons[key] = widget
        processing.append(preset_row)
        self._choice(processing, "preset", "Пользовательские пресеты")
        self.preset_form = Gtk.Box(spacing=8)
        self.preset_name = name_widget(Gtk.Entry(placeholder_text="Имя пресета", max_length=48,
                                                hexpand=True), "Имя пресета")
        self.preset_name.connect("changed", self._render_save)
        self.preset_name.connect("activate", self._save_preset)
        self.preset_form.append(self.preset_name)
        self.save_button = Gtk.Button(label="Сохранить как пресет")
        self.save_button.connect("clicked", self._save_preset)
        self.preset_form.append(self.save_button)
        processing.append(self.preset_form)
        self._choice(processing, "algorithm", "Алгоритм")
        self._choice(processing, "compute", "Вычисления")
        self.compute_status = label("", "caption", wrap=True)
        processing.append(self.compute_status)
        self._scale(processing, "strength", "Сила шумоподавления", 0, 100, "%")
        self._scale(processing, "gain", "Усиление", -12, 18, "дБ")
        self._scale(processing, "threshold", "Порог речи", 0, 100, "%")
        processing.append(Gtk.Separator())
        self._switch(processing, "agc", "Автоматический уровень")
        self._switch(processing, "echo", "Подавление эха")

        monitor = self._card("Проверка звука")
        monitor_row = Gtk.Box(spacing=12)
        self.monitor_note = label("Записывает 4 секунды звука в память и воспроизводит их после записи.",
                                  "caption", wrap=True)
        self.monitor_note.set_hexpand(True)
        monitor_row.append(self.monitor_note)
        self.monitor_button = Gtk.Button(label="Послушать себя", valign=Gtk.Align.CENTER)
        self.monitor_button.add_css_class("suggested-action")
        self.monitor_button.connect("clicked", self._monitor)
        monitor_row.append(self.monitor_button)
        monitor.append(monitor_row)
        self.monitor_status = label("", "caption", wrap=True)
        monitor.append(self.monitor_status)

        system = self._card("Интеграция с системой")
        self._switch(system, "autostart", "Запускать при входе")
        self._switch(system, "default", "Виртуальный микрофон по умолчанию",
                     "В приложениях с ручным выбором входа выберите «Z13 AI Microphone».")

    def _calibration_card(self):
        card = self._card("Калибровка микрофона")
        card.append(label("После запуска помолчите 3 секунды, затем 5 секунд говорите "
                          "с обычного расстояния до микрофона. Звук хранится только в памяти.",
                          "caption", wrap=True))
        self.calibration_status = label("", "caption", wrap=True)
        card.append(self.calibration_status)
        self.calibration_progress = name_widget(Gtk.ProgressBar(), "Ход калибровки")
        card.append(self.calibration_progress)
        self.calibration_comparison = label("", "field", wrap=True)
        card.append(self.calibration_comparison)
        card.append(self._calibration_buttons())

    def _calibration_buttons(self):
        row = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, column_spacing=6, row_spacing=6,
                          min_children_per_line=1, max_children_per_line=4)
        self.calibration_buttons = {}
        for action, title in (
            ("start", "Откалибровать"),
            ("preview", "Послушать пример"),
            ("apply", "Применить"),
            ("cancel", "Отменить"),
        ):
            button = Gtk.Button(label=title)
            button.connect("clicked", self._calibrate, action)
            row.append(button)
            self.calibration_buttons[action] = button
        return row

    def _card(self, title=None):
        frame = column()
        frame.add_css_class("panel")
        content = column(10, padding=14)
        frame.append(content)
        self.body.append(frame)
        if title:
            content.append(label(title, "section-title", heading=2))
        return content

    @staticmethod
    def _control(parent, title, widget, detail=None, *, equal=False):
        row = Gtk.Box(spacing=12, homogeneous=equal)
        if title:
            texts = column(3)
            texts.set_hexpand(True)
            texts.append(label(title, "field", wrap=True))
            if detail:
                texts.append(label(detail, "caption", wrap=True))
            row.append(texts)
        row.append(widget)
        parent.append(row)

    def _switch(self, parent, key, title, detail=None):
        widget = name_widget(Gtk.Switch(valign=Gtk.Align.CENTER), title)
        widget.connect("notify::active", lambda w, _p: self._change(key, w.get_active()))
        self._control(parent, title, widget, detail)
        self.switches[key] = widget

    def _choice(self, parent, key, title):
        widget = MicChoice(title)
        widget.connect("notify::selected", lambda w, _p: self._change(key, w.value))
        self._control(parent, title, widget, equal=True)
        self.choices[key] = widget

    def _scale(self, parent, key, title, low, high, unit):
        layout = column(3)
        line = Gtk.Box(spacing=8)
        text = label(title, "field")
        text.set_hexpand(True)
        line.append(text)
        number = label("", "value")
        line.append(number)
        layout.append(line)
        scale = name_widget(Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, low, high, 1), title)
        scale.set_draw_value(False)
        scale.set_round_digits(0)
        layout.append(scale)
        parent.append(layout)
        self.sliders[key] = scale
        self.scale_values[key] = number

        def changed(widget):
            value = round(widget.get_value())
            number.set_label(f"{value:+d} {unit}" if low < 0 and value else f"{value} {unit}")
            self._change(key, value, debounce=True)

        scale.connect("value-changed", changed)
        changed(scale)

    def _preset(self, _widget, key):
        if not self.active or self._calibrating(self.controller.snapshot()):
            return
        self._flush_patch()
        self.controller.update(preset=key)
        self.refresh()

    @staticmethod
    def _calibrating(state):
        return (state.get("calibration") or {}).get("stage") in CALIBRATING

    def _render_save(self, _entry=None, *, state=None):
        name = self.preset_name.get_text().strip().casefold()
        if state is None:
            state = self.controller.snapshot()
        existing = (state.get("user_presets") or {}).values()
        duplicate = any(value.casefold() == name for value in (*existing, *PRESETS.values()))
        self.save_button.set_sensitive(self.active and bool(name) and not duplicate
                                       and not self._calibrating(state))
        self.save_button.set_tooltip_text("Пресет с таким именем уже есть." if duplicate else None)

    def _save_preset(self, _widget):
        self._render_save()
        if self.save_button.get_sensitive():
            self._flush_patch()
            self.controller.update(save_preset=self.preset_name.get_text().strip())
            self.refresh()

    def _calibrate(self, button, action):
        if self.active and button.get_sensitive() and button.get_visible():
            self._flush_patch()
            self.controller.update(calibrate=action, **(self.shown_input if action == "start" else {}))
            self.refresh()

    def _monitor(self, _widget):
        state = self.controller.snapshot()
        if self.active and not self._calibrating(state):
            self.controller.update(listen=not state["listen"])
            self.refresh()

    def _change(self, key, value, *, debounce=False):
        if self.rendering or not self.active or value is None:
            return
        if key == "preset" and not value:
            self.refresh()
            return
        state = self.controller.snapshot()
        if self._calibrating(state):
            return
        if key == "physical_volume":
            if not state.get("physical_source") or state.get("physical_volume") is None:
                return
            self.pending.update(self.shown_input)
        if key == "source":
            self._flush_patch()
        self.pending[key] = value
        if debounce:
            if self.patch_timer:
                GLib.source_remove(self.patch_timer)
            self.patch_timer = GLib.timeout_add(180, self._commit_patch)
        else:
            self._flush_patch()
            self.refresh()

    def _commit_patch(self):
        self.patch_timer = 0
        if self.pending:
            patch, self.pending = self.pending, {}
            state = self.controller.snapshot()
            if "physical_volume" in patch and (
                patch["physical_source"] != state.get("physical_source")
                or patch["physical_id"] != state.get("physical_id") or state.get("physical_volume") is None
            ):
                del patch["physical_volume"], patch["physical_source"], patch["physical_id"]
            if patch and not self._calibrating(state):
                self.controller.update(**patch)
        return GLib.SOURCE_REMOVE

    def _flush_patch(self):
        if self.patch_timer:
            GLib.source_remove(self.patch_timer)
        self._commit_patch()

    def set_active(self, active):
        if active == self.active:
            return
        self.active = active
        if active:
            self.controller.refresh()
            self.refresh()
            self.poll_timer = GLib.timeout_add(180, self.refresh)
        else:
            GLib.source_remove(self.poll_timer)
            self.poll_timer = 0
            self._flush_patch()
            state = self.controller.snapshot()
            if (state.get("calibration") or {}).get("stage", "idle") != "idle":
                self.controller.update(listen=False, calibrate="cancel")
            else:
                self.controller.update(listen=False)

    def stop(self):
        self.set_active(False)

    def refresh(self):
        snapshot = self.controller.snapshot()
        self.shown_input = {k: snapshot.get(k) for k in ("physical_source", "physical_id")}
        state = {**snapshot, **self.pending}
        if (state.get("physical_source") != snapshot.get("physical_source")
                or state.get("physical_id") != snapshot.get("physical_id")
                or snapshot.get("physical_volume") is None):
            state.update(self.shown_input)
            state["physical_volume"] = snapshot.get("physical_volume")
        busy = self._calibrating(state)
        self.rendering = True
        try:
            for key, widget in self.switches.items():
                widget.set_sensitive(not busy)
                if widget.get_active() != state[key]:
                    widget.set_active(state[key])
            for key, widget in self.sliders.items():
                value = state.get(key)
                if key == "physical_volume":
                    widget.get_adjustment().set_upper(max(100, value or 0))
                widget.set_sensitive(not busy and value is not None)
                if value is not None and widget.get_value() != value:
                    widget.set_value(value)
            for key, widget in self.preset_buttons.items():
                widget.set_sensitive(not busy)
                widget.set_active(not self.pending and state["preset"] == key)
            for widget in self.choices.values():
                widget.set_sensitive(not busy)
            self.preset_name.set_sensitive(not busy)
            self._render_save(state=state)
            self._render_choices(state)
            self._render_status(state)
            self._render_input(state)
            self._render_calibration(state)
            for key, (meter, readout) in self.levels.items():
                show = state["state"] == "running"
                meter.set_value(state[key] if show else 0)
                readout.set_label(f"{state[key]:.0%}" if show else "—")
        finally:
            self.rendering = False
        return GLib.SOURCE_CONTINUE

    def _render_choices(self, state):
        sources = {"": "Автоматический выбор", **state["sources"]}
        if state["source"] not in sources:
            sources[state["source"]] = f"{state['source']} · отключён"
        self.choices["source"].fill(sources, state["source"])
        user_presets = state.get("user_presets") or {}
        self.choices["preset"].fill({"": "Выберите пресет", **user_presets},
                                   state["preset"] if state["preset"] in user_presets else "")
        algorithms = ALGORITHMS.copy()
        if not state["deepfilter"]:
            if state["algorithm"] == "deepfilter":
                algorithms["deepfilter"] += " · недоступен"
            else:
                del algorithms["deepfilter"]
        self.choices["algorithm"].fill(algorithms, state["algorithm"])
        compute = COMPUTE.copy()
        if not state["npu"]:
            if state["compute"] == "npu":
                compute["npu"] += " · недоступен"
            else:
                del compute["npu"]
        self.choices["compute"].fill(compute, state["compute"])
        messages = []
        if state["state"] == "running" and state["enabled"]:
            messages.append(f"Сейчас работает {state['actual']}.")
        elif state["compute"] == "auto":
            messages.append("В режиме «Авто» используется CPU. Для RNNoise на этом устройстве он быстрее.")
        elif state["compute"] == "npu" and state["npu"]:
            messages.append("Матрицы RNNoise вычисляет NPU, остальную обработку выполняет CPU.")
        if not state["npu"]:
            messages.append(state["npu_reason"] or "NPU недоступен.")
        if not state["deepfilter"]:
            messages.append("DeepFilterNet 3 недоступен.")
        self.compute_status.set_label(" ".join(messages))

    def _render_status(self, state):
        messages = {
            "starting": "Подключение виртуального микрофона…",
            "idle": "Ожидание приложения, которое использует виртуальный микрофон",
            "running": "Шумоподавление работает" if state["enabled"] else "Обход обработки",
            "error": "Ошибка аудиообработки",
            "offline": "Виртуальный микрофон недоступен",
        }
        message = messages[state["state"]]
        if state["error"]:
            message = f"{message} · {state['error']}"
        self.status.set_label(message)
        for style, condition in (
            ("error", state["state"] == "error" or bool(state["error"])),
            ("success", state["state"] == "running" and not state["error"]),
        ):
            if condition:
                self.status.add_css_class(style)
            else:
                self.status.remove_css_class(style)
        listening = state["listen"]
        self.monitor_button.set_label("Остановить" if listening else "Послушать себя")
        self.monitor_button.set_sensitive(not self._calibrating(state)
                                          and (listening or state.get("listen_available", False)))
        reason = state.get("listen_reason", "Подключите наушники для прослушивания.")
        self.monitor_status.set_label("Идёт запись или воспроизведение. Остановится автоматически." if listening else reason)
        self.monitor_status.set_visible(bool(self.monitor_status.get_label()))

    def _render_input(self, state):
        value = state.get("physical_volume")
        self.scale_values["physical_volume"].set_label("—" if value is None else f"{value} %")
        message = ""
        if value is None:
            message = "Уровень физического входа недоступен."
        elif state.get("overload"):
            message = "Перегрузка входа. Уменьшите уровень микрофона."
        elif value > 100:
            message = "Вход усилен выше 100 %. При шуме уменьшите уровень."
        elif state["state"] == "idle":
            message = "Для проверки входа запустите прослушивание или калибровку."
        self.input_status.set_label(message)
        self.input_status.set_visible(bool(message))

    def _render_calibration(self, state):
        calibration = state.get("calibration") or {}
        stage = calibration.get("stage", "idle")
        message = calibration.get("message") or CALIBRATION_STEPS.get(stage, "")
        self.calibration_status.set_label(message)
        self.calibration_status.set_visible(bool(message))
        self.calibration_progress.set_visible(stage in {"silence", "speech"})
        self.calibration_progress.set_fraction(calibration.get("progress", 0))
        recommendation = calibration.get("recommendation") or {}
        comparison = []
        if stage in {"ready", "playing"}:
            for key, title in (
                ("physical_volume", "Уровень входа"),
                ("strength", "Сила шумоподавления"),
                ("threshold", "Порог речи"),
            ):
                if key in recommendation:
                    current = "—" if state.get(key) is None else f"{state[key]} %"
                    comparison.append(f"{title} · {current} → {recommendation[key]} %")
        if comparison:
            comparison.append("Пример приближённо показывает результат до изменения уровня входа. "
                              "Обработка примера выполняется на CPU без подавления эха.")
            comparison.append("«Применить» изменит уровень физического входа, "
                              "силу шумоподавления и порог речи. «Отменить» сохранит текущие значения.")
        self.calibration_comparison.set_label("\n".join(comparison))
        self.calibration_comparison.set_visible(bool(comparison))
        for action, button in self.calibration_buttons.items():
            visible = {
                "start": stage in {"idle", "error"},
                "preview": stage in {"ready", "playing"},
                "apply": stage in {"ready", "playing"},
                "cancel": stage != "idle",
            }[action]
            button.get_parent().set_visible(visible)
            button.set_visible(visible)
            allowed = {
                "start": state.get("physical_volume") is not None and not state["listen"],
                "preview": stage == "ready" and bool(recommendation),
                "apply": stage == "ready" and bool(recommendation),
                "cancel": True,
            }[action]
            button.set_sensitive(allowed)
