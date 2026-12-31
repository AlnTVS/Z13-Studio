"""Optional physical XDNA 2 check. No microphone or audio server needed."""
import argparse
import json
from pathlib import Path
import sys
import time


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app-dir", type=Path, default=Path(__file__).resolve().parents[1],
                        help="Каталог установленного Studio с включённым NPU")
    args = parser.parse_args()
    app = args.app_dir.expanduser().resolve()
    try:
        features = json.loads((app/"runtime_features.json").read_text())
    except (OSError, ValueError):
        parser.error("В каталоге нет корректного runtime_features.json. Укажите установленный Studio.")
    if not isinstance(features, dict) or features.get("npu") is not True:
        parser.error("NPU не включён при установке Studio.")
    if not all((app/name).is_file() for name in ("mic_accel.py", "mic_dsp.py", "npu_backend.py")):
        parser.error("В каталоге отсутствуют модули Studio.")
    sys.path.insert(0, str(app))
    import numpy as np
    from mic_accel import Denoiser
    from mic_dsp import _RNNoise

    accel = Denoiser()
    try:
        cpu = _RNNoise()
        try:
            rng = np.random.default_rng(42)
            times, errors = [], []
            start = time.monotonic()
            for i in range(400):
                frame = np.clip(rng.normal(0, .05, 480), -1, 1).astype("f")
                t0 = time.monotonic()
                out, prob = accel.process(frame)
                times.append(1000 * (time.monotonic() - t0))
                ref, _ = cpu.process(frame)
                if i >= 200:
                    errors.append(np.abs(out - ref).mean())
                assert np.isfinite(out).all() and 0 <= prob <= 1
                time.sleep(max(0, start + .01 * (i + 1) - time.monotonic()))
            print("XDNA jobs", accel.dispatches, "p95 ms", np.percentile(times, 95),
                  "mean abs error", np.mean(errors))
            assert accel.dispatches >= 400 * 7 and np.percentile(times, 95) < 10 and np.mean(errors) < .005
        finally:
            cpu.close()
    finally:
        accel.close()


if __name__ == "__main__":
    main()
