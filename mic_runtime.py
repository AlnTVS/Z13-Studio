"""Prepare slow native engines off the audio path; keep emitting RNNoise meanwhile."""
from mic_dsp import DSP
from mic_accel import Denoiser


def build(cfg):
    external = None
    if cfg["compute"] == "npu" and cfg["algorithm"] == "rnnoise":
        external = Denoiser()
    try:
        return DSP(cfg, denoiser=external), external
    except Exception:
        if external:
            external.close()
        raise


def discard(future):
    if not future.cancelled() and future.exception() is None:
        future.result()[0].close()


class Processor:
    def __init__(self, executor, cfg):
        self.executor = executor
        self.pending = self.external = None
        self.problem = ""
        self.dsp = DSP({**cfg, "algorithm":"rnnoise"})
        self.previous = cfg
        if cfg["compute"]=="npu" and cfg["algorithm"]!="rnnoise":
            self.problem = "На NPU доступен только RNNoise. DeepFilterNet работает на CPU"
        if cfg["algorithm"]=="deepfilter" or cfg["compute"]=="npu":
            self.pending = executor.submit(build, cfg)

    def process(self, cfg, frame):
        if self.pending and self.pending.done():
            try:
                new, self.external = self.pending.result()
                self.dsp.close()
                self.dsp = new
                self.previous = None
            except Exception as e:
                self.problem = f"{e}. Включён RNNoise на CPU"
            self.pending = None
        if cfg is not self.previous:
            self.dsp.configure({**cfg, "algorithm":"rnnoise"} if self.pending else cfg)
            self.previous = cfg
        audio = self.dsp.process(frame)
        self.actual = "DeepFilterNet 3" if self.dsp.algorithm=="deepfilter" else "RNNoise"
        self.actual += " · NPU + CPU" if self.external and not self.dsp.error else " · CPU"
        if self.pending:
            self.actual += " (загрузка выбранного режима)"
        self.error = self.dsp.error or self.problem
        return audio

    def close(self):
        if self.pending:
            self.pending.add_done_callback(discard)
            self.pending.cancel()
        self.dsp.close()
