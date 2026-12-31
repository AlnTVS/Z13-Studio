"""Power controls through the z13ctl 1.4.4 user daemon's Unix socket."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import socket
from threading import RLock
from time import sleep


STOCK = {"quiet": "Тихий", "balanced": "Сбалансированный", "performance": "Производительный"}
TDP_KEYS = ("pl1_spl", "pl2_sppt", "fppt")
FAN_AUTO = 2
FAN_CUSTOM = 1
TDP = tuple[int, int, int]
Curve = tuple[tuple[int, int], ...]
HIGH_TDP_CURVE = ((30, 127), (40, 127), (50, 140), (60, 165), (65, 190), (70, 215), (75, 235), (80, 255))


class PowerError(RuntimeError):
    pass


@dataclass(frozen=True)
class Limits:
    ranges: tuple[tuple[int, int], ...]
    safe_max: int


@dataclass(frozen=True)
class SavedProfile:
    tdp: TDP | None
    curve: Curve | None
    undervolt: bool

    @property
    def empty(self):
        return self.tdp is None and self.curve is None and not self.undervolt


@dataclass(frozen=True)
class Autoswitch:
    enabled: bool = False
    ac: str = ""
    battery: str = ""


@dataclass(frozen=True)
class PowerState:
    active: str
    profiles: dict[str, SavedProfile]
    tdp: TDP | None
    limits: Limits | None
    curve: Curve | None
    fan_mode: int | None
    temperature: int | None
    rpm: int | None
    on_ac: bool | None
    autoswitch: Autoswitch


def _tdp(data):
    if isinstance(data, dict):
        items = tuple(data.get(key) for key in TDP_KEYS)
        if all(type(item) is int and item > 0 for item in items):
            return items
    return None


def _curve(data):
    if not isinstance(data, dict) or not isinstance(data.get("points"), list):
        return None
    points = []
    for point in data["points"]:
        if not isinstance(point, dict):
            return None
        temp, pwm = point.get("temp"), point.get("pwm")
        if type(temp) is not int or type(pwm) is not int or not (0 <= temp <= 120 and 0 <= pwm <= 255):
            return None
        points.append((temp, pwm))
    return tuple(points) if len(points) == 8 else None


def _limits(data):
    if not isinstance(data, dict) or type(data.get("safe_max")) is not int:
        return None
    ranges = []
    for key in ("pl1", "pl2", "pl3"):
        pair = data.get(key)
        if not isinstance(pair, dict):
            return None
        low, high = pair.get("min"), pair.get("max")
        if type(low) is not int or type(high) is not int or not (0 < low <= high):
            return None
        ranges.append((low, high))
    return Limits(tuple(ranges), data["safe_max"])


def decode_state(data, autoswitch):
    saved = {}
    for name, profile in (data.get("custom_profiles") or {}).items():
        if name not in STOCK and isinstance(profile, dict):
            saved[name] = SavedProfile(_tdp(profile.get("tdp")), _curve(profile.get("fan_curve")),
                                       isinstance(profile.get("undervolt"), dict))
    fan = data.get("fan_curve") or {}
    return PowerState(
        data.get("profile") or "", saved, _tdp(data.get("tdp")), _limits(data.get("tdp_limits")),
        _curve(fan), fan.get("mode"), data.get("temperature"), data.get("fan_rpm"),
        autoswitch.get("on_ac") if autoswitch.get("source_known") else None,
        Autoswitch(autoswitch.get("enabled", False), autoswitch.get("ac", ""), autoswitch.get("battery", "")),
    )


def profile_name(name):
    name = name.strip()
    if not re.fullmatch(r"[a-z0-9_-]{1,32}", name):
        raise PowerError("Имя должно содержать от 1 до 32 строчных латинских букв, цифр, дефисов или подчёркиваний.")
    if name in STOCK or name == "custom":
        raise PowerError("Это имя зарезервировано z13ctl.")
    return name


def floor_pwm(temp):
    if temp <= HIGH_TDP_CURVE[0][0]:
        return HIGH_TDP_CURVE[0][1]
    for (lo, lo_pwm), (hi, hi_pwm) in zip(HIGH_TDP_CURVE, HIGH_TDP_CURVE[1:]):
        if temp <= hi:
            return lo_pwm + (hi_pwm - lo_pwm) * (temp - lo) // (hi - lo)
    return HIGH_TDP_CURVE[-1][1]


def validate_tdp(values, limits, force=False):
    if limits is None:
        raise PowerError("Диапазоны мощности сейчас недоступны.")
    if len(values) != 3:
        raise PowerError("Укажите три лимита мощности.")
    for index, (value, (low, high)) in enumerate(zip(values, limits.ranges), 1):
        if type(value) is not int or not low <= value <= high:
            raise PowerError(f"PL{index} допускает от {low} до {high} Вт.")
    if values[0] > limits.safe_max and not force:
        raise PowerError(f"Чтобы превысить {limits.safe_max} Вт для PL1, включите повышенный лимит.")


def validate_curve(points, pl1=None, safe_max=75):
    if len(points) != 8:
        raise PowerError("Кривая должна содержать восемь точек.")
    for index, (temp, pwm) in enumerate(points):
        if type(temp) is not int or type(pwm) is not int or not (0 <= temp <= 120 and 0 <= pwm <= 255):
            raise PowerError("Температура должна быть от 0 до 120 °C, а PWM — от 0 до 255.")
        if index:
            last_temp, last_pwm = points[index - 1]
            if temp <= last_temp:
                raise PowerError(f"Температура в точке {index + 1} должна быть выше предыдущей.")
            if pwm < last_pwm:
                raise PowerError(f"PWM в точке {index + 1} не может быть ниже предыдущей.")
        if pl1 is not None and pl1 > safe_max and pwm < floor_pwm(temp):
            raise PowerError(f"При PL1 выше {safe_max} Вт задайте не менее {floor_pwm(temp)} PWM в точке {index + 1} ({temp} °C).")


class _DesktopProfiles:
    """The desktop power profile is separate from z13ctl's named presets."""

    SERVICES = (
        ("org.freedesktop.UPower.PowerProfiles", "/org/freedesktop/UPower/PowerProfiles"),
        ("net.hadess.PowerProfiles", "/net/hadess/PowerProfiles"),
    )
    PROPERTIES = "org.freedesktop.DBus.Properties"

    def __init__(self, gio, glib, connection, owner, interface, path):
        self.gio, self.glib = gio, glib
        self.connection = connection
        self.owner, self.interface, self.path = owner, interface, path

    @classmethod
    def find(cls):
        try:
            from gi.repository import Gio, GLib
        except ImportError:
            return None, {}
        try:
            connection = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        except GLib.Error:
            return None, {}
        for service, path in cls.SERVICES:
            try:
                # Address the same provider throughout one transition, even if its name moves.
                owner, = connection.call_sync(
                    "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                    "GetNameOwner", GLib.Variant("(s)", (service,)), GLib.VariantType.new("(s)"),
                    Gio.DBusCallFlags.NO_AUTO_START, 1000, None,
                ).unpack()
            except GLib.Error as error:
                if Gio.DBusError.get_remote_error(error) == "org.freedesktop.DBus.Error.NameHasNoOwner":
                    continue
                raise PowerError("Не удалось определить системную службу профилей питания.") from error
            provider = cls(Gio, GLib, connection, owner, service, path)
            properties = provider.properties()
            if properties:
                return provider, properties
        return None, {}

    def _call(self, method, parameters, result):
        return self.connection.call_sync(
            self.owner, self.path, self.PROPERTIES, method, parameters, self.glib.VariantType.new(result),
            self.gio.DBusCallFlags.NO_AUTO_START, 2500, None,
        )

    def properties(self):
        try:
            result, = self._call("GetAll", self.glib.Variant("(s)", (self.interface,)), "(a{sv})").unpack()
        except self.glib.Error as error:
            raise PowerError("Системная служба не ответила на запрос профиля питания.") from error
        if result and not isinstance(result.get("ActiveProfile"), str):
            raise PowerError("Системная служба не сообщила активный профиль питания.")
        return result

    def set_balanced(self):
        try:
            self._call("Set", self.glib.Variant("(ssv)", (self.interface, "ActiveProfile",
                                                         self.glib.Variant("s", "balanced"))), "()")
        except self.glib.Error as error:
            raise PowerError("Системная служба не подтвердила выход из энергосбережения.") from error


