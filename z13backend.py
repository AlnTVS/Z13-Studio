"""Lighting settings, z13ctl integration, and local Linux automation."""

import array
import copy
import json
import math
import ntpath
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path


MODES = ("static", "breathe", "cycle", "rainbow", "strobe", "off")
BRIGHTNESS = ("off", "low", "medium", "high")
SPEEDS = ("slow", "normal", "fast")
TARGETS = ("all", "keyboard", "lightbar")
ZONES = TARGETS[1:]
DEFAULT_EFFECT = {
    "mode": "static", "color": "#FF8B50", "color2": "#6531D4",
    "speed": "normal", "brightness": "medium",
}


def _both(effect):
    return {zone: dict(effect) for zone in ZONES}


DEFAULT_PRESETS = [
    {"id": "amber", "name": "Тёплый янтарь", "effects": _both(DEFAULT_EFFECT)},
    {"id": "aurora", "name": "Северное сияние", "effects": _both({
        **DEFAULT_EFFECT, "mode": "breathe", "color": "#39D6A4",
        "color2": "#5868FF", "speed": "slow",
    })},
    {"id": "blackout", "name": "Без подсветки", "effects": _both({
        **DEFAULT_EFFECT, "mode": "off", "brightness": "off",
    })},
]
DEFAULT_SETTINGS = {
    "manual": _both(DEFAULT_EFFECT),
    "presets": DEFAULT_PRESETS,
    "audio": {
        "enabled": False, "threshold": 35, "preset": "aurora", "source": "output",
        "mode": "reactive", "target": "all",
    },
    "rules": [],
    "automation": False,
    "held_zones": [],
}
CONFIG_VERSION = 2


def _choice(value, choices, label):
    if value not in choices:
        raise ValueError(f"Недопустимое значение параметра «{label}».")
    return value


def _color(value):
    if not isinstance(value, str) or not re.fullmatch(r"#?[\dA-Fa-f]{6}", value, re.ASCII):
        raise ValueError("Цвет должен иметь формат #RRGGBB.")
    return "#" + value.lstrip("#").upper()


def _effect(value):
    value = {**DEFAULT_EFFECT, **value}
    return {
        "mode": _choice(value["mode"], MODES, "эффект"),
        "color": _color(value["color"]),
        "color2": _color(value["color2"]),
        "speed": _choice(value["speed"], SPEEDS, "скорость"),
        "brightness": _choice(value["brightness"], BRIGHTNESS, "яркость"),
    }


def _effects(value):
    if not isinstance(value, dict) or not value or any(zone not in ZONES for zone in value):
        raise ValueError("Выберите клавиатуру, заднюю полосу или обе зоны.")
    return {zone: _effect(effect) for zone, effect in value.items()}


def _legacy_effects(effect):
    target = _choice(effect.get("target", "all"), TARGETS, "зона")
    return {zone: dict(effect) for zone in (ZONES if target == "all" else (target,))}


def _boolean(value, label):
    if not isinstance(value, bool):
        raise ValueError(f"Недопустимое значение параметра «{label}».")
    return value


def _label(value, label):
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise ValueError(f"Укажите «{label}» длиной от 1 до 256 символов.")
    return value.strip()


def _settings(value):
    presets = [
        {"id": _label(item["id"], "ID пресета"), "name": _label(item["name"], "Название пресета"),
         "effects": _effects(item["effects"])}
        for item in value["presets"]
    ]
    preset_ids = {item["id"] for item in presets}
    if len(preset_ids) != len(presets):
        raise ValueError("Идентификаторы пресетов должны быть уникальны.")
    rules = [
        {"id": _label(item["id"], "ID правила"), "enabled": _boolean(item["enabled"], "Правило"),
         "process": _label(item["process"], "Процесс"), "preset": _label(item["preset"], "Пресет правила")}
        for item in value["rules"]
    ]
    if len({item["id"] for item in rules}) != len(rules):
        raise ValueError("Идентификаторы правил должны быть уникальны.")
    audio = {**DEFAULT_SETTINGS["audio"], **value["audio"]}
    threshold = audio["threshold"]
    if isinstance(threshold, bool) or not isinstance(threshold, int) or not 1 <= threshold <= 100:
        raise ValueError("Порог звука должен быть целым числом от 1 до 100.")
    automation = _boolean(value["automation"], "Автоматика")
    if not isinstance(value["held_zones"], list) or set(value["held_zones"]) - set(ZONES):
        raise ValueError("Некорректный список зон ручного управления.")
    return {
        "manual": _effects({**DEFAULT_SETTINGS["manual"], **value["manual"]}),
        "presets": presets,
        "audio": {
            "enabled": _boolean(audio["enabled"], "Правило звука"),
            "source": _choice(audio["source"], ("output", "microphone"), "источник звука"),
            "threshold": threshold,
            "preset": audio["preset"] if isinstance(audio["preset"], str) and audio["preset"] in preset_ids else None,
            "mode": _choice(audio["mode"], ("reactive", "preset"), "режим звука"),
            "target": _choice(audio["target"], TARGETS, "зона сигнала"),
        },
        "rules": [item for item in rules if item["preset"] in preset_ids],
        "automation": automation,
        "held_zones": [zone for zone in ZONES if automation and zone in value["held_zones"]],
    }


