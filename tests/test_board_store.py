"""The board's config and store (lib/board_config.py, lib/board_store.py): live sessions, claims, codes, notes."""
import json
import os
import stat
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))

import board_config  # noqa: E402
import board_store  # noqa: E402

NOW = 1_800_000_000.0


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _load(self, data):
        path = os.path.join(self.tmp.name, "cfg.json")
        with open(path, "w") as f:
            f.write(data if isinstance(data, str) else json.dumps(data))
        return board_config.load(path)

    def test_bad_config_values_mean_defaults(self):
        cfg = self._load({"board_mode": "not-a-real-mode", "board_live_minutes": -3, "board_enabled": "yes",
                          "board_skip_paths": "not-a-list"})
        self.assertEqual((cfg.enabled, cfg.mode, cfg.live_minutes, cfg.skip_paths), (True, "warn", 30, ()))
        self.assertEqual(self._load("{ unreadable").mode, "warn")
        self.assertEqual(board_config.load(os.path.join(self.tmp.name, "missing.json")).live_minutes, 30)
        good = self._load({"board_mode": "stop", "board_live_minutes": 45, "board_enabled": False})
        self.assertEqual((good.enabled, good.mode, good.live_minutes), (False, "stop", 45))

    def test_ignored_and_skipped_paths(self):
        home = os.path.join(self.tmp.name, "home")
        os.makedirs(os.path.join(home, ".claude", "projects", "x"))
        skip = os.path.join(self.tmp.name, "skipme")
        with mock.patch.dict(os.environ, {"HOME": home}):
            cfg = self._load({"board_skip_paths": [skip], "board_ignore_paths": ["~/scratch/"]})
            self.assertTrue(board_config.ignored(os.path.join(home, ".claude", "projects", "x", "MEMORY.md"), cfg))
            self.assertTrue(board_config.ignored(os.path.join(home, ".claude", ".cortex_ops_log.jsonl"), cfg))
            self.assertTrue(board_config.ignored(os.path.join(home, "scratch", "a.txt"), cfg))
            self.assertFalse(board_config.ignored(os.path.join(home, "work", "a.txt"), cfg))
        self.assertTrue(board_config.skipped(os.path.join(skip, "a"), cfg))
        self.assertTrue(board_config.skipped(skip, cfg))
        self.assertFalse(board_config.skipped(skip + "-other/a", cfg))


