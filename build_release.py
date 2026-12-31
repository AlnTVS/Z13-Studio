#!/usr/bin/env python3
"""Build a reproducible public source archive and its SHA-256 checksums."""
import argparse
from contextlib import ExitStack
import gzip
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parent
ARCHIVE_ROOT = 'z13-studio'
MANIFEST = 'SHA256.json'
CHECKSUMS = 'SHA256SUMS'

# Release inputs are reviewed individually. Local builds and optional add-ons
# can coexist in a checkout without becoming release inputs.
FILES = (
    '.gitignore',
    'npu_files/BUILD.md',
    'npu_files/backend.cc',
    'npu_files/gemv.cc',
    'npu_files/gemv.py',
    'npu_files/build-host.sh',
    'npu_files/build-kernel.sh',
    'npu_files/RNNoise-COPYING',
    'npu_files/AIE-API-LICENSE',
    'npu_files/MLIR-AIE-LICENSE',
    'INSTALL.md', 'LICENSE', 'Makefile', 'QA.md', 'README.md',
    'THIRD_PARTY.md', 'UNINSTALL.md',
    'armoury_button.py', 'assets/io.github.z13studio.Z13Studio.svg',
    'build_release.py',
    'docs/screenshots/audio-reactive.png', 'docs/screenshots/lighting.png',
    'docs/screenshots/microphone.png', 'docs/screenshots/power.png',
    'install.py', 'mic_accel.py', 'mic_calibration.py', 'mic_dsp.py',
    'mic_pipewire.cpp', 'mic_runtime.py', 'mic_service.py', 'mic_session.py',
    'microphone.py', 'microphone_page.py', 'monitor_backend.py',
    'monitor_page.py', 'npu_backend.py', 'power_backend.py', 'power_page.py',
    'quick_panel.py', 'tray.py', 'z13_studio.py', 'z13backend.py',
    'tests/gtk_smoke.py', 'tests/mic_npu_check.py', 'tests/quick_panel_smoke.py',
    'tests/test_armoury.py', 'tests/test_backend.py', 'tests/test_build_release.py',
    'tests/test_install.py', 'tests/test_mic_calibration.py',
    'tests/test_mic_controls.py', 'tests/test_mic_dsp.py',
    'tests/test_mic_settings.py', 'tests/test_mic_ui.py', 'tests/test_monitor.py',
    'tests/test_power.py', 'tests/test_quick_panel.py',
)


def release_paths(names):
    names = tuple(names)
    seen = {MANIFEST.casefold(), CHECKSUMS.casefold()}
    for name in names:
        parts = name.split('/')
        if any(part in ('', '.', '..') or not re.fullmatch(r'[A-Za-z0-9._-]+', part)
               for part in parts) or PurePosixPath(name).is_absolute():
            raise ValueError(f'Invalid release path: {name!r}')
        key = name.casefold()
        if key in seen:
            raise ValueError(f'Duplicate or reserved release path: {name!r}')
        seen.add(key)
    return sorted(names)


def read_source(root_fd, name):
    parts = name.split('/')
    with ExitStack() as stack:
        directory = root_fd
        for part in parts[:-1]:
            directory = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            stack.callback(os.close, directory)
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        stack.callback(os.close, fd)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f'Release input must be a regular file without hard links: {name!r}')
        with os.fdopen(fd, 'rb', closefd=False) as source:
            return source.read()


def source_files(root):
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        return {name: read_source(root_fd, name) for name in release_paths(FILES)}
    finally:
        os.close(root_fd)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def write_archive(stream, files):
    manifest = json.dumps({name: sha256(data) for name, data in files.items()},
                          sort_keys=True, indent=2) + '\n'
    entries = {**files, MANIFEST: manifest.encode('utf-8')}
    with gzip.GzipFile(filename='', mode='wb', fileobj=stream, mtime=0) as compressed:
        with tarfile.open(fileobj=compressed, mode='w', format=tarfile.USTAR_FORMAT) as archive:
            for name, data in sorted(entries.items()):
                entry = tarfile.TarInfo(f'{ARCHIVE_ROOT}/{name}')
                entry.mode = 0o644
                entry.size = len(data)
                archive.addfile(entry, io.BytesIO(data))


def stage_file(directory, writer):
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as pending:
        path = Path(pending.name)
        try:
            writer(pending)
            os.fchmod(pending.fileno(), 0o644)
        except BaseException:
            path.unlink()
            raise
    return path


def build(root, output):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*\.tar\.gz', output.name):
        raise ValueError('Use a .tar.gz output filename with only letters, digits, dots, underscores or hyphens')
    checksums = output.with_name(CHECKSUMS)
    protected = {root.resolve() / name for name in FILES}
    for path in (output, checksums):
        if path.is_symlink() or path.resolve() in protected or (path.exists() and not path.is_file()):
            raise ValueError(f'Invalid release output: {path}')
    files = source_files(root)
    output.parent.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        archive = stage_file(output.parent, lambda stream: write_archive(stream, files))
        stack.callback(archive.unlink, missing_ok=True)
        with archive.open('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        content = f'{digest}  {output.name}\n'.encode('ascii')
        checksum = stage_file(output.parent, lambda stream: stream.write(content))
        stack.callback(checksum.unlink, missing_ok=True)
        archive.replace(output)
        checksum.replace(checksums)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True,
                        help='destination .tar.gz (SHA256SUMS is written next to it)')
    args = parser.parse_args()
    try:
        build(ROOT, args.output)
    except (OSError, ValueError) as error:
        parser.exit(1, f'{error}\n')
    print(args.output)
    print(args.output.with_name(CHECKSUMS))


if __name__ == '__main__':
    main()
