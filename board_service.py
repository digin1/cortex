#!/usr/bin/env python3
"""The cortex board service: which session is changing which file, for every agent session on this machine.

One JSON request and one JSON reply per connection, on an owner-only Unix socket (no network port). It owns the
board's SQLite file; nothing else writes it. Standard library only: it never loads the memory store's libraries, so
it keeps working when they are down. Run by systemd (cortex-board.service), or by hand:

    python3 board_service.py [--dir FOLDER]        # default ~/.claude/cortex-board (CORTEX_BOARD_DIR overrides)
"""
import argparse
import json
import os
import signal
import socket
import socketserver
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "lib"))

import board_config  # noqa: E402
import board_core  # noqa: E402
import board_store  # noqa: E402

MAX_REQUEST = 4 * 1024 * 1024
SWEEP_SECONDS = 60


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(5)
        chunks, total = [], 0
        try:
            while True:
                chunk = self.connection.recv(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_REQUEST:
                    self._send({"v": 1, "ok": False, "error": "request too large"})
                    return
                chunks.append(chunk)
            request = json.loads(b"".join(chunks))
        except (OSError, ValueError):
            self._send({"v": 1, "ok": False, "error": "not a board request"})
            return
        try:
            reply = self.server.board.handle(request)
        except Exception as e:                      # never let one bad request take the service down
            reply = {"v": 1, "ok": False, "error": f"board error: {type(e).__name__}"}
        self._send(reply)

    def _send(self, reply):
        try:
            self.wfile.write(json.dumps(reply).encode())
        except OSError:
            pass


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    # Many sessions' hooks fire at once; the default backlog of 5 refuses the rest, and a refused hook reads the
    # board as offline
    request_queue_size = 128


def prune_markers(folder, now, max_age=7 * 86400):
    """Drop the hooks' week-old "told this session the board is offline" markers."""
    told = os.path.join(folder, "offline-told")
    try:
        names = os.listdir(told)
    except OSError:
        return
    for name in names:
        path = os.path.join(told, name)
        try:
            if now - os.lstat(path).st_mtime > max_age:
                os.unlink(path)
        except OSError:
            pass


def _answering(path):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(1)
    try:
        s.connect(path)
        return True
    except OSError:
        return False
    finally:
        s.close()


def main(argv=None):
    args = _parse(argv)
    folder = os.path.abspath(args.dir)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    os.chmod(folder, 0o700)
    sock = os.path.join(folder, "board.sock")
    if os.path.exists(sock):
        if _answering(sock):
            print(f"cortex board: another service is already answering on {sock}", file=sys.stderr)
            return 1
        os.unlink(sock)                              # a stale socket from a service that died
    store = board_store.Store(os.path.join(folder, "board.sqlite"))
    store.close_open_commands()          # their ends were lost with the old process
    store.forget_repo_states()           # snapshots from before may predate changes made while it was down
    board = board_core.Board(store)
    old = os.umask(0o177)
    try:
        server = Server(sock, Handler)
    finally:
        os.umask(old)
    os.chmod(sock, 0o600)
    server.board = board
    stop = threading.Event()

    def sweeper():
        while not stop.wait(SWEEP_SECONDS):
            try:
                board.sweep()
                prune_markers(folder, time.time())
            except Exception:
                pass
    threading.Thread(target=sweeper, daemon=True).start()

    def on_signal(*_):
        stop.set()
        threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        try:
            os.unlink(sock)
        except OSError:
            pass
    return 0


def _parse(argv):
    p = argparse.ArgumentParser(description="the cortex board service")
    p.add_argument("--dir", default=board_config.board_dir(), help="the board's folder (socket, store)")
    return p.parse_args(argv)


if __name__ == "__main__":
    sys.exit(main())
