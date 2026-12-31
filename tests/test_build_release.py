import gzip
import io
import json
import os
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import build_release as release


class BuildReleaseTest(unittest.TestCase):
    def test_strict_paths(self):
        for names in (('/absolute',), ('../parent',), ('dir/../x',), ('./x',),
                      ('dir//x',), ('dir\\x',), ('x', 'x'), ('x', 'X'),
                      ('SHA256.json',), ('SHA256SUMS',)):
            with self.subTest(names=names), self.assertRaises(ValueError):
                release.release_paths(names)

    def test_rejects_symbolic_links_and_hard_links(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / 'real').mkdir()
            (root / 'real/file').write_text('test')
            (root / 'alias').symlink_to(root / 'real', target_is_directory=True)
            (root / 'symlink').symlink_to(root / 'real/file')
            os.link(root / 'real/file', root / 'hardlink')
            for name in ('alias/file', 'symlink', 'hardlink'):
                with self.subTest(name=name), patch.object(release, 'FILES', (name,)):
                    with self.assertRaises((OSError, ValueError)):
                        release.source_files(root)

    def test_reproducible_archive_and_exact_manifest(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            source = root / 'input'
            source.write_bytes(b'public')
            (root / 'private').write_bytes(b'excluded')
            first = root / 'first/release.tar.gz'
            second = root / 'second/release.tar.gz'
            with patch.object(release, 'FILES', ('input',)):
                release.build(root, first)
                os.utime(source, (123456789, 123456789))
                source.chmod(0o755)
                release.build(root, second)
            data = first.read_bytes()
            self.assertEqual(second.read_bytes(), data)
            self.assertEqual(data[3:8], b'\0' * 5)
            self.assertEqual(first.with_name('SHA256SUMS').read_text(),
                             f'{release.sha256(data)}  release.tar.gz\n')
            with tarfile.open(fileobj=io.BytesIO(gzip.decompress(data))) as archive:
                self.assertEqual(archive.getnames(), ['z13-studio/SHA256.json', 'z13-studio/input'])
                for entry in archive:
                    self.assertTrue(entry.isfile())
                    self.assertEqual((entry.uid, entry.gid, entry.uname, entry.gname,
                                      entry.mtime, entry.mode, entry.pax_headers),
                                     (0, 0, '', '', 0, 0o644, {}))
                with archive.extractfile('z13-studio/SHA256.json') as file:
                    self.assertEqual(json.load(file), {'input': release.sha256(b'public')})

    def test_invalid_checksum_destination_preserves_existing_archive(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / 'input').write_bytes(b'public')
            output = root / 'release.tar.gz'
            output.write_bytes(b'previous')
            output.with_name('SHA256SUMS').mkdir()
            with patch.object(release, 'FILES', ('input',)), self.assertRaises(ValueError):
                release.build(root, output)
            self.assertEqual(output.read_bytes(), b'previous')
