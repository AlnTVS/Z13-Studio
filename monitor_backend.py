"""Read-only z13ctl telemetry. No GTK calls are made from this module."""

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import socket

from z13backend import _command


MISSING = "Недоступно"
FIRMWARE_PROFILES = ("quiet", "balanced", "performance")
DETAIL_COMMANDS = {
    "fancurve": ("fancurve", "--get"),
    "tdp": ("tdp", "--get"),
    "autoswitch": ("autoswitch", "--get"),
    "undervolt": ("undervolt", "--get"),
    "battery": ("batterylimit", "--get"),
    "boot_sound": ("bootsound", "--get"),
    "panel_overdrive": ("paneloverdrive", "--get"),
    "devices": ("list",),
    "version": ("--version",),
}
FAN_MODES = {
    "0": "Полная скорость", "full-speed": "Полная скорость",
    "1": "Пользовательская кривая", "custom": "Пользовательская кривая",
    "2": "Автоматический", "auto": "Автоматический",
}
PROFILES = {"quiet": "Тихий", "balanced": "Сбалансированный", "performance": "Производительный"}
TDP_FIELDS = ("pl1_spl", "pl2_sppt", "fppt", "apu_sppt", "platform_sppt")
READ_REQUESTS = frozenset({
    "get-state", "profile-get", "autoswitch-get", "batterylimit-get",
    "bootsound-get", "paneloverdrive-get",
})
LIGHT_MODES = {
    "static": "постоянный свет", "breathe": "дыхание", "cycle": "смена цветов",
    "rainbow": "радуга", "strobe": "стробоскоп",
}
LIGHT_SPEEDS = {"slow": "медленно", "normal": "обычно", "fast": "быстро"}
ZONES = {"keyboard": "Клавиатура", "lightbar": "Задняя полоса"}


@dataclass
class Reading:
    values: dict = field(default_factory=dict)
    lists: dict = field(default_factory=dict)
    failed: bool = False


def _match(expr, text):
    result = re.search(expr, text, re.MULTILINE)
    return result[1] if result else None


def _integer(value):
    return int(value) if re.fullmatch(r"-?\d+", str(value)) else None


def _quantity(number, unit):
    return MISSING if number is None else f"{number}\u00a0{unit}"


def _reason(error):
    reason = str(error).casefold()
    if "curve optimizer not available" in reason or "ryzen_smu kernel module not detected" in reason:
        return "Модуль ryzen_smu отсутствует или не поддерживает Curve Optimizer на этом устройстве."
    if "requires the daemon" in reason or "daemon not running" in reason:
        return "Для этих данных нужна служба z13ctl."
    if "permission denied" in reason or "access denied" in reason:
        return "Нет прав для чтения."
    if "не ответила" in reason:
        return "z13ctl не ответил вовремя."
    if "не установлена" in reason:
        return "z13ctl не установлен."
    if "not responding" in reason or "not answering" in reason or "has not answered" in reason:
        return "Контроллер устройства не отвечает."
    if "unknown command" in reason or "unknown flag" in reason:
        return "Установленная версия z13ctl не предоставляет эти данные."
    return "z13ctl не смог прочитать параметр."


def _profile(raw):
    return PROFILES.get(raw, raw or MISSING) if raw not in ("unknown", "N/A") else MISSING


def _source(raw):
    return {"AC": "От сети", "battery": "От батареи"}.get(raw, MISSING)


def _fan_mode(raw):
    if raw is None:
        return MISSING
    return FAN_MODES.get(str(raw), "Неизвестный режим")


def _status(output):
    temperature = _integer(_match(r"^APU:\s*(-?\d+)°C", output))
    rpm = _integer(_match(r"^Fans:\s*(\d+) RPM", output))
    fan_mode = _match(r"^Fans:[^\n]*?mode: (\S+)", output)
    profile = _match(r"^Profile:\s*(\S+)", output)
    firmware = _match(r"^Profile:[^\n]*?\(platform: ([^)]+)\)", output)
    # A stock active profile is also the firmware profile when the two agree.
    if firmware is None and profile in FIRMWARE_PROFILES:
        firmware = profile
    source = _match(r"^Power:\s*(\S+)", output)
    charge = _integer(_match(r"^Battery:\s*(\d+)%", output))
    threshold = _integer(_match(r"^Battery:[^\n]*?limit: (\d+)%", output))
    values = {
        "temperature": _quantity(temperature, "°C"), "rpm": _quantity(rpm, "об/мин"),
        "fan_mode": _fan_mode(fan_mode), "profile": _profile(profile),
        "firmware_profile": _profile(firmware), "source": _source(source),
        "charge": _quantity(charge, "%"), "charge_limit": _quantity(threshold, "%"),
    }
    for index in range(1, 4):
        watts = _integer(_match(rf"(\d+)W \(PL{index}\)", output))
        values[f"pl{index}"] = _quantity(watts, "Вт")
    target = _match(r"^Power:[^\n]*?\(autoswitch: ([^)]+)\)", output)
    if source in ("AC", "battery"):
        values["auto_target"] = _profile(target) if target else "Не выбрана"
    else:
        values["auto_target"] = MISSING
    return values


