"""Microphone controls against a local mixer double. No audio devices or login changes."""
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import microphone as m
import mic_service as service
from mic_session import Calibration, Input


class ControlsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.enterContext(patch.object(m, "SETTINGS", root/"microphone.json"))
        self.enterContext(patch.object(m, "START", root/"autostart.desktop"))
        self.enterContext(patch.object(service, "SETTINGS", m.SETTINGS))
        self.enterContext(patch.object(service, "npu_support", return_value=(False, "test")))
        self.enterContext(patch.object(service, "pulse", self.mixer))
        self.source = dict(name="usb", description="USB", properties={}, index=9,
                           active_port="usb-1", mute=False,
                           volume={"L":{"value":65536}, "R":{"value":32768}})
        self.writes = []
        self.s = service.Service()
        self.addCleanup(self.s.executor.shutdown)
        self.target = dict(physical_source="usb", physical_id=[9, "usb-1"])

    def mixer(self, *args):
        if args == ("get-default-source",):
            return m.SOURCE
        if args == ("-f", "json", "list", "sources"):
            return json.dumps([self.source, dict(self.source, name=m.SOURCE, index=7)])
        self.assertEqual(args[:2], ("set-source-volume", "9"))
        self.writes.append(tuple(map(int, args[2:])))
        for channel, value in zip(self.source["volume"].values(), self.writes[-1], strict=True):
            channel["value"] = value

    def ready(self, level=70):
        session = self.s.calibration
        session.device = self.s.input
        session.audio = b"example"
        session.expires = time.monotonic() + 90
        values = dict(physical_volume=level, strength=88, threshold=38)
        session.status = m.calibration_status("ready", "", 1., values)
        return session

    def test_selected_input_balance_and_external_levels(self):
        d = self.s.handle(dict(self.target, physical_volume=50))
        self.assertEqual(self.writes, [(32768, 16384)])
        self.assertEqual((d["physical_volume"], d["gain"], d["default"]), (50, 0, True))
        self.assertFalse(m.SETTINGS.exists())
        self.source["volume"]["L"]["value"] = 72090
        d = self.s.handle(dict(refresh=True))
        self.assertEqual(d["physical_volume"], 110)
        self.ready(100)
        self.s.handle(dict(calibrate="apply"))
        self.assertEqual(self.writes[-1][0], 65536)

    def test_source_replaced_before_dispatch(self):
        for change in (dict(index=15), dict(active_port="usb-2"), dict(name="usb2")):
            with self.subTest(change=change), patch.dict(self.source, change):
                with self.assertRaises(RuntimeError):
                    self.s.handle(dict(self.target, physical_volume=66))
                with patch.object(Calibration, "_launch") as launch:
                    d = self.s.handle(dict(self.target, calibrate="start"))
                    self.assertEqual(d["calibration"]["stage"], "error")
                    launch.assert_not_called()
        self.assertFalse(self.writes)

    def test_reject_muted_input_cancel_on_mixer_change_and_expiry(self):
        self.source["mute"] = True
        d = self.s.handle(dict(self.target, calibrate="start"))
        self.assertEqual(d["calibration"]["stage"], "error")
        self.source["mute"] = False
        session = self.ready()
        d = self.s.handle(dict(calibrate="apply"))
        self.assertEqual(d["calibration"]["stage"], "error")
        self.assertIsNone(session.audio)
        self.assertFalse(self.writes)
        self.ready().expires = 0
        self.s.handle({})
        self.assertIsNone(session.audio)
        self.assertIsNone(session.device)

    def test_cancel_releases_audio_and_stale_worker_cannot_republish(self):
        session = self.ready()
        token = session.stop
        self.s.handle(dict(calibrate="cancel"))
        session._publish(token, m.calibration_status("ready"), b"stale")
        self.assertFalse(self.writes)
        self.assertIsNone(session.audio)
        self.assertEqual(session.status["stage"], "idle")
        self.assertFalse(m.SETTINGS.exists())

    def test_rollback_on_config_failure(self):
        session = self.ready()
        with patch.object(service, "save", side_effect=OSError("disk full")):
            d = self.s.handle(dict(calibrate="apply"))
        self.assertEqual(self.writes[-1], (65536,32768))
        self.assertEqual(d["strength"], m.DEFAULTS["strength"])
        self.assertIsNone(session.audio)
        self.assertEqual(d["calibration"]["stage"], "error")

    def test_preset_restart_and_recall_only_processing_fields(self):
        profile = dict(algorithm="deepfilter", compute="cpu", strength=83, threshold=40,
                       echo=True, gain=8, agc=True)
        m.START.write_text("unchanged")
        result = self.s.handle(dict(settings=profile, save_preset=" Студия "))
        uid = result["preset"]
        self.assertEqual(result["user_presets"], {uid:"Студия"})
        self.s.handle(dict(settings=dict(compute="auto", preset="home", source="usb", enabled=True)))
        self.s.settings = m.load()
        d = self.s.handle(dict(settings=dict(preset=uid)))
        self.assertEqual({k:d[k] for k in m.PROFILE_KEYS}, profile)
        self.assertTrue(d["default"] and d["enabled"])
        self.assertEqual(d["source"], "usb")
        self.assertFalse(self.writes)
        self.assertEqual(m.START.read_text(), "unchanged")
        self.assertEqual(self.s.handle(dict(settings=dict(gain=2)))["preset"], "custom")
        self.assertEqual(m.load()["saved_presets"][uid]["gain"], 8)
        for name in ("", "Дом", "студия", "x"*49, "a\nb"):
            with self.assertRaises(ValueError):
                self.s.handle(dict(save_preset=name))

    def test_batched_saves_keep_their_own_values(self):
        client = m.Microphone(dry_run=True)
        client.dry_run = False
        client.update(gain=4)
        client.update(save_preset="Первый")
        client.update(gain=7)
        client.update(save_preset="Второй")
        for command in client.commands:
            self.s.handle(command)
        self.assertEqual([x["gain"] for x in m.load()["saved_presets"].values()], [4,7])

    def test_shutdown_drains_cancel_after_inflight_request(self):
        started, release = threading.Event(), threading.Event()
        actions = []
        def request(msg):
            action = msg.get("calibrate")
            if action:
                actions.append(action)
            if action == "start":
                started.set()
                release.wait(timeout=2)
            return m.initial(m.DEFAULTS)
        with patch.object(m, "request", request), patch.object(m, "SOCKET", m.SETTINGS):
            m.SETTINGS.write_text("{}")
            client = m.Microphone()
            client.update(calibrate="start", **self.target)
            self.assertTrue(started.wait(timeout=2))
            threading.Timer(.05, release.set).start()
            client.close()
            self.assertEqual(actions, ["start","cancel"])
            self.assertFalse(client.thread.is_alive())