def _default_path(dry_run):
    config_dir = os.environ.get("XDG_CONFIG_HOME")
    root = Path(config_dir) if config_dir else Path.home() / ".config"
    filename = "dry-run-config.json" if dry_run else "config.json"
    return root / "z13-studio" / filename


def _load(path, read_current):
    with path.open(encoding="utf-8") as file:
        value = json.load(file)
    version = value.get("version", 1)
    if version not in (1, CONFIG_VERSION):
        raise ValueError("Версия файла настроек не поддерживается.")
    if version == 1:
        if "manual" in value:
            manual = _legacy_effects(value["manual"])
            if len(manual) == 1:
                manual = {**read_current(), **manual}
            value["manual"] = manual
        if "presets" in value:
            value["presets"] = [{**item, "effects": _legacy_effects(item["effect"])} for item in value["presets"]]
        value["audio"] = {**value.get("audio", {}), "mode": "preset"}
    return _settings({**DEFAULT_SETTINGS, **value}), version


def _save(path, settings):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        temp_path = Path(file.name)
        try:
            json.dump({"version": CONFIG_VERSION, **settings}, file, ensure_ascii=False, indent=2)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
            os.replace(temp_path, path)
        finally:
            temp_path.unlink(missing_ok=True)


def _command(args, timeout):
    try:
        result = subprocess.run(args, text=True, errors="replace", capture_output=True, timeout=timeout,
                                env={**os.environ, "LC_ALL": "C"})
    except FileNotFoundError as error:
        raise RuntimeError(f"Команда {args[0]} не установлена.") from error
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(f"Команда {args[0]} не ответила за {timeout} с.") from error
    except OSError as error:
        raise RuntimeError(f"Не удалось запустить {args[0]}: {error}") from error
    if result.returncode:
        lines = (result.stderr or result.stdout).strip().splitlines()
        raise RuntimeError(lines[0] if lines else f"{args[0]} завершился с кодом {result.returncode}.")
    return result.stdout


class _Hardware:
    def __init__(self, dry_run):
        self.dry_run = dry_run
        self.paths = {}
        self._dry_effects = {}
        self._manual_effects = {}

    def probe(self):
        self.paths = {}
        output = _command(["z13ctl", "list"], timeout=3)
        self.paths = {
            name: path for path, name in re.findall(
                r"^(/dev/hidraw\d+)\s+(keyboard|lightbar)\s+\[Aura/0x5d confirmed\]", output, re.MULTILINE
            )
        }
        if not self.paths:
            if "permission denied" in output.lower():
                raise RuntimeError("Нет доступа к подсветке. Проверьте права z13ctl на устройства hidraw.")
            raise RuntimeError("Устройства подсветки ASUS Z13 не обнаружены.")

    def current(self):
        """The z13ctl daemon records each zone, including its enabled state."""
        if self.dry_run:
            return self._dry_effects.copy()
        runtime = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
        path = str(Path(runtime) / "z13ctl" / "z13ctl.sock")
        try:
            with socket.socket(socket.AF_UNIX) as connection:
                connection.settimeout(1)
                connection.connect(path)
                connection.sendall(b'{"cmd":"get-state"}\n')
                with connection.makefile("rb") as response:
                    state = json.loads(response.readline(256_000)).get("state") or {}
        except (OSError, ValueError, AttributeError):
            state = {}
        if not isinstance(state, dict):
            state = {}
        devices = state.get("devices")
        if not isinstance(devices, dict):
            devices = {}
        effects = {**self._manual_effects}
        for zone in ZONES:
            raw = devices.get(zone, state.get("lighting"))
            if raw is None:
                continue
            try:
                level = raw["brightness"]
                if level not in range(len(BRIGHTNESS)):
                    raise ValueError("Invalid brightness")
                effect = _effect({
                    "mode": raw["mode"] if raw["enabled"] else "off",
                    "color": raw["color"], "color2": raw["color2"], "speed": raw["speed"],
                    "brightness": BRIGHTNESS[level] if raw["enabled"] else "off",
                })
            except (ValueError, KeyError, TypeError, IndexError):
                if not isinstance(raw, dict) or raw.get("enabled", True):
                    continue
                effect = {**DEFAULT_EFFECT, "mode": "off", "brightness": "off"}
            effects[zone] = effect
        return effects

    def available(self, zone):
        return zone in self.paths or self.dry_run

    def write(self, zone, effect, *, temporary):
        if not self.available(zone):
            raise RuntimeError(("Клавиатура" if zone == "keyboard" else "Задняя полоса") + " недоступна.")
        off = effect["mode"] == "off" or effect["brightness"] == "off"
        # Raw paths leave the daemon's saved per-zone effect intact.
        target = self.paths.get(zone, zone) if temporary else zone
        args = ["z13ctl", "off" if off else "apply", "--device", target]
        if not off:
            args += ["--mode", effect["mode"], "--color", effect["color"][1:], "--color2", effect["color2"][1:],
                     "--speed", effect["speed"], "--brightness", effect["brightness"]]
        if self.dry_run:
            args.append("--dry-run")
        _command(args, timeout=2 if temporary else 5)
        if off:
            effect = {**effect, "mode": "off", "brightness": "off"}
        if not temporary:
            remembered = self._dry_effects if self.dry_run else self._manual_effects
            remembered[zone] = dict(effect)


