"""Streaming 48 kHz mono microphone processing."""

from collections import deque
import ctypes as C
from functools import lru_cache
import json
import math
import os
from pathlib import Path
import select
import subprocess
import sys
import time

import numpy as np

FRAME_SIZE = 480
SAMPLE_RATE = 48000
_FRAME_BYTES = FRAME_SIZE * np.dtype(np.float32).itemsize
_FRAME_RAMP = np.linspace(0, 1, FRAME_SIZE, dtype=np.float32)
_FLOAT_P = C.POINTER(C.c_float)
_PLUGIN = Path(__file__).resolve().parent / "vendor/deepfilter/libdeep_filter_ladspa.so"


def feature_enabled(name):
    """Optional engines require an explicit installation, including after upgrades."""
    try:
        features = json.loads((Path(__file__).resolve().parent / "runtime_features.json").read_text())
        return isinstance(features, dict) and features.get(name) is True
    except (OSError, ValueError):
        return False


class _Descriptor(C.Structure):
    pass


_Descriptor._fields_ = [
    ("unique_id", C.c_ulong),
    ("label", C.c_char_p),
    ("properties", C.c_int),
    ("name", C.c_char_p),
    ("maker", C.c_char_p),
    ("copyright", C.c_char_p),
    ("port_count", C.c_ulong),
    ("port_descriptors", C.POINTER(C.c_int)),
    ("port_names", C.POINTER(C.c_char_p)),
    ("port_range_hints", C.c_void_p),
    ("implementation_data", C.c_void_p),
    ("instantiate", C.CFUNCTYPE(C.c_void_p, C.POINTER(_Descriptor), C.c_ulong)),
    ("connect_port", C.CFUNCTYPE(None, C.c_void_p, C.c_ulong, _FLOAT_P)),
    ("activate", C.CFUNCTYPE(None, C.c_void_p)),
    ("run", C.CFUNCTYPE(None, C.c_void_p, C.c_ulong)),
    ("run_adding", C.c_void_p),
    ("set_run_adding_gain", C.c_void_p),
    ("deactivate", C.CFUNCTYPE(None, C.c_void_p)),
    ("cleanup", C.CFUNCTYPE(None, C.c_void_p)),
]


def _deepfilter_descriptor():
    lib = C.CDLL(str(_PLUGIN))
    lib.ladspa_descriptor.argtypes = [C.c_ulong]
    lib.ladspa_descriptor.restype = C.POINTER(_Descriptor)
    descriptor = lib.ladspa_descriptor(0)
    if not descriptor or descriptor.contents.label != b"deep_filter_mono":
        raise RuntimeError("DeepFilterNet mono LADSPA descriptor not found")
    return lib, descriptor


@lru_cache(maxsize=1)
def deepfilter_available():
    """Whether the explicitly installed mono plugin can be loaded."""
    if not feature_enabled("deepfilter"):
        return False
    try:
        _deepfilter_descriptor()
    except (OSError, AttributeError, RuntimeError):
        return False
    return True


def _deepfilter_worker():
    lib, descriptor = _deepfilter_descriptor()
    plugin = descriptor.contents
    ports = {plugin.port_names[i].decode(): i for i in range(plugin.port_count)}
    source = np.empty(FRAME_SIZE, dtype=np.float32)
    output = np.empty_like(source)
    controls = {
        "Attenuation Limit (dB)": 100,
        "Post Filter Beta": 0,
        "Min processing threshold (dB)": -15,
        "Max ERB processing threshold (dB)": 35,
        "Max DF processing threshold (dB)": 35,
        "Min Processing Buffer (frames)": 10,
    }
    controls = {name: C.c_float(value) for name, value in controls.items()}
    instance = plugin.instantiate(descriptor, SAMPLE_RATE)
    if not instance:
        raise RuntimeError("DeepFilterNet could not initialize")
    plugin.connect_port(instance, ports["Audio In"], source.ctypes.data_as(_FLOAT_P))
    plugin.connect_port(instance, ports["Audio Out"], output.ctypes.data_as(_FLOAT_P))
    for name, control in controls.items():
        plugin.connect_port(instance, ports[name], C.pointer(control))

    inp = sys.stdin.buffer
    out = sys.stdout.buffer
    out.write(b"ready\n")
    while inp.readinto(source) == _FRAME_BYTES:
        # DeepFilterNet skips its spectral state on very quiet frames. Keep
        # the analysis clock running through silence with a -69 dBFS tone at
        # Nyquist, outside the audible band.
        if np.dot(source, source) < FRAME_SIZE * 1e-7:
            source[::2] = 0.00035
            source[1::2] = -0.00035
        start = time.monotonic()
        plugin.run(instance, FRAME_SIZE)
        # LADSPA inserts a frame on underrun without reporting a latency port.
        # Stop rather than continue mixing streams whose alignment is unknown.
        if time.monotonic() - start >= 0.010:
            return
        out.write(memoryview(output).cast("B"))


