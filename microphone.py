"""Nonblocking Studio client and the settings shared with its PipeWire worker."""
from collections import deque
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import unicodedata

HERE = Path(__file__).resolve().parent
SOURCE = "z13_ai_mic"
PRESETS = {
    # strength, gain dB, voice threshold, automatic level, echo cancellation
    "home": (65, 0, 15, False, False),
    "office": (84, 0, 32, True, True),
    "street": (95, 2, 45, True, False),
    "cafe": (100, 1, 53, True, True),
}
TUNING = ("strength", "gain", "threshold", "agc", "echo")
PROFILE_KEYS = (*TUNING, "algorithm", "compute")
BUILTIN_NAMES = {"дом", "офис", "улица", "кафе"}
DEFAULTS = dict(enabled=False, source="", algorithm="rnnoise", compute="auto",
                autostart=False, preset="home", **dict(zip(TUNING, PRESETS["home"])))
CHOICES = {"algorithm": ("rnnoise", "deepfilter"), "compute": ("auto", "cpu", "npu"),
           "preset": (*PRESETS, "custom")}
LIMITS = {"strength": (0, 100), "gain": (-12, 18), "threshold": (0, 100)}
CONFIG = Path(os.getenv("XDG_CONFIG_HOME") or Path.home()/".config")
SETTINGS = CONFIG/"z13-studio"/"microphone.json"
START = CONFIG/"autostart"/"io.github.z13studio.Microphone.desktop"
RUNTIME = Path(os.getenv("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")/"z13-studio"
SOCKET = RUNTIME/"mic.sock"


def profile_names(settings):
    return {key: item["name"] for key, item in settings.get("saved_presets", {}).items()}


def preset_name(raw):
    if not isinstance(raw, str):
        raise ValueError("Введите название пресета")
    name = unicodedata.normalize("NFC", raw.strip())
    if not 1 <= len(name) <= 48 or not name.isprintable():
        raise ValueError("Введите название от 1 до 48 символов без переносов строк")
    return name


def add_preset(settings, raw):
    name = preset_name(raw)
    names = profile_names(settings)
    if name.casefold() in BUILTIN_NAMES | {v.casefold() for v in names.values()}:
        raise ValueError("Такое название уже есть. Выберите другое имя пресета.")
    if len(names) >= 128:
        raise ValueError("Достигнут предел в 128 пресетов")
    uid = "user-" + uuid.uuid4().hex
    entry = dict(name=name, **{k: settings[k] for k in PROFILE_KEYS})
    saved = {**settings.get("saved_presets", {}), uid: entry}
    return dict(settings, saved_presets=saved, preset=uid)


def calibration_status(stage="idle", message="", progress=0., recommendation=None):
    return dict(stage=stage, message=message, progress=progress, recommendation=recommendation or {})


def adjusted(old, patch):
    result = old.copy()
    saved = old.get("saved_presets", {})
    for k, v in patch.items():
        if k == "preset" and isinstance(v,str) and v in saved:
            result[k] = v
            continue
        if k not in DEFAULTS or type(v) is not type(DEFAULTS[k]):
            continue
        if k in CHOICES and v not in CHOICES[k]:
            continue
        if k in LIMITS:
            v = min(LIMITS[k][1], max(LIMITS[k][0], v))
        if k == "source" and (len(v) > 512 or v == SOURCE or v.endswith(".monitor") or "\0" in v):
            continue
        result[k] = v
    if "preset" in patch and result["preset"] in PRESETS:
        result.update(zip(TUNING, PRESETS[result["preset"]]))
    elif "preset" in patch and result["preset"] in saved:
        entry = saved[result["preset"]]
        result.update({k:entry[k] for k in PROFILE_KEYS})
    elif set(TUNING).intersection(patch) or (old["preset"] in saved and {"compute","algorithm"}.intersection(patch)):
        result["preset"] = "custom"
    return result


def load():
    try:
        data = json.loads(SETTINGS.read_text())
        if isinstance(data, dict):
            saved = {}
            rows = data.get("saved_presets")
            if isinstance(rows, dict):
                for key, entry in rows.items():
                    if not key.startswith("user-") or len(key) != 37 or not isinstance(entry, dict):
                        continue
                    try:
                        name = preset_name(entry.get("name"))
                    except ValueError:
                        continue
                    values = adjusted(DEFAULTS, {k:entry.get(k) for k in PROFILE_KEYS})
                    if all(type(entry.get(k)) is type(values[k]) and entry[k] == values[k] for k in PROFILE_KEYS):
                        saved[key] = dict(name=name, **{k:values[k] for k in PROFILE_KEYS})
            base = dict(DEFAULTS, saved_presets=saved) if saved else DEFAULTS
            if data.get("preset") not in (*PRESETS, *saved, "custom"):
                data["preset"] = "custom"
            return adjusted(base, data)
    except (OSError, ValueError):
        pass
    return DEFAULTS.copy()


def atomic(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as f:
        f.write(content)
    Path(f.name).replace(path)


def save(settings, *, update_login=True):
    atomic(SETTINGS, json.dumps(settings, indent=2, ensure_ascii=False)+"\n")
    if not update_login:
        return
    if settings["autostart"]:
        target = str(HERE/"mic_service.py").replace("\\", "\\\\").replace('"', '\\"').replace('%','%%').replace('$','\\$').replace('`','\\`')
        atomic(START, '[Desktop Entry]\nType=Application\nName=Z13 AI Microphone\n'
                     f'Exec=/usr/bin/python3 "{target}" --login\nTerminal=false\n')
    elif START.exists():
        START.unlink()


def initial(settings):
    return dict(**settings, user_presets=profile_names(settings), physical_volume=None,
                physical_source="", physical_id=None, overload=False, calibration=calibration_status(), default=False, listen=False, listen_available=False, listen_reason="Нет микрофона",
                before=0., after=0., state="offline", error="", actual="Обход", sources={},
                npu=False, npu_reason="Ускоритель для этой модели недоступен", deepfilter=False)


def request(data):
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as peer:
        peer.settimeout(2)
        peer.connect(str(SOCKET))
        peer.sendall(json.dumps(data).encode())
        return json.loads(peer.recv(131072))


def start_service():
    """Give calls a separate lifetime from the UI's systemd control group."""
    RUNTIME.mkdir(mode=0o700, parents=True, exist_ok=True)
    command = [sys.executable, str(HERE/"mic_service.py")]
    if (RUNTIME.parent/"systemd/private").is_socket() and Path("/usr/bin/systemd-run").exists():
        # Transient unit only. No enablement, login policy stays with the XDG switch.
        result = subprocess.run(["/usr/bin/systemd-run", "--user", "--collect", "--quiet",
            "--unit=z13-studio-microphone", "--service-type=exec", "--description=Z13 AI Microphone",
            "--property=Restart=on-failure", "--property=RestartSec=2s",
            "--property=UMask=0077", "--property=StandardError=append:"+str(RUNTIME/"mic.log"),
            *command], capture_output=True, timeout=4)
        if result.returncode == 0 or SOCKET.exists():
            return None
    with (RUNTIME/"mic.log").open("w") as log:
        child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log,
                                 stderr=log, start_new_session=True)
    threading.Thread(target=child.wait, daemon=True).start()
    return child


class Microphone:
    def __init__(self, dry_run=False):
        self.dry_run = dry_run
        self.data = initial(DEFAULTS if dry_run else load())
        self.lock = threading.Lock()
        self.pending = {}
        self.commands = deque()
        self.wake = threading.Event()
        self.active = self.done = False
        self.last = self.launch = 0.
        if dry_run:
            self.data.update(sources={"demo": "Встроенный микрофон"}, state="idle",
                             deepfilter=True, listen_reason="Предпросмотр без записи",
                             physical_source="demo", physical_volume=48)
        else:
            self.thread = threading.Thread(target=self.worker, daemon=True, name="mic-settings")
            self.thread.start()
            if self.data["autostart"] or SOCKET.exists():
                self.refresh()

    def snapshot(self):
        with self.lock:
            if self.active and not self.dry_run and time.monotonic() - self.last > .09:
                self.wake.set()
            return self.data.copy()

    def toggle(self):
        self.update(enabled=not self.snapshot()["enabled"])

    def update(self, **patch):
        with self.lock:
            if not self.active and patch == {"listen": False}:
                return
            self.active = True
            self.data = adjusted(self.data, patch)
            if self.dry_run:
                if "save_preset" in patch:
                    try:
                        self.data = add_preset(self.data, patch["save_preset"])
                        self.data.update(user_presets=profile_names(self.data),error="")
                    except ValueError as exc:
                        self.data["error"] = str(exc)
                if "physical_volume" in patch and patch.get("physical_source") == "demo":
                    self.data["physical_volume"] = max(0, min(100, patch["physical_volume"]))
                if "calibrate" in patch:
                    self.data["calibration"] = (calibration_status() if patch["calibrate"]=="cancel" else
                        calibration_status("error","Калибровка недоступна в режиме симуляции"))
                self.data.update({k:v for k,v in patch.items() if k=="default"})
                self.data["actual"] = ("RNNoise" if self.data["algorithm"]=="rnnoise" else "DeepFilterNet 3") + " · CPU" if self.data["enabled"] else "Обход"
                return
            if set(DEFAULTS).intersection(patch):
                changes = self.pending.setdefault("settings", {})
                changes.update({k:self.data[k] for k in patch if k in DEFAULTS})
                if "preset" in patch:
                    keys = PROFILE_KEYS if self.data["preset"].startswith("user-") else TUNING
                    changes.update({k:self.data[k] for k in keys})
                elif set(PROFILE_KEYS).intersection(patch) and self.data["preset"]=="custom":
                    changes["preset"] = "custom"
            if patch.get("calibrate") == "start":
                self.data["calibration"] = calibration_status("silence","Подготовка входа. Сохраняйте тишину…")
            elif patch.get("calibrate") == "preview":
                self.data["calibration"] = dict(self.data["calibration"], stage="playing", message="Подготовка звука…")
            if "physical_volume" in patch and patch.get("physical_source")==self.data["physical_source"]:
                self.data["physical_volume"] = patch["physical_volume"]
            self.pending.update({k:v for k,v in patch.items() if k in (
                "listen", "default", "refresh", "save_preset", "physical_volume", "physical_source", "physical_id", "calibrate")})
            # Preserve the order of explicit actions relative to later slider changes.
            if "save_preset" in patch or "calibrate" in patch:
                self.commands.append(self.pending)
                self.pending = {}
            self.wake.set()

    def refresh(self):
        self.update(refresh=True)

    def worker(self):
        while self.wake.wait():
            with self.lock:
                self.wake.clear()
                if self.commands:
                    msg = self.commands.popleft()
                    if self.commands or self.pending:
                        self.wake.set()
                else:
                    msg, self.pending = self.pending, {}
                if self.done:
                    if not msg or (msg == {"listen":False, "calibrate":"cancel"} and not SOCKET.exists()
                                   and not self.commands and not self.pending):
                        return
                    if msg.get("calibrate") in ("start", "preview"):
                        msg["calibrate"] = "cancel"
            try:
                try:
                    result = request(msg)
                except (FileNotFoundError, ConnectionRefusedError):
                    if time.monotonic() - self.launch < 3:
                        raise
                    self.launch = time.monotonic()
                    with self.lock:
                        self.data["state"] = "starting"
                    child = start_service()
                    for _ in range(50):
                        time.sleep(.05)
                        try:
                            result = request(msg)
                            break
                        except (FileNotFoundError, ConnectionRefusedError):
                            if child and child.poll() is not None:
                                raise RuntimeError(f"Микрофон не запустился. Журнал {RUNTIME/'mic.log'}")
                    else:
                        raise RuntimeError("Нет ответа службы микрофона")
                with self.lock:
                    if not self.pending and not self.commands:
                        self.data = result
            except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as e:
                with self.lock:
                    self.data.update(state="error", error=str(e), listen=False, calibration=calibration_status())
            self.last = time.monotonic()
            if self.done and not self.pending and not self.commands:
                return

    def close(self):
        if not self.dry_run:
            if self.active:
                self.update(listen=False, calibrate="cancel")
            self.done = True
            self.wake.set()
            # IPC and service startup already have timeouts. Drain cancellation
            # before leaving the long-lived microphone service on its own.
            self.thread.join()
