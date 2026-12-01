"""The board's git helper (lib/board_git.py): never takes a lock, never follows inherited git variables."""
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))

import board_git  # noqa: E402

# git for test fixtures, with no global or system config (and a HOME with none, for git before 2.32)
_NO_GIT_HOME = os.path.join(tempfile.gettempdir(), "cortex-tests-no-git-config")
GIT_ENV = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", HOME=_NO_GIT_HOME,
               XDG_CONFIG_HOME=_NO_GIT_HOME)


def git(*args):
    return subprocess.run(["git", "-c", "user.email=t@example.org", "-c", "user.name=t", *args],
                          capture_output=True, check=True, env=GIT_ENV, text=True).stdout


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


class GitHelperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = os.path.realpath(os.path.join(self.tmp.name, "shop-api"))
        git("init", "-q", self.repo)
        write(os.path.join(self.repo, "a.py"), "a\n")
        write(os.path.join(self.repo, "gone.py"), "g\n")
        git("-C", self.repo, "add", "-A")
        git("-C", self.repo, "commit", "-q", "-m", "init")

    def test_dirty_lists_modified_new_and_deleted_files(self):
        write(os.path.join(self.repo, "a.py"), "changed\n")
        write(os.path.join(self.repo, "new", "b.py"), "b\n")
        os.remove(os.path.join(self.repo, "gone.py"))
        d = board_git.dirty(self.repo)
        self.assertEqual(set(d), {os.path.join(self.repo, p) for p in ("a.py", "new/b.py", "gone.py")})
        self.assertEqual(d[os.path.join(self.repo, "gone.py")], -1.0)
        self.assertGreater(d[os.path.join(self.repo, "a.py")], 0)

    def test_no_index_lock_is_taken(self):
        # a file touched but unchanged makes a plain `git status` refresh (rewrite) the index; this must not
        index = os.path.join(self.repo, ".git", "index")
        before = os.stat(index).st_mtime_ns
        time.sleep(0.05)
        os.utime(os.path.join(self.repo, "a.py"))
        self.assertEqual(board_git.dirty(self.repo), {})
        self.assertEqual(os.stat(index).st_mtime_ns, before)
        self.assertFalse(os.path.exists(index + ".lock"))

    def test_checkout_top_for_a_new_file_and_outside_any_repo(self):
        self.assertEqual(board_git.checkout_top(os.path.join(self.repo, "not", "yet", "here.py")), self.repo)
        plain = os.path.join(self.tmp.name, "plain")
        os.makedirs(plain)
        self.assertEqual(board_git.checkout_top(os.path.join(plain, "x.txt")), "")

    def test_a_worktree_is_its_own_checkout(self):
        wt = os.path.realpath(os.path.join(self.tmp.name, "shop-api-fix"))
        git("-C", self.repo, "worktree", "add", "-q", wt)
        self.assertEqual(board_git.checkout_top(os.path.join(wt, "a.py")), wt)

    def test_new_commits_and_push_hashes(self):
        upstream = os.path.join(self.tmp.name, "upstream.git")
        git("init", "-q", "--bare", upstream)
        git("-C", self.repo, "remote", "add", "origin", upstream)
        git("-C", self.repo, "push", "-q", "-u", "origin", "HEAD")
        old = board_git.head(self.repo)
        for n in (1, 2):
            write(os.path.join(self.repo, f"c{n}.py"), f"{n}\n")
            git("-C", self.repo, "add", "-A")
            git("-C", self.repo, "commit", "-q", "-m", f"change {n}")
        new = board_git.head(self.repo)
        self.assertEqual([s for _, s in board_git.new_commits(self.repo, old, new)], ["change 1", "change 2"])
        self.assertEqual(board_git.new_commits(self.repo, new, new), [])
        self.assertEqual(len(board_git.push_hashes(self.repo, "git push")), 2)
        plain_repo = os.path.join(self.tmp.name, "no-upstream")
        git("init", "-q", plain_repo)
        self.assertEqual(board_git.push_hashes(plain_repo, "git push"), [])

    def test_the_first_commit_of_a_new_repo_is_found(self):
        fresh = os.path.join(self.tmp.name, "fresh")
        git("init", "-q", fresh)
        write(os.path.join(fresh, "a.py"), "a\n")
        git("-C", fresh, "add", "-A")
        git("-C", fresh, "commit", "-q", "-m", "first")
        self.assertEqual([s for _, s in board_git.new_commits(fresh, "", board_git.head(fresh))], ["first"])

    def test_a_push_naming_a_branch_checks_that_branch(self):
        upstream = os.path.join(self.tmp.name, "upstream.git")
        git("init", "-q", "--bare", upstream)
        git("-C", self.repo, "remote", "add", "origin", upstream)
        git("-C", self.repo, "push", "-q", "-u", "origin", "HEAD")
        main = git("-C", self.repo, "rev-parse", "--abbrev-ref", "HEAD").strip()
        git("-C", self.repo, "checkout", "-q", "-b", "feature")
        write(os.path.join(self.repo, "f.py"), "f\n")
        git("-C", self.repo, "add", "-A")
        git("-C", self.repo, "commit", "-q", "-m", "on feature")
        feature = board_git.head(self.repo)
        git("-C", self.repo, "checkout", "-q", main)                    # HEAD is up to date; feature is not
        self.assertEqual(board_git.push_hashes(self.repo, "git push"), [])
        self.assertEqual(board_git.push_hashes(self.repo, "git push origin feature:review"), [feature])
        self.assertEqual(board_git.push_hashes(self.repo, "git push -u origin feature"), [feature])
        self.assertEqual(board_git.push_hashes(self.repo, f"git push origin {main}"), [])
        for flags in ("-f", "--force", "--force-with-lease", f"--force-with-lease=review:{feature}"):
            with self.subTest(flags=flags):
                self.assertEqual(board_git.push_hashes(self.repo, f"git push {flags} origin feature:review"),
                                 [feature])

    def test_a_plain_push_checks_where_it_pushes_not_where_it_pulls(self):
        upstream, publish = (os.path.join(self.tmp.name, n) for n in ("upstream.git", "publish.git"))
        for bare in (upstream, publish):
            git("init", "-q", "--bare", bare)
        git("-C", self.repo, "remote", "add", "origin", upstream)
        git("-C", self.repo, "remote", "add", "publish", publish)
        git("-C", self.repo, "push", "-q", "-u", "origin", "HEAD")
        git("-C", self.repo, "push", "-q", "publish", "HEAD")
        write(os.path.join(self.repo, "p.py"), "p\n")
        git("-C", self.repo, "add", "-A")
        git("-C", self.repo, "commit", "-q", "-m", "pulled side only")
        git("-C", self.repo, "push", "-q", "origin", "HEAD")          # on the pull side, not yet where it pushes
        git("-C", self.repo, "config", "remote.pushDefault", "publish")
        git("-C", self.repo, "config", "push.default", "current")
        self.assertEqual(board_git.push_hashes(self.repo, "git push"), [board_git.head(self.repo)])

    def test_commits_after_the_window_are_not_its_own(self):
        old = board_git.head(self.repo)
        write(os.path.join(self.repo, "late.py"), "late\n")
        git("-C", self.repo, "add", "-A")
        git("-C", self.repo, "commit", "-q", "-m", "late")
        new = board_git.head(self.repo)
        self.assertEqual(board_git.new_commits(self.repo, old, new, since=0, until=int(time.time()) - 3600), [])
        self.assertEqual(len(board_git.new_commits(self.repo, old, new, since=0, until=int(time.time()) + 1)), 1)

    def test_git_never_inherits_index_or_object_store_overrides(self):
        passed = {}
        real_run = subprocess.run

        def run(args, **kwargs):
            passed.update(kwargs.get("env") or {})
            return real_run(args, **kwargs)
        overrides = {"GIT_INDEX_FILE": "/elsewhere/index", "GIT_OBJECT_DIRECTORY": "/elsewhere/objects",
                     "GIT_ALTERNATE_OBJECT_DIRECTORIES": "/elsewhere/alternates",
                     "GIT_CONFIG_GLOBAL": "/elsewhere/gitconfig", "GIT_CONFIG_SYSTEM": "/elsewhere/gitconfig",
                     "GIT_CONFIG_PARAMETERS": "'core.excludesfile'='/elsewhere/exclude'", "GIT_CONFIG_COUNT": "1",
                     "GIT_CONFIG_KEY_0": "core.excludesFile", "GIT_CONFIG_VALUE_0": "/elsewhere/exclude",
                     "GIT_TRACE": "/elsewhere/trace", "GIT_TRACE2_EVENT": "/elsewhere/t2",
                     "GIT_GRAFT_FILE": "/elsewhere/grafts"}
        opt_out = {"GIT_CONFIG_NOSYSTEM": "1"}                  # makes git read less: kept
        with mock.patch.dict(os.environ, dict(overrides, **opt_out)), \
                mock.patch.object(board_git.subprocess, "run", side_effect=run):
            board_git.head(self.repo)
        self.assertEqual(set(overrides) & set(passed), set())
        self.assertEqual(passed.get("GIT_CONFIG_NOSYSTEM"), "1")

    def test_a_folder_turned_into_a_link_mid_scan_is_not_looked_through(self):
        # each changed file's folder is checked when that file is looked at, not once for the scan
        sys.path.insert(0, os.path.join(ROOT, "lib"))
        import board_config
        nas = os.path.join(self.tmp.name, "nas")
        os.makedirs(nas)
        sub = os.path.join(self.repo, "sub")
        for name in ("a", "b"):
            write(os.path.join(sub, name), name + "\n")
        git("-C", self.repo, "add", "-A")
        git("-C", self.repo, "commit", "-q", "-m", "sub")
        for name in ("a", "b"):
            write(os.path.join(sub, name), name + " changed\n")
        cfg = board_config.BoardConfig(skip_paths=(nas,))
        seen, real_lstat = [], os.lstat

        def lstat(p, *a, **k):
            p = os.fspath(p)
            seen.append(p)
            got = real_lstat(p, *a, **k)
            if p == os.path.join(sub, "a"):           # after the first file: sub becomes a link into the skip folder
                os.rename(sub, sub + "-old")
                os.symlink(nas, sub)
            return got
        with mock.patch("os.lstat", side_effect=lstat), self.assertRaises(board_git.GitUnavailable):
            board_git.dirty(self.repo, cfg)
        self.assertNotIn(os.path.join(sub, "b"), seen)
        self.assertEqual([p for p in seen if p == nas or p.startswith(nas + "/")], [])

    def test_inherited_git_variables_are_ignored(self):
        other = os.path.join(self.tmp.name, "other")
        git("init", "-q", other)
        sub = os.path.join(self.repo, "sub")
        os.makedirs(sub)
        with mock.patch.dict(os.environ, {"GIT_DIR": os.path.join(other, ".git"), "GIT_WORK_TREE": other}):
            self.assertEqual(board_git.checkout_top(sub), self.repo)


if __name__ == "__main__":
    unittest.main()