def _process_key(value):
    return ntpath.basename(value.strip()).casefold()


def _processes():
    found = {}
    uid = os.getuid()
    for entry in Path("/proc").iterdir():
        if not entry.name.isascii() or not entry.name.isdecimal():
            continue
        try:
            if entry.stat().st_uid != uid:
                continue
            with (entry / "cmdline").open("rb") as file:
                cmdline = file.read(8192)
            if not cmdline:
                continue
            argv = [os.fsdecode(arg) for arg in cmdline.rstrip(b"\0").split(b"\0")]
        except OSError:
            continue
        names = [ntpath.basename(argv[0])]
        try:
            names.append((entry / "comm").read_text(errors="replace").strip())
            names.append(Path(os.readlink(entry / "exe")).name.removesuffix(" (deleted)"))
        except OSError:
            pass
        launcher = names[0].casefold()
        if len(argv) > 1 and (launcher.startswith(("python", "node")) or launcher in ("sh", "bash", "zsh", "fish")):
            if not argv[1].startswith("-"):
                names.append(ntpath.basename(argv[1]))
            elif len(argv) > 2 and argv[1] == "-m":
                names.append(argv[2])
        if launcher.startswith("java") and "-jar" in argv:
            jar = argv.index("-jar") + 1
            if jar < len(argv):
                names.append(ntpath.basename(argv[jar]))
        try:
            groups = (entry / "cgroup").read_text(errors="replace")
            desktop_ids = re.findall(r"(?:^|/)app-(?:flatpak|gnome|kde)-([^/]+?)-[\da-f]+\.scope(?:$|/)",
                                     groups, re.MULTILINE)
            names.extend(re.sub(r"\\x([\da-f]{2})", lambda match: chr(int(match[1], 16)), desktop_id)
                         for desktop_id in desktop_ids)
        except OSError:
            pass
        for name in names:
            if name and name.isprintable():
                found.setdefault(name.casefold(), name)
    return sorted(found.values(), key=str.casefold)


_AUDIO_RATE = 16000
_AUDIO_WINDOW = 1024
_WINDOW = [0.5 - 0.5 * math.cos(2 * math.pi * index / (_AUDIO_WINDOW - 1))
           for index in range(_AUDIO_WINDOW)]
