"""Hook payloads from each agent, normalised to one Event (lib/board_payload.py)."""
import json
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))

import board_payload  # noqa: E402

SAMPLES = os.path.join(ROOT, "tests", "board_samples")


def sample(name):
    with open(os.path.join(SAMPLES, name)) as f:
        return json.load(f)


class PayloadTests(unittest.TestCase):
    def test_claude_edit_paths_are_absolute(self):
        e = board_payload.normalize("claude", sample("claude_pre_edit.json"))
        self.assertEqual(e.session, "claude:11111111-aaaa-4bbb-8ccc-000000000001")
        self.assertEqual((e.kind, e.tool, e.cwd), ("edit", "Edit", "/work/shop-api"))
        # as written: ".." is applied by the core's resolving, after any link before it (a link's ".." is not
        # the folder the spelling suggests)
        self.assertEqual(e.paths, ["/work/shop-api/src/billing/../billing/invoice.py"])
        self.assertEqual(board_payload.normalize("claude", sample("claude_pre_multiedit.json")).paths,
                         ["/work/shop-api/README.md"])
        self.assertEqual(board_payload.normalize("claude", sample("claude_pre_notebook.json")).paths,
                         ["/work/shop-api/nb/explore.ipynb"])

    def test_grok_spellings_normalise_the_same(self):
        g = board_payload.normalize("grok", sample("grok_pre_edit.json"))
        self.assertEqual((g.session, g.kind, g.paths),
                         ("grok:g-2222", "edit", ["/work/shop-api/src/billing/invoice.py"]))
        s = board_payload.normalize("grok", sample("grok_post_shell.json"))
        self.assertEqual((s.kind, s.command), ("shell", "make test"))

    def test_shell_command_is_read(self):
        e = board_payload.normalize("claude", sample("claude_post_bash.json"))
        self.assertEqual((e.kind, e.command, e.paths), ("shell", "git add -A && git commit -m wip", []))

    def test_no_session_id_gives_an_empty_session(self):
        p = sample("claude_pre_edit.json")
        del p["session_id"]
        self.assertEqual(board_payload.normalize("claude", p).session, "")
        self.assertEqual(board_payload.normalize("claude", "not a dict").session, "")

    def test_unknown_tool_is_other(self):
        e = board_payload.normalize("claude", sample("claude_read.json"))
        self.assertEqual((e.kind, e.paths), ("other", []))
        self.assertEqual(board_payload.normalize("claude", sample("claude_prompt.json")).kind, "other")


if __name__ == "__main__":
    unittest.main()
