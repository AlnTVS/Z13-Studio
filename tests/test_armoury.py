import io
from pathlib import Path
import unittest
from unittest import mock

from armoury_button import listen


class ArmouryButtonTests(unittest.TestCase):
    def test_only_acknowledged_toggle_events_outside_the_debounce_trigger(self):
        hits = []
        path = Path('/test-runtime/z13ctl.sock')
        events = io.BytesIO(
            b'{"ok":true}\n'
            b'{"ok":true,"event":"power-source"}\n'
            b'{"ok":false,"event":"gui-toggle"}\n'
            b'{malformed input}\n'
            b'{"ok":true,"event":"gui-toggle"}\n'
            b'{"ok":true,"event":"gui-toggle"}\n'
            b'{"ok":true,"event":"gui-toggle"}\n'
        )
        with mock.patch('armoury_button.socket.socket') as socket, mock.patch(
            'armoury_button.time.monotonic', side_effect=(1.00, 1.01, 1.20)
        ):
            connection = socket.return_value.__enter__.return_value
            connection.makefile.return_value = events
            with self.assertRaisesRegex(OSError, 'закрыл поток событий'):
                listen(path, lambda: hits.append('panel'))
        connection.connect.assert_called_once_with(str(path))
        connection.sendall.assert_called_once_with(b'{"cmd":"subscribe","events":["gui-toggle"]}\n')
        self.assertEqual(hits, ['panel', 'panel'])