_FFT_REVERSE = [int(f"{index:010b}"[::-1], 2) for index in range(_AUDIO_WINDOW)]
_FFT_ROTATIONS = [
    [complex(math.cos(-math.tau * index / size), math.sin(-math.tau * index / size))
     for index in range(size // 2)]
    for size in (2 ** exponent for exponent in range(1, 11))
]
_FFT_BANDS = [
    range(math.ceil(low * _AUDIO_WINDOW / _AUDIO_RATE),
          math.ceil(high * _AUDIO_WINDOW / _AUDIO_RATE))
    for low, high in ((35, 250), (250, 2000), (2000, 7500))
]
AUDIO_PALETTE = ("#FF542D", "#71EE57", "#4891FF")


def _fft_band_power(samples):
    spectrum = [samples[index] * _WINDOW[index] for index in _FFT_REVERSE]
    for rotations in _FFT_ROTATIONS:
        half = len(rotations)
        for start in range(0, _AUDIO_WINDOW, 2 * half):
            for left, rotation in enumerate(rotations, start):
                right = left + half
                first, second = spectrum[left], spectrum[right] * rotation
                spectrum[left], spectrum[right] = first + second, first - second
    return [sum(abs(spectrum[index]) ** 2 for index in band) for band in _FFT_BANDS]


def _audio_features(samples):
    """Measure stereo RMS and Hann-windowed spectral energy, in three bands."""
    rms = math.sqrt(sum(sample * sample for sample in samples) / len(samples)) / 32768
    level = max(0.0, 100.0 + (100.0 / 60.0) * 20.0 * math.log10(max(rms, 0.001)))
    if not level:
        return 0.0, (0.0, 0.0, 0.0)
    left = _fft_band_power(samples[::2])
    right = _fft_band_power(samples[1::2])
    # Sum channel powers rather than mixing samples, so opposite-phase stereo is visible too.
    energy = [a + b for a, b in zip(left, right)]
    total = sum(energy)
    return round(level, 1), tuple(power / total if total else 0.0 for power in energy)


class _AudioCapture:
    """Read recent PCM in a dedicated thread, independent of lighting write latency."""

    def __init__(self):
        self.process = None
        self.source = None
        self.device = None
        self.level = None
        self.bands = None
        self.error = None
        self.generation = 0
        self._next_probe = 0.0
        self._last_frame = 0.0
        self._source_index = None
        self._verified = False
        self._pcm = b""

    def _stop(self):
        process, self.process = self.process, None
        if process:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=0.25)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            process.stdout.close()
            process.stderr.close()
        self.device = None
        self.level = None
        self.bands = None
        self._source_index = None
        self._verified = False
        self._pcm = b""

    def _start(self, source, device, source_index, now):
        self._stop()
        if not shutil.which("parec"):
            raise RuntimeError("Установите parec из пакета клиентских утилит PulseAudio.")
        # PipeWire's Pulse server supports this property. It prevents moving an
        # output monitor to a different source if the chosen monitor vanishes.
        self.process = subprocess.Popen(
            ["parec", "--raw", "--format=s16le", "--channels=2", f"--rate={_AUDIO_RATE}", "--latency-msec=70",
             "--process-time-msec=50", "--client-name=Z13 Studio", "--stream-name=Z13 Studio audio analysis",
             "--property=node.dont-reconnect=true", f"--device={device}"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={**os.environ, "LC_ALL": "C"},
        )
        os.set_blocking(self.process.stdout.fileno(), False)
        self.device = device
        self.source = source
        self._source_index = source_index
        self._last_frame = now
        self.generation += 1

    @staticmethod
    def _default_device(source):
        if source == "microphone":
            name = _command(["pactl", "get-default-source"], timeout=2).strip()
        else:
            sink = _command(["pactl", "get-default-sink"], timeout=2).strip()
            name = f"{sink}.monitor" if sink else ""
        if not name:
            raise RuntimeError("В системе не выбран источник звука.")
        return name

    @staticmethod
    def _pulse_rows(*args):
        try:
            data = json.loads(_command(["pactl", "-f", "json", "list", *args], timeout=2))
        except ValueError as error:
            raise RuntimeError("Не удалось прочитать список аудиоустройств.") from error
        return data if isinstance(data, list) else []

    def _device_index(self, device):
        index = next((item.get("index") for item in self._pulse_rows("short", "sources")
                      if item.get("name") == device), None)
        if index is None:
            raise RuntimeError("Выбранное аудиоустройство отключено.")
        return index

    def _verify_stream(self, now):
        # PipeWire may bind an existing stream to the default input if a target
        # vanishes. Check the actual server assignment before using its PCM.
        index = next((item.get("source") for item in self._pulse_rows("source-outputs")
                      if str(item.get("properties", {}).get("application.process.id")) == str(self.process.pid)), None)
        if index is None and not self._verified and now - self._last_frame < 0.40:
            return False
        if str(index) != str(self._source_index):
            raise RuntimeError("Поток подключён к другому аудиоустройству.")
        self._verified = True
        return True

    def tick(self, source, now):
        if source is None:
            if self.process:
                self._stop()
            self.source = None
            self.error = None
            self._next_probe = 0.0
            return
        if source != self.source:
            self._stop()
            self.source = source
            self._next_probe = 0.0
        probing = now >= self._next_probe
        if probing:
            self._next_probe = now + 1.5
            try:
                device = self._default_device(source)
                index = self._device_index(device)
                if device != self.device or index != self._source_index or self.process is None:
                    self._start(source, device, index, now)
            except (RuntimeError, OSError) as error:
                self._stop()
                self.error = f"Источник звука недоступен. {error}"
                return
        if not self.process:
            return
        if self.process.poll() is not None:
            detail = os.read(self.process.stderr.fileno(), 2048).decode(errors="replace").strip().splitlines()
            self._stop()
            self.error = f"Захват уровня звука остановлен. {detail[0]}" if detail else "Захват уровня звука остановлен."
            return
        if probing or not self._verified:
            try:
                if not self._verify_stream(now):
                    return
            except RuntimeError as error:
                self._stop()
                self.error = str(error)
                return
        try:
            data = os.read(self.process.stdout.fileno(), 65_536)
        except BlockingIOError:
            data = b""
        except OSError as error:
            self._stop()
            self.error = f"Ошибка чтения аудио. {error}"
            return
        if data:
            data = self._pcm + data
            end = len(data) - len(data) % 4
            start = max(0, end - _AUDIO_WINDOW * 4)
            self._pcm = data[start:]
            if end - start == _AUDIO_WINDOW * 4:
                samples = array.array("h", data[start:end])
                if sys.byteorder != "little":
                    samples.byteswap()
                self.level, self.bands = _audio_features(samples)
                self.error = None
                self._last_frame = now
        if source == "output" and now - self._last_frame > 0.45:
            # PipeWire can suspend an idle sink while its monitor stays connected.
            self.level, self.bands = 0.0, (0.0, 0.0, 0.0)
            self.error = None
        elif now - self._last_frame > 1.5:
            self._stop()
            self.error = "Источник звука не передаёт данные."

    def close(self):
        self._stop()


class _AudioGate:
    """Activate after a short attack and release only below a lower threshold."""

    def __init__(self):
        self._options = None
        self._pending_since = None
        self.active = False

    def tick(self, options, level, now):
        if options != self._options or level is None:
            self._options = options
            self._pending_since = None
            self.active = False
        if level is None:
            return False
        threshold = options["threshold"]
        change = level <= max(0, threshold - 6) if self.active else level >= threshold
        if not change:
            self._pending_since = None
        elif self._pending_since is None:
            self._pending_since = now
        elif now - self._pending_since >= (0.75 if self.active else 0.14):
            self.active = not self.active
            self._pending_since = None
        return self.active


class _AudioReactive:
    """Map audio level to hardware steps and the spectrum to a smoothed RGB mix."""

    def __init__(self):
        self._stream = None
        self._time = 0.0
        self._level = 0.0
        self._color = None
        self._step = 0

    def tick(self, options, stream, level, bands, now):
        key = (options["threshold"], stream)
        if level is None or stream is None:
            self._stream = None
            return None
        elapsed = min(now - self._time, 0.3)
        self._time = now
        if key != self._stream:
            self._stream = key
            self._level = level
            self._color = None
            self._step = 0
        time_constant = 0.08 if level > self._level else 0.20
        self._level += (level - self._level) * -math.expm1(-elapsed / time_constant)
        threshold = options["threshold"]
        span = 100 - threshold
        boundaries = (threshold, threshold + span * 0.36, threshold + span * 0.70)
        while self._step < 3 and self._level >= boundaries[self._step]:
            self._step += 1
        hysteresis = min(3, max(0.3, span * 0.15))
        while self._step > 0 and self._level < max(threshold * 0.5, boundaries[self._step - 1] - hysteresis):
            self._step -= 1
        if not self._step:
            self._color = None
            return {**DEFAULT_EFFECT, "mode": "off", "brightness": "off"}
        if bands and any(bands):
            palette = [bytes.fromhex(color[1:]) for color in AUDIO_PALETTE]
            color = [sum(weight * value for weight, value in zip(bands, component))
                     for component in zip(*palette)]
            if self._color is None:
                self._color = color
            else:
                alpha = -math.expm1(-elapsed / 0.18)
                self._color = [previous + alpha * (target - previous)
                               for previous, target in zip(self._color, color)]
        components = self._color or bytes.fromhex(AUDIO_PALETTE[1][1:])
        # A true blackout is sent as off. RGB 000000 has a special firmware meaning.
        color = "#" + "".join(f"{round(component):02X}" for component in components)
        return {**DEFAULT_EFFECT, "color": color, "brightness": BRIGHTNESS[self._step]}


class Engine:
    """Thread-safe backend. Snapshot reads never wait for subprocesses."""

    _AUDIO_COMMAND_GAP = 0.14

    def __init__(self, path=None, dry_run=False):
        self.path = Path(path) if path is not None else _default_path(dry_run)
        self._state_lock = threading.Lock()
        self._operations = threading.RLock()
        self._wake = threading.Event()
        self._closed = threading.Event()
        self._hardware = _Hardware(dry_run)
        self._audio = _AudioCapture()
        self._audio_stream = None
        self._gate = _AudioGate()
        self._reactive = _AudioReactive()
        self._cached_processes_until = 0.0
        self._next_probe = 0.0
        self._next_retry = {}
        self._next_audio_write = 0.0
        self._audio_priority = "keyboard"
        self._settings = copy.deepcopy(DEFAULT_SETTINGS)
        self._config_version = CONFIG_VERSION
        self._status = {
            "available": False, "devices": [], "active": "manual", "active_preset": None, "active_rule": None,
            "active_zones": {}, "level": None, "bands": None, "audio_device": None, "audio_effect": None,
            "error": None, "audio_error": None, "config_error": None, "processes": [],
            "dry_run": dry_run, "current": {}, "hardware_error": None,
        }
        self._override = {}
        self._baselines = {}
        self._dirty_zones = set()
        self._device_tokens = {}
        self._persistent_current = {}
        try:
            self._settings, self._config_version = _load(self.path, self._hardware.current)
        except FileNotFoundError:
            self._settings["manual"].update(self._hardware.current())
        except (OSError, AttributeError, ValueError, TypeError, KeyError) as error:
            self._status["config_error"] = f"Не удалось загрузить файл настроек. {error}"
        self._worker = threading.Thread(target=self._run, name="Z13 Studio automation", daemon=True)
        self._worker.start()

    def snapshot(self):
        with self._state_lock:
            return copy.deepcopy({**self._settings, "status": self._status})

    def _status_update(self, **patch):
        with self._state_lock:
            self._status.update(patch)

    def _commit(self, settings):
        if (settings == self._settings and self._status["config_error"] is None
                and self._config_version == CONFIG_VERSION and self.path.is_file()):
            return
        try:
            _save(self.path, settings)
        except OSError as error:
            message = f"Не удалось сохранить файл настроек. {error}"
            self._status_update(config_error=message)
            raise RuntimeError(message) from error
        with self._state_lock:
            self._settings = settings
            self._status["config_error"] = None
        self._config_version = CONFIG_VERSION
        self._next_retry.clear()
        self._wake.set()

    def update(self, patch):
        """Persist changes. Partial manual-zone and audio dictionaries are merged."""
        with self._operations:
            self._ensure_open()
            proposed = self._settings.copy()
            for key, value in patch.items():
                if key not in DEFAULT_SETTINGS:
                    raise ValueError(f"Неизвестный параметр: {key}")
                if key == "manual":
                    if not any(zone in ZONES for zone in value):
                        value = _legacy_effects(value)
                    proposed[key] = {**proposed[key], **{
                        zone: {**proposed[key].get(zone, {}), **effect} for zone, effect in value.items()
                    }}
                elif key == "audio":
                    proposed[key] = {**proposed[key], **value}
                else:
                    proposed[key] = value
            if patch.get("automation") is True and "held_zones" not in patch:
                proposed["held_zones"] = []
            self._commit(_settings(proposed))
        return self.snapshot()

    def _ensure_open(self):
        if self._closed.is_set():
            raise RuntimeError("Управление подсветкой остановлено.")

    def _probe(self, now):
        previous_paths = self._hardware.paths.copy()
        self._next_probe = now + 7.0
        try:
            self._hardware.probe()
        except RuntimeError as error:
            self._status_update(available=False, devices=[], hardware_error=str(error))
        else:
            self._status_update(available=True, devices=[zone for zone in ZONES if zone in self._hardware.paths],
                                hardware_error=None)
        tokens = {}
        for zone, device in self._hardware.paths.items():
            try:
                stat = os.stat(device)
                tokens[zone] = (stat.st_ino, stat.st_rdev, stat.st_ctime_ns)
            except OSError:
                continue
        if previous_paths != self._hardware.paths or tokens != self._device_tokens:
            for zone in ZONES:
                if (self._hardware.paths.get(zone) != previous_paths.get(zone)
                        or tokens.get(zone) != self._device_tokens.get(zone)):
                    self._dirty_zones.add(zone)
                    self._next_retry.pop(zone, None)
            self._persistent_current = self._hardware.current()
            self._device_tokens = tokens
        if self._persistent_current or previous_paths != self._hardware.paths:
            self._publish()

    def apply(self, preset_id=None, *, effects=None, effect=None):
        """Apply and save the requested zones. An active automation keeps its other zones."""
        with self._operations:
            self._ensure_open()
            if sum(value is not None for value in (preset_id, effects, effect)) > 1:
                raise ValueError("Выберите пресет или укажите настройки зон.")
            if preset_id is not None:
                effects = next((item["effects"] for item in self._settings["presets"] if item["id"] == preset_id), None)
                if effects is None:
                    raise ValueError("Выбранный пресет не найден.")
            elif effect is not None:
                effects = {zone: {**self._settings["manual"][zone], **value}
                           for zone, value in _legacy_effects(effect).items()}
            elif effects is None:
                effects = self._settings["manual"]
            effects = _effects(effects)
            if time.monotonic() >= self._next_probe or not self._status["available"]:
                self._probe(time.monotonic())
            errors = []
            self._persistent_current = self._hardware.current()
            for zone, desired in effects.items():
                previous = self._persistent_current.get(zone, self._settings["manual"][zone])
                try:
                    self._hardware.write(zone, desired, temporary=False)
                except RuntimeError as error:
                    errors.append(str(error))
                    continue
                settings = self._settings
                held = set(settings["held_zones"])
                if settings["automation"]:
                    held.add(zone)
                automation = settings["automation"] and len(held) < len(ZONES)
                try:
                    self._commit({**settings, "manual": {**settings["manual"], zone: desired},
                                  "automation": automation,
                                  "held_zones": [member for member in ZONES if automation and member in held]})
                except RuntimeError as error:
                    errors.append(str(error))
                    try:
                        self._hardware.write(zone, previous, temporary=False)
                        if zone in self._override:
                            self._dirty_zones.add(zone)
                    except RuntimeError as restore_error:
                        errors.append(f"Не удалось восстановить настройки зоны. {restore_error}")
                    continue
                self._override.pop(zone, None)
                self._baselines.pop(zone, None)
                self._dirty_zones.discard(zone)
            self._persistent_current = self._hardware.current()
            self._publish()
            issue = " ".join(dict.fromkeys(errors))
            self._status_update(error=issue or None)
            if issue:
                raise RuntimeError(issue)
        return self.snapshot()

    def process_names(self):
        names = _processes()
        self._status_update(processes=names)
        return names

    def _restore_zone(self, zone, manual, current):
        baseline = current.get(zone, self._baselines[zone] or manual[zone])
        self._hardware.write(zone, baseline, temporary=True)
        del self._baselines[zone]
        self._override.pop(zone, None)
        self._dirty_zones.discard(zone)

    def _select(self, settings, presets, audio_active, reactive, names):
        if not settings["automation"]:
            return {}
        held = set(settings["held_zones"])
        selected = {}
        for rule in settings["rules"]:
            if rule["enabled"] and _process_key(rule["process"]) in names:
                for zone, effect in presets[rule["preset"]].items():
                    if zone not in held:
                        selected.setdefault(zone, ("application", rule["preset"], rule["id"], effect))
        audio = settings["audio"]
        if audio_active and audio["preset"] in presets:
            for zone, effect in presets[audio["preset"]].items():
                if zone not in held:
                    selected.setdefault(zone, ("audio", audio["preset"], None, effect))
        elif reactive is not None:
            for zone in ZONES if audio["target"] == "all" else (audio["target"],):
                if zone not in held:
                    selected.setdefault(zone, ("reactive", None, None, reactive))
        return selected

    def _publish(self):
        live = {zone: info for zone, info in self._override.items() if self._hardware.available(zone)}
        active_zones = {zone: {"kind": info[0], "preset": info[1], "rule": info[2]} for zone, info in live.items()}
        current = {**self._persistent_current, **{zone: info[3] for zone, info in live.items()}}
        active, preset, rule, _ = min(live.values(), key=lambda item: {
            "application": 0, "audio": 1, "reactive": 2,
        }[item[0]], default=("manual", None, None, None))
        self._status_update(active=active, active_preset=preset, active_rule=rule, active_zones=active_zones,
                            current=current)

    @staticmethod
    def _same_audio_color(previous, desired):
        if previous["brightness"] != desired["brightness"]:
            return False
        return max(abs(a - b) for a, b in zip(bytes.fromhex(previous["color"][1:]),
                                              bytes.fromhex(desired["color"][1:]))) < 14

    def _switch(self, selected, manual):
        due = lambda zone: time.monotonic() >= self._next_retry.get(zone, 0)
        restoring = [zone for zone in self._baselines
                     if zone not in selected and self._hardware.available(zone) and due(zone)]
        errors = []
        changed = False
        if restoring:
            self._persistent_current = self._hardware.current()
        for zone in restoring:
            try:
                self._restore_zone(zone, manual, self._persistent_current)
                changed = True
            except RuntimeError as error:
                errors.append(str(error))
                self._next_retry[zone] = time.monotonic() + 2.0
        order = sorted(selected, key=lambda zone: (selected[zone][0] == "reactive", zone != self._audio_priority))
        for zone in order:
            if not self._hardware.available(zone) or not due(zone):
                continue
            desired = selected[zone]
            effect = desired[3]
            previous = self._override.get(zone)
            if previous and zone not in self._dirty_zones:
                if desired == previous:
                    continue
                if effect == previous[3]:
                    self._override[zone] = desired
                    changed = True
                    continue
                if desired[0] == previous[0] == "reactive" and self._same_audio_color(previous[3], effect):
                    continue
            if desired[0] == "reactive" and time.monotonic() < self._next_audio_write:
                continue
            if zone not in self._baselines:
                self._persistent_current = self._hardware.current()
                self._baselines[zone] = self._persistent_current.get(zone)
            try:
                self._hardware.write(zone, effect, temporary=True)
                self._override[zone] = desired
                self._dirty_zones.discard(zone)
                changed = True
            except RuntimeError as error:
                errors.append(str(error))
                self._next_retry[zone] = time.monotonic() + 2.0
            finally:
                if desired[0] == "reactive":
                    # One global, completion-based interval prevents queued or burst writes.
                    self._next_audio_write = time.monotonic() + self._AUDIO_COMMAND_GAP
                    self._audio_priority = "lightbar" if zone == "keyboard" else "keyboard"
        if changed:
            self._publish()
        if errors or (changed and all(due(zone) for zone in self._next_retry)):
            self._status_update(error=" ".join(dict.fromkeys(errors)) or None)

    @staticmethod
    def _capture_source(settings):
        audio = settings["audio"]
        if not settings["automation"] or not audio["enabled"]:
            return None
        if audio["mode"] == "reactive" or audio["preset"] is not None:
            return audio["source"]
        return None

    def _capture(self):
        try:
            while not self._closed.is_set():
                with self._state_lock:
                    source = self._capture_source(self._settings)
                self._audio.tick(source, time.monotonic())
                level = self._audio.level
                with self._state_lock:
                    self._audio_stream = (source, self._audio.device, self._audio.generation) if level is not None else None
                    self._status.update(level=level, bands=self._audio.bands, audio_error=self._audio.error,
                                        audio_device=self._audio.device)
                self._closed.wait(0.055 if source else 0.12)
        finally:
            self._audio.close()

    def _run(self):
        suspended_seconds = time.clock_gettime(time.CLOCK_BOOTTIME) - time.monotonic()
        capture = threading.Thread(target=self._capture, name="Z13 Studio audio capture", daemon=True)
        capture.start()
        try:
            while not self._closed.is_set():
                now = time.monotonic()
                suspend = time.clock_gettime(time.CLOCK_BOOTTIME) - now
                with self._state_lock:
                    settings = self._settings
                    stream = self._audio_stream
                    level, bands = self._status["level"], self._status["bands"]
                presets = {item["id"]: item["effects"] for item in settings["presets"]}
                audio = settings["audio"]
                source = self._capture_source(settings)
                if not stream or not source or stream[0] != source:
                    stream, level, bands = None, None, None
                gate_options = {**audio, "stream": stream}
                audio_active = self._gate.tick(gate_options, level if audio["mode"] == "preset" else None, now)
                reactive = self._reactive.tick(audio, stream if audio["mode"] == "reactive" else None, level, bands, now)
                self._status_update(audio_effect=reactive)
                if now >= self._cached_processes_until and (self._cached_processes_until == 0 or (
                    settings["automation"] and any(rule["enabled"] for rule in settings["rules"])
                )):
                    self.process_names()
                    self._cached_processes_until = now + 0.85
                with self._operations:
                    if self._closed.is_set():
                        break
                    if suspend - suspended_seconds > 0.5:
                        self._dirty_zones.update(self._override)
                        self._next_probe = 0.0
                    suspended_seconds = suspend
                    if now >= self._next_probe:
                        self._probe(now)
                    # Settings may have changed during the sound or process scan.
                    if settings is self._settings:
                        names = {name.casefold() for name in self._status["processes"]}
                        selected = self._select(settings, presets, audio_active, reactive, names)
                        self._switch(selected, settings["manual"])
                self._wake.wait(0.05 if source else 0.22)
                self._wake.clear()
        finally:
            capture.join()
            with self._operations:
                current = self._hardware.current() if self._baselines else {}
                for zone in tuple(self._baselines):
                    if self._hardware.available(zone):
                        try:
                            self._restore_zone(zone, self._settings["manual"], current)
                        except RuntimeError as error:
                            self._status_update(error=str(error))

    def close(self):
        self._closed.set()
        self._wake.set()
        self._worker.join()
