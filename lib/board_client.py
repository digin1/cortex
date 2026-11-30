"""Ask the board service one thing. Standard library only (socket, json): hooks import it on every tool call.

request() returns the reply, or None when the board is offline: no socket, a refused connection, no answer within
the timeout, or a reply that is not the board's. Callers fail open on None.
"""
import json
import os
import socket
import time

import board_config

MAX_REPLY = 4 * 1024 * 1024


def socket_path():
    return os.path.join(board_config.board_dir(), "board.sock")


def request(payload, timeout, sock_path=None):
    deadline = time.monotonic() + timeout
    s = None
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect(sock_path or socket_path())
        s.sendall(json.dumps(payload).encode())
        s.shutdown(socket.SHUT_WR)
        chunks, total = [], 0
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            s.settimeout(left)
            chunk = s.recv(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_REPLY:
                return None
            chunks.append(chunk)
        reply = json.loads(b"".join(chunks))
        return reply if isinstance(reply, dict) and reply.get("v") == 1 else None
    except Exception:
        return None
    finally:
        if s is not None:
            s.close()
