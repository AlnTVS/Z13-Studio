#!/usr/bin/env python3
"""Install the desktop application for the current user, without sudo."""
import argparse
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile

APP_ID = 'io.github.z13studio.Z13Studio'
ROOT = Path(__file__).resolve().parent
MODULES = (
    'z13_studio.py', 'z13backend.py', 'power_page.py', 'power_backend.py',
    'monitor_page.py', 'monitor_backend.py', 'quick_panel.py', 'tray.py',
    'armoury_button.py', 'microphone.py', 'microphone_page.py', 'mic_service.py',
    'mic_runtime.py', 'mic_accel.py', 'mic_dsp.py', 'npu_backend.py',
    'mic_calibration.py', 'mic_session.py',
)
SOURCE_FILES = (*MODULES, 'mic_pipewire.cpp')
DOCUMENTS = ('README.md', 'QA.md', 'INSTALL.md', 'UNINSTALL.md', 'LICENSE', 'THIRD_PARTY.md')
NPU_FILES = ('libz13-rnnoise-npu.so', 'aie.xclbin', 'insts_main_sequence.bin')


def build_bridge(root, output):
    """Build against the target system's PipeWire and WebRTC libraries."""
    try:
        flags = subprocess.check_output(
            ['pkg-config', '--cflags', '--libs', 'libpipewire-0.3',
             'webrtc-audio-processing-1'], text=True)
        compiler = shlex.split(os.environ.get('CXX', 'c++'))
        subprocess.run([*compiler, '-std=gnu++17', '-O2', '-Wall', '-fPIC', '-shared',
                        str(root/'mic_pipewire.cpp'), '-o', str(output),
                        *shlex.split(flags), '-Wl,-z,defs'], check=True)
    except (OSError, subprocess.CalledProcessError) as error:
        raise SystemExit('Не удалось собрать мост PipeWire. Проверьте C++ компилятор, '
                         'pkg-config и заголовки PipeWire и WebRTC.') from error


def optional_files(deepfilter, npu):
    files = []
    if deepfilter:
        files.append((deepfilter, 'vendor/deepfilter/libdeep_filter_ladspa.so'))
    if npu:
        files.extend((npu/name, 'npu_files/' + name) for name in NPU_FILES)
    for source, _ in files:
        if source.is_symlink() or not source.is_file():
            raise SystemExit(f'Нет обычного файла дополнительного модуля: {source}')
    return files


ICON = f'assets/{APP_ID}.svg'
ARMOURY_UNIT = 'z13-studio-armoury-button.service'
LEGACY_UNIT = 'z13gui.service'


def check(bridge=None):
    p = subprocess.run(['/usr/bin/python3', '-c', "import gi, cairo; gi.require_version('Gtk','4.0'); from gi.repository import Gtk; assert Gtk.check_version(4,10,0) is None, 'Требуется GTK 4.10 или новее'"], capture_output=True, text=True)
    if p.returncode:
        raise SystemExit('Нужны GTK4, PyGObject и cairo для /usr/bin/python3. ' + p.stderr)
    probe = subprocess.run(['/usr/bin/python3', '-c',
        "import numpy, mic_dsp; mic_dsp._rnnoise_lib()"],
        cwd=ROOT, capture_output=True, text=True)
    if probe.returncode:
        raise SystemExit('Проверка микрофона не пройдена. Нужны python-numpy, rnnoise, '
                         'libpipewire и webrtc-audio-processing-1.\n' + probe.stderr)
    if bridge is None:
        with tempfile.TemporaryDirectory() as temporary:
            bridge = Path(temporary)/'mic_pipewire.so'
            build_bridge(ROOT, bridge)
            check_bridge(bridge)
    else:
        check_bridge(bridge)
    if not shutil.which('z13ctl'):
        print('Предупреждение: z13ctl не найден в PATH. Интерфейс откроется, управление устройством недоступно.')
    for tool in ('pactl', 'parec', 'paplay'):
        if not shutil.which(tool):
            print(f'Предупреждение: нет {tool}; отдельные функции звука будут недоступны.')


def check_bridge(bridge):
    probe = subprocess.run(['/usr/bin/python3', '-c',
        'import ctypes, sys; ctypes.CDLL(sys.argv[1])', str(bridge)],
        capture_output=True, text=True)
    if probe.returncode:
        raise SystemExit('Не удалось загрузить мост PipeWire. ' + probe.stderr)


def desktop_arg(path):
    argument = str(path).replace('\\', '\\\\').replace('"', '\\"')
    argument = argument.replace('`', '\\`').replace('$', '\\$').replace('%', '%%')
    # Desktop Entry string escaping is applied before command-line quoting.
    argument = argument.replace('\\', '\\\\').replace('\n', '\\n').replace('\r', '\\r').replace('\t', '\\t')
    return f'"{argument}"'


def systemd_arg(path):
    return '"' + str(path).replace('\\', '\\\\').replace('"', '\\"').replace('$', '$$').replace('%', '%%') + '"'


