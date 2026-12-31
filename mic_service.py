"""Private service. Capture only for a virtual-node client or explicit calibration."""
import ctypes as C
import fcntl
import json
import os
import select
import signal
import socket
import subprocess as sp
import sys
import threading
import time
import traceback

os.environ["OPENBLAS_NUM_THREADS"] = "1"
import numpy as np
from mic_dsp import deepfilter_available
from mic_runtime import Processor
from mic_session import Calibration, Input, AUDIO_ARGS, INPUT_CHANGED, play
from concurrent.futures import ThreadPoolExecutor
from microphone import (HERE, SOURCE, SOCKET, RUNTIME, SETTINGS, adjusted,
                        initial, load, save, atomic, add_preset, profile_names, request)

def pulse(*args):
    p = sp.run(["pactl", *args], text=True, capture_output=True, timeout=1.5)
    if p.returncode:
        raise RuntimeError(p.stderr.strip()[:200] or "Сервер PipeWire-Pulse недоступен")
    return p.stdout.strip()


def physical(items):
    return {s["name"]: s["description"] for s in items
            if s["name"] != SOURCE and not s["name"].endswith(".monitor")
            and s["properties"].get("device.class") != "monitor"
            and s["properties"].get("node.virtual") not in ("true", True)}


class PipeWire:
    def __init__(self):
        self.lib = lib = C.CDLL(str(HERE/"mic_pipewire.so"))
        ptr = C.c_void_p
        for name, result, args in (
            ("open", ptr, []), ("close", None, [ptr]),
            ("capture", C.c_int, [ptr, C.c_char_p, C.c_int]),
            ("read", C.c_int, [ptr, ptr, ptr, C.c_int]),
            ("cancel", C.c_int, [ptr, ptr, ptr]), ("write", None, [ptr, ptr])):
            func = getattr(lib, "mic_"+name)
            func.argtypes, func.restype = args, result
        self.handle = lib.mic_open()
        if not self.handle:
            raise RuntimeError("Не удалось подключиться к PipeWire")
        self.raw = np.empty(480, np.float32)
        self.ref = np.empty_like(self.raw)
        self.input, self.reverse = self.raw.ctypes.data, self.ref.ctypes.data

    def close(self):
        if self.handle:
            self.lib.mic_close(self.handle)
            self.handle = None

    def capture(self, source=None, echo=False):
        if self.lib.mic_capture(self.handle, source.encode() if source else None, echo):
            raise RuntimeError("Ошибка подключения источника или опорного сигнала WebRTC")

    def read(self):
        return self.lib.mic_read(self.handle, self.input, self.reverse, 300)

    def cancel(self):
        return self.lib.mic_cancel(self.handle, self.input, self.reverse)

    def write(self, audio):
        self.lib.mic_write(self.handle, audio.ctypes.data)


def meter(audio, previous):
    peak = max(float(audio.max()), -float(audio.min()))
    return min(1., max(peak**.5, previous*.96))


def npu_support():
    try:
        from mic_accel import available
        return available()
    except Exception as e:
        return False, f"Движок NPU недоступен ({e})"


