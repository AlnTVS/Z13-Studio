#!/usr/bin/env python3
"""Translate the z13ctl Armoury Crate button event into a Studio action."""

import argparse
import json
import logging
import os
from pathlib import Path
import signal
import socket
import time


LOG = logging.getLogger("z13-studio-armoury-button")
EVENT = "gui-toggle"
REQUEST = b'{"cmd":"subscribe","events":["gui-toggle"]}\n'
DEBOUNCE = 0.05


def decode_message(line):
    try:
        message = json.loads(line)
    except (ValueError, UnicodeError):
        return {}
    return message if isinstance(message, dict) else {}


def listen(socket_path, toggle):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(3)
        conn.connect(str(socket_path))
        conn.sendall(REQUEST)
        with conn.makefile("rb") as stream:
            if decode_message(stream.readline(65536)).get("ok") is not True:
                raise OSError("z13ctl отклонил подписку на событие кнопки")
            LOG.info("Подписка на кнопку Armoury Crate активна")
            conn.settimeout(None)
            last_toggle = float("-inf")
            for line in iter(lambda: stream.readline(65536), b""):
                message = decode_message(line)
                if message.get("event") == EVENT and message.get("ok") is True:
                    now = time.monotonic()
                    if now - last_toggle >= DEBOUNCE:
                        last_toggle = now
                        toggle()
    raise OSError("z13ctl закрыл поток событий")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("launcher", type=Path)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    socket_path = Path(os.environ.get("XDG_RUNTIME_DIR") or "/tmp") / "z13ctl" / "z13ctl.sock"
    launcher = str(args.launcher)
    signal.signal(signal.SIGCHLD, signal.SIG_IGN)

    def toggle():
        try:
            # A cold launch must live outside this listener's service cgroup.
            command = ("systemd-run", "--user", "--quiet", "--collect", "--slice=app.slice",
                       "--property=Type=exec", "--property=PartOf=graphical-session.target",
                       "--", launcher, "--quick-panel")
            os.posix_spawnp(command[0], command, os.environ, setsigdef=(signal.SIGCHLD,))
        except OSError as error:
            LOG.error("Не удалось открыть быструю панель: %s", error)

    # EOF and temporary socket errors are normal when the daemon restarts.
    retry = 1
    while True:
        started = time.monotonic()
        try:
            listen(socket_path, toggle)
        except OSError as error:
            if time.monotonic() - started > 5:
                retry = 1
            LOG.warning("%s; повтор через %d с", error, retry)
            time.sleep(retry)
            retry = min(15, retry * 2)


if __name__ == "__main__":
    main()