def user_path(variable, default):
    return Path(os.environ.get(variable) or Path.home() / default)


def user_systemctl(*args, check=True):
    return subprocess.run(['systemctl', '--user', *args], text=True, capture_output=True, check=check)


def write_private(path, content):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode='w', delete=False) as pending:
        pending.write(content)
    Path(pending.name).replace(path)


def install_armoury_button(app, launcher):
    # Save the original unit state once for an exact rollback even after upgrades.
    config = user_path('XDG_CONFIG_HOME', '.config')
    state = user_path('XDG_STATE_HOME', '.local/state') / 'z13-studio'
    state.mkdir(parents=True, exist_ok=True)
    restore_file = state / 'armoury-button-restore.json'
    first_setup = not restore_file.exists()
    newly_masked = False
    was_active = False
    if first_setup:
        old = user_systemctl('show', LEGACY_UNIT, '-p', 'LoadState', '-p', 'ActiveState',
                             '-p', 'UnitFileState', '-p', 'FragmentPath', '-p', 'DropInPaths', check=False)
        if not old.stdout:
            raise SystemExit(old.stderr.strip() or 'Не удалось прочитать состояние пользовательской службы z13gui.')
        unit = dict(line.split('=', 1) for line in old.stdout.splitlines() if '=' in line)
        was_active = unit.get('ActiveState') == 'active'
        original = user_systemctl('cat', LEGACY_UNIT, check=False)
        write_private(state / 'armoury-button-z13gui-original.txt', old.stdout + '\n' + original.stdout)
        newly_masked = unit.get('LoadState') == 'loaded' and not unit.get('UnitFileState', '').startswith('masked')
    units = config / 'systemd' / 'user'
    units.mkdir(parents=True, exist_ok=True)
    unit_file = units / ARMOURY_UNIT
    unit_file.write_text(
        '[Unit]\nDescription=Armoury Crate button for Z13 Studio\n'
        'PartOf=graphical-session.target\nAfter=z13ctl.socket\n'
        '\n[Service]\nType=simple\n'
        f'ExecStart=/usr/bin/python3 {systemd_arg(app / "armoury_button.py")} {systemd_arg(launcher)}\n'
        'Restart=on-failure\nRestartSec=2s\n'
        '\n[Install]\nWantedBy=graphical-session.target\n'
    )
    try:
        if first_setup:
            write_private(restore_file, json.dumps({'unmask': newly_masked, 'start': was_active}) + '\n')
        if newly_masked:
            user_systemctl('mask', '--now', LEGACY_UNIT)
        user_systemctl('daemon-reload')
        user_systemctl('enable', ARMOURY_UNIT)
        if user_systemctl('is-active', '--quiet', 'graphical-session.target', check=False).returncode == 0:
            user_systemctl('restart', ARMOURY_UNIT)
    except subprocess.CalledProcessError as error:
        if first_setup:
            try:
                restore_armoury_button()
            except subprocess.CalledProcessError:
                pass  # Keep the rollback record so it can be retried.
        raise SystemExit(error.stderr.strip() or str(error)) from error
    print(f'Кнопка Armoury Crate: {ARMOURY_UNIT}')