class PowerBackend:
    def __init__(self, *, dry_run=False, socket_path=None):
        self.dry_run = dry_run
        runtime = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
        self.socket_path = Path(socket_path or Path(runtime) / "z13ctl" / "z13ctl.sock")
        self._simulation = _Simulation() if dry_run else None
        self._profile_lock = RLock()

    def _request(self, command, **fields):
        if self._simulation is not None:
            return self._simulation.request(command, **fields)
        request = json.dumps({"cmd": command, **fields}).encode() + b"\n"
        try:
            with socket.socket(socket.AF_UNIX) as connection:
                connection.settimeout(1)
                connection.connect(os.fspath(self.socket_path))
                connection.settimeout(10)
                connection.sendall(request)
                with connection.makefile("rb") as stream:
                    response = json.loads(stream.readline(1024 * 1024))
        except (FileNotFoundError, ConnectionRefusedError) as error:
            raise PowerError("Демон z13ctl недоступен. Запустите пользовательскую службу z13ctl и обновите раздел.") from error
        except PermissionError as error:
            raise PowerError("Нет доступа к сокету z13ctl. Запустите демон от своего пользователя.") from error
        except TimeoutError as error:
            raise PowerError("Демон z13ctl не ответил вовремя. Обновите состояние перед повторной попыткой.") from error
        except (OSError, ValueError) as error:
            raise PowerError(f"Не удалось получить ответ от z13ctl. {error}") from error
        if not isinstance(response, dict) or response.get("ok") is not True:
            details = response.get("error") if isinstance(response, dict) else None
            details = str(details or "Неизвестный ответ демона.")
            if "permission denied" in details.lower() or "operation not permitted" in details.lower():
                raise PowerError("Нет доступа к настройкам устройства. Администратор может настроить права командой sudo z13ctl setup.\n" + details)
            if "embedded controller has not answered" in details.lower():
                raise PowerError("Контроллер устройства не отвечает после сна. Дождитесь восстановления связи и обновите состояние.")
            if "unknown command" in details.lower():
                raise PowerError("Демон z13ctl не поддерживает эту команду. Требуется z13ctl 1.4.4 или новее.\n" + details)
            raise PowerError("z13ctl отклонил операцию.\n" + details)
        return response

    def read(self):
        data = self._request("get-state").get("state")
        autoswitch = self._request("autoswitch-get").get("value", "{}")
        try:
            return decode_state(data, json.loads(autoswitch))
        except (AttributeError, TypeError, ValueError) as error:
            raise PowerError("Демон z13ctl вернул данные в неизвестном формате.") from error

    def activate(self, name):
        with self._profile_lock:
            if self.dry_run or name in STOCK:
                self._request("profile", set=name)
                return

            before = self._request("get-state").get("state") or {}
            profiles = before.get("custom_profiles")
            profile = profiles.get(name) if isinstance(profiles, dict) else None
            if not isinstance(profile, dict) or not any(profile.get(key) is not None
                                                       for key in ("tdp", "fan_curve", "undervolt")):
                raise PowerError("Пользовательский профиль отсутствует или пока не содержит настроек.")

            desktop, properties = _DesktopProfiles.find()
            leaving_eco = properties.get("ActiveProfile") == "power-saver"
            if leaving_eco:
                leaving_eco = self._leave_eco(desktop, before)

            try:
                self._request("profile", set=name)
                if leaving_eco:
                    self._verify_after_eco(desktop, name, profile)
            except PowerError as error:
                if leaving_eco:
                    raise PowerError(
                        f"Системный режим переключился. Применение профиля «{name}» не подтверждено.\n{error}"
                    ) from error
                raise

    def _leave_eco(self, desktop, before):
        properties = desktop.properties()
        if properties.get("ActiveProfile") in ("balanced", "performance"):
            return False
        if properties.get("ActiveProfile") != "power-saver":
            raise PowerError("Системная служба не подтвердила текущий профиль питания.")
        if properties.get("ActiveProfileHolds"):
            raise PowerError("Другое приложение удерживает системное энергосбережение.")
        balanced = next((profile for profile in properties.get("Profiles", ())
                         if profile.get("Profile") == "balanced"), None)
        if balanced is None:
            raise PowerError("Системная служба не предоставляет сбалансированный профиль.")

        platform_profile = (balanced.get("PlatformDriver") or balanced.get("Driver")) == "platform_profile"
        if platform_profile and not _limits(before.get("tdp_limits")):
            raise PowerError("z13ctl пока не подтверждает доступ к контроллеру. Повторите переключение после обновления.")

        desktop.set_balanced()
        # A provider may expose ActiveProfile before the platform driver's write is visible.
        for attempt in range(6):
            active = desktop.properties().get("ActiveProfile")
            if active == "balanced" and (not platform_profile or
                                         self._request("profile-get").get("value") == "balanced"):
                return True
            if active not in ("balanced", "power-saver"):
                break
            if attempt < 5:
                sleep(0.10)
        raise PowerError("Сбалансированный системный режим не подтверждён. Настройки z13ctl не применены.")

    def _verify_after_eco(self, desktop, name, profile):
        state = self._request("get-state").get("state") or {}
        if state.get("profile") != name:
            raise PowerError("z13ctl не подтвердил активный профиль.")
        if desktop.properties().get("ActiveProfile") != "balanced":
            raise PowerError("Системный профиль изменился во время переключения.")

        tdp = _tdp(profile.get("tdp"))
        curve = _curve(profile.get("fan_curve"))
        if tdp:
            live = self._request("tdp-get").get("value", "")
            try:
                actual_tdp = _tdp(json.loads(live))
            except (TypeError, ValueError):
                actual_tdp = None
            if actual_tdp != tdp:
                raise PowerError("Текущие лимиты мощности отличаются от сохранённых.")
        limits = _limits(state.get("tdp_limits"))
        if tdp and limits and tdp[0] > limits.safe_max:
            curve = tuple((temp, max(pwm, floor_pwm(temp))) for temp, pwm in (curve or HIGH_TDP_CURVE))
        fan = state.get("fan_curve") or {}
        if curve and (fan.get("mode") != FAN_CUSTOM or _curve(fan) != curve):
            raise PowerError("Контроллер не подтвердил сохранённую кривую вентиляторов.")

    def create(self, name, *, copy=False):
        name = profile_name(name)
        with self._profile_lock:
            self._request("profile-save" if copy else "profile-create", set=name)

    def delete(self, name):
        with self._profile_lock:
            self._request("profile-delete", set=name)

    def _edit_profile(self, command, name, **fields):
        with self._profile_lock:
            if name:
                # Older daemons silently ignore the profile field and can write to
                # the running hardware. This read-only probe is also used by z13ctl.
                self._request("profile-list")
            self._request(command, profile=name, **fields)

    def set_tdp(self, name, values, limits, force):
        validate_tdp(values, limits, force)
        pl1, pl2, pl3 = map(str, values)
        self._edit_profile("tdp", name, set=pl1, pl2=pl2, pl3=pl3, force=force)

    def reset_tdp(self, name):
        self._edit_profile("tdp-reset", name)

    def set_curve(self, name, points, pl1, safe_max):
        validate_curve(points, pl1, safe_max)
        self._edit_profile("fancurve", name, set=",".join(f"{temp}:{pwm}" for temp, pwm in points))

    def reset_curve(self, name):
        self._edit_profile("fancurve-reset", name)

    def set_autoswitch(self, state):
        with self._profile_lock:
            self._request("autoswitch", enabled=state.enabled, ac=state.ac, battery=state.battery)


