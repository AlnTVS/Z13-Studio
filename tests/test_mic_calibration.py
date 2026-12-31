import shutil
import subprocess
import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mic_calibration import SILENCE_SECONDS, SPEECH_SECONDS, analyze, preview
from mic_dsp import SAMPLE_RATE


class MicrophoneCalibrationTest(unittest.TestCase):
    def setUp(self):
        self.background = np.zeros(SILENCE_SECONDS * SAMPLE_RATE, dtype=np.float32)
        self.speech = np.zeros(SPEECH_SECONDS * SAMPLE_RATE, dtype=np.float32)

    def test_invalid_capture(self):
        self.speech[0] = np.nan
        for capture in (self.speech, self.speech[:-1], self.speech.reshape(-1, 1),
                        self.speech.astype(np.float64)):
            with self.subTest(shape=capture.shape, dtype=capture.dtype):
                with self.assertRaisesRegex(ValueError, "Некорректная запись"):
                    analyze(self.background, capture, 50)
        with self.assertRaisesRegex(ValueError, "уровень физического входа"):
            analyze(self.background, self.speech, 0)

    def test_rejects_silence_constant_tone_and_ambient_noise(self):
        rng = np.random.default_rng(42)
        times = np.arange(len(self.speech)) / SAMPLE_RATE
        tone = (0.1 * np.sin(2 * np.pi * 440 * times)).astype(np.float32)
        background = rng.normal(0, 0.02, len(self.background)).astype(np.float32)
        noise = rng.normal(0, 0.04, len(self.speech)).astype(np.float32)
        for label, speech in {"silence": self.speech, "tone": tone, "noise": noise}.items():
            with self.subTest(capture=label):
                with self.assertRaisesRegex(ValueError, "Речь"):
                    analyze(background, speech, 60)

    def test_preview_predicts_gain_and_limits_using_dsp(self):
        rng = np.random.default_rng(98)
        speech = rng.uniform(-0.15, 0.15, len(self.speech)).astype(np.float32)
        original = speech.copy()
        recommendation = dict(physical_volume=60, strength=0, threshold=0)
        settings = dict(enabled=False, compute="npu", algorithm="rnnoise", gain=0)
        result = preview(speech, 50, recommendation, settings)
        self.assertEqual(result.dtype, np.float32)
        np.testing.assert_array_equal(speech, original)
        np.testing.assert_allclose(result, speech * (60 / 50) ** 3, atol=1e-7)
        limited = preview(speech, 50, recommendation, {**settings, "gain": 18})
        self.assertAlmostEqual(float(np.abs(limited).max()), 0.98, places=5)


@unittest.skipUnless(shutil.which("espeak-ng") and shutil.which("ffmpeg"),
                     "espeak-ng and ffmpeg required for synthesized speech")
class MicrophoneCalibrationSpeechTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        phrase = ("Проверка микрофона. Я говорю обычным голосом на привычном расстоянии. "
                  "Микрофон записывает мою речь для калибровки.")
        wav = subprocess.run(["espeak-ng", "--stdout", "-v", "ru", phrase],
                             check=True, stdout=subprocess.PIPE).stdout
        raw = subprocess.run(["ffmpeg", "-v", "error", "-f", "wav", "-i", "pipe:0",
                              "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "f32le", "pipe:1"],
                             input=wav, check=True, stdout=subprocess.PIPE).stdout
        speech = np.frombuffer(raw, dtype="<f4")[:SPEECH_SECONDS * SAMPLE_RATE]
        cls.speech = speech / np.max(np.abs(speech))
        rng = np.random.default_rng(42)
        cls.background = rng.normal(size=SILENCE_SECONDS * SAMPLE_RATE).astype(np.float32)
        cls.noise = rng.normal(size=len(speech)).astype(np.float32)

    def test_speech_yields_bounded_headroom_and_boost(self):
        volume = 60
        for scale in (0.1, 1, 1.8):
            with self.subTest(scale=scale):
                speech = np.clip(self.speech * scale + self.noise * 0.001, -1, 1)
                result = analyze(self.background * 0.001, speech, volume)
                actual = result["physical_volume"]
                gain = (actual / volume) ** 3
                self.assertLessEqual(gain, 10 ** (6 / 20))
                self.assertLessEqual(np.abs(speech).max() * gain, 0.63)
                self.assertEqual(actual > volume, scale < 1)
                for value in result.values():
                    self.assertIs(type(value), int)
                    self.assertGreaterEqual(value, 0)
                    self.assertLessEqual(value, 100)

    def test_strength_accounts_for_background_and_rejects_poor_snr(self):
        results = []
        for floor in (0.001, 0.003):
            speech = self.speech * 0.1 + self.noise * floor
            results.append(analyze(self.background * floor, speech, 60))
        self.assertGreater(results[1]["strength"], results[0]["strength"])
        with self.assertRaisesRegex(ValueError, "Речь слишком слабо выделяется"):
            analyze(self.background * 0.018, self.speech * 0.1 + self.noise * 0.018, 60)
