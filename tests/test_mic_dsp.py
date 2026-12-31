import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mic_dsp
import mic_accel
from mic_dsp import DSP, FRAME_SIZE


class TestDenoiser:
    delay_frames = 0

    def __init__(self, ratio=1.0, vad=1.0):
        self.ratio = ratio
        self.vad = vad
        self.closed = False

    def process(self, frame):
        return frame * self.ratio, self.vad

    def close(self):
        self.closed = True


class MicrophoneDSPTest(unittest.TestCase):
    def make_dsp(self, denoiser=None, **settings):
        dsp = DSP(dict(enabled=True, **settings), denoiser=denoiser)
        self.addCleanup(dsp.close)
        return dsp

    def test_disabled_is_transparent(self):
        dsp = DSP({"enabled": False, "gain": 18, "threshold": 100, "agc": True})
        self.addCleanup(dsp.close)
        source = np.linspace(-1, 1, FRAME_SIZE, dtype=np.float32)
        np.testing.assert_array_equal(source, dsp.process(source))

    def test_external_denoiser_strength_is_continuous(self):
        external = TestDenoiser(ratio=0.25)
        dsp = self.make_dsp(external, strength=0)
        source = np.full(FRAME_SIZE, 0.3, dtype=np.float32)
        np.testing.assert_allclose(dsp.process(source), source)
        dsp.configure({"strength": 50})
        out = dsp.process(source)
        self.assertAlmostEqual(float(out[0]), 0.30)
        self.assertAlmostEqual(float(out[-1]), 0.1875)
        np.testing.assert_allclose(dsp.process(source), source * 0.625)
        dsp.close()
        self.assertTrue(external.closed)

    def test_vad_soft_gate_and_phrase_hold(self):
        external = TestDenoiser(vad=0)
        dsp = self.make_dsp(external, threshold=60)
        source = np.full(FRAME_SIZE, 0.1, dtype=np.float32)
        for _ in range(160):
            out = dsp.process(source)
        self.assertAlmostEqual(float(out[-1]), 0.018, places=4)
        external.vad = 0.9
        self.assertAlmostEqual(float(dsp.process(source)[-1]), 0.1)
        external.vad = 0
        for _ in range(30):
            np.testing.assert_allclose(dsp.process(source), source)
        self.assertLess(float(dsp.process(source)[-1]), 0.1)

    def test_agc_and_limiter(self):
        dsp = self.make_dsp(TestDenoiser(), agc=True)
        source = np.full(FRAME_SIZE, 0.04, dtype=np.float32)
        for _ in range(200):
            out = dsp.process(source)
        self.assertAlmostEqual(float(out[-1]), 0.1, places=2)
        dsp.configure({"gain": 18, "agc": False})
        self.assertLessEqual(float(np.abs(dsp.process(np.full_like(source, -0.9))).max()), 0.981)
        self.assertEqual(out.dtype, np.float32)

    def test_rnnoise_native_alignment(self):
        dsp = self.make_dsp(strength=0)
        self.assertEqual(dsp.algorithm, "rnnoise")
        self.assertEqual(dsp.error, "")
        rng = np.random.default_rng(42)
        source = rng.normal(0, 0.05, size=(24, FRAME_SIZE)).astype(np.float32)
        dry = np.array([dsp.process(row) for row in source])
        np.testing.assert_array_equal(dry[2:], source[:-2])
        dsp.configure({"strength": 100})
        wet = np.array([dsp.process(row) for row in source])
        self.assertGreater(float(np.std(wet)), 0)
        self.assertLess(float(np.std(wet[4:])), 0.5 * float(np.std(dry)))

    def test_deepfilter_missing_falls_back_to_rnnoise(self):
        with patch.object(mic_dsp, "deepfilter_available", return_value=False):
            dsp = self.make_dsp(algorithm="deepfilter")
        self.assertEqual(dsp.algorithm, "rnnoise")
        self.assertIn("DeepFilterNet", dsp.error)
        self.assertEqual(dsp.process(np.zeros(FRAME_SIZE, dtype=np.float32)).shape, (FRAME_SIZE,))

    def test_legacy_optional_engines_require_explicit_installation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch.object(mic_dsp, "__file__", str(root/"mic_dsp.py")), \
                 patch.object(mic_dsp, "_deepfilter_descriptor", side_effect=AssertionError), \
                 patch.object(mic_accel.os, "access", side_effect=AssertionError):
                mic_dsp.deepfilter_available.cache_clear()
                self.addCleanup(mic_dsp.deepfilter_available.cache_clear)
                self.assertFalse(mic_dsp.deepfilter_available())
                self.assertFalse(mic_accel.available()[0])
                with self.assertRaises(RuntimeError):
                    mic_accel.Denoiser()
                (root/"runtime_features.json").write_text('{"deepfilter": true, "npu": true}')
                self.assertTrue(mic_dsp.feature_enabled("deepfilter"))
                self.assertTrue(mic_dsp.feature_enabled("npu"))
                (root/"runtime_features.json").write_text('{"deepfilter": 1, "npu": false}')
                self.assertFalse(mic_dsp.feature_enabled("deepfilter"))
                self.assertFalse(mic_dsp.feature_enabled("npu"))

    @unittest.skipUnless(mic_dsp.deepfilter_available(), "optional bundled LADSPA plugin unavailable")
    def test_native_deepfilter_and_worker_lifetime(self):
        dsp = self.make_dsp(algorithm="deepfilter", strength=100)
        self.assertEqual(dsp.algorithm, "deepfilter", dsp.error)
        worker = dsp._deepfilter.worker
        rng = np.random.default_rng(42)
        inputs = rng.normal(0, 0.05, size=(30, FRAME_SIZE)).astype(np.float32)
        wet = np.array([dsp.process(row) for row in inputs])
        self.assertEqual(dsp.algorithm, "deepfilter", dsp.error)
        self.assertGreater(float(np.std(wet)), 0)
        self.assertLess(float(np.std(wet)), 0.5 * float(np.std(inputs)))
        # Losing the helper during capture leaves the warm RNNoise path active.
        worker.kill()
        worker.wait()
        out = dsp.process(inputs[-1])
        self.assertEqual(out.shape, (FRAME_SIZE,))
        self.assertEqual(dsp.algorithm, "rnnoise")
        self.assertIn("DeepFilterNet", dsp.error)
        dsp.close()
        self.assertIsNotNone(worker.poll())


if __name__ == "__main__":
    unittest.main()