class Service:
    def __init__(self):
        self.settings = load()
        self.status = initial(self.settings)
        self.support = npu_support()
        self.status.update(state="starting", deepfilter=deepfilter_available())
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mic-prepare")
        self.closing = threading.Event()
        self.cancel = threading.Event()
        self.test = None
        self.preview_error = self.control_error = ""
        self.calibration = Calibration()
        self.input = None
        self.overload_until = 0.
        self.action_error = ""
        self.default = ""
        self.last_source = SETTINGS.with_name("mic-previous-source")
        self.devices = {}
        self.source = ""
        self.refresh_devices()

    def refresh_devices(self):
        try:
            sources = json.loads(pulse("-f","json","list","sources"))
            self.devices = physical(sources)
            self.default = pulse("get-default-source")
            self.control_error = ""
        except (RuntimeError, ValueError, OSError, sp.TimeoutExpired) as e:
            self.control_error = str(e)
            self.source, self.input, self.devices = "", None, {}
            self.calibration.check(None)
            return
        chosen = self.settings["source"]
        if not chosen:
            previous = self.last_source.read_text().strip() if self.last_source.exists() else ""
            chosen = next((name for name in (self.default, previous, *self.devices) if name in self.devices), "")
        self.source = chosen if chosen in self.devices else ""
        self.input = next((Input.from_source(s) for s in sources if s["name"] == self.source), None)
        self.calibration.check(self.input)

    def set_levels(self, device, levels):
        # Address this exact source, never @DEFAULT_SOURCE@ or the virtual microphone.
        if not device or device != self.input or device.name not in self.devices or not device.levels:
            raise RuntimeError("Выбранный микрофон изменился. Проверьте вход.")
        pulse("set-source-volume", str(device.index), *map(str, levels))
        self.overload_until = 0.
        self.refresh_devices()

    def store(self, new):
        if new != self.settings:
            save(new, update_login=new["autostart"] != self.settings["autostart"])
            previous = self.settings
            self.settings = new
            if new["source"] != previous["source"]:
                self.refresh_devices()

    def apply_calibration(self):
        session = self.calibration
        self.refresh_devices()
        if session.status["stage"] != "ready" or session.device is None:
            return
        original = session.device
        values = session.status["recommendation"]
        level = values["physical_volume"]
        new = adjusted(self.settings, {k:values[k] for k in ("strength","threshold")})
        session.cancel()  # release preview before the expected mixer change
        try:
            if original.percent != level or max(original.levels) > 65536:
                self.set_levels(original, original.scaled(level))
                if not self.input or self.input.identity != original.identity or abs(self.input.percent-level)>1:
                    raise RuntimeError("Микрофон не подтвердил новый уровень. Повторите проверку.")
            self.store(new)
        except (OSError, ValueError, RuntimeError, sp.TimeoutExpired) as exc:
            session.cancel(str(exc))
            self.refresh_devices()
            if (self.input and self.input.name == original.name and self.input.identity == original.identity
                    and self.input.levels != original.levels):
                self.set_levels(self.input, original.levels)
            return
        session.status.update(message="Калибровка применена. Изменены уровень входа, сила подавления и порог речи.")


    def set_default(self, enabled):
        current = pulse("get-default-source")
        if enabled and current != SOURCE:
            if not self.source:
                raise RuntimeError("Сначала подключите микрофон")
            atomic(self.last_source, current)
            pulse("set-default-source", SOURCE)
        elif not enabled and current == SOURCE:
            previous = self.last_source.read_text().strip() if self.last_source.exists() else ""
            names = [s["name"] for s in json.loads(pulse("-f","json","list","sources"))]
            target = previous if previous in names else self.source
            if not target:
                raise RuntimeError("Прежний микрофон недоступен")
            pulse("set-default-source", target)
        self.refresh_devices()

    def preview(self):
        # Record at most four seconds into RAM, close capture before playback.
        args = AUDIO_ARGS
        audio = bytearray()
        try:
            limit = time.monotonic()+5.5
            with sp.Popen(["parec", "-d", SOURCE, *args], stdout=sp.PIPE, bufsize=0) as mic:
                try:
                    while len(audio) < 48000*4*4 and not self.cancel.is_set():
                        if time.monotonic() > limit or mic.poll() is not None:
                            raise RuntimeError("Нет сигнала от виртуального микрофона")
                        if select.select([mic.stdout], [], [], .08)[0]:
                            audio.extend(os.read(mic.stdout.fileno(), min(8192, 48000*4*4-len(audio))))
                finally:
                    mic.terminate()
            if self.cancel.is_set():
                return
            play(audio, self.cancel, 4)
        except (RuntimeError,OSError) as exc:
            self.preview_error = str(exc)

    def handle(self, msg):
        session = self.calibration
        action = msg.get("calibrate")
        if msg:
            self.action_error = self.preview_error = ""
        if action == "cancel":
            session.cancel()
        if msg.get("refresh") or "physical_volume" in msg or action in ("start","preview"):
            self.refresh_devices()
        session.check(self.input)
        testing = self.test and self.test.is_alive()
        if session.active and (msg.get("settings") or "physical_volume" in msg
                               or "save_preset" in msg or "default" in msg or msg.get("listen")):
            session.cancel("Настройки изменились. Повторите калибровку.")
        if isinstance(msg.get("settings"), dict):
            self.store(adjusted(self.settings, msg["settings"]))
        matches = (self.input is not None and msg.get("physical_source") == self.input.name
                   and msg.get("physical_id") == self.input.identity)
        if "physical_volume" in msg:
            if not matches:
                raise RuntimeError("Вход изменился. Уровень микрофона не изменён.")
            self.set_levels(self.input, self.input.scaled(msg["physical_volume"]))
        if "save_preset" in msg:
            self.store(add_preset(self.settings, msg["save_preset"]))
        if action == "start":
            if not matches or not self.input or self.input.identity != msg.get("physical_id"):
                session.cancel(INPUT_CHANGED)
            elif testing or msg.get("listen"):
                session.cancel("Сначала остановите прослушивание.")
            else:
                session.start(self.input, self.settings)
        elif action == "preview":
            session.listen()
        elif action == "apply":
            self.apply_calibration()
        if type(msg.get("default")) is bool:
            self.set_default(msg["default"])
        if msg.get("listen") is False:
            self.cancel.set()
        if msg.get("listen") is True and self.source and not (self.test and self.test.is_alive()):
            self.preview_error = ""
            self.cancel.clear()
            self.test = threading.Thread(target=self.preview, daemon=True)
            self.test.start()
        support = self.support if self.settings["algorithm"]=="rnnoise" else (False, "DeepFilterNet 3 работает на CPU")
        result = {**self.status, **self.settings}
        result.update(sources=self.devices, default=self.default == SOURCE,
                      physical_volume=self.input.percent if self.input and self.input.levels else None,
                      physical_source=self.source, physical_id=self.input.identity if self.input else None,
                      overload=session.clipped or time.monotonic() < self.overload_until,
                      calibration=session.status, user_presets=profile_names(self.settings),
                      listen=bool(self.test and self.test.is_alive()), listen_available=bool(self.source),
                      listen_reason="" if self.source else "Подключите или выберите микрофон",
                      npu=support[0], npu_reason=support[1])
        result["error"] = self.action_error or self.preview_error or self.control_error or result["error"]
        if not self.source and not result["error"]:
            result["error"] = "Выбранный микрофон недоступен" if self.settings["source"] else "Подключите микрофон"
        return result

    def engine(self):
        while not self.closing.is_set():
            pw = None
            try:
                pw = PipeWire()
                self.audio(pw)
            except Exception as e:
                traceback.print_exc()
                self.status.update(state="error", error=str(e), before=0., after=0.)
            finally:
                if pw:
                    pw.close()
            self.closing.wait(2)

    def audio(self, pw):
        start = time.monotonic()
        target = current = processor = None
        echo_error = ""
        try:
            while not self.closing.is_set():
                flags = pw.read()
                if flags < 0:
                    raise RuntimeError("Потеряно подключение к PipeWire")
                cfg, source = self.settings, self.source
                enabled = cfg["enabled"]
                echo = enabled and cfg["echo"]
                active = bool(flags & 2 and source)
                requested = (source, echo) if active else None
                if requested != target:
                    pw.capture(*(requested or ()))
                    echo_start = start = time.monotonic()
                    target = requested
                    flags &= ~16
                    echo_error = ""
                    self.overload_until = 0.
                mode = (cfg["compute"], cfg["algorithm"], source) if active and enabled else None
                if current != mode:
                    if processor:
                        processor.close()
                    current = mode
                    processor = Processor(self.executor, cfg) if mode else None
                if not active:
                    self.status.update(state="idle" if flags & 1 else "starting",
                                       before=0., after=0., actual="Ожидание" if enabled else "Обход", error="")
                    continue
                if not flags & 16:
                    if time.monotonic()-start > 1.8:
                        self.status.update(state="error", error="Нет потока с выбранного микрофона", before=0., after=0.)
                        pw.capture()
                        target = None
                        start = time.monotonic()
                    continue
                start = time.monotonic()
                before = meter(pw.raw, self.status["before"])
                if before >= .995:  # meter uses sqrt amplitude; hold near full scale for the UI
                    self.overload_until = time.monotonic() + 2.
                if echo and flags & 8:
                    echo_error = "Ошибка подавления эха" if pw.cancel() else ""
                elif echo and time.monotonic()-echo_start > 2:
                    echo_error = "Опорный сигнал динамиков недоступен"
                frame = processor.process(cfg, pw.raw) if processor else pw.raw
                pw.write(frame)
                actual, error = "Обход", ""
                if processor:
                    actual = processor.actual
                    error = processor.error or echo_error
                self.status.update(state="running", before=before, after=meter(frame, self.status["after"]),
                                   actual=actual, error=error)
        finally:
            if processor:
                processor.close()

    def serve(self, server):
        thread = threading.Thread(target=self.engine, daemon=True)
        thread.start()
        last = time.monotonic()
        monitor = sp.Popen(["pactl", "subscribe"], stdout=sp.PIPE, env={**os.environ,"LC_ALL":"C"})
        try:
            while not self.closing.is_set():
                ready = select.select([server] + ([monitor.stdout] if monitor.poll() is None else []), [], [], 1)[0]
                if monitor.stdout in ready:
                    lines = os.read(monitor.stdout.fileno(), 16384).splitlines()
                    if any(b"on server" in x or b"on source #" in x or b"on card #" in x for x in lines):
                        self.refresh_devices()
                if monitor.poll() is not None and time.monotonic()-last > 3:
                    self.refresh_devices()
                    monitor = sp.Popen(["pactl", "subscribe"], stdout=sp.PIPE, env={**os.environ,"LC_ALL":"C"})
                    last = time.monotonic()
                self.calibration.check(self.input)
                if server not in ready:
                    continue
                with server.accept()[0] as peer:
                    peer.settimeout(.75)
                    try:
                        msg = json.loads(peer.recv(16384))
                        if not isinstance(msg, dict):
                            continue
                        if msg == {"shutdown": True}:
                            self.closing.set()
                            peer.sendall(b'{"stopping": true}')
                            continue
                        try:
                            reply = self.handle(msg)
                        except (OSError,ValueError,RuntimeError,sp.TimeoutExpired) as e:
                            self.action_error = str(e)
                            reply = self.handle({})
                        peer.sendall(json.dumps(reply, ensure_ascii=False).encode())
                    except (OSError,ValueError):
                        pass
        finally:
            self.cancel.set()
            self.calibration.cancel()
            self.closing.set()
            monitor.terminate()
            monitor.wait(timeout=2)
            thread.join(timeout=3)
            self.executor.shutdown(wait=True, cancel_futures=True)
            if self.test:
                self.test.join(timeout=1)
            if self.calibration.thread:
                self.calibration.thread.join(timeout=1)