class ConfigSafetyTests(ConfigTests):
    def test_a_fifo_config_is_not_waited_on_and_skips_everything(self):
        path = os.path.join(self.tmp.name, "fifo.json")
        os.mkfifo(path)
        t = time.monotonic()
        cfg = board_config.load(path)
        self.assertLess(time.monotonic() - t, 1.0)
        self.assertTrue(cfg.skip_all)
        self.assertTrue(board_config.skipped("/any/where", cfg))

    def test_a_malformed_skip_list_skips_everything(self):
        self.assertTrue(board_config.skipped("/any/where", self._load({"board_skip_paths": ["relative/x"]})))
        self.assertTrue(board_config.skipped("/any/where", self._load({"hygiene_skip_paths": "nope"})))
        self.assertFalse(board_config.skipped("/any/where", self._load({})))

    def test_hygiene_skip_paths_count_too(self):
        a, b = os.path.join(self.tmp.name, "a"), os.path.join(self.tmp.name, "b")
        cfg = self._load({"hygiene_skip_paths": [a]})
        self.assertTrue(board_config.skipped(os.path.join(a, "x"), cfg))
        cfg = self._load({"board_skip_paths": [a], "hygiene_skip_paths": [b]})
        self.assertTrue(board_config.skipped(os.path.join(a, "x"), cfg))
        self.assertTrue(board_config.skipped(os.path.join(b, "x"), cfg))

    def test_nothing_inside_a_skip_folder_is_looked_at(self):
        skip = os.path.join(self.tmp.name, "mount")
        os.makedirs(os.path.join(skip, "deep"))
        cfg = self._load({"board_skip_paths": [skip]})
        seen = []
        real_lstat = os.lstat

        def recording(p, *a, **k):
            seen.append(os.fspath(p))
            return real_lstat(p, *a, **k)
        with mock.patch("os.lstat", side_effect=recording):
            self.assertTrue(board_config.skipped(os.path.join(skip, "deep", "x.txt"), cfg))
            self.assertFalse(board_config.ignored(os.path.join(skip, "deep", "x.txt"), cfg))
        self.assertEqual([p for p in seen if p == skip or p.startswith(skip + "/")], [])

    def _looks(self, inside, fn):
        """The looks (os.lstat calls) fn makes at or under the folder inside."""
        seen, real_lstat = [], os.lstat

        def recording(p, *a, **k):
            seen.append(os.fspath(p))
            return real_lstat(p, *a, **k)
        with mock.patch("os.lstat", side_effect=recording):
            fn()
        return [p for p in seen if p == inside or p.startswith(inside + "/")]

    def test_a_link_into_a_skip_folder_is_never_followed_inside_it(self):
        skip = os.path.join(self.tmp.name, "mount")
        os.makedirs(os.path.join(skip, "deep"))
        link = os.path.join(self.tmp.name, "link")
        os.symlink(skip, link)
        cfg = self._load({"board_skip_paths": [skip]})
        via_link = os.path.join(link, "deep", "x.txt")
        self.assertEqual(self._looks(skip, lambda: (board_config.skipped(via_link, cfg),
                                                    board_config.ignored(via_link, cfg))), [])
        self.assertTrue(board_config.skipped(via_link, cfg))

    def test_a_skip_folder_named_two_ways_is_never_looked_inside(self):
        real = os.path.join(self.tmp.name, "real")
        mount = os.path.join(real, "mount")
        os.makedirs(os.path.join(mount, "deep"))
        safe = os.path.join(self.tmp.name, "safe")
        os.makedirs(safe)
        os.symlink(real, os.path.join(safe, "alias"))
        by_link, inside = os.path.join(safe, "alias", "mount"), os.path.join(mount, "deep", "skip")
        path = os.path.join(self.tmp.name, "two.json")
        for data in ({"board_skip_paths": [by_link, inside]}, {"board_skip_paths": [inside, by_link]},
                     {"board_skip_paths": [inside], "hygiene_skip_paths": [by_link]}):
            with self.subTest(data=data):
                with open(path, "w") as f:
                    json.dump(data, f)
                self.assertEqual(self._looks(mount, lambda: board_config.load(path)), [])
                self.assertTrue(board_config.skipped(os.path.join(mount, "deep", "a.txt"), board_config.load(path)))

    def test_reading_the_config_looks_inside_no_skip_folder(self):
        inside = os.path.join(self.tmp.name, "a", "b")
        path = os.path.join(self.tmp.name, "nested.json")
        with open(path, "w") as f:
            json.dump({"board_skip_paths": [inside, os.path.join(inside, "c", "d")],
                       "board_ignore_paths": [os.path.join(inside, "e") + "/"]}, f)
        self.assertEqual(self._looks(inside, lambda: board_config.load(path)), [])

    def test_the_on_off_switch_is_read_without_resolving_anything(self):
        path = os.path.join(self.tmp.name, "switch.json")
        with open(path, "w") as f:
            json.dump({"board_enabled": False, "board_skip_paths": ["/x/y"]}, f)
        self.assertEqual(self._looks("/", lambda: self.assertFalse(board_config.enabled(path))), [])
        os.unlink(path)
        self.assertTrue(board_config.enabled(path))

    def test_a_config_that_should_be_there_but_is_not_skips_everything(self):
        dangling = os.path.join(self.tmp.name, "dangling.json")
        os.symlink(os.path.join(self.tmp.name, "nowhere.json"), dangling)
        none = os.path.join(self.tmp.name, "none.json")
        without = {k: v for k, v in os.environ.items() if k != "CORTEX_CONFIG"}
        with mock.patch.dict(os.environ, without, clear=True):
            self.assertTrue(board_config.load(dangling).skip_all)         # a link to nothing
            self.assertFalse(board_config.load(none).skip_all)            # simply no config: nothing to skip
        with mock.patch.dict(os.environ, {"CORTEX_CONFIG": none}):
            self.assertTrue(board_config.load().skip_all)                 # named on purpose, and not there

    def test_a_parent_step_in_a_skip_entry_skips_everything(self):
        # "/safe/link/../mount" is not "/safe/mount" when link leads elsewhere: the folder meant can't be told
        self.assertTrue(self._load({"board_skip_paths": ["/a/link/../mount"]}).skip_all)
        self.assertTrue(self._load({"hygiene_skip_paths": ["/a/link/../mount"]}).skip_all)
        self.assertFalse(self._load({"board_skip_paths": ["/a/mount"]}).skip_all)

    def test_a_nul_in_a_skip_entry_skips_everything(self):
        self.assertTrue(self._load({"hygiene_skip_paths": ["/a\u0000b"]}).skip_all)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "board.sqlite")
        self.s = board_store.Store(self.path)

    def test_the_store_file_is_owner_only(self):
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)

    def test_a_session_is_live_only_within_the_window(self):
        self.s.touch("claude:a", "claude", "/w", NOW - 29 * 60)
        self.s.touch("claude:b", "claude", "/w", NOW - 31 * 60)
        self.s.touch("claude:c", "claude", "/w", NOW)
        self.s.end_session("claude:c", NOW)
        self.assertEqual({r["session"] for r in self.s.live(NOW, 30)}, {"claude:a"})

    def test_claims_on_lists_only_live_sessions(self):
        self.s.touch("claude:a", "claude", "/w", NOW)
        self.s.touch("claude:old", "claude", "/w", NOW - 3600)
        self.s.add_claim("claude:a", "/w/f.py", "/w", "edit", NOW)
        self.s.add_claim("claude:old", "/w/g.py", "/w", "edit", NOW - 3600)
        got = self.s.claims_on(["/w/f.py", "/w/g.py"], NOW, 30)
        self.assertEqual([(c["session"], c["path"]) for c in got], [("claude:a", "/w/f.py")])

    def test_a_code_works_once_and_needs_words(self):
        self.s.touch("claude:a", "claude", "/w", NOW)
        self.s.touch("claude:b", "claude", "/w", NOW)                    # the claim's holder is live
        cid = self.s.add_claim("claude:b", "/w/f.py", "/w", "edit", NOW)
        code = self.s.issue_code("claude:a", "go", ["/w/f.py"], [cid], NOW)
        with self.assertRaises(board_store.BoardError):
            self.s.use_code(code, "   ", NOW)
        with self.assertRaises(board_store.BoardError):
            self.s.use_code("not-a-real-code", "yes go ahead", NOW)
        got = self.s.use_code(code, "yes go ahead", NOW)
        self.assertEqual((got["session"], got["paths"]), ("claude:a", ["/w/f.py"]))
        self.assertTrue(self.s.has_go("claude:a", "/w/f.py", cid))
        self.assertFalse(self.s.has_go("claude:a", "/w/f.py", cid + 1))
        with self.assertRaises(board_store.BoardError):
            self.s.use_code(code, "yes go ahead", NOW)

    def test_a_note_is_one_line_of_at_most_120_characters(self):
        self.s.touch("claude:a", "claude", "/w", NOW)
        self.s.set_note("claude:a", "fixing the hook\nin cortex " + "x" * 200)
        note = self.s.live(NOW, 30)[0]["note"]
        self.assertNotIn("\n", note)
        self.assertTrue(note.startswith("fixing the hook in cortex"))
        self.assertLessEqual(len(note), 120)

    def test_quiet_and_ended_sessions_give_up_their_claims(self):
        self.s.touch("claude:a", "claude", "/w", NOW - 31 * 60)
        self.s.touch("claude:b", "claude", "/w", NOW)
        self.s.touch("claude:c", "claude", "/w", NOW)
        for sid in ("a", "b", "c"):
            self.s.add_claim(f"claude:{sid}", f"/w/{sid}.py", "/w", "edit", NOW - 60)
        self.s.end_session("claude:c", NOW)
        self.s.end_quiet_claims(NOW, 30)
        self.assertEqual([len(self.s.claims_of(f"claude:{x}")) for x in "abc"], [0, 1, 0])

    def test_a_later_change_updates_the_claims_repo_and_time(self):
        self.s.add_claim("s1", "/w/x.py", "", "edit", 100.0, mtime=99.5)       # made before the folder was a repo
        self.s.add_claim("s1", "/w/x.py", "/w", "edit", 110.0, mtime=109.5)
        c = self.s.claims_of("s1")[0]
        self.assertEqual((c["repo"], c["mtime"]), ("/w", 109.5))
        self.s.add_claim("s1", "/w/x.py", "", "edit", 120.0)                    # a failed lookup forgets nothing
        self.assertEqual(self.s.claims_of("s1")[0]["repo"], "/w")

    def test_a_claim_number_is_never_given_out_twice(self):
        # a go names a claim by number: a number given again after a prune would let an old go clear a new claim
        first = self.s.add_claim("s1", "/w/a.py", "/w", "edit", 100.0)
        self.s.end_claims([first], 100.0)
        self.s.prune(100.0 + 8 * 86400)
        self.assertNotEqual(self.s.add_claim("s2", "/w/a.py", "/w", "edit", 100.0 + 8 * 86400), first)

    def test_uncertain_evidence_never_weakens_a_certain_claim(self):
        self.s.add_claim("s1", "/w/a.py", "/w", "edit", 100.0)
        self.s.add_claim("s1", "/w/a.py", "/w", "shell", 110.0, uncertain=True)
        self.assertEqual(self.s.claims_of("s1")[0]["uncertain"], 0)
        self.s.add_claim("s2", "/w/b.py", "/w", "shell", 100.0, uncertain=True)
        self.s.add_claim("s2", "/w/b.py", "/w", "edit", 110.0)                  # a sure change makes it sure
        self.assertEqual(self.s.claims_of("s2")[0]["uncertain"], 0)

    def test_a_claim_changed_since_it_was_read_is_not_ended(self):
        self.s.add_claim("s1", "/w/a.py", "/w", "edit", 100.0)
        seen = self.s.claims_of("s1")
        self.s.add_claim("s1", "/w/a.py", "/w", "edit", 100.0)                  # refreshed, even at the same time
        self.s.end_unchanged_claims(seen, 101.0)
        self.assertEqual(len(self.s.claims_of("s1")), 1)
        self.s.end_unchanged_claims(self.s.claims_of("s1"), 102.0)
        self.assertEqual(self.s.claims_of("s1"), [])

    def test_a_repo_snapshot_is_replaced_only_by_a_scan_of_the_one_it_read(self):
        self.s.save_repo_state("/w", {"/w/a.py": 1.0}, "h1", 100.0)
        seen = self.s.repo_state("/w")
        self.s.note_change("/w", "/w/b.py", 2.0)                         # changed since it was read
        self.assertFalse(self.s.save_repo_state("/w", {"/w/a.py": 1.0}, "h1", 101.0, expected=seen))
        self.assertIn("/w/b.py", self.s.repo_state("/w")["dirty"])
        self.assertTrue(self.s.save_repo_state("/w", {}, "h2", 102.0, expected=self.s.repo_state("/w")))
        self.assertFalse(self.s.save_repo_state("/v", {}, "h", 103.0, expected=seen))   # none there to replace
        self.assertTrue(self.s.save_repo_state("/v", {}, "h", 103.0, expected=None))

    def test_a_long_list_of_hashes_is_looked_up(self):
        # SQLite caps the variables in one query (999 before 3.32, 32766 after, more in some builds); a first push can list many
        self.assertEqual(self.s.commit_sessions("/w", [f"h{i}" for i in range(300000)]), {})

    def test_open_windows_lapse_and_close_at_start(self):
        old = self.s.command_start("claude:a", "/w", NOW - 3600)        # its end never came
        self.assertIsNone(self.s.take_command("claude:a", "/w", "", NOW))
        self.assertFalse(self.s.windows_overlap("/w", NOW - 5, NOW, other_than="claude:b"))
        self.s.command_start("claude:a", "/w", NOW - 30)
        self.assertTrue(self.s.windows_overlap("/w", NOW - 5, NOW, other_than="claude:b"))
        self.s.close_open_commands()
        self.assertFalse(self.s.windows_overlap("/w", NOW - 5, NOW, other_than="claude:b"))
        self.assertGreater(old, 0)

    def test_prune_drops_old_commits_and_repo_states(self):
        self.s.record_commits("/w", "claude:a", [("h1", "s")], NOW - 40 * 86400)
        self.s.save_repo_state("/w", {}, "h1", NOW - 8 * 86400)
        self.s.prune(NOW)
        self.assertEqual(self.s.commit_sessions("/w", ["h1"]), {})
        self.assertIsNone(self.s.repo_state("/w"))

    def test_prune_drops_week_old_sessions_and_month_old_goes(self):
        self.s.touch("claude:old", "claude", "/w", NOW - 8 * 86400)
        self.s.touch("claude:new", "claude", "/w", NOW - 86400)
        self.s.add_claim("claude:old", "/w/f.py", "/w", "edit", NOW - 8 * 86400)
        self.s.touch("claude:x", "claude", "/w", NOW - 40 * 86400)     # live when the go was given
        cid = self.s.add_claim("claude:x", "/w/g.py", "/w", "edit", NOW - 40 * 86400)
        code = self.s.issue_code("claude:new", "go", ["/w/g.py"], [cid], NOW - 40 * 86400)
        self.s.use_code(code, "go", NOW - 40 * 86400)
        self.s.prune(NOW)
        self.assertEqual({r["session"] for r in self.s.live(NOW, 10 * 86400 // 60)}, {"claude:new"})
        self.assertEqual(self.s.claims_of("claude:old"), [])
        self.assertFalse(self.s.has_go("claude:new", "/w/g.py", cid))


if __name__ == "__main__":
    unittest.main()