def _request(command):
    if command not in READ_REQUESTS:
        raise ValueError("Unsupported monitoring request")
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR") or "/tmp")
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(1.5)
        connection.connect(str(runtime / "z13ctl" / "z13ctl.sock"))
        connection.sendall((json.dumps({"cmd": command}) + "\n").encode())
        with connection.makefile("rb") as response:
            payload = json.loads(response.readline(256_000))
    if not isinstance(payload, dict):
        raise ValueError("Invalid daemon response")
    if payload.get("ok") is not True:
        raise RuntimeError(str(payload.get("error", "")))
    return payload


def _daemon_state():
    payload = _request("get-state")
    state = payload.get("state")
    if not isinstance(state, dict):
        raise ValueError("Missing daemon state")
    return state


def _daemon_value(command):
    try:
        value = _request(command).get("value")
        return (value if isinstance(value, str) else ""), ""
    except (OSError, RuntimeError, ValueError) as error:
        return "", _reason(error)


def _charge():
    # The socket does not expose capacity. Use z13ctl's BAT*/capacity lookup
    # only when the daemon can read the EC.
    for path in sorted(Path("/sys/class/power_supply").glob("BAT*/capacity")):
        try:
            return _integer(path.read_text().strip())
        except OSError:
            continue
    return None


def _socket_summary(state):
    raw, error = _daemon_value("autoswitch-get")
    try:
        source = json.loads(raw)
    except ValueError:
        source = {}
    if not isinstance(source, dict):
        source = {}
    known = source.get("source_known") is True
    source_key = "ac" if source.get("on_ac") is True else "battery"
    enabled = source.get("enabled")
    target = source.get(source_key) if enabled else None
    platform, _ = _daemon_value("profile-get")
    curve = state.get("fan_curve")
    tdp = state.get("tdp")
    values = {
        "temperature": _quantity(_integer(state.get("temperature")), "°C"),
        "rpm": _quantity(_integer(state.get("fan_rpm")), "об/мин"),
        "fan_mode": _fan_mode(curve.get("mode") if isinstance(curve, dict) else None),
        "firmware_profile": _profile(platform),
        "profile": _profile(state.get("profile") or platform),
        "source": _source("AC" if source_key == "ac" else "battery") if known else MISSING,
        "charge": _quantity(_charge() if known else None, "%"),
        "charge_limit": _quantity(_integer(state.get("battery_limit")) if known else None, "%"),
        "auto_target": (_profile(target) if target else "Не выбрана") if known else MISSING,
        "auto": ("Включено" if enabled else "Выключено") if isinstance(enabled, bool) else error or MISSING,
    }
    if known:
        threshold, error = _daemon_value("batterylimit-get")
        if threshold:
            values["charge_limit"] = _quantity(_integer(threshold), "%")
        elif error:
            values["charge_limit"] = error
    if isinstance(enabled, bool):
        for key in ("ac", "battery"):
            values[f"auto_{key}"] = _profile(source[key]) if source.get(key) else "Оставить текущий"
    # get-state can fall back to saved TDP when the EC is unavailable.
    live = known and isinstance(state.get("tdp_limits"), dict) and isinstance(tdp, dict)
    for index, key in enumerate(TDP_FIELDS[:3], 1):
        values[f"pl{index}"] = _quantity(_integer(tdp.get(key)) if live else None, "Вт")
    return values


def _details(key):
    try:
        return _command(["z13ctl", *DETAIL_COMMANDS[key]], timeout=2).strip(), ""
    except RuntimeError as error:
        return "", _reason(error)


def _points(curve):
    points = curve.get("points", ()) if isinstance(curve, dict) else ()
    if not isinstance(points, list):
        return []
    valid = []
    for point in points:
        if isinstance(point, dict):
            temp, pwm = _integer(point.get("temp")), _integer(point.get("pwm"))
            if temp is not None and pwm is not None and 0 <= pwm <= 255:
                valid.append((temp, pwm))
    return valid


