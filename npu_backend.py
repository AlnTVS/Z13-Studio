"""Float32 audio adapter for RNNoise with AMD XDNA2 matrix products."""

import ctypes
import os
from pathlib import Path
from threading import Lock

import numpy as np


_FRAME_SIZE = 480
_FLOAT_ARRAY = np.ctypeslib.ndpointer(
    dtype=np.float32, ndim=1, shape=(_FRAME_SIZE,), flags="C_CONTIGUOUS"
)
_ERROR_SIZE = 512


class NpuNoiseSuppressor:
    """Process mono 48 kHz frames with an independent RNNoise stream state."""

    def __init__(self, assets_dir=None):
        directory = Path(assets_dir) if assets_dir else Path(__file__).with_name("npu_files")
        self._lib = ctypes.CDLL(str((directory / "libz13-rnnoise-npu.so").resolve()))
        self._lib.z13_npu_open.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_size_t]
        self._lib.z13_npu_open.restype = ctypes.c_void_p
        self._lib.z13_npu_process.argtypes = [
            ctypes.c_void_p, _FLOAT_ARRAY, _FLOAT_ARRAY,
            ctypes.POINTER(ctypes.c_float), ctypes.c_char_p, ctypes.c_size_t,
        ]
        self._lib.z13_npu_process.restype = ctypes.c_int
        self._lib.z13_npu_dispatches.argtypes = [ctypes.c_void_p]
        self._lib.z13_npu_dispatches.restype = ctypes.c_uint64
        self._lib.z13_npu_close.argtypes = [ctypes.c_void_p]
        self._lib.z13_npu_close.restype = None
        self._lock = Lock()
        error = ctypes.create_string_buffer(_ERROR_SIZE)
        self._handle = self._lib.z13_npu_open(os.fsencode(directory.resolve()), error, len(error))
        if not self._handle:
            raise RuntimeError(error.value.decode(errors="replace"))

    def process(self, frame):
        """Return a float32 array of 480 samples and a VAD probability."""
        if not isinstance(frame, np.ndarray) or frame.shape != (_FRAME_SIZE,) or frame.dtype != np.float32:
            raise ValueError("Expected 480 mono samples as a float32 numpy array")
        if not np.isfinite(frame).all() or np.max(np.abs(frame)) > 1:
            raise ValueError("Expected finite audio samples in [-1, 1]")
        samples = np.ascontiguousarray(frame)
        result = np.empty_like(samples)
        vad = ctypes.c_float()
        error = ctypes.create_string_buffer(_ERROR_SIZE)
        with self._lock:
            if not self._handle:
                raise RuntimeError("The XDNA2 noise suppressor is closed")
            rc = self._lib.z13_npu_process(self._handle, samples, result, ctypes.byref(vad), error, len(error))
        if rc:
            raise RuntimeError(error.value.decode(errors="replace"))
        return result, vad.value

    @property
    def dispatches(self):
        """Number of completed XDNA2 jobs for this stream."""
        with self._lock:
            if not self._handle:
                raise RuntimeError("The XDNA2 noise suppressor is closed")
            return self._lib.z13_npu_dispatches(self._handle)

    def close(self):
        with self._lock:
            if self._handle:
                self._lib.z13_npu_close(self._handle)
                self._handle = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()
