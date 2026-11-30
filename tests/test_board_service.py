"""The board service and its client, as real processes on a temporary socket (board_service.py, lib/board_client.py)."""
import json
import os
import signal
import socket
import stat
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))

import board_client  # noqa: E402

_NO_GIT_HOME = os.path.join(tempfile.gettempdir(), "cortex-tests-no-git-config")
GIT_ENV = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", HOME=_NO_GIT_HOME,
               XDG_CONFIG_HOME=_NO_GIT_HOME)


def git(*args):
    subprocess.run(["git", "-c", "user.email=t@example.org", "-c", "user.name=t", *args], capture_output=True,
                   check=True, env=GIT_ENV)


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.w = os.path.realpath(self.tmp.name)
        self.dir = os.path.join(self.w, "board")
        self.sock = os.path.join(self.dir, "board.sock")
        self.cfg = os.path.join(self.w, "cfg.json")
        with open(self.cfg, "w") as f:
            json.dump({"board_mode": "stop"}, f)
        self.repo = os.path.join(self.w, "shop")
        git("init", "-q", self.repo)
        self.procs = []
        self.addCleanup(self.stop_all)

    def start(self, wait=True):
        p = subprocess.Popen([sys.executable, os.path.join(ROOT, "board_service.py"), "--dir", self.dir],
                             env=dict(os.environ, CORTEX_CONFIG=self.cfg), stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True)
        self.procs.append(p)
        if wait:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if board_client.request({"v": 1, "op": "status", "cwd": "/"}, 0.5, self.sock) is not None:
                    return p
                time.sleep(0.05)
            self.fail("the service did not start: " + (p.stderr.read() if p.poll() is not None else ""))
        return p

    def stop(self, p):
        if p.poll() is None:
            p.send_signal(signal.SIGTERM)
            p.wait(timeout=10)

    def stop_all(self):
        for p in self.procs:
            if p.poll() is None:
                p.kill()
                p.wait(timeout=10)

    def req(self, op, sid=None, path=None, tool="Edit", timeout=2.0, **extra):
        r = {"v": 1, "op": op, "agent": "claude", **extra}
        if sid:
            tin = {"file_path": path} if tool == "Edit" else {"command": "make"}
            r["event"] = {"session_id": sid, "cwd": self.repo, "tool_name": tool, "tool_input": tin}
        return board_client.request(r, timeout, self.sock)

    def test_round_trip_and_owner_only_files(self):
        self.start()
        self.assertEqual(self.req("status", cwd=self.repo)["others_here"], 0)
        for path, mode in ((self.dir, 0o700), (self.sock, 0o600), (os.path.join(self.dir, "board.sqlite"), 0o600)):
            with self.subTest(path=os.path.basename(path)):
                self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), mode)

    def test_client_says_offline_without_a_service(self):
        t = time.monotonic()
        self.assertIsNone(board_client.request({"v": 1, "op": "status"}, 0.3, os.path.join(self.w, "none.sock")))
        silent = os.path.join(self.w, "silent.sock")          # accepts, never answers
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(silent)
        srv.listen(1)
        self.addCleanup(srv.close)
        self.assertIsNone(board_client.request({"v": 1, "op": "status"}, 0.3, silent))
        self.assertLess(time.monotonic() - t, 2.0)

    def test_a_second_instance_refuses_and_a_stale_socket_is_replaced(self):
        first = self.start()
        second = self.start(wait=False)
        self.assertEqual(second.wait(timeout=10), 1)
        self.stop(first)
        self.assertFalse(os.path.exists(self.sock))
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)   # a socket file nothing answers on
        stale.bind(self.sock)
        stale.close()
        self.start()
        self.assertIsNotNone(self.req("status", cwd=self.repo))

    def test_claims_survive_a_restart_and_the_first_shell_check_only_baselines(self):
        p = self.start()
        a = os.path.join(self.repo, "a.py")
        self.req("post_edit", "bbbb", a)
        self.stop(p)
        self.start()
        self.assertEqual(self.req("pre_edit", "aaaa", a)["decision"], "deny")
        # the pre_shell was lost while the service was down: the first post_shell only takes a baseline
        with open(os.path.join(self.repo, "b.py"), "w") as f:
            f.write("b\n")
        self.req("post_shell", "aaaa", tool="Bash")
        shown = self.req("show", scope="all")["context"]
        self.assertNotIn("b.py", shown)

    def test_a_restart_closes_open_windows_and_forgets_snapshots(self):
        p = self.start()
        self.req("pre_shell", "aaaa", tool="Bash")                     # a window opened, its end never comes
        self.stop(p)
        self.start()
        import sqlite3
        db = sqlite3.connect(os.path.join(self.dir, "board.sqlite"))
        self.assertEqual(db.execute("SELECT COUNT(*) FROM commands WHERE end IS NULL").fetchone()[0], 0)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM repos").fetchone()[0], 0)

    def test_week_old_offline_markers_are_dropped(self):
        sys.path.insert(0, ROOT)
        import board_service
        told = os.path.join(self.dir, "offline-told")
        os.makedirs(told)
        old, new = os.path.join(told, "old"), os.path.join(told, "new")
        for p in (old, new):
            open(p, "w").close()
        os.utime(old, (time.time() - 8 * 86400,) * 2)
        board_service.prune_markers(self.dir, time.time())
        self.assertEqual(sorted(os.listdir(told)), ["new"])

    def test_twenty_clients_at_once(self):
        self.start()
        replies = []

        def client(n):
            path = os.path.join(self.repo, f"f{n}.py")
            replies.append(self.req("post_edit", f"s{n:02d}", path, timeout=5))
            replies.append(self.req("pre_edit", f"s{n:02d}", path, timeout=5))
        threads = [threading.Thread(target=client, args=(n,)) for n in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(len(replies), 40)
        self.assertNotIn(None, replies)
        self.assertEqual(self.req("show", scope="all")["context"].count(".py ("), 20)

    def test_an_edit_check_answers_in_50_ms(self):
        self.start()
        a = os.path.join(self.repo, "a.py")
        self.req("post_edit", "bbbb", a)
        times = []
        for _ in range(20):
            t = time.monotonic()
            self.assertIsNotNone(self.req("pre_edit", "aaaa", a))
            times.append(time.monotonic() - t)
        self.assertLess(statistics.median(times), 0.05)


if __name__ == "__main__":
    unittest.main()