def _curve_rows(points):
    return [
        (f"{index}.  {temperature}\u00a0°C", f"{pwm}\u00a0/\u00a0255   ·   {pwm * 100 // 255}\u00a0%")
        for index, (temperature, pwm) in enumerate(points, 1)
    ]


def _watts_extra(raw, live_available):
    watts = _integer(raw)
    if watts is None and not live_available:
        return MISSING
    if not watts:
        return "Драйвер не предоставляет"
    return _quantity(watts, "Вт")


def _tdp_details(values, output, state):
    limits = state.get("tdp_limits") if state is not None else None
    tdp = state.get("tdp") if state is not None else None
    if isinstance(limits, dict):
        values["tdp_backend"] = limits.get("backend") or MISSING
        values["tdp_safe_max"] = _quantity(_integer(limits.get("safe_max")), "Вт")
        for key in ("pl1", "pl2", "pl3"):
            bounds = limits.get(key)
            if isinstance(bounds, dict):
                lo, hi = _integer(bounds.get("min")), _integer(bounds.get("max"))
                if lo is not None and hi is not None:
                    values[f"{key}_range"] = f"{lo}–{hi}\u00a0Вт"
    elif output:
        values["tdp_backend"] = _match(r"^\s*Interface:\s*(\S+)", output) or MISSING
        for index in range(1, 4):
            bounds = _match(rf"PL{index} (\d+–\d+)W", output)
            if bounds:
                values[f"pl{index}_range"] = f"{bounds}\u00a0Вт"
    if isinstance(tdp, dict) and isinstance(limits, dict):
        for key in TDP_FIELDS[3:]:
            values[key] = _watts_extra(tdp.get(key), True)
    elif output:
        for key, name in (("apu_sppt", "APU"), ("platform_sppt", "Platform")):
            values[key] = _watts_extra(_match(rf"^\s*{name} sPPT:\s*(\d+)", output), True)


def _autoswitch(values, output, error):
    enabled = _match(r"^Autoswitch:\s*(enabled|disabled)", output)
    values["auto"] = {"enabled": "Включено", "disabled": "Выключено"}.get(enabled, error or MISSING)
    if enabled is None:
        return
    for key, label in (("auto_ac", "AC"), ("auto_battery", "Battery")):
        target = _match(rf"^\s*{label}:\s*([^\n]+)", output)
        values[key] = "Оставить текущий" if target == "(unchanged)" else _profile(target)


def _undervolt(values, output, error):
    offset = _integer(_match(r"^\s*CPU:\s*(-?\d+)", output))
    if "stock (0)" in output:
        values.update(co_offset="0", co_state="Штатное значение")
    elif offset is not None:
        saved = "(saved)" in output
        values.update(co_offset=str(offset), co_state="Сохранено, не применяется" if saved else "Применяется")
        profile = _match(r"not active — (.+?) profile\)", output)
        if profile:
            values["co_profile"] = _profile(profile)
        elif not saved:
            values["co_profile"] = values["profile"]
    elif "daemon not running" in output:
        values["co_state"] = "Модуль обнаружен. Для чтения сохранённого смещения нужна служба z13ctl."
    else:
        values["co_state"] = error or MISSING


def _saved_profiles(state):
    profiles = state.get("custom_profiles") or {}
    if not isinstance(profiles, dict):
        return []
    rows = []
    for name, profile in sorted(profiles.items()):
        if not isinstance(profile, dict):
            continue
        parts = []
        tdp = profile.get("tdp")
        if isinstance(tdp, dict):
            limits = (
                f"{label} {_quantity(watts, 'Вт')}"
                for key, label in zip(TDP_FIELDS, ("PL1", "PL2", "PL3", "APU sPPT", "Platform sPPT"))
                if (watts := _integer(tdp.get(key)))
            )
            if limits := " · ".join(limits):
                parts.append(limits)
        if curve := _points(profile.get("fan_curve")):
            parts.append("Кривая PWM: " + " · ".join(f"{temp} °C / {pwm}" for temp, pwm in curve))
        offset = profile.get("undervolt")
        if isinstance(offset, dict) and (co := _integer(offset.get("cpu_co"))) is not None:
            parts.append(f"Curve Optimizer {co}")
        title = f"{name} · активен" if state.get("profile") == name else name
        rows.append((title, "\n".join(parts) or "Без настроек"))
    return rows


