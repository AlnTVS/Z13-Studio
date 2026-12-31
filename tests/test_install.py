import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import gi

gi.require_version('GioUnix', '2.0')
from gi.repository import GioUnix

SPEC = importlib.util.spec_from_file_location('z13_installer', Path(__file__).resolve().parents[1]/'install.py')
installer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(installer)


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.source = self.base/'source'
        self.source.mkdir()
        (self.source/'assets').mkdir()
        for name in installer.SOURCE_FILES:
            (self.source/name).write_text('# source\n')
        (self.source/'z13_studio.py').write_text('import json, sys; print(json.dumps(sys.argv[1:]))')
        (self.source/installer.ICON).write_text('<svg/>')
        (self.source/'README.md').write_text('README')
        # Unrelated files must never be copied, even under optional module directories.
        for directory in ('vendor/deepfilter', 'npu_files'):
            (self.source/directory).mkdir(parents=True)
            (self.source/directory/'private.txt').write_text('private')
        self.prefix = self.base/"prefix ' space $dollar `literal` %value \"quote\" \\slash"
        self.env = {
            'HOME': str(self.base/'home'),
            'XDG_CONFIG_HOME': str(self.base/'config'),
            'XDG_STATE_HOME': str(self.base/'state'),
            'XDG_RUNTIME_DIR': str(self.base/'runtime'),
        }

    def invoke(self, *args, check=True):
        def fake_build(root, output):
            output.write_bytes(b'local bridge')
        with mock.patch.object(installer, 'ROOT', self.source), \
             mock.patch.object(installer, 'check') as check_mock, \
             mock.patch.object(installer, 'build_bridge', side_effect=fake_build), \
             mock.patch.object(installer.shutil, 'which', return_value=None), \
             mock.patch.object(sys, 'argv', ['install.py', '--prefix', str(self.prefix), *args]), \
             mock.patch.dict(os.environ, self.env), contextlib.redirect_stdout(io.StringIO()) as output:
            installer.main()
            return output.getvalue(), check_mock.call_count

    def test_install_runs_outside_source_and_quotes_paths(self):
        _, checked = self.invoke()
        self.assertEqual(checked, 1)
        result = subprocess.run([str(self.prefix/'bin/z13-studio'), '--example', 'hello world', '$literal'],
                                cwd='/tmp', capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(result.stdout), ['--example', 'hello world', '$literal'])
        app = self.prefix/'share/z13-studio'
        for name in installer.SOURCE_FILES:
            self.assertTrue((app/name).is_file())
        self.assertEqual((app/'mic_pipewire.so').read_bytes(), b'local bridge')
        self.assertFalse((app/'vendor').exists())
        self.assertFalse((app/'npu_files').exists())
        self.assertEqual(json.loads((app/'runtime_features.json').read_text()),
                         {'deepfilter': False, 'npu': False})
        desktop_file = self.prefix/'share/applications'/f'{installer.APP_ID}.desktop'
        desktop = desktop_file.read_text()
        self.assertIn('Terminal=false', desktop)
        self.assertIn('%%value', desktop)
        self.assertIn('\\$dollar', desktop)
        info = GioUnix.DesktopAppInfo.new_from_filename(str(desktop_file))
        self.assertEqual(info.get_executable(), '/usr/bin/python3')

    def test_dry_run_has_no_side_effects(self):
        output, checked = self.invoke('--dry-run', '--autostart', '--bind-armoury-button')
        self.assertEqual(checked, 0)
        self.assertIn('mic_pipewire.so', output)
        self.assertFalse(self.prefix.exists())
        self.assertFalse((self.base/'config').exists())

    def test_optional_modules_are_explicit_and_bounded(self):
        plugin = self.base/'plugin.so'
        plugin.write_bytes(b'plugin')
        npu = self.base/'npu'
        npu.mkdir()
        for name in (*installer.NPU_FILES, 'private.txt'):
            (npu/name).write_text(name)
        self.invoke('--with-deepfilter', str(plugin), '--with-npu', str(npu))
        app = self.prefix/'share/z13-studio'
        self.assertEqual((app/'vendor/deepfilter/libdeep_filter_ladspa.so').read_bytes(), b'plugin')
        self.assertEqual({p.name for p in (app/'npu_files').iterdir()}, set(installer.NPU_FILES))
        self.assertEqual(json.loads((app/'runtime_features.json').read_text()),
                         {'deepfilter': True, 'npu': True})
        # Upgrades leave pre-existing files alone and deactivate unrequested engines.
        self.invoke()
        self.assertTrue((app/'vendor/deepfilter/libdeep_filter_ladspa.so').exists())
        self.assertEqual(json.loads((app/'runtime_features.json').read_text()),
                         {'deepfilter': False, 'npu': False})
        (npu/installer.NPU_FILES[0]).unlink()
        (npu/installer.NPU_FILES[0]).symlink_to(plugin)
        with self.assertRaises(SystemExit):
            self.invoke('--dry-run', '--with-npu', str(npu))

    def test_button_uses_fake_systemctl_and_restores(self):
        fakebin = self.base/'fakebin'
        fakebin.mkdir()
        log = self.base/'calls'
        systemctl = fakebin/'systemctl'
        systemctl.write_text("""#!/bin/sh
printf '%s\\n' "$*" >> "$CALL_LOG"
case "$2" in
 show) printf 'LoadState=loaded\\nActiveState=active\\nUnitFileState=enabled\\n' ;;
 cat) printf '[Service]\\n' ;;
esac
""")
        systemctl.chmod(0o755)
        self.env.update(PATH=str(fakebin)+':/usr/bin:/bin', CALL_LOG=str(log))
        self.invoke('--autostart', '--bind-armoury-button')
        restore = self.base/'state/z13-studio/armoury-button-restore.json'
        self.assertEqual(json.loads(restore.read_text()), {'unmask': True, 'start': True})
        self.assertTrue((self.base/'config/autostart'/f'{installer.APP_ID}.desktop').is_file())
        self.invoke('--restore-armoury-button')
        calls = log.read_text()
        for command in ('mask --now z13gui.service', 'unmask z13gui.service', 'start z13gui.service'):
            self.assertIn(command, calls)
        self.assertFalse(restore.exists())


if __name__ == '__main__':
    unittest.main()
