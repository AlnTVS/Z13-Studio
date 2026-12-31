"""Lighting configuration, scoped automation, and signal analysis regressions."""

import json
import math
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from z13backend import AUDIO_PALETTE, DEFAULT_EFFECT, Engine, _AudioCapture, _AudioReactive, _audio_features


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "config.json"
        self.worker = mock.patch.object(Engine, "_run", return_value=None)
        self.worker.start()
        self.addCleanup(self.worker.stop)

    def engine(self):
        engine = Engine(self.path, dry_run=True)
        self.addCleanup(engine.close)
        return engine

    def test_partial_update_persists_and_snapshot_is_independent(self):
        engine = self.engine()
        engine.update({"manual": {"lightbar": {"color": "#12ab34"}}})
        snapshot = engine.snapshot()
        snapshot["manual"]["lightbar"]["color"] = "#000000"
        self.assertEqual(self.engine().snapshot()["manual"]["lightbar"]["color"], "#12AB34")
        self.assertEqual(engine.snapshot()["manual"]["lightbar"]["color"], "#12AB34")
        self.assertEqual(engine.snapshot()["manual"]["keyboard"], DEFAULT_EFFECT)

    def test_invalid_update_preserves_previous_file(self):
        engine = self.engine()
        engine.update({"manual": {"keyboard": {"color": "#123456"}}})
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            engine.update({"manual": {"keyboard": {"color": "$(false)"}}})
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(engine.snapshot()["manual"]["keyboard"]["color"], "#123456")

    def test_corrupt_config_is_reported_without_overwrite(self):
        self.path.write_text("{broken")
        engine = self.engine()
        self.assertTrue(engine.snapshot()["status"]["config_error"])
        self.assertEqual(self.path.read_text(), "{broken")
        engine.update({"manual": {"keyboard": {"color": "#ABCDEF"}}})
        self.assertIsNone(engine.snapshot()["status"]["config_error"])
        self.assertEqual(json.loads(self.path.read_text())["manual"]["keyboard"]["color"], "#ABCDEF")

    def test_legacy_migration_preserves_scope_and_old_audio_mode(self):
        old = {
            "version": 1,
            "manual": {"target": "keyboard", "mode": "breathe", "color": "#ABCDEF"},
            "presets": [{"id": "p", "name": "Полоса", "effect": {"target": "lightbar", "color": "#01FAAB"}}],
            "automation": True,
            "audio": {"enabled": True, "preset": "p", "threshold": 43, "source": "microphone"},
            "rules": [{"id": "r", "enabled": True, "process": "firefox", "preset": "p"}],
        }
        self.path.write_text(json.dumps(old))
        with mock.patch("z13backend._Hardware.current", return_value={
            "lightbar": {**DEFAULT_EFFECT, "color": "#123456", "brightness": "low"},
        }):
            engine = self.engine()
        snapshot = engine.snapshot()
        self.assertEqual(snapshot["manual"]["keyboard"]["mode"], "breathe")
        self.assertEqual(snapshot["manual"]["lightbar"]["color"], "#123456")
        self.assertEqual(set(snapshot["presets"][0]["effects"]), {"lightbar"})
        self.assertEqual(snapshot["audio"], {**old["audio"], "mode": "preset", "target": "all"})
        self.assertEqual(snapshot["rules"], old["rules"])
        self.assertEqual(json.loads(self.path.read_text()), old)
        engine.update({"audio": {"threshold": 44}})
        self.assertEqual(json.loads(self.path.read_text())["version"], 2)

    def test_apply_one_zone_preserves_other_and_both_persist_after_restart(self):
        keyboard = {**DEFAULT_EFFECT, "mode": "rainbow", "brightness": "low"}
        lightbar = {**DEFAULT_EFFECT, "mode": "breathe", "color": "#3145FD", "brightness": "high"}
        engine = self.engine()
        with mock.patch("z13backend._command", return_value="") as command:
            engine.apply(effects={"keyboard": keyboard, "lightbar": lightbar})
            commands = [args[0][0] for args in command.call_args_list if args[0][0][1] == "apply"]
            self.assertEqual([cmd[3] for cmd in commands], ["keyboard", "lightbar"])
            command.reset_mock()
            keyboard["color"] = "#DC5310"
            engine.apply(effects={"keyboard": keyboard})
            commands = [args[0][0] for args in command.call_args_list if args[0][0][1] == "apply"]
            self.assertEqual([cmd[3] for cmd in commands], ["keyboard"])
        self.assertEqual(engine.snapshot()["status"]["current"]["lightbar"], lightbar)
        self.assertEqual(self.engine().snapshot()["manual"], {"keyboard": keyboard, "lightbar": lightbar})

    def test_partial_hardware_failure_commits_only_changed_zone(self):
        engine = self.engine()

        def run(args, timeout):
            if args[1] == "apply" and args[3] == "lightbar":
                raise RuntimeError("Device busy")
            return ""

        effect = {**DEFAULT_EFFECT, "color": "#DCF610"}
        with mock.patch("z13backend._command", side_effect=run):
            with self.assertRaisesRegex(RuntimeError, "Device busy"):
                engine.apply(effects={"keyboard": effect, "lightbar": effect})
        self.assertEqual(self.engine().snapshot()["manual"], {"keyboard": effect, "lightbar": DEFAULT_EFFECT})

    def test_manual_zone_can_override_automation_without_interrupting_other_zone(self):
        engine = self.engine()
        engine.update({"automation": True})
        keyboard = {**DEFAULT_EFFECT, "color": "#19C9FF"}
        lightbar = {**DEFAULT_EFFECT, "color": "#FF2700"}
        engine._hardware.paths = {"keyboard": "/dev/hidraw4", "lightbar": "/dev/hidraw9"}
        with mock.patch("z13backend._command", return_value="") as command:
            engine.apply(effects={"keyboard": keyboard, "lightbar": lightbar})
            engine.update({"automation": True})
            reactive = {**DEFAULT_EFFECT, "color": "#1EA6C5"}
            engine._switch({"lightbar": ("reactive", None, None, reactive)}, engine.snapshot()["manual"])
            command.reset_mock()
            engine.apply(effects={"keyboard": keyboard})
            writes = [args[0][0] for args in command.call_args_list if args[0][0][1] == "apply"]
            self.assertEqual([cmd[3] for cmd in writes], ["keyboard"])
            self.assertEqual(engine.snapshot()["held_zones"], ["keyboard"])
            self.assertEqual(engine.snapshot()["status"]["current"]["lightbar"], reactive)
            engine._switch({}, engine.snapshot()["manual"])
        self.assertEqual(engine.snapshot()["status"]["current"]["lightbar"], lightbar)

    def test_audio_command_gap_starts_after_slow_write(self):
        engine = self.engine()
        time_now = 20.0

        def write(zone, effect, *, temporary):
            nonlocal time_now
            time_now += 0.37

        current = engine.snapshot()["manual"]
        both = {zone: ("reactive", None, None, DEFAULT_EFFECT) for zone in current}
        with mock.patch.object(engine._hardware, "write", side_effect=write) as writer:
            with mock.patch("z13backend.time.monotonic", side_effect=lambda: time_now):
                engine._switch(both, current)
                engine._switch(both, current)
                self.assertEqual([call.args[0] for call in writer.call_args_list], ["keyboard"])
                time_now += 0.15
                engine._switch(both, current)
                self.assertEqual([call.args[0] for call in writer.call_args_list], ["keyboard", "lightbar"])


