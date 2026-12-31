"""One bounded, explicitly requested microphone calibration. No file I/O for PCM."""
from dataclasses import dataclass
import os
import select
import subprocess as sp
import threading
import time

import numpy as np
from microphone import calibration_status

RATE = 48000
AUDIO_ARGS = ["--raw", "--format=float32le", "--rate=48000", "--channels=1",
              "--latency-msec=30", "--client-name=Z13 Studio"]
INPUT_CHANGED = "Микрофон или его уровень изменился. Настройки сохранены. Повторите калибровку."


@dataclass(frozen=True)
class Input:
    name: str
    index: int
    port: str
    levels: tuple
    muted: bool

    @classmethod
    def from_source(cls, item):
        levels = tuple(channel["value"] for channel in item["volume"].values())
        return cls(item["name"], item["index"], item.get("active_port") or "", levels, item["mute"])

    @property
    def percent(self):
        return round(max(self.levels, default=0) * 100 / 65536)

    @property
    def identity(self):
        return [self.index, self.port]

    def scaled(self, percent):
        if type(percent) is not int or not 0 <= percent <= max(100, self.percent):
            raise ValueError("Уровень микрофона должен быть от 0 до 100%")
        peak = max(self.levels)
        new = round(percent * 65536 / 100)
        return tuple(round(v * new / peak) if peak else new for v in self.levels)


def play(audio, stop, seconds):
    """Stop promptly on cancellation, including when a sound server stalls."""
    with sp.Popen(["paplay", *AUDIO_ARGS], stdin=sp.PIPE) as speaker:
        try:
            limit = time.monotonic() + seconds + 1.5
            chunk = audio
            while not stop.is_set():
                if time.monotonic() >= limit:
                    raise RuntimeError("Выход не отвечает. Проверьте устройство воспроизведения.")
                try:
                    speaker.communicate(chunk, timeout=.08)
                    if speaker.returncode and not stop.is_set():
                        raise RuntimeError("Не удалось воспроизвести запись")
                    return
                except sp.TimeoutExpired:
                    chunk = None
        finally:
            if speaker.poll() is None:
                speaker.terminate()


class Calibration:
    """The control thread owns the session. Workers may only publish while current."""
    def __init__(self):
        self.status = calibration_status()
        self.device = None
        self.audio = None
        self.stop = threading.Event()
        self.thread = None
        self.lock = threading.Lock()
        self.expires = 0.
        self.clipped = False

    @property
    def active(self):
        return self.status["stage"] not in ("idle", "error")

    def cancel(self, reason=""):
        with self.lock:
            self.stop.set()
            self.audio = self.device = None
            self.clipped = False
            self.status = calibration_status("error", reason) if reason else calibration_status()

    def check(self, device):
        if self.active:
            if device != self.device:
                self.cancel(INPUT_CHANGED)
            elif time.monotonic() > self.expires:
                self.cancel("Время калибровки истекло. Для новой проверки нажмите «Откалибровать».")

    def _publish(self, token, status, audio=None):
        with self.lock:
            if token.is_set() or token is not self.stop:
                return
            self.status = status
            if audio is not None:
                self.audio = audio
                self.expires = time.monotonic() + 90
            if status["stage"] == "error":
                self.audio = self.device = None
                token.set()

    def _run(self, token, fn, *args):
        try:
            fn(token, *args)
        except Exception as exc:
            self._publish(token, calibration_status("error", str(exc) or "Повторите калибровку"))

    def _launch(self, fn, *args):
        self.thread = threading.Thread(target=self._run, args=(self.stop, fn, *args),
                                       daemon=True, name="mic-calibrate")
        self.thread.start()

    def start(self, device, settings):
        if self.active:
            return
        if not device or not device.levels or device.muted or not device.percent:
            self.cancel("Выберите микрофон, включите его и проверьте уровень входа.")
            return
        self.device = device
        self.clipped = False
        self.stop = threading.Event()
        self.expires = time.monotonic() + 18
        self.status = calibration_status("silence", "Сохраняйте тишину 3 секунды…")
        self._launch(self._record, device, settings.copy())

    def _record(self, token, device, settings):
        # Pin the physical device. A disappearing headset must not silently switch to a laptop mic.
        command = ["parec", "-d", device.name, *AUDIO_ARGS, "--property=node.dont-fallback=true",
                   "--property=node.dont-move=true", "--property=node.dont-reconnect=true"]
        data = bytearray()
        nbytes = 8 * RATE * 4
        try:
            limit = time.monotonic()+10
            with sp.Popen(command, stdout=sp.PIPE, bufsize=0) as mic:
                try:
                    while len(data) < nbytes:
                        if token.is_set():
                            return
                        if time.monotonic() > limit or mic.poll() is not None:
                            raise RuntimeError("Нет сигнала. Подключите микрофон и повторите проверку.")
                        if select.select([mic.stdout], [], [], .08)[0]:
                            chunk = os.read(mic.stdout.fileno(), min(8192, nbytes-len(data)))
                            if not chunk:
                                raise RuntimeError(INPUT_CHANGED)
                            offset = len(data) // 4 * 4
                            data.extend(chunk)
                            frames = (len(data)-offset) // 4
                            if frames and not self.clipped:
                                peak = np.max(np.abs(np.frombuffer(data, "<f4", frames, offset)))
                                if peak >= .99:
                                    with self.lock:
                                        if token is self.stop and not token.is_set():
                                            self.clipped = True
                            background = len(data) < 3*RATE*4
                            self._publish(token, calibration_status(
                                "silence" if background else "speech",
                                "Сохраняйте тишину…" if background else "Говорите обычным голосом с привычного расстояния.",
                                len(data)/nbytes))
                finally:
                    mic.terminate()
            if token.is_set():
                return
            self._publish(token, calibration_status("speech", "Подбираю параметры…", 1.))
            from mic_calibration import analyze, preview
            pcm = np.frombuffer(data, dtype="<f4")
            speech = pcm[3*RATE:]
            values = analyze(pcm[:3*RATE], speech, device.percent, stop=token)
            if token.is_set():
                return
            audio = preview(speech, device.percent, values, settings, stop=token)
            if audio.shape != speech.shape or not np.isfinite(audio).all():
                raise RuntimeError("Не удалось подготовить образец. Повторите калибровку.")
            self._publish(token, calibration_status("ready", "Сравните значения и прослушайте результат.", 1., values),
                          audio.astype("<f4", copy=False).tobytes())
        finally:
            # Drop the raw capture immediately. Only the rendered preview survives until apply/cancel.
            data[:] = bytes(len(data))

    def listen(self):
        if self.status["stage"] != "ready" or self.audio is None:
            return
        ready = self.status
        self.status = dict(ready, stage="playing", message="Воспроизведение образца…")
        self._launch(self._play, self.audio, ready)

    def _play(self, token, audio, ready):
        play(audio, token, 5)
        self._publish(token, ready)
