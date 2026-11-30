"""The board's hook script (board_hook.sh): the service's replies as Claude Code hook JSON, failing open."""
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))

import board_client  # noqa: E402

HOOK = os.path.join(ROOT, "board_hook.sh")
SAMPLES = os.path.join(ROOT, "tests", "board_samples")


class HookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.w = os.path.realpath(self.tmp.name)
        self.dir = os.path.join(self.w, "board")
        self.cfg = os.path.join(self.w, "cfg.json")
        self.config(board_mode="stop")
        self.repo = os.path.join(self.w, "shop")
        os.makedirs(self.repo)
        self.env = dict(os.environ, CORTEX_BOARD_DIR=self.dir, CORTEX_CONFIG=self.cfg)
        self.proc = None
        self.addCleanup(self.stop)

    def config(self, **values):
        with open(self.cfg, "w") as f:
            json.dump(values, f)

    def start(self):
        self.proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "board_service.py")], env=self.env,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        sock = os.path.join(self.dir, "board.sock")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if board_client.request({"v": 1, "op": "status"}, 0.5, sock) is not None:
                return
            time.sleep(0.05)
        self.fail("the service did not start")

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            self.proc.wait(timeout=10)

    def hook(self, op, payload, agent=None):
        p = subprocess.run(["bash", HOOK, op] + ([agent] if agent else []), input=json.dumps(payload), env=self.env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout) if p.stdout.strip() else None

    def edit(self, sid, name, **extra_input):
        return {"session_id": sid, "cwd": self.repo, "hook_event_name": "PreToolUse", "tool_name": "Edit",
                "tool_input": {"file_path": os.path.join(self.repo, name), **extra_input}}

    def test_stop_mode_denies_with_the_reason(self):
        self.start()
        self.hook("post_edit", self.edit("bbbb", "a.py"))
        out = self.hook("pre_edit", self.edit("aaaa", "a.py"))["hookSpecificOutput"]
        self.assertEqual((out["hookEventName"], out["permissionDecision"]), ("PreToolUse", "deny"))
        self.assertIn("board_go", out["permissionDecisionReason"])

    def test_warn_mode_adds_context_and_allows(self):
        self.config(board_mode="warn")
        self.start()
        self.hook("post_edit", self.edit("bbbb", "a.py"))
        out = self.hook("pre_edit", self.edit("aaaa", "a.py"))["hookSpecificOutput"]
        self.assertNotIn("permissionDecision", out)
        self.assertIn("nothing is refused", out["additionalContext"])

    def test_offline_allows_and_says_so_once_per_session(self):
        first = self.hook("pre_edit", self.edit("aaaa", "a.py"))
        self.assertIn("offline", first["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn("permissionDecision", first["hookSpecificOutput"])
        self.assertIsNone(self.hook("pre_edit", self.edit("aaaa", "a.py")))
        self.assertIsNone(self.hook("post_edit", self.edit("aaaa", "a.py")))
        self.assertIn("offline", self.hook("pre_edit", self.edit("cccc", "a.py"))["hookSpecificOutput"]
                      ["additionalContext"])

    def test_disabled_does_nothing(self):
        self.start()
        self.hook("post_edit", self.edit("bbbb", "a.py"))
        self.config(board_mode="stop", board_enabled=False)
        self.assertIsNone(self.hook("pre_edit", self.edit("aaaa", "a.py")))

    def test_a_huge_payload_still_works(self):
        self.start()
        self.hook("post_edit", self.edit("bbbb", "a.py"))
        out = self.hook("pre_edit", self.edit("aaaa", "a.py", new_string="x" * 300_000))
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_a_huge_write_is_still_checked(self):
        # an Edit/Write payload carries whole files (the new content, and the old one in tool_response): over the
        # service's request cap the check would be lost, so the hook sends only what the board reads
        self.start()
        self.hook("post_edit", self.edit("bbbb", "a.py"))
        payload = self.edit("aaaa", "a.py", content="x" * 5_000_000)
        payload["tool_response"] = {"originalFile": "y" * 5_000_000}
        out = self.hook("pre_edit", payload)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_a_failed_command_answers_under_its_own_event(self):
        repo = os.path.join(self.w, "gitrepo")
        subprocess.run(["git", "init", "-q", repo], capture_output=True, check=True,
                       env=dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1"))
        self.start()
        a = os.path.join(repo, "a.py")
        with open(a, "w") as f:
            f.write("b's change\n")
        self.hook("post_edit", {"session_id": "bbbb", "cwd": repo, "tool_name": "Edit", "tool_input": {"file_path": a}})
        shell = {"session_id": "aaaa", "cwd": repo, "tool_name": "Bash", "tool_input": {"command": "make"}}
        self.hook("pre_shell", shell)
        self.hook("post_shell", shell)
        self.hook("pre_shell", shell)
        with open(a, "w") as f:
            f.write("a's change\n")
        out = self.hook("post_shell", dict(shell, hook_event_name="PostToolUseFailure"))
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "PostToolUseFailure")
        self.assertIn("tell the user now", out["hookSpecificOutput"]["additionalContext"])

    def test_the_hook_and_status_line_read_only_the_switch(self):
        # load() resolves the skip and ignore folders' parents; these run on every tool call and every render
        for name in ("board_hook.sh", "statusline.sh"):
            with open(os.path.join(ROOT, name)) as f:
                text = f.read()
            with self.subTest(name=name):
                self.assertNotIn("board_config.load(", text)
                self.assertIn("board_config.enabled(", text)

    def test_grok_sample_maps_the_same(self):
        self.start()
        with open(os.path.join(SAMPLES, "grok_pre_edit.json")) as f:
            grok = json.load(f)
        grok["cwd"] = self.repo
        self.hook("post_edit", grok)                 # no agent given: Grok runs the very same hook command
        rel = grok["toolInput"]["file_path"]
        out = self.hook("pre_edit", self.edit("aaaa", rel))["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("grok session g-2222", out["permissionDecisionReason"])


if __name__ == "__main__":
    unittest.main()