class AudioSignalTests(unittest.TestCase):
    @staticmethod
    def tone(frequency, amplitude):
        frames = [round(amplitude * 32767 * math.sin(math.tau * frequency * i / 16000)) for i in range(1024)]
        return [sample for value in frames for sample in (value, -value)]

    def test_equal_level_tones_have_different_colors_and_level_changes_brightness(self):
        options = {"threshold": 35}

        def effect(frequency, amplitude):
            data = _audio_features(self.tone(frequency, amplitude))
            return data, _AudioReactive().tick(options, "output", *data, now=0.1)

        bass, bass_effect = effect(125, 0.4)
        treble, treble_effect = effect(4000, 0.4)
        self.assertAlmostEqual(bass[0], treble[0], delta=0.1)
        self.assertEqual(bass_effect["color"], AUDIO_PALETTE[0])
        self.assertEqual(treble_effect["color"], AUDIO_PALETTE[2])
        self.assertEqual(bass_effect["brightness"], "high")
        self.assertEqual(effect(125, 0.03)[1]["brightness"], "low")

    def test_silence_fades_to_off_and_source_loss_releases_effect(self):
        mapper = _AudioReactive()
        options = {"threshold": 35}
        self.assertEqual(mapper.tick(options, "output", 91, (1, 0, 0), 0.1)["brightness"], "high")
        self.assertEqual(mapper.tick(options, "output", 0, (0, 0, 0), 0.15)["brightness"], "medium")
        effect = mapper.tick(options, "output", 0, (0, 0, 0), 0.45)
        self.assertEqual(effect["mode"], "off")
        self.assertIsNone(mapper.tick(options, None, None, None, 0.5))

    def test_silence_reaches_off_at_the_lowest_threshold(self):
        mapper = _AudioReactive()
        options = {"threshold": 1}
        mapper.tick(options, "output", 91, (1, 0, 0), 0.1)
        for frame in range(2, 20):
            effect = mapper.tick(options, "output", 0, (0, 0, 0), frame / 10)
        self.assertEqual(effect["brightness"], "off")

    def test_capture_rejects_an_implicitly_moved_recording_stream(self):
        capture = _AudioCapture()
        capture.process = mock.Mock(pid=45)
        capture._source_index = 501
        rows = [{"properties": {"application.process.id": "45"}, "source": 505}]
        with mock.patch.object(capture, "_pulse_rows", return_value=rows):
            with self.assertRaisesRegex(RuntimeError, "другому аудиоустройству"):
                capture._verify_stream(1.0)


if __name__ == "__main__":
    unittest.main()
