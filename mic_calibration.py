"""Estimate microphone settings and render a local calibration preview."""

import math
from numbers import Integral

import numpy as np

from mic_dsp import DSP, FRAME_SIZE, SAMPLE_RATE, _RNNoise

SILENCE_SECONDS = 3
SPEECH_SECONDS = 5
_MIN_VOICE_FRAMES = 40
_MIN_SNR_DB = 8.0
_PEAK_TARGET = 0.63
_MAX_BOOST = 10 ** (6 / 20)


def _frames(audio, seconds):
    if (not isinstance(audio, np.ndarray) or audio.dtype != np.float32
            or audio.shape != (SAMPLE_RATE * seconds,)
            or not np.isfinite(audio).all() or np.max(np.abs(audio)) > 1):
        raise ValueError("Некорректная запись микрофона. Повторите калибровку.")
    return audio.reshape(-1, FRAME_SIZE)


def _check_volume(volume):
    if isinstance(volume, bool) or not isinstance(volume, Integral) or not 1 <= volume <= 65536:
        raise ValueError("Проверьте уровень физического входа микрофона и повторите калибровку.")


def _check_cancel(stop):
    if stop is not None and stop.is_set():
        raise InterruptedError("Калибровка отменена")


def _voice_probabilities(background, speech, stop):
    def probabilities(frames):
        for frame in frames:
            _check_cancel(stop)
            yield detector.process(frame)[1]

    try:
        detector = _RNNoise()
    except (OSError, AttributeError, RuntimeError) as error:
        raise ValueError("Не удалось запустить распознавание речи RNNoise.") from error
    try:
        # Keep the detector's history across the recordings so background
        # analysis also warms it up before the speech sample.
        noise_vad = np.fromiter(probabilities(background),
                                dtype=np.float32, count=len(background))
        speech_vad = np.fromiter(probabilities(speech),
                                 dtype=np.float32, count=len(speech))
    finally:
        detector.close()
    return noise_vad, speech_vad


def _rms(frames):
    return np.sqrt(np.mean(np.square(frames), axis=1))


def analyze(silence, speech, physical_volume, *, stop=None):
    """Recommend hardware volume and two DSP settings, or raise ValueError."""
    _check_volume(physical_volume)
    background = _frames(silence, SILENCE_SECONDS)
    foreground = _frames(speech, SPEECH_SECONDS)
    noise_vad, speech_vad = _voice_probabilities(background, foreground, stop)
    noise_rms = max(1e-5, float(np.percentile(_rms(background), 90)))
    speech_rms = _rms(foreground)

    candidates = (speech_vad >= 0.6) & (speech_rms >= 1e-4)
    if np.count_nonzero(candidates) < _MIN_VOICE_FRAMES:
        raise ValueError("Речь не обнаружена. Проверьте микрофон и повторите фразу.")
    voiced_rms = float(np.percentile(speech_rms[candidates], 75))
    snr_db = 20 * math.log10(voiced_rms / noise_rms)
    if snr_db < _MIN_SNR_DB:
        raise ValueError("Речь слишком слабо выделяется на фоне. Повторите калибровку в более тихом месте.")
    voiced = candidates & (speech_rms >= 1.5 * noise_rms)
    if np.count_nonzero(voiced) < _MIN_VOICE_FRAMES:
        raise ValueError("Речь слишком короткая. Повторите всю фразу.")
    # RNNoise may accept a steady tone as voiced. Speech varies in level
    # across its voiced frames even when an automatic level control is active.
    low_rms, high_rms = np.percentile(speech_rms[voiced], [10, 90])
    if high_rms < 1.4 * low_rms:
        raise ValueError("Речь не обнаружена. Проверьте микрофон и повторите фразу.")

    peak = max(float(np.max(np.abs(silence))), float(np.max(np.abs(speech))))
    linear_gain = min(_MAX_BOOST, 0.10 / voiced_rms, _PEAK_TARGET / peak)
    # PulseAudio's software volume uses a cubic mapping to linear amplitude.
    # Round down so the integer recommendation preserves the predicted margin.
    if physical_volume == 1 and peak > _PEAK_TARGET:
        raise ValueError("Сигнал слишком громкий даже при минимальном уровне. "
                         "Увеличьте расстояние до микрофона и повторите калибровку.")
    volume = max(1, min(100, math.floor(physical_volume * math.cbrt(linear_gain))))
    strength = float(np.clip(95 - 1.5 * (snr_db - _MIN_SNR_DB), 35, 95))
    noise_probability = float(np.percentile(noise_vad[10:], 95))
    voice_probability = float(np.percentile(speech_vad[voiced], 25))
    threshold = float(np.clip(50 * (noise_probability + voice_probability), 25, 70))
    return dict(physical_volume=volume, strength=round(strength), threshold=round(threshold))


def preview(speech, physical_volume, recommendation, settings, *, stop=None):
    """Render the recommended settings through the same DSP on CPU."""
    _check_volume(physical_volume)
    volume = recommendation["physical_volume"]
    _check_volume(volume)
    frames = _frames(speech, SPEECH_SECONDS)
    gain = (volume / physical_volume) ** 3
    settings = {**settings, "enabled": True, "strength": recommendation["strength"],
                "threshold": recommendation["threshold"]}

    _check_cancel(stop)
    dsp = DSP(settings, stop=stop)
    try:
        # Both supported CPU filters have the same two-frame latency. Flush
        # their tail and omit the leading padding in the returned preview.
        delay = _RNNoise.delay_frames
        predicted = np.zeros((len(frames) + delay, FRAME_SIZE), dtype=np.float32)
        np.multiply(frames, gain, out=predicted[:len(frames)])
        np.clip(predicted, -1, 1, out=predicted)
        output = np.empty_like(predicted)
        for i, frame in enumerate(predicted):
            _check_cancel(stop)
            output[i] = dsp.process(frame)
            if dsp.error:
                raise RuntimeError("Не удалось обработать пример. Проверьте выбранный алгоритм.")
        return output[delay:].reshape(-1).copy()
    finally:
        dsp.close()
