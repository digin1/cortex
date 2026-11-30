"""The installer's settings merge adds the board's hooks once, and leaves everything else as it was."""
import json
import os
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# post_shell and post_edit twice: after a call that succeeds (PostToolUse) and after one that fails
# (PostToolUseFailure)
BOARD_OPS = ("pre_edit", "post_edit", "post_edit", "pre_shell", "post_shell", "post_shell", "prompt", "activity",
             "session_end", "note_code")


def merge_body():
    src = open(os.path.join(ROOT, "install.sh")).read()
    start = src.index('python3 -W ignore -c "\nimport json, os, re')
    return src[src.index('"', start) + 1:src.index('\n"', start)]


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()                # one install folder per test, as a real upgrade has
        self.addCleanup(self.tmp.cleanup)

    def run_merge(self, settings_data, runs=2):
        d = self.tmp.name
        settings = os.path.join(d, "settings.json")
        cortex = os.path.join(d, "skills", "cortex")
        with open(settings, "w") as f:
            json.dump(settings_data, f)
        env = dict(os.environ, SETTINGS_FILE=settings, CORTEX_DIR=cortex, CLAUDE_DIR=d, HOME=d)
        for _ in range(runs):
            r = subprocess.run(["bash", "-c", 'python3 -W ignore -c "' + merge_body() + '"'], env=env,
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
        with open(settings) as f:
            self.settings = json.load(f)
        return self.settings["hooks"], cortex

    @staticmethod
    def board_hooks(hooks):
        found = []
        for event, groups in hooks.items():
            for g in groups:
                for h in g.get("hooks", []):
                    if "board_hook.sh" in h.get("command", ""):
                        found.append((event, g.get("matcher"), h["command"].split()[2], h))
        return found

    def test_the_matchers_name_every_tool_the_board_reads(self):
        # Grok runs these hooks with its own tool names; the normaliser's lists are the ones the board understands
        import sys
        sys.path.insert(0, os.path.join(ROOT, "lib"))
        import board_payload
        wanted = {"pre_edit": board_payload.EDIT_TOOLS, "post_edit": board_payload.EDIT_TOOLS,
                  "pre_shell": board_payload.SHELL_TOOLS, "post_shell": board_payload.SHELL_TOOLS}
        hooks, _ = self.run_merge({})
        checked = 0
        for event, matcher, op, _ in self.board_hooks(hooks):
            if op in wanted:
                with self.subTest(event=event, op=op):
                    self.assertEqual(set(matcher.split("|")), set(wanted[op]))
                checked += 1
        self.assertEqual(checked, 6)

    def test_every_board_hook_gives_up_within_ten_seconds(self):
        # a hook that runs out of time does not hold the tool up: whatever stalls inside one, the agent goes on
        hooks, _ = self.run_merge({})
        for event, _, op, h in self.board_hooks(hooks):
            with self.subTest(event=event, op=op):
                self.assertLessEqual(h.get("timeout", 600), 10)

    def test_board_hooks_are_added_once(self):
        hooks, _ = self.run_merge({})
        found = self.board_hooks(hooks)
        self.assertEqual(sorted(op for _, _, op, _ in found), sorted(BOARD_OPS))
        where = {op: (event, matcher) for event, matcher, op, _ in found}
        self.assertEqual(where["pre_edit"][0], "PreToolUse")
        self.assertIn("Edit", where["pre_edit"][1].split("|"))
        self.assertEqual(where["pre_shell"][0], "PreToolUse")
        self.assertIn("Bash", where["pre_shell"][1].split("|"))
        self.assertEqual(where["prompt"], ("UserPromptSubmit", None))
        self.assertEqual(where["note_code"], ("PostToolUse", "mcp__cortex__board_show"))

    def test_failed_commands_are_seen_too(self):
        # a Bash call that exits non-zero fires PostToolUseFailure, not PostToolUse
        hooks, _ = self.run_merge({})
        failure = [(g.get("matcher"), h["command"].split()[2]) for g in hooks.get("PostToolUseFailure", [])
                   for h in g["hooks"] if "board_hook.sh" in h["command"]]
        self.assertEqual(failure, [("Bash|run_terminal_command", "post_shell"),
                                   ("Edit|Write|MultiEdit|NotebookEdit|search_replace|write_file|hashline_edit|"
                                    "EditNotebook", "post_edit")])

    def test_show_and_note_are_allowed_and_go_is_not(self):
        self.run_merge({})
        allow = self.settings["permissions"]["allow"]
        self.assertIn("mcp__cortex__board_show", allow)
        self.assertIn("mcp__cortex__board_note", allow)
        self.assertNotIn("mcp__cortex__board_go", allow)

    def test_the_activity_hook_is_async(self):
        hooks, _ = self.run_merge({})
        activity = [h for _, _, op, h in self.board_hooks(hooks) if op == "activity"]
        self.assertEqual(len(activity), 1)
        self.assertIs(activity[0].get("async"), True)

    def test_an_existing_install_still_gets_the_board(self):
        # an install that already has the enrich hook (the upgrade's common case) must still get the board's hooks
        hooks, cortex = self.run_merge({}, runs=1)
        for event in hooks:
            for g in hooks[event]:
                g["hooks"] = [h for h in g["hooks"] if "board_hook.sh" not in h["command"]]
            hooks[event] = [g for g in hooks[event] if g["hooks"]]
        again, _ = self.run_merge({"hooks": hooks})
        self.assertEqual(sorted(op for _, _, op, _ in self.board_hooks(again)), sorted(BOARD_OPS))
        enrich = [h for g in again["PreToolUse"] for h in g["hooks"] if "cortex_pretool_enrich.sh" in h["command"]]
        self.assertEqual(len(enrich), 1)

    def test_existing_hooks_are_untouched(self):
        mine = {"matcher": "Bash", "hooks": [{"type": "command", "command": "bash /x/my-own-check.sh"}]}
        hooks, _ = self.run_merge({"hooks": {"PreToolUse": [mine]}})
        self.assertIn(mine, hooks["PreToolUse"])


if __name__ == "__main__":
    unittest.main()