class _Simulation:
    """An in-memory daemon stand-in. It never uses the socket or the CLI."""

    STOCK_TDP = {"quiet": (40, 55, 55), "balanced": (52, 71, 70), "performance": (70, 86, 86)}
    STOCK_CURVE = ((48, 2), (53, 22), (57, 30), (60, 43), (63, 56), (65, 68), (70, 89), (76, 102))

    def __init__(self):
        self.active = "balanced"
        self.firmware = "balanced"
        self.profiles = {"custom": {"name": "custom", "tdp": self.pack_tdp((70, 86, 86))}}
        self.autoswitch = {"enabled": False, "source_known": True, "on_ac": True}

    @staticmethod
    def pack_tdp(values):
        return dict(zip(TDP_KEYS, values))

    @staticmethod
    def pack_curve(points, mode):
        return {"mode": mode, "points": [{"temp": temp, "pwm": pwm} for temp, pwm in points]}

    def _state(self):
        profile = self.profiles.get(self.active, {})
        tdp = profile.get("tdp", self.pack_tdp(self.STOCK_TDP[self.firmware]))
        fan_curve = profile.get("fan_curve")
        if tdp["pl1_spl"] > 75:
            points = _curve(fan_curve) or HIGH_TDP_CURVE
            fan_curve = self.pack_curve(tuple((temp, max(pwm, floor_pwm(temp))) for temp, pwm in points), FAN_CUSTOM)
        if fan_curve is None:
            fan_curve = self.pack_curve(self.STOCK_CURVE, FAN_AUTO)
        return {"profile": self.active, "custom_profiles": deepcopy(self.profiles), "tdp": tdp, "fan_curve": fan_curve,
                "tdp_limits": {"pl1": {"min": 28, "max": 80}, "pl2": {"min": 32, "max": 92},
                               "pl3": {"min": 45, "max": 93}, "safe_max": 75},
                "temperature": 52, "fan_rpm": 2700}

    def request(self, command, **fields):
        name = fields.get("set")
        if command == "get-state":
            return {"state": self._state()}
        if command == "profile-list":
            return {"value": json.dumps(list(self.profiles.values()))}
        if command == "autoswitch-get":
            return {"value": json.dumps(self.autoswitch)}
        if command == "autoswitch":
            self.autoswitch.update(fields)
        elif command == "profile":
            if name in STOCK:
                self.firmware = name
            elif not any(key in self.profiles.get(name, {}) for key in ("tdp", "fan_curve", "undervolt")):
                raise PowerError("Сначала добавьте в профиль лимиты мощности или кривую вентиляторов.")
            self.active = name
        elif command in ("profile-create", "profile-save"):
            if name in self.profiles:
                raise PowerError("Профиль с таким именем уже существует.")
            values = deepcopy(self.profiles.get(self.active, {})) if command == "profile-save" else {}
            self.profiles[name] = {**values, "name": name}
        elif command == "profile-delete":
            if name in (self.active, self.autoswitch.get("ac"), self.autoswitch.get("battery")):
                raise PowerError("Профиль используется. Сначала выберите другой профиль.")
            del self.profiles[name]
        else:
            self._edit(command, fields)
        return {}

    def _edit(self, command, fields):
        target = fields["profile"]
        if not target and command == "fancurve-reset" and self.active in STOCK:
            return
        if target != "custom" and target not in self.profiles:
            raise PowerError("Профиль не найден.")
        current = deepcopy(self.profiles.get(target, {"name": target}))
        live = target == self.active
        tdp = _tdp(current.get("tdp"))
        curve = _curve(current.get("fan_curve"))
        if command == "tdp":
            values = tuple(int(fields[key]) for key in ("set", "pl2", "pl3"))
            if not live and curve:
                validate_curve(curve, values[0])
            current["tdp"] = self.pack_tdp(values)
        elif command == "tdp-reset":
            current.pop("tdp", None)
            if live:
                current.pop("fan_curve", None)
                self.active = self.firmware = "balanced"
        elif command == "fancurve":
            points = tuple(tuple(map(int, point.split(":"))) for point in fields["set"].split(","))
            validate_curve(points, tdp[0] if tdp else None)
            current["fan_curve"] = self.pack_curve(points, FAN_CUSTOM)
        elif command == "fancurve-reset":
            if tdp and tdp[0] > 75:
                raise PowerError("Сначала снизьте PL1 до 75 Вт или сбросьте TDP.")
            current.pop("fan_curve", None)
        else:
            raise PowerError("Команда недоступна в режиме симуляции.")
        self.profiles[target] = current
