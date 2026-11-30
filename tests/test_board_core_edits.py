"""The board's edit check: claims, the stop (or the trial's warning), the go code and the note (lib/board_core.py)."""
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
import board_payload  # noqa: E402
import board_store  # noqa: E402

T0 = 1_800_000_000.0


class FakeGit:
    """Every file is in one checkout; no git runs."""
    GitUnavailable = board_git.GitUnavailable

    def __init__(self, top):
        self.top = top

    def checkout_top(self, path):
        return self.top if path.startswith(self.top) else ""

    def ignored_by_git(self, top, path):
        return False


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now


def edit(sid, path, cwd, tool="Edit"):
    return {"session_id": sid, "cwd": cwd, "hook_event_name": "PreToolUse", "tool_name": tool,
            "tool_input": {"file_path": path}}


class EditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = os.path.realpath(os.path.join(self.tmp.name, "shop-api"))
        os.makedirs(self.repo)
        self.mode = "stop"
        self.enabled = True
        self.skip = ()
        self.ignore = (os.path.join(self.repo, ".cache") + "/",)
        self.clock = Clock()
        self.store = board_store.Store(os.path.join(self.tmp.name, "board.sqlite"))
        self.board = board_core.Board(
            self.store, load_config=lambda: board_config.BoardConfig(
                enabled=self.enabled, mode=self.mode, ignore_paths=self.ignore, skip_paths=self.skip),
            git=FakeGit(self.repo), clock=self.clock)

    def op(self, op, sid=None, path=None, agent="claude", **extra):
        req = {"v": 1, "op": op, "agent": agent, **extra}
        if sid:
            req["event"] = edit(sid, path, self.repo)
        return self.board.handle(req)

    def claim(self, sid, name):
        return self.op("post_edit", sid, os.path.join(self.repo, name))

    def test_another_live_sessions_claim_is_refused_in_stop_mode_with_a_code(self):
        self.claim("bbbbbbbb-1111", "a.py")
        r = self.op("pre_edit", "aaaaaaaa-2222", os.path.join(self.repo, "a.py"))
        self.assertEqual(r["decision"], "deny")
        self.assertIn(os.path.join(self.repo, "a.py"), r["context"])
        self.assertIn("bbbbbbbb", r["context"])
        self.assertRegex(r["context"], r"board_go with code [0-9a-f]{8}")
        self.assertIn("If nobody can answer", r["context"])

    def test_warn_mode_warns_and_records_but_never_refuses(self):
        self.mode = "warn"
        self.claim("bbbbbbbb-1111", "a.py")
        r = self.op("pre_edit", "aaaaaaaa-2222", os.path.join(self.repo, "a.py"))
        self.assertEqual(r["decision"], "warn")
        self.assertNotIn("board_go", r["context"])
        self.assertEqual(len(self.store.overlaps()), 1)

    def test_own_claim_and_ignored_path_are_allowed(self):
        self.claim("aaaaaaaa-2222", "a.py")
        self.assertEqual(self.op("pre_edit", "aaaaaaaa-2222", os.path.join(self.repo, "a.py"))["decision"], "allow")
        self.claim("bbbbbbbb-1111", ".cache/x.json")
        self.assertEqual(self.op("pre_edit", "aaaaaaaa-2222", os.path.join(self.repo, ".cache/x.json"))["decision"],
                         "allow")

    def test_a_file_ignored_after_it_was_claimed_never_blocks(self):
        # the owner adds a folder to board_ignore_paths while a claim on a file in it is still open
        self.claim("bbbbbbbb-1111", "gen/out.json")
        self.ignore = self.ignore + (os.path.join(self.repo, "gen") + "/",)
        self.assertEqual(self.op("pre_edit", "aaaaaaaa-2222", os.path.join(self.repo, "gen/out.json"))["decision"],
                         "allow")

    def test_a_returning_quiet_session_does_not_revive_its_claims(self):
        self.claim("bbbbbbbb-1111", "a.py")
        self.clock.now += 31 * 60
        self.claim("aaaaaaaa-2222", "a.py")
        self.clock.now += 60
        self.op("activity", "bbbbbbbb-1111", os.path.join(self.repo, "x"))          # B comes back
        self.assertEqual(self.op("pre_edit", "aaaaaaaa-2222", os.path.join(self.repo, "a.py"))["decision"], "allow")

    def test_the_trial_warns_once_per_claim_and_shows_what_it_recorded(self):
        self.mode = "warn"
        self.claim("bbbbbbbb-1111", "a.py")
        first = self.op("pre_edit", "aaaaaaaa-2222", os.path.join(self.repo, "a.py"))
        again = self.op("pre_edit", "aaaaaaaa-2222", os.path.join(self.repo, "a.py"))
        self.assertEqual((first["decision"], again["decision"]), ("warn", "allow"))
        self.assertEqual(len(self.store.overlaps()), 1)
        trial = self.board.handle({"v": 1, "op": "show", "scope": "trial"})["context"]
        self.assertIn(os.path.join(self.repo, "a.py"), trial)
        self.assertIn("aaaaaaaa", trial)
        self.assertIn("bbbbbbbb", trial)

    def test_a_go_for_claims_that_have_all_ended_is_refused(self):
        self.claim("bbbbbbbb-1111", "a.py")
        refusal = self.op("pre_edit", "aaaaaaaa-2222", os.path.join(self.repo, "a.py"))["context"]
        code = re.search(r"code ([0-9a-f]{8})", refusal).group(1)
        self.store.end_claims([c["id"] for c in self.store.claims_of("claude:bbbbbbbb-1111")], self.clock.now)
        r = self.board.handle({"v": 1, "op": "go", "code": code, "words": "yes, go ahead"})
        self.assertFalse(r["ok"])                       # the code lapsed with its claim: nothing to go ahead over
        self.assertEqual(self.store._q("SELECT * FROM goes"), [])

    def test_the_trial_headline_counts_every_overlap(self):
        self.mode = "warn"
        a = os.path.join(self.repo, "a.py")
        self.claim("bbbbbbbb-1111", "a.py")
        self.op("pre_edit", "aaaaaaaa-2222", a)
        self.store.end_claims([c["id"] for c in self.store.claims_of("claude:bbbbbbbb-1111")], self.clock.now)
        self.claim("bbbbbbbb-1111", "a.py")                          # a new claim on the same file
        self.op("pre_edit", "aaaaaaaa-2222", a)
        trial = self.board.handle({"v": 1, "op": "show", "scope": "trial"})["context"]
        self.assertIn("2 overlaps", trial)
        self.assertIn("(2 times)", trial)

    def test_a_parent_step_after_a_link_meets_the_real_file(self):
        real = os.path.join(self.repo, "real")
        os.makedirs(os.path.join(real, "dir"))
        safe = os.path.join(self.repo, "safe")
        os.makedirs(safe)
        os.symlink(os.path.join(real, "dir"), os.path.join(safe, "link"))
        self.claim("bbbbbbbb-1111", os.path.join(real, "a.txt"))
        # the system reads safe/link/../a.txt as real/a.txt: ".." steps up from where the link leads
        r = self.op("pre_edit", "aaaaaaaa-2222", os.path.join(safe, "link", "..", "a.txt"))
        self.assertEqual(r["decision"], "deny")

    def test_a_disabled_board_says_so_for_go_note_and_show(self):
        self.enabled = False
        for op in ("go", "note", "show"):
            with self.subTest(op=op):
                r = self.board.handle({"v": 1, "op": op, "code": "deadbeef", "words": "yes", "text": "x"})
                self.assertFalse(r["ok"])
                self.assertIn("switched off", r["error"])

    def test_the_edit_check_never_looks_inside_a_skip_folder(self):
        from unittest import mock
        skip = os.path.join(self.repo, "mount")
        os.makedirs(os.path.join(skip, "deep"))
        self.skip = (skip,)
        seen = []
        real_lstat = os.lstat

        def recording(p, *a, **k):
            seen.append(os.fspath(p))
            return real_lstat(p, *a, **k)
        with mock.patch("os.lstat", side_effect=recording):
            self.claim("bbbbbbbb-1111", "mount/deep/x.txt")
            r = self.op("pre_edit", "aaaaaaaa-2222", os.path.join(skip, "deep", "x.txt"))
        self.assertEqual(r["decision"], "deny")                 # still protected, by the path as written
        self.assertEqual([p for p in seen if p == skip or p.startswith(skip + "/")], [])

    def test_a_link_into_a_skip_folder_meets_the_same_claim(self):
        skip = os.path.join(self.tmp.name, "mount")
        os.makedirs(os.path.join(skip, "deep"))
        link = os.path.join(self.tmp.name, "link")
        os.symlink(skip, link)
        self.skip = (skip,)
        self.claim("bbbbbbbb-1111", os.path.join(link, "deep", "x.txt"))
        r = self.op("pre_edit", "aaaaaaaa-2222", os.path.join(skip, "deep", "x.txt"))
        self.assertEqual(r["decision"], "deny")

    def test_a_failed_checkout_lookup_is_tried_again_soon(self):
        from unittest import mock
        tried = []

        class Flaky(FakeGit):
            def checkout_top(self, path):
                tried.append(path)
                if len(tried) == 1:
                    raise board_git.GitUnavailable("timed out")
                return FakeGit.checkout_top(self, path)
        self.board.git = Flaky(self.repo)
        self.claim("bbbbbbbb-1111", "a.py")
        with mock.patch.object(board_core.time, "monotonic", return_value=board_core.time.monotonic() + 31):
            self.claim("bbbbbbbb-1111", "a.py")
        self.assertEqual(self.store.claims_of("claude:bbbbbbbb-1111")[0]["repo"], self.repo)

    def test_a_quiet_sessions_claim_no_longer_counts(self):
        self.claim("bbbbbbbb-1111", "a.py")
        self.clock.now += 31 * 60
        self.assertEqual(self.op("pre_edit", "aaaaaaaa-2222", os.path.join(self.repo, "a.py"))["decision"], "allow")

    def test_go_with_the_code_and_words_lets_the_retry_through_once_per_claim(self):
        self.claim("bbbbbbbb-1111", "a.py")
        r = self.op("pre_edit", "aaaaaaaa-2222", os.path.join(self.repo, "a.py"))
        code = re.search(r"board_go with code ([0-9a-f]{8})", r["context"]).group(1)
        g = self.board.handle({"v": 1, "op": "go", "code": code, "words": "yes, go ahead"})
        self.assertTrue(g["ok"], g)
        self.assertEqual(self.op("pre_edit", "aaaaaaaa-2222", os.path.join(self.repo, "a.py"))["decision"], "allow")
        self.claim("cccccccc-3333", "a.py")                    # a third session's claim needs its own go
        self.assertEqual(self.op("pre_edit", "aaaaaaaa-2222", os.path.join(self.repo, "a.py"))["decision"], "deny")

    def test_go_refuses_a_wrong_used_or_wordless_code(self):
        self.claim("bbbbbbbb-1111", "a.py")
        code = re.search(r"code ([0-9a-f]{8})",
                         self.op("pre_edit", "aaaaaaaa-2222", os.path.join(self.repo, "a.py"))["context"]).group(1)
        for c, words in (("deadbeef", "yes"), (code, ""), (code, "   ")):
            with self.subTest(code=c, words=words):
                self.assertFalse(self.board.handle({"v": 1, "op": "go", "code": c, "words": words})["ok"])
        self.assertTrue(self.board.handle({"v": 1, "op": "go", "code": code, "words": "yes"})["ok"])
        self.assertFalse(self.board.handle({"v": 1, "op": "go", "code": code, "words": "yes"})["ok"])

    def test_several_paths_one_refusal(self):
        a, b = os.path.join(self.repo, "a.py"), os.path.join(self.repo, "b.py")
        self.claim("bbbbbbbb-1111", "a.py")
        self.claim("cccccccc-3333", "b.py")
        board_payload.READERS["multi"] = lambda p: board_payload.Event(
            agent="multi", session="multi:aaaa", cwd=self.repo, tool="patch", paths=[a, b], kind="edit")
        self.addCleanup(board_payload.READERS.pop, "multi")
        r = self.board.handle({"v": 1, "op": "pre_edit", "agent": "multi", "event": {"x": 1}})
        self.assertEqual(r["decision"], "deny")
        self.assertEqual(len(re.findall(r"board_go with code", r["context"])), 1)
        self.assertIn(a, r["context"])
        self.assertIn(b, r["context"])

    def test_spellings_of_one_new_file_meet_one_claim(self):
        link = os.path.join(self.tmp.name, "link")
        os.symlink(self.repo, link)
        self.op("post_edit", "bbbbbbbb-1111", os.path.join(link, "sub", "..", "new.txt"))
        r = self.op("pre_edit", "aaaaaaaa-2222", os.path.join(self.repo, "new.txt"))
        self.assertEqual(r["decision"], "deny")

    def test_the_note_nudge_comes_once_with_a_code(self):
        first = self.claim("aaaaaaaa-2222", "a.py")
        code = re.search(r'code="([0-9a-f]{8})"', first["context"]).group(1)
        self.assertNotIn("board_note", self.claim("aaaaaaaa-2222", "b.py").get("context", ""))
        self.assertFalse(self.board.handle({"v": 1, "op": "note", "code": "deadbeef", "text": "x"})["ok"])
        self.assertTrue(self.board.handle({"v": 1, "op": "note", "code": code, "text": "fixing invoices"})["ok"])
        self.assertEqual(self.store.session("claude:aaaaaaaa-2222")["note"], "fixing invoices")


if __name__ == "__main__":
    unittest.main()
