"""Tests for the quick panel's display-independent behavior."""

from copy import deepcopy
from types import SimpleNamespace
import unittest

from quick_panel import audio_toggle_patch, brightness_effect, panel_geometry
from z13backend import DEFAULT_EFFECT, DEFAULT_SETTINGS


class QuickPanelTests(unittest.TestCase):
    def test_positions_on_an_offset_monitor(self):
        area = SimpleNamespace(x=-1920, y=240, width=1920, height=1200)
        self.assertEqual(panel_geometry(area, 342, 570), (-354, 555, 342, 570))

    def test_clamps_to_small_monitor(self):
        area = SimpleNamespace(x=100, y=300, width=340, height=480)
        self.assertEqual(panel_geometry(area, 342, 570), (112, 312, 316, 456))

    def test_hiding_a_zone_preserves_its_effect_for_restoration(self):
        original = {**DEFAULT_EFFECT, "mode": "breathe", "color": "#01A2B3"}
        hidden = brightness_effect(original, "off")
        self.assertEqual(hidden, {**original, "brightness": "off"})
        self.assertEqual(brightness_effect(hidden, "high"), {**original, "brightness": "high"})
        off = {**original, "mode": "off", "brightness": "off"}
        self.assertEqual(brightness_effect(off, "off"), off)
        self.assertEqual(brightness_effect(off, "low"), {**original, "mode": "static", "brightness": "low"})

    def test_reactive_audio_releases_only_its_target(self):
        state = deepcopy(DEFAULT_SETTINGS)
        state["audio"]["target"] = "lightbar"
        state["held_zones"] = ["keyboard", "lightbar"]
        self.assertEqual(audio_toggle_patch(state, True), {
            "audio": {"enabled": True}, "automation": True, "held_zones": ["keyboard"],
        })
        self.assertEqual(audio_toggle_patch(state, False), {"audio": {"enabled": False}})

    def test_threshold_audio_requires_a_preset_and_releases_its_zones(self):
        state = deepcopy(DEFAULT_SETTINGS)
        state["audio"].update(mode="preset", preset="missing")
        with self.assertRaisesRegex(ValueError, "Выберите пресет"):
            audio_toggle_patch(state, True)
        state["presets"] = [{"id": "one", "effects": {"keyboard": DEFAULT_EFFECT}}]
        state["held_zones"] = ["keyboard", "lightbar"]
        state["audio"]["preset"] = "one"
        self.assertEqual(audio_toggle_patch(state, True)["held_zones"], ["lightbar"])