class _DeepFilter:
    delay_frames = 2

    def __init__(self, stop=None):
        self.stop = stop
        # Upstream LADSPA's infinite native worker loop survives cleanup, and a
        # Rust panic can abort its host. The helper owns the plugin lifetime.
        self.worker = subprocess.Popen(
            [sys.executable, "-u", str(Path(__file__).resolve()), "--deepfilter-worker"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            bufsize=0,
        )
        try:
            if self._read(6, 8) != b"ready\n":
                raise RuntimeError("DeepFilterNet initialization failed")
        except Exception:
            self.close()
            raise

    def _read(self, size, seconds):
        fd = self.worker.stdout.fileno()
        deadline = time.monotonic() + seconds
        data = bytearray()
        while len(data) < size:
            remaining = max(0, deadline - time.monotonic())
            if self.stop is not None and self.stop.is_set():
                raise RuntimeError("Calibration cancelled")
            timeout = remaining if self.stop is None else min(remaining, .08)
            if not select.select([fd], [], [], timeout)[0]:
                if timeout < remaining:
                    continue
                raise RuntimeError("DeepFilterNet did not respond in time")
            chunk = os.read(fd, size - len(data))
            if not chunk:
                raise RuntimeError("DeepFilterNet stopped processing frames")
            data.extend(chunk)
        return data

    def process(self, frame):
        self.worker.stdin.write(memoryview(frame).cast("B"))
        return np.frombuffer(self._read(_FRAME_BYTES, 0.025), dtype=np.float32)

    def close(self):
        if self.worker.poll() is None:
            self.worker.kill()
        self.worker.wait()
        self.worker.stdin.close()
        self.worker.stdout.close()


@lru_cache(maxsize=1)
def _rnnoise_lib():
    lib = C.CDLL("librnnoise.so.0")
    lib.rnnoise_get_frame_size.restype = C.c_int
    if lib.rnnoise_get_frame_size() != FRAME_SIZE:
        raise RuntimeError("RNNoise does not support 480-sample frames")
    lib.rnnoise_create.argtypes = [C.c_void_p]
    lib.rnnoise_create.restype = C.c_void_p
    lib.rnnoise_destroy.argtypes = [C.c_void_p]
    lib.rnnoise_destroy.restype = None
    lib.rnnoise_process_frame.argtypes = [C.c_void_p, _FLOAT_P, _FLOAT_P]
    lib.rnnoise_process_frame.restype = C.c_float
    return lib


class _RNNoise:
    delay_frames = 2

    def __init__(self):
        self.lib = _rnnoise_lib()
        self.source = np.empty(FRAME_SIZE, dtype=np.float32)
        self.output = np.empty_like(self.source)
        self.source_ptr = self.source.ctypes.data_as(_FLOAT_P)
        self.output_ptr = self.output.ctypes.data_as(_FLOAT_P)
        self.state = self.lib.rnnoise_create(None)
        if not self.state:
            raise RuntimeError("RNNoise could not initialize")

    def process(self, frame):
        # RNNoise operates at the scale of signed PCM16 samples.
        np.multiply(frame, 32768, out=self.source)
        vad = self.lib.rnnoise_process_frame(self.state, self.output_ptr, self.source_ptr)
        self.output *= 1 / 32768
        return self.output, vad

    def close(self):
        if self.state:
            self.lib.rnnoise_destroy(self.state)
            self.state = None


def _clamp(value, low, high):
    return min(high, max(low, value))


def _smooth(previous, target, time_ms):
    return previous + (target - previous) * -math.expm1(-10 / time_ms)


class DSP:
    """Apply live settings on one processing thread.

    Disabled processing returns the original frame. When enabled, the active
    native denoisers both delay samples by two frames. An injected denoiser
    processes in place of RNNoise and may expose its own integer delay_frames.
    Its required method is process(frame) -> (clean_frame, vad).
    """

    def __init__(self, settings, denoiser=None, *, stop=None):
        self._stop = stop
        self._closed = False
        self._external = denoiser
        self._use_external = denoiser is not None
        self._rnnoise = None
        self._deepfilter = None
        self._requested = None
        self.algorithm = "rnnoise"
        self.error = ""
        self._settings = {
            "enabled": False, "algorithm": "rnnoise", "strength": 70,
            "gain": 0, "threshold": 0, "agc": False,
        }
        self._zeros = np.zeros(FRAME_SIZE, dtype=np.float32)
        self._dry = deque()
        self._reset()
        self.configure(settings)

    def _reset(self):
        self._dry.clear()
        self._warm_frames = -1
        self._wet_level = _clamp(float(self._settings["strength"]), 0, 100) / 100
        self._gate = 1.0
        self._hold = 0
        self._agc_db = 0.0
        self._level = 10 ** (_clamp(float(self._settings["gain"]), -12, 18) / 20)
        self._limiter = 1.0

    def configure(self, settings):
        if self._closed:
            raise RuntimeError("Microphone DSP is closed")
        enabled = self._settings["enabled"]
        self._settings.update(settings)
        s = self._settings
        self._strength = _clamp(float(s["strength"]), 0, 100) / 100
        self._threshold = _clamp(float(s["threshold"]), 0, 100) / 100
        self._gain_db = _clamp(float(s["gain"]), -12, 18)
        if enabled != s["enabled"]:
            self._reset()
        if not s["enabled"]:
            if self._deepfilter is not None:
                self._deepfilter.close()
                self._deepfilter = None
            return
        if self._requested != s["algorithm"] or not enabled:
            self._select_algorithm(s["algorithm"])

    def _select_algorithm(self, requested):
        self._requested = requested
        self.error = ""
        if requested != "deepfilter" and self._deepfilter is not None:
            self._deepfilter.close()
            self._deepfilter = None
        if (requested == "deepfilter" or not self._use_external) and self._rnnoise is None:
            try:
                self._rnnoise = _RNNoise()
            except (OSError, AttributeError, RuntimeError) as error:
                self.error = f"RNNoise: {error}"
        if requested == "deepfilter" and self._deepfilter is None:
            try:
                if not deepfilter_available():
                    raise RuntimeError("bundled LADSPA plugin unavailable")
                self._deepfilter = _DeepFilter(self._stop)
            except (OSError, RuntimeError) as error:
                self.error = f"DeepFilterNet: {error}"
        self.algorithm = "deepfilter" if self._deepfilter is not None else "rnnoise"

    def _denoise(self, frame):
        clean, vad = frame, 1.0
        delay = 0
        if self.algorithm == "rnnoise" and self._use_external:
            try:
                clean, vad = self._external.process(frame)
                delay = int(getattr(self._external, "delay_frames", _RNNoise.delay_frames))
                if not 0 <= delay <= 100 or clean.shape != frame.shape or clean.dtype != frame.dtype:
                    raise ValueError("unexpected frame shape, format or latency")
                if not np.isfinite(clean).all() or not 0 <= vad <= 1:
                    raise ValueError("invalid denoiser samples or voice probability")
                return clean, float(vad), delay
            except Exception as error:
                self._use_external = False
                self._select_algorithm("rnnoise")
                self.error = f"External denoiser: {error}"
        if self._rnnoise is not None:
            clean, vad = self._rnnoise.process(frame)
            delay = _RNNoise.delay_frames
        if self._deepfilter is not None:
            try:
                return self._deepfilter.process(frame), vad, _DeepFilter.delay_frames
            except (OSError, RuntimeError) as error:
                self._deepfilter.close()
                self._deepfilter = None
                self.algorithm = "rnnoise"
                self.error = f"DeepFilterNet: {error}"
        return clean, vad, delay

    def process(self, frame):
        if self._closed:
            raise RuntimeError("Microphone DSP is closed")
        if frame.shape != (FRAME_SIZE,) or frame.dtype != np.float32:
            raise ValueError("expected 480 mono float32 samples")
        if not self._settings["enabled"]:
            return frame

        clean, vad, delay = self._denoise(np.ascontiguousarray(frame))
        # The dry signal follows the native filter's delay so intermediate
        # strengths don't sum copies of the same signal at different times.
        if self._warm_frames < 0:
            self._warm_frames = delay
        if self._warm_frames > 0:
            clean = self._zeros
            self._warm_frames -= 1
        self._dry.append(frame.copy())
        while len(self._dry) > delay + 1:
            self._dry.popleft()
        dry = self._dry[0] if len(self._dry) > delay else self._zeros
        wet_level = self._strength
        mix = self._wet_level + (wet_level - self._wet_level) * _FRAME_RAMP
        out = dry + (clean - dry) * mix
        self._wet_level = wet_level

        # The VAD can open the gate before the delayed audio arrives. Keep it
        # open across pauses and move gently toward a finite attenuation floor.
        gate = 1.0
        if self._threshold:
            if vad >= self._threshold:
                self._hold = 30
            elif self._hold:
                self._hold -= 1
            else:
                gate = _smooth(self._gate, 0.18, 180)
        else:
            self._hold = 0
        out *= self._gate + (gate - self._gate) * _FRAME_RAMP
        self._gate = gate

        if self._settings["agc"]:
            rms = float(np.sqrt(np.dot(out, out) / FRAME_SIZE))
            if vad >= max(0.35, self._threshold) and rms > 0.003:
                target_db = _clamp(20 * math.log10(0.10 / rms), -9, 12)
                self._agc_db = _smooth(self._agc_db, target_db, 380 if target_db > self._agc_db else 120)
        else:
            self._agc_db = 0.0
        level = 10 ** ((self._gain_db + self._agc_db) / 20)
        out *= self._level + (level - self._level) * _FRAME_RAMP
        self._level = level

        # Fast limiting and gradual release, with a final numerical bound.
        peak = max(float(out.max()), -float(out.min()))
        ceiling = 0.98 / max(0.98, peak)
        start = min(self._limiter, ceiling)
        end = min(_smooth(start, 1.0, 120), ceiling)
        out *= start + (end - start) * _FRAME_RAMP
        self._limiter = end
        return np.clip(out, -0.98, 0.98, out=out)

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self._deepfilter is not None:
            self._deepfilter.close()
        if self._rnnoise is not None:
            self._rnnoise.close()
        if callable(close := getattr(self._external, "close", None)):
            close()


if __name__ == "__main__" and sys.argv[1:] == ["--deepfilter-worker"]:
    _deepfilter_worker()
