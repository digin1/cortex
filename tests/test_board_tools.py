"""The board's cortex tools (board_show, board_note, board_go) and its status-line line."""
import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "lib"))

import board_client  # noqa: E402


class BoardFixture(unittest.TestCase):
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
        subprocess.run(["git", "init", "-q", self.repo], capture_output=True, check=True,
                       env=dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1"))
        self.env = {"CORTEX_BOARD_DIR": self.dir, "CORTEX_CONFIG": self.cfg}
        self.proc = None
        self.addCleanup(self.stop)

    def start(self):
        self.proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "board_service.py")],
                                     env=dict(os.environ, **self.env), stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if board_client.request({"v": 1, "op": "status"}, 0.5, self.sock) is not None:
                return
            time.sleep(0.05)
        self.fail("the service did not start")

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            self.proc.wait(timeout=10)

    def edit(self, op, sid, name):
        return board_client.request({"v": 1, "op": op, "agent": "claude", "event": {
            "session_id": sid, "cwd": self.repo, "tool_name": "Edit",
            "tool_input": {"file_path": os.path.join(self.repo, name)}}}, 2, self.sock)


class ToolTests(BoardFixture):
    @classmethod
    def setUpClass(cls):
        import mcp_server
        cls.M = mcp_server

    def test_tools_against_a_running_service(self):
        self.start()
        with mock.patch.dict(os.environ, self.env):
            nudge = self.edit("post_edit", "bbbb", "a.py")["context"]
            note_code = re.search(r'code="([0-9a-f]{8})"', nudge).group(1)
            self.assertIn("Board note set", self.M.board_note("fixing invoices", note_code))
            refusal = self.edit("pre_edit", "aaaa", "a.py")["context"]
            go_code = re.search(r"code ([0-9a-f]{8})", refusal).group(1)
            self.assertIn("Go recorded", self.M.board_go(go_code, "yes, go ahead"))
            shown = self.M.board_show("all")
            self.assertIn("bbbb", shown)
            self.assertIn("fixing invoices", shown)
            self.assertIn(os.path.join(self.repo, "a.py"), shown)

    def test_tools_say_offline(self):
        with mock.patch.dict(os.environ, self.env):
            for out in (self.M.board_show(), self.M.board_note("x", "deadbeef"), self.M.board_go("deadbeef", "yes")):
                self.assertIn("offline", out)
            self.assertIn("not cleared", self.M.board_go("deadbeef", "yes"))

    def test_go_without_words_never_succeeds(self):
        self.start()
        with mock.patch.dict(os.environ, self.env):
            self.edit("post_edit", "bbbb", "a.py")
            go_code = re.search(r"code ([0-9a-f]{8})", self.edit("pre_edit", "aaaa", "a.py")["context"]).group(1)
            self.assertIn("NOT recorded", self.M.board_go(go_code, "  "))
            self.assertEqual(self.edit("pre_edit", "aaaa", "a.py")["decision"], "deny")


class StatusLineTests(BoardFixture):
    def statusline(self, session="aaaa"):
        cache = os.path.join(self.w, "cache")
        with open(cache, "w") as f:
            f.write("cached lines\n")                       # fresh: the status line takes its fast path
        t = time.monotonic()
        p = subprocess.run(["bash", os.path.join(ROOT, "statusline.sh")],
                           input=json.dumps({"session_id": session, "cwd": self.repo}),
                           env=dict(os.environ, CORTEX_STATUSLINE_CACHE=cache, **self.env),
                           capture_output=True, text=True, timeout=30)
        return p.stdout, time.monotonic() - t

    def test_others_here(self):
        self.start()
        self.edit("post_edit", "bbbb", "a.py")
        out, _ = self.statusline()
        self.assertIn("cached lines", out)
        self.assertIn("1 other live here", out)
        self.assertNotIn("other live here", self.statusline(session="bbbb")[0])   # itself is not an other

    def test_offline_within_the_limit(self):
        os.makedirs(self.dir, exist_ok=True)
        silent = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)    # accepts, never answers
        silent.bind(self.sock)
        silent.listen(1)
        self.addCleanup(silent.close)
        out, took = self.statusline()
        self.assertIn("board offline", out)
        self.assertLess(took, 1.5)

    def test_offline_when_installed_but_not_running(self):
        os.makedirs(self.dir, exist_ok=True)
        open(os.path.join(self.dir, "board.sqlite"), "w").close()     # installed once: its store exists
        out, _ = self.statusline()
        self.assertIn("board offline", out)

    def test_a_stalled_board_check_does_not_hold_up_the_status_line(self):
        self.start()
        site = os.path.join(self.w, "site")
        os.makedirs(site)
        with open(os.path.join(site, "sitecustomize.py"), "w") as f:   # the board part's Python stalls at start
            f.write("import os, time\nif 'STATUS_INPUT' in os.environ:\n    time.sleep(5)\n")
        self.env["PYTHONPATH"] = site
        out, took = self.statusline()
        self.assertLess(took, 2.0)
        self.assertIn("cached lines", out)
        # while that one is stuck, the next renders start no other: no pile of stuck processes
        self.edit("post_edit", "bbbb", "a.py")
        del self.env["PYTHONPATH"]
        self.assertNotIn("other live here", self.statusline()[0])

    def test_no_socket_no_line(self):
        out, _ = self.statusline()
        self.assertEqual(out.strip(), "cached lines")


if __name__ == "__main__":
    unittest.main()
