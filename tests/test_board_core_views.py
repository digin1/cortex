"""Where sessions are ("here"), what they are told on a prompt, the board view, the status count and the sweep."""
import os
import re
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))

import board_config  # noqa: E402
import board_core  # noqa: E402
import board_git  # noqa: E402
import board_store  # noqa: E402

T0 = 1_800_000_000.0


class FakeGit:
    """Checkouts at fixed folders (the longest matching one wins); dirty() answers from a dict."""
    GitUnavailable = board_git.GitUnavailable

    def __init__(self, tops):
        self.tops = sorted(tops, key=len, reverse=True)
        self.dirty_files = {}
        self.state_reads = 0

    def checkout_top(self, path):
        return next((t for t in self.tops if path == t or path.startswith(t + "/")), "")

    def ignored_by_git(self, top, path):
        return False

    def dirty(self, top, cfg=None):
        return {p: 1.0 for p in self.dirty_files.get(top, ())}


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now


class ViewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.w = os.path.realpath(self.tmp.name)
        self.shop, self.inner, self.other = (os.path.join(self.w, p) for p in ("shop", "shop/vendor/lib", "other"))
        self.git = FakeGit([self.shop, self.inner, self.other])
        self.clock = Clock()
        self.store = board_store.Store(os.path.join(self.w, "board.sqlite"))
        self.board = board_core.Board(self.store, load_config=lambda: board_config.BoardConfig(), git=self.git,
                                      clock=self.clock)

    def ev(self, op, sid, cwd, path=None, **extra):
        event = {"session_id": sid, "cwd": cwd, "prompt": "hello"}
        if path:
            event.update(tool_name="Edit", tool_input={"file_path": path})
        return self.board.handle({"v": 1, "op": op, "agent": "claude", "event": event, **extra})

    def claim(self, sid, cwd, path):
        return self.ev("post_edit", sid, cwd, path)

    def test_the_board_says_why_it_looks_in_no_folder(self):
        why = "the cortex config /x.json could not be read"
        board = board_core.Board(self.store, load_config=lambda: board_config.BoardConfig(skip_all=True, skip_why=why),
                                 git=self.git, clock=self.clock)
        ctx = board.handle({"v": 1, "op": "show", "scope": "repo", "cwd": self.shop})["context"]
        self.assertIn("no folder is looked in", ctx)
        self.assertIn(why, ctx)
        self.assertNotIn("not in a git repo", ctx)
        everyone = board.handle({"v": 1, "op": "show", "scope": "all"})["context"]    # the view the repo one points to
        self.assertIn(why, everyone)
        self.assertNotIn("no folder is looked in", self.board.handle({"v": 1, "op": "show", "scope": "all"})["context"])

    def test_first_prompt_lists_others_here_and_nothing_when_alone(self):
        self.assertNotIn("other live", self.ev("prompt", "aaaa", self.shop).get("context", ""))
        self.claim("bbbb", self.shop, os.path.join(self.shop, "a.py"))
        ctx = self.ev("prompt", "cccc", self.shop)["context"]
        self.assertIn("bbbb", ctx)
        self.assertIn("1 file", ctx)
        self.assertNotIn("bbbb", self.ev("prompt", "dddd", self.other).get("context", ""))

    def test_later_prompt_speaks_only_about_new_claims(self):
        self.ev("prompt", "aaaa", self.shop)
        self.clock.now += 60
        self.assertEqual(self.ev("prompt", "aaaa", self.shop).get("context", ""), "")
        self.claim("bbbb", self.shop, os.path.join(self.shop, "a.py"))
        self.clock.now += 60
        ctx = self.ev("prompt", "aaaa", self.shop)["context"]
        self.assertIn("bbbb", ctx)
        self.assertEqual(len(ctx.strip().splitlines()), 1)                 # one line, not one per file
        self.clock.now += 60
        self.assertEqual(self.ev("prompt", "aaaa", self.shop).get("context", ""), "")

    def test_nested_repos_are_here_to_each_other(self):
        self.claim("bbbb", self.inner, os.path.join(self.inner, "x.py"))
        self.assertIn("bbbb", self.ev("prompt", "aaaa", self.shop)["context"])

    def test_a_session_is_here_where_it_has_claimed(self):
        home = os.path.join(self.w, "home")
        self.claim("bbbb", home, os.path.join(self.shop, "a.py"))         # started outside any repo
        self.assertIn("bbbb", self.ev("prompt", "aaaa", self.shop)["context"])

    def test_weeks_idle_sessions_count_nowhere(self):
        for n in range(25):
            self.clock.now = T0 - (n * 86400 if n >= 3 else 0)
            self.claim(f"s{n:02d}", self.shop, os.path.join(self.shop, f"f{n}.py"))
        self.clock.now = T0
        status = self.board.handle({"v": 1, "op": "status", "cwd": self.shop})
        self.assertEqual(status["others_here"], 3)
        shown = self.board.handle({"v": 1, "op": "show", "scope": "repo", "cwd": self.shop})["context"]
        self.assertEqual(len(re.findall(r"session s\d\d", shown)), 3)

    def test_silent_sessions_are_left_out_of_counts_but_listed_in_show_all(self):
        self.ev("prompt", "quiet", self.shop)                             # no claim, no note
        self.assertEqual(self.board.handle({"v": 1, "op": "status", "cwd": self.shop})["others_here"], 0)
        everything = self.board.handle({"v": 1, "op": "show", "scope": "all"})["context"]
        self.assertIn("quiet", everything)

    def test_status_counts_others_here(self):
        self.claim("bbbb", self.shop, os.path.join(self.shop, "a.py"))
        self.claim("cccc", self.other, os.path.join(self.other, "b.py"))
        r = self.board.handle({"v": 1, "op": "status", "cwd": self.shop, "session": "claude:aaaa"})
        self.assertEqual(r["others_here"], 1)
        r = self.board.handle({"v": 1, "op": "status", "cwd": self.shop, "session": "claude:bbbb"})
        self.assertEqual(r["others_here"], 0)                             # itself is not an other

    def test_note_code_is_the_calling_sessions_own(self):
        code = re.search(r"[0-9a-f]{8}", self.ev("note_code", "aaaa", self.shop)["context"]).group(0)
        self.assertEqual(code, re.search(r"[0-9a-f]{8}", self.ev("note_code", "aaaa", self.shop)["context"]).group(0))
        self.assertTrue(self.board.handle({"v": 1, "op": "note", "code": code, "text": "x"})["ok"])
        self.assertEqual(self.store.session("claude:aaaa")["note"], "x")
        self.assertNotEqual(code, re.search(r"[0-9a-f]{8}",
                                            self.ev("note_code", "bbbb", self.shop)["context"]).group(0))

    def test_sweep_ends_claims_on_committed_files_and_leaves_repo_state_alone(self):
        a, b = os.path.join(self.shop, "a.py"), os.path.join(self.shop, "b.py")
        self.claim("bbbb", self.shop, a)
        self.claim("bbbb", self.shop, b)
        self.store.save_repo_state(self.shop, {a: 5.0}, "h1", T0)
        self.git.dirty_files[self.shop] = [a]                             # b was committed meanwhile
        self.board.sweep(self.clock.now)
        self.assertEqual([c["path"] for c in self.store.claims_of("claude:bbbb")], [a])
        # a command's window compares against the state saved at its start: the sweep must not move it
        self.assertEqual(self.store.repo_state(self.shop)["dirty"], {a: 5.0})


if __name__ == "__main__":
    unittest.main()
