"""Isolate the matching XRT runtime from GTK and the system PipeWire libraries."""
import os
from pathlib import Path
import select
import struct
import subprocess as sp
import sys
import time

import numpy as np
from mic_dsp import feature_enabled

HERE = Path(__file__).resolve().parent
XRT = Path(os.environ["XILINX_XRT"]) if os.environ.get("XILINX_XRT") else None
SIZE = 480 * 4
# Each response also contains VAD and the actual number of accelerator dispatches.
META = struct.Struct("<fQ")


def available():
    if not feature_enabled("npu"):
        return False, "Модуль RNNoise для XDNA 2 не включён при установке"
    if not (HERE/"npu_backend.py").is_file() or not all((HERE/"npu_files"/name).is_file()
            for name in ("aie.xclbin","insts_main_sequence.bin","libz13-rnnoise-npu.so")):
        return False, "Не установлен модуль RNNoise для XDNA 2"
    if not os.access("/dev/accel/accel0", os.R_OK | os.W_OK):
        return False, "Нет доступа к AMD NPU"
    device = Path("/sys/class/accel/accel0/device/device")
    if not device.exists() or device.read_text().strip() != "0x17f0":
        return False, "Для этой сборки нужен AMD XDNA 2"
    runtime = XRT/"lib" if XRT else Path("/usr/lib")
    if not all((runtime/name).exists() for name in ("libxrt_driver_xdna.so.2","libxrt_coreutil.so.2","libxrt_core.so.2")):
        return False, "Не найдены библиотеки XRT для AMD NPU"
    return True, ""


def child():
    from npu_backend import NpuNoiseSuppressor
    model = NpuNoiseSuppressor()
    src, dest = sys.stdin.buffer, sys.stdout.buffer
    try:
        # Exercise the actual kernels before claiming availability.
        rng = np.random.default_rng(42)
        for _ in range(4):
            model.process((rng.standard_normal(480)*.02).astype("f"))
        if model.dispatches <= 0:
            raise RuntimeError("NPU не выполнил матричных операций")
        # Drain the overlap-add buffer, so the self-test never reaches a call.
        silence = np.zeros(480, dtype=np.float32)
        for _ in range(12):
            model.process(silence)
        dest.write(b"ready\n")
        while data := src.read(SIZE):
            if len(data) != SIZE:
                break
            result, vad = model.process(np.clip(np.frombuffer(data, dtype=np.float32), -1., 1.))
            dest.write(META.pack(vad, model.dispatches) + result.tobytes())
    finally:
        model.close()


class Denoiser:
    delay_frames = 2

    def __init__(self):
        if not feature_enabled("npu"):
            raise RuntimeError("Модуль RNNoise для XDNA 2 не включён при установке")
        env = {**os.environ, "OPENBLAS_NUM_THREADS": "1"}
        if XRT and (XRT/"lib/libxrt_driver_xdna.so.2").exists():
            env["XILINX_XRT"] = str(XRT)
            env["LD_LIBRARY_PATH"] = str(XRT/"lib") + (":" + env["LD_LIBRARY_PATH"] if env.get("LD_LIBRARY_PATH") else "")
        self.dispatches = self.late = 0
        self.proc = sp.Popen([sys.executable, "-u", str(HERE/"mic_accel.py")],
                            stdin=sp.PIPE, stdout=sp.PIPE, env=env, bufsize=0)
        try:
            if self.read(6, 6.) != b"ready\n":
                raise RuntimeError("Ошибка инициализации AMD NPU")
        except Exception:
            self.close()
            raise

    def read(self, n, timeout):
        fd = self.proc.stdout.fileno()
        data = bytearray()
        deadline = time.monotonic() + timeout
        while len(data) < n:
            if not select.select([fd], [], [], max(0.,deadline-time.monotonic()))[0]:
                raise RuntimeError("Превышено время ответа AMD NPU")
            chunk = os.read(fd, n-len(data))
            if not chunk:
                raise RuntimeError("Драйвер или модель AMD NPU недоступны")
            data.extend(chunk)
        return data

    def process(self, frame):
        try:
            start = time.monotonic()
            self.proc.stdin.write(memoryview(frame).cast("B"))
            data = self.read(SIZE+META.size, .04)
            vad, self.dispatches = META.unpack_from(data)
            self.late = self.late+1 if time.monotonic()-start > .009 else 0
            if self.late >= 3:
                raise RuntimeError("NPU не успевает обработать звук в реальном времени")
            return np.frombuffer(data, dtype=np.float32, offset=META.size), vad
        except Exception:
            self.close()
            raise

    def close(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(.2)
            except sp.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.proc.stdin.close()
        self.proc.stdout.close()


if __name__ == "__main__":
    child()