def main():
    if sys.argv[1:] == ["--stop"]:
        # Connect only to an existing daemon. Never start one for shutdown.
        if not SOCKET.exists():
            print("Служба микрофона не запущена.")
            return
        try:
            reply = request({"shutdown": True})
        except (FileNotFoundError, ConnectionRefusedError):
            print("Служба микрофона не запущена.")
            return
        except OSError as error:
            raise SystemExit(f"Не удалось остановить службу микрофона: {error}") from error
        if not reply.get("stopping"):
            raise SystemExit("Служба микрофона не подтвердила остановку.")
        deadline = time.monotonic() + 15
        while SOCKET.exists() and time.monotonic() < deadline:
            time.sleep(.1)
        if SOCKET.exists():
            raise SystemExit("Служба не завершилась. Проверьте её состояние перед удалением.")
        print("Служба микрофона остановлена.")
        return
    if "--login" in sys.argv and not load()["autostart"]:
        return
    os.umask(0o077)
    RUNTIME.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (RUNTIME/"mic.lock").open("a") as lock, socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as server:
        try:
            fcntl.flock(lock, fcntl.LOCK_NB | fcntl.LOCK_EX)
        except BlockingIOError:
            return
        SOCKET.unlink(missing_ok=True)
        server.bind(str(SOCKET))
        server.listen(8)
        try:
            service = Service()
            for signum in (signal.SIGINT, signal.SIGTERM):
                signal.signal(signum, lambda *_: service.closing.set())
            service.serve(server)
        finally:
            SOCKET.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