def _device_rows(output):
    rows = []
    confirmed = set()
    for path, zone, status in re.findall(r"^(/dev/hidraw\d+)\s+(\S+)\s+([^\n]+)$", output, re.MULTILINE):
        if "[Aura/0x5d confirmed]" in status:
            caption = "Aura 0x5D доступен"
            confirmed.add(zone)
        elif "[no Aura report]" in status:
            caption = "Интерфейс без Aura 0x5D"
        elif "permission denied" in status.lower():
            caption = "Интерфейс недоступен для текущего пользователя"
        else:
            caption = "Интерфейс недоступен"
        rows.append((f"{ZONES.get(zone, zone)} · {path}", caption))
    return rows, confirmed


def _lighting(state, zone, confirmed):
    if state is None:
        return "Для чтения настроек нужна служба z13ctl."
    devices = state.get("devices")
    effect = devices.get(zone, state.get("lighting")) if isinstance(devices, dict) else state.get("lighting")
    if not isinstance(effect, dict):
        return MISSING
    if not confirmed:
        return "Зона Aura недоступна."
    if effect.get("enabled") is False:
        return "Выключена"
    mode = effect.get("mode")
    brightness = _integer(effect.get("brightness"))
    level = {0: "выкл.", 1: "низкая", 2: "средняя", 3: "высокая"}.get(brightness)
    parts = [LIGHT_MODES.get(mode, "неизвестный эффект")]
    if level:
        parts.append(f"яркость {level}")
    speed = LIGHT_SPEEDS.get(effect.get("speed"))
    if speed:
        parts.append(speed)
    for color in ("color", "color2"):
        value = effect.get(color)
        if isinstance(value, str) and re.fullmatch(r"[A-Fa-f0-9]{6}", value):
            parts.append("#" + value.upper())
    return " · ".join(parts)


def read_monitor(*, full):
    """Poll the summary frequently and the full set of details less often."""
    try:
        state = _daemon_state()
    except (FileNotFoundError, ConnectionRefusedError):
        state = None
    except TimeoutError:
        return Reading(values={"status_error": "Служба z13ctl не ответила вовремя."}, failed=True)
    except (OSError, RuntimeError, ValueError) as error:
        return Reading(values={"status_error": _reason(error)}, failed=True)
    if state is None:
        try:
            values = _status(_command(["z13ctl", "status"], timeout=2))
        except RuntimeError as error:
            return Reading(values={"status_error": _reason(error)}, failed=True)
    else:
        values = _socket_summary(state)
    reading = Reading(values=values)
    if not full:
        if state is None and values["charge_limit"] == MISSING:
            values.pop("charge_limit")
        return reading

    values["daemon"] = "Отвечает" if state is not None else "Нет ответа от службы"
    version, _ = _details("version")
    values["version"] = _match(r"z13ctl version (\S+)", version) or MISSING

    if state is not None:
        curve = state.get("fan_curve")
        points = _points(curve)
        if values["source"] != MISSING:
            _tdp_details(values, "", state)
        reading.lists["profiles"] = _saved_profiles(state)
        values["saved_profiles"] = "Сохранённых профилей нет."
    else:
        curve, _ = _details("fancurve")
        points = [(int(t), int(p)) for t, p in re.findall(r"^\s*(-?\d+)°C:\s*(\d+)/255", curve, re.MULTILINE)]
        tdp, _ = _details("tdp")
        _tdp_details(values, tdp, None)
        values["saved_profiles"] = "Для чтения профилей нужна служба z13ctl."
        _autoswitch(values, *_details("autoswitch"))
    reading.lists["curve"] = _curve_rows(points)
    _undervolt(values, *_details("undervolt"))
    for name, request in (("boot_sound", "bootsound-get"), ("panel_overdrive", "paneloverdrive-get")):
        raw, error = _daemon_value(request) if state is not None else _details(name)
        values[name] = {"0": "Выключено", "1": "Включено"}.get(raw, error or MISSING)
    if state is None and values["charge_limit"] == MISSING:
        raw, error = _details("battery")
        values["charge_limit"] = _quantity(_integer(raw), "%") if raw else error or MISSING
    raw, error = _details("devices")
    devices, confirmed = _device_rows(raw)
    values["device_list"] = error or "Устройства Aura не обнаружены."
    reading.lists["devices"] = devices
    for zone in ZONES:
        values[zone] = _lighting(state, zone, zone in confirmed)
    return reading
