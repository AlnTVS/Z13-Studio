import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import microphone as m
from mic_service import physical


class SettingsTest(unittest.TestCase):
    def test_preset_keeps_selected_engine_and_device(self):
        old = dict(m.DEFAULTS, compute='npu', source='alsa_input.usb', enabled=True)
        for name, values in m.PRESETS.items():
            state = m.adjusted(old, dict(preset=name))
            self.assertEqual(tuple(state[k] for k in m.TUNING), values)
            self.assertEqual(state['source'], old['source'])
            self.assertEqual(state['compute'], 'npu')
            self.assertTrue(state['enabled'])
            self.assertEqual(m.adjusted(state,dict(gain=0))['preset'], 'custom')

    def test_never_selects_self_or_an_output(self):
        for bad in [m.SOURCE, "sink.monitor", "a\0b"]:
            self.assertEqual(m.adjusted(m.DEFAULTS, {"source":bad})["source"], "")
        names = [m.SOURCE, "out.monitor", "other", "real"]
        items = [dict(name=n,description=n,properties={"node.virtual": n=="other"}) for n in names]
        self.assertEqual(physical(items), {"real":"real"})

    def test_clamp_and_invalid_data(self):
        result = m.adjusted(m.DEFAULTS, dict(gain=999, threshold=-4, strength=102, enabled=1, algorithm="none", extra=True))
        self.assertEqual((result["gain"],result["threshold"],result["strength"]), (18,0,100))
        self.assertFalse(result["enabled"])
        self.assertNotIn("extra",result)
        self.assertEqual(result["algorithm"],"rnnoise")

    def test_config_round_trip_no_preview_or_default_stored(self):
        with tempfile.TemporaryDirectory() as td, patch.object(m,'SETTINGS',Path(td)/'settings.json'), patch.object(m,'START',Path(td)/'startup.desktop'):
            for on in (True,False):
                state = m.adjusted(m.DEFAULTS, dict(gain=-3,autostart=on,listen=True,default=True))
                m.save(state)
                self.assertEqual(m.load(),state)
                self.assertNotIn("listen",m.load())
                self.assertNotIn("default",m.load())
                self.assertEqual(m.START.exists(),on)
                self.assertEqual(m.SETTINGS.stat().st_mode & 0o077,0)

    def test_dry_run_never_starts_audio(self):
        with patch.object(m,'request',side_effect=AssertionError):
            client=m.Microphone(dry_run=True)
            client.refresh()
            client.toggle()
            client.update(listen=True,preset='street')
            self.assertFalse(client.snapshot()['listen'])
            self.assertTrue(client.snapshot()['enabled'])
            client.close()

    def test_client_does_not_overwrite_unrelated_changes(self):
        client = m.Microphone(dry_run=True)
        client.dry_run = False
        client.update(enabled=True)
        changes = client.pending["settings"]
        self.assertEqual(changes, {"enabled":True})
        self.assertEqual(m.adjusted(dict(m.DEFAULTS,gain=7),changes)["gain"],7)
        client.update(preset="cafe")
        client.update(gain=-3)
        latest = m.adjusted(m.DEFAULTS,client.pending["settings"])
        self.assertEqual((latest["preset"],latest["gain"],latest["threshold"]),("custom",-3,m.PRESETS["cafe"][2]))