def restore_armoury_button():
    state = user_path('XDG_STATE_HOME', '.local/state') / 'z13-studio'
    restore_file = state / 'armoury-button-restore.json'
    if not restore_file.exists():
        return
    old = json.loads(restore_file.read_text())
    user_systemctl('disable', '--now', ARMOURY_UNIT)
    if old['unmask']:
        user_systemctl('unmask', LEGACY_UNIT)
        if old['start']:
            user_systemctl('start', LEGACY_UNIT)
    units = user_path('XDG_CONFIG_HOME', '.config') / 'systemd' / 'user'
    (units / ARMOURY_UNIT).unlink(missing_ok=True)
    user_systemctl('daemon-reload')
    restore_file.unlink()
    print('Восстановлена прежняя привязка кнопки Armoury Crate.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prefix', type=Path, default=Path.home()/'.local')
    parser.add_argument('--check', action='store_true', help='Проверить зависимости без установки')
    parser.add_argument('--with-deepfilter', type=Path, metavar='PLUGIN',
                        help='Установить отдельно полученный LADSPA DeepFilterNet')
    parser.add_argument('--with-npu', type=Path, metavar='DIR',
                        help='Установить отдельно полученные файлы модуля XDNA 2')
    parser.add_argument('--dry-run', action='store_true', help='Показать файлы установки без изменений')
    parser.add_argument('--autostart', action='store_true', help='Показывать значок Z13 Studio после входа')
    options = parser.add_mutually_exclusive_group()
    options.add_argument('--bind-armoury-button', action='store_true', help='Переназначить кнопку Armoury Crate на быструю панель')
    options.add_argument('--restore-armoury-button', action='store_true', help='Восстановить прежнюю привязку кнопки Armoury Crate')
    args = parser.parse_args()
    if args.check:
        check()
        print('GTK4 / PyGObject / cairo / PipeWire / WebRTC / RNNoise: OK')
        return
    if args.restore_armoury_button:
        if args.dry_run:
            print(f'Восстановление {LEGACY_UNIT}')
            return
        restore_armoury_button()
        return
    extras = optional_files(args.with_deepfilter, args.with_npu)
    for name in (*SOURCE_FILES, ICON):
        if (ROOT/name).is_symlink() or not (ROOT/name).is_file():
            raise SystemExit(f'Нет обязательного файла: {ROOT/name}')
    prefix = args.prefix.expanduser().resolve()
    app = prefix/'share'/'z13-studio'
    bindir = prefix/'bin'
    desktopdir = prefix/'share'/'applications'
    icondir = prefix/'share'/'icons'/'hicolor'/'scalable'/'apps'
    if args.dry_run:
        for name in (*SOURCE_FILES, *[n for n in DOCUMENTS if (ROOT/n).is_file()],
                     'mic_pipewire.so', 'runtime_features.json', ICON, *[n for _, n in extras]):
            print(app/name)
        print(bindir/'z13-studio', desktopdir/f'{APP_ID}.desktop', icondir/Path(ICON).name)
        if args.autostart:
            print(user_path('XDG_CONFIG_HOME', '.config')/'autostart'/f'{APP_ID}.desktop')
        if args.bind_armoury_button:
            print(f'Пользовательская служба {ARMOURY_UNIT}')
        return
    with tempfile.TemporaryDirectory() as temporary:
        bridge = Path(temporary)/'mic_pipewire.so'
        build_bridge(ROOT, bridge)
        check(bridge)
        install_files(app, bridge, extras)
        write_private(app/'runtime_features.json', json.dumps({
            'deepfilter': bool(args.with_deepfilter), 'npu': bool(args.with_npu)
        }) + '\n')
    for path in (bindir, desktopdir, icondir): path.mkdir(parents=True, exist_ok=True)
    icon = ROOT/ICON
    shutil.copyfile(icon, icondir/icon.name)
    shutil.copyfile(icon, app/ICON)
    icon_cache = shutil.which('gtk-update-icon-cache')
    if icon_cache:
        subprocess.run([icon_cache, '--quiet', '--force', '--ignore-theme-index', str(icondir.parents[1])],
                       check=False)
    launcher = bindir/'z13-studio'
    launcher.write_text('#!/bin/sh\nexec /usr/bin/python3 '+shlex.quote(str(app/'z13_studio.py'))+' "$@"\n')
    launcher.chmod(0o755)
    desktop_exec = f'/usr/bin/python3 {desktop_arg(app/"z13_studio.py")}'
    desktop = ('[Desktop Entry]\nType=Application\nName=Z13 Studio\n'
               f'Comment=Микрофон, подсветка, питание и мониторинг ROG Flow Z13\nExec={desktop_exec}\n'
               f'Icon={APP_ID}\nTerminal=false\nCategories=Settings;HardwareSettings;\n'
               'StartupNotify=true\nActions=QuickPanel;Microphone;\n'
               f'\n[Desktop Action Microphone]\nName=Микрофон\nExec={desktop_exec} --microphone\n'
               f'\n[Desktop Action QuickPanel]\nName=Быстрая панель\nExec={desktop_exec} --quick-panel\n')
    (desktopdir/f'{APP_ID}.desktop').write_text(desktop)
    if args.autostart:
        autostart = user_path('XDG_CONFIG_HOME', '.config') / 'autostart'
        autostart.mkdir(parents=True, exist_ok=True)
        (autostart/f'{APP_ID}.desktop').write_text(
            f'[Desktop Entry]\nType=Application\nName=Z13 Studio\nExec={desktop_exec} --background\n'
            f'Icon={APP_ID}\nTerminal=false\nX-GNOME-Autostart-enabled=true\n'
        )
    if args.bind_armoury_button:
        install_armoury_button(app, launcher)
    updater = shutil.which('update-desktop-database')
    if updater: subprocess.run([updater, str(desktopdir)], check=False)
    print(f'Установлено: {launcher}\nЯрлык: {desktopdir/APP_ID}.desktop\nЗапуск: {launcher}')


def install_files(app, bridge, extras):
    files = [(ROOT/name, name) for name in SOURCE_FILES]
    files += [(ROOT/name, name) for name in DOCUMENTS if (ROOT/name).is_file()]
    files += [(bridge, 'mic_pipewire.so'), (ROOT/ICON, ICON), *extras]
    for source, name in files:
        target = app/name
        target.parent.mkdir(parents=True, exist_ok=True)
        with source.open('rb') as src, tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as f:
            shutil.copyfileobj(src, f)
            temp = Path(f.name)
        os.chmod(temp, 0o644)
        temp.replace(target)

if __name__ == '__main__': main()
