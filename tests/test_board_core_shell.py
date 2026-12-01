"""The board and shell commands: what a command changed, commits, and the warnings at push and add-all."""
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))

import board_config  # noqa: E402
import board_core  # noqa: E402
import board_git  # noqa: E402
import board_store  # noqa: E402

_NO_GIT_HOME = os.path.join(tempfile.gettempdir(), "cortex-tests-no-git-config")
GIT_ENV = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", HOME=_NO_GIT_HOME,
               XDG_CONFIG_HOME=_NO_GIT_HOME)


def git(*args):
    return subprocess.run(["git", "-c", "user.email=t@example.org", "-c", "user.name=t", *args],
                          capture_output=True, check=True, env=GIT_ENV, text=True).stdout


def write(path, text, mtime=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    if mtime is not None:
        os.utime(path, (mtime, mtime))


class NoGit:
    """For a repo the board must never run git in."""
    from board_git import GitUnavailable

    def __getattr__(self, name):
        raise AssertionError(f"git.{name} was called")


class ShellTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = os.path.realpath(os.path.join(self.tmp.name, "shop-api"))
        git("init", "-q", self.repo)
        write(os.path.join(self.repo, "a.py"), "a\n")
        git("-C", self.repo, "add", "-A")
        git("-C", self.repo, "commit", "-q", "-m", "init")
        self.mode = "stop"
        self.skip = ()
        self.store = board_store.Store(os.path.join(self.tmp.name, "board.sqlite"))
        self.board = board_core.Board(self.store, load_config=lambda: board_config.BoardConfig(
            mode=self.mode, skip_paths=self.skip))

    def shell(self, op, sid, command="make", cwd=None, call=None):
        event = {"session_id": sid, "cwd": cwd or self.repo, "tool_name": "Bash", "tool_input": {"command": command}}
        if call:
            event["tool_use_id"] = call
        return self.board.handle({"v": 1, "op": op, "agent": "claude", "event": event})

    def edit(self, op, sid, name):
        return self.board.handle({"v": 1, "op": op, "agent": "claude", "event": {
            "session_id": sid, "cwd": self.repo, "tool_name": "Edit",
            "tool_input": {"file_path": os.path.join(self.repo, name)}}})

    def run_command(self, sid, change=None, command="make", cwd=None, call=None):
        pre = self.shell("pre_shell", sid, command, cwd, call)
        if change:
            change()
        post = self.shell("post_shell", sid, command, cwd, call)
        return pre, post

    def fake_time(self, start=None):
        """The board's clock from now on is self.t, set by the test (file times are set to match)."""
        self.t = time.time() if start is None else start
        self.board.clock = lambda: self.t
        return self.t

    def claimed(self, sid):
        return {(os.path.basename(c["path"]), c["how"], c["uncertain"]) for c in self.store.claims_of(f"claude:{sid}")}

    def test_a_file_changed_in_the_window_is_claimed(self):
        self.run_command("aaaa", lambda: write(os.path.join(self.repo, "a.py"), "changed\n"))
        self.assertEqual(self.claimed("aaaa"), {("a.py", "shell", 0)})

    def test_a_file_changed_before_the_window_is_not_pinned_on_the_command(self):
        self.run_command("aaaa")                                      # the repo's state is known from here on
        write(os.path.join(self.repo, "a.py"), "an editor's change\n", mtime=time.time() - 60)
        self.run_command("aaaa")
        self.assertEqual(self.claimed("aaaa"), set())

    def test_overlapping_windows_make_an_uncertain_claim_that_never_refuses(self):
        self.run_command("aaaa")
        self.shell("pre_shell", "bbbb")                               # another session's command is still running
        self.run_command("aaaa", lambda: write(os.path.join(self.repo, "a.py"), "whose?\n"))
        self.assertEqual(self.claimed("aaaa"), {("a.py", "shell", 1)})
        self.assertEqual(self.edit("pre_edit", "cccc", "a.py")["decision"], "allow")

    def test_overlap_with_another_sessions_claim_says_tell_the_user_now(self):
        self.edit("pre_edit", "bbbb", "a.py")
        write(os.path.join(self.repo, "a.py"), "b's change\n")
        self.edit("post_edit", "bbbb", "a.py")
        self.run_command("aaaa")
        _, post = self.run_command("aaaa", lambda: write(os.path.join(self.repo, "a.py"), "a's change\n"))
        self.assertIn("tell the user now", post["context"])
        self.assertIn("bbbb", post["context"])

    def test_a_commit_ends_the_claims_and_records_the_commit_for_the_session(self):
        write(os.path.join(self.repo, "a.py"), "a's change\n")
        self.edit("post_edit", "aaaa", "a.py")
        self.run_command("aaaa")

        def commit():
            git("-C", self.repo, "commit", "-q", "-am", "fix rounding")
        self.run_command("aaaa", commit, command="git commit -am 'fix rounding'")
        self.assertEqual(self.claimed("aaaa"), set())
        head = git("-C", self.repo, "rev-parse", "HEAD").strip()
        self.assertEqual(self.store.commit_sessions(self.repo, [head])[head]["session"], "claude:aaaa")

    def test_push_warns_about_another_sessions_commits(self):
        upstream = os.path.join(self.tmp.name, "up.git")
        git("init", "-q", "--bare", upstream)
        git("-C", self.repo, "remote", "add", "origin", upstream)
        git("-C", self.repo, "push", "-q", "-u", "origin", "HEAD")
        self.run_command("bbbb")

        def commit():
            write(os.path.join(self.repo, "b.py"), "b\n")
            git("-C", self.repo, "add", "b.py")
            git("-C", self.repo, "commit", "-q", "-m", "b's work")
        self.run_command("bbbb", commit, command="git commit")
        pre = self.shell("pre_shell", "aaaa", "git push")
        self.assertIn("b's work", pre["context"])
        self.assertIn("bbbb", pre["context"])

    def test_add_all_warns_about_another_sessions_claimed_files(self):
        write(os.path.join(self.repo, "a.py"), "b's change\n")
        self.edit("post_edit", "bbbb", "a.py")
        pre = self.shell("pre_shell", "aaaa", "git add -A && git commit -m wip")
        self.assertIn(os.path.join(self.repo, "a.py"), pre["context"])
        self.assertIn("bbbb", pre["context"])
        self.assertNotIn("deny", pre.get("decision", ""))

    def test_a_failed_commands_open_window_lapses(self):
        # a command whose end never came (it failed or was interrupted) must not make every later claim uncertain
        self.store.command_start("claude:aaaa", self.repo, time.time() - 3600)
        self.run_command("bbbb")
        self.run_command("bbbb", lambda: write(os.path.join(self.repo, "b.py"), "x\n"))
        self.assertEqual(self.claimed("bbbb"), {("b.py", "shell", 0)})

    def test_an_edit_during_another_sessions_command_is_not_credited_to_it(self):
        self.run_command("aaaa")
        self.shell("pre_shell", "aaaa")
        write(os.path.join(self.repo, "a.py"), "b's edit\n")
        self.edit("post_edit", "bbbb", "a.py")
        post = self.shell("post_shell", "aaaa")
        self.assertEqual(self.claimed("aaaa"), set())
        self.assertNotIn("tell the user now", post.get("context", ""))
        self.assertEqual(self.edit("pre_edit", "bbbb", "a.py")["decision"], "allow")

    def test_a_command_that_undoes_another_sessions_change_is_reported(self):
        write(os.path.join(self.repo, "a.py"), "b's change\n")
        self.edit("post_edit", "bbbb", "a.py")
        self.run_command("aaaa")
        _, post = self.run_command("aaaa", lambda: write(os.path.join(self.repo, "a.py"), "a\n"))   # back as committed
        self.assertIn("tell the user now", post["context"])
        self.assertIn("bbbb", post["context"])

    def test_a_git_ignored_file_keeps_its_claim(self):
        write(os.path.join(self.repo, ".gitignore"), "local.env\n")
        git("-C", self.repo, "add", ".gitignore")
        git("-C", self.repo, "commit", "-q", "-m", "ignore")
        write(os.path.join(self.repo, "local.env"), "x=1\n")
        self.edit("post_edit", "bbbb", "local.env")
        self.board.sweep()
        self.assertEqual(self.edit("pre_edit", "aaaa", "local.env")["decision"], "deny")

    def test_commits_made_outside_the_window_are_not_credited(self):
        self.run_command("aaaa")
        write(os.path.join(self.repo, "c.py"), "c\n")
        git("-C", self.repo, "add", "c.py")
        old = "@%d +0000" % (int(time.time()) - 3600)
        subprocess.run(["git", "-c", "user.email=t@example.org", "-c", "user.name=t", "-C", self.repo, "commit", "-q",
                        "-m", "the owner's own commit"], check=True, capture_output=True,
                       env=dict(GIT_ENV, GIT_COMMITTER_DATE=old, GIT_AUTHOR_DATE=old))
        head = git("-C", self.repo, "rev-parse", "HEAD").strip()
        self.run_command("aaaa")
        self.assertEqual(self.store.commit_sessions(self.repo, [head]), {})

    def test_a_first_push_without_upstream_is_checked(self):
        upstream = os.path.join(self.tmp.name, "up.git")
        git("init", "-q", "--bare", upstream)
        git("-C", self.repo, "remote", "add", "origin", upstream)
        git("-C", self.repo, "push", "-q", "-u", "origin", "HEAD")
        git("-C", self.repo, "checkout", "-q", "-b", "feature")
        self.run_command("bbbb")

        def commit():
            write(os.path.join(self.repo, "f.py"), "f\n")
            git("-C", self.repo, "add", "f.py")
            git("-C", self.repo, "commit", "-q", "-m", "b's feature work")
        self.run_command("bbbb", commit, command="git commit")
        pre = self.shell("pre_shell", "aaaa", "git push -u origin feature")
        self.assertIn("b's feature work", pre["context"])

    def test_a_deletion_before_the_window_is_not_credited(self):
        self.run_command("aaaa")
        os.remove(os.path.join(self.repo, "a.py"))
        os.utime(self.repo, (time.time() - 60, time.time() - 60))   # the delete happened a minute ago
        self.run_command("aaaa")
        self.assertEqual(self.claimed("aaaa"), set())

    def test_a_claim_made_before_git_init_ends_when_committed(self):
        proj = os.path.join(os.path.dirname(self.repo), "newproj")
        x = os.path.join(proj, "x.py")
        write(x, "1\n")

        def ev(op, sid):
            return self.board.handle({"v": 1, "op": op, "agent": "claude", "event": {
                "session_id": sid, "cwd": proj, "tool_name": "Edit", "tool_input": {"file_path": x}}})
        ev("post_edit", "bbbb")
        git("init", "-q", proj)
        self.board._tops.clear()                          # the folder lookups have lapsed
        write(x, "2\n")
        ev("post_edit", "bbbb")
        git("-C", proj, "add", "-A")
        git("-C", proj, "commit", "-q", "-m", "x")
        self.board.sweep()
        self.assertEqual(ev("pre_edit", "aaaa")["decision"], "allow")

    def test_another_sessions_own_revert_is_not_blamed_on_a_command(self):
        a = os.path.join(self.repo, "a.py")
        write(a, "b's change\n")
        self.edit("post_edit", "bbbb", "a.py")
        self.run_command("aaaa")                          # the first look: a baseline
        self.shell("pre_shell", "aaaa")
        write(a, "a\n")                                   # bbbb's edit tool puts it back as committed
        self.edit("post_edit", "bbbb", "a.py")
        post = self.shell("post_shell", "aaaa")
        self.assertNotIn("undid", post.get("context") or "")

    def test_an_edit_the_saved_state_missed_is_not_credited_to_a_command(self):
        a = os.path.join(self.repo, "a.py")
        write(a, "b1\n")
        self.edit("post_edit", "bbbb", "a.py")
        self.run_command("aaaa")
        self.shell("pre_shell", "aaaa")
        before = self.store.repo_state(self.repo)
        write(a, "b2\n")
        self.edit("post_edit", "bbbb", "a.py")
        # another command's end saved its snapshot just after this edit noted its time: the note is lost
        self.store.save_repo_state(self.repo, before["dirty"], before["head"], time.time())
        post = self.shell("post_shell", "aaaa")
        self.assertNotIn("tell the user now", post.get("context") or "")
        self.assertEqual([c for c in self.claimed("aaaa") if c[0] == "a.py"], [])

    def test_a_repo_holding_a_skip_folder_gets_no_git(self):
        self.skip = (os.path.join(self.repo, "mount"),)

        class TopOnly:
            GitUnavailable = board_git.GitUnavailable

            def checkout_top(self, path):
                return board_git.checkout_top(path)

            def __getattr__(self, name):
                raise AssertionError(f"git.{name} was called")
        self.board.git = TopOnly()
        self.run_command("aaaa", lambda: write(os.path.join(self.repo, "mount", "x"), "x\n"))
        self.run_command("aaaa", lambda: write(os.path.join(self.repo, "mount", "y"), "y\n"))
        self.board.sweep()
        self.assertEqual(self.claimed("aaaa"), set())

    def test_a_commit_lookup_that_times_out_still_tells(self):
        class SlowLog:
            GitUnavailable = board_git.GitUnavailable

            def new_commits(self, *args, **kwargs):
                raise board_git.GitUnavailable("timed out")

            def __getattr__(self, name):
                return getattr(board_git, name)
        self.board.git = SlowLog()
        a = os.path.join(self.repo, "a.py")
        write(a, "b's change\n")
        self.edit("post_edit", "bbbb", "a.py")
        self.run_command("aaaa")
        _, post = self.run_command("aaaa", lambda: write(a, "a's change\n"))
        self.assertIn("tell the user now", post["context"])

    def test_a_command_that_never_ran_leaves_no_window_open(self):
        T = self.fake_time()
        self.run_command("aaaa")                          # a baseline
        self.shell("pre_shell", "aaaa", call="refused")   # refused at the permission prompt: no end comes
        self.t = T + 60
        self.run_command("aaaa", call="next")             # the session's next command ends the dead window
        self.t = T + 61
        self.run_command("bbbb", lambda: write(os.path.join(self.repo, "a.py"), "b\n", mtime=T + 61))
        self.assertIn(("a.py", "shell", 0), self.claimed("bbbb"))     # not uncertain: aaaa has no window open

    def test_each_command_ends_its_own_window(self):
        T = self.fake_time()
        self.run_command("aaaa")
        self.t = T + 10
        self.shell("pre_shell", "aaaa", call="c1")
        self.t = T + 10.5
        self.shell("pre_shell", "aaaa", call="c2")        # two calls of one session, side by side
        self.t = T + 13
        self.shell("post_shell", "aaaa", call="c1")       # the first one ends first
        write(os.path.join(self.repo, "y.py"), "y\n", mtime=T + 15)    # the second, still running, writes
        self.t = T + 20
        self.shell("post_shell", "aaaa", call="c2")
        self.assertIn("y.py", {c[0] for c in self.claimed("aaaa")})

    def test_a_short_command_does_not_take_a_long_ones_change(self):
        T = self.fake_time()
        self.run_command("aaaa")                          # a baseline
        self.t = T + 100
        self.shell("pre_shell", "aaaa")                   # a long command starts
        write(os.path.join(self.repo, "a.py"), "a's change\n", mtime=T + 101)
        self.t = T + 105
        self.run_command("bbbb")                          # another session's short command changes nothing
        self.t = T + 107
        self.shell("post_shell", "aaaa")
        self.assertIn("a.py", {c[0] for c in self.claimed("aaaa")})
        self.assertEqual(self.claimed("bbbb"), set())
        self.assertEqual(self.store.outside_changes(0), [])

    def test_an_edit_whose_end_hook_is_late_is_not_taken_by_a_command(self):
        a = os.path.join(self.repo, "a.py")
        self.run_command("aaaa")                          # a baseline
        self.shell("pre_shell", "aaaa")
        self.edit("pre_edit", "bbbb", "a.py")             # bbbb's edit is allowed...
        write(a, "b's change\n")                          # ...and made, but its end hook has not run yet
        self.shell("post_shell", "aaaa")
        self.edit("post_edit", "bbbb", "a.py")
        self.assertEqual([c for c in self.claimed("aaaa") if c[0] == "a.py"], [])
        self.assertEqual(self.edit("pre_edit", "bbbb", "a.py")["decision"], "allow")

    def test_a_claim_refreshed_while_the_sweep_scans_stays(self):
        a = os.path.join(self.repo, "a.py")
        write(a, "b1\n")
        self.edit("post_edit", "bbbb", "a.py")
        git("-C", self.repo, "commit", "-qam", "b1")      # committed: the file is clean
        board, edit = self.board, self.edit

        class Racing:
            GitUnavailable = board_git.GitUnavailable

            def dirty(self, top, cfg=None):
                seen = board_git.dirty(top)               # the scan sees a.py clean...
                write(a, "b2\n")                          # ...then bbbb changes it again
                edit("post_edit", "bbbb", "a.py")
                return seen

            def __getattr__(self, name):
                return getattr(board_git, name)
        board.git = Racing()
        board.sweep()
        board.git = board_git
        self.assertEqual(self.edit("pre_edit", "aaaa", "a.py")["decision"], "deny")

    def test_git_never_runs_where_the_repo_metadata_is_in_a_skip_folder(self):
        base = os.path.dirname(self.repo)
        wt = os.path.join(base, "wt")
        git("-C", self.repo, "worktree", "add", "-q", wt)     # its .git file points into shop-api/.git
        meta = os.path.join(base, "meta")
        git("init", "-q", os.path.join(meta, "r"))
        linked = os.path.join(base, "linked")
        os.makedirs(linked)
        os.symlink(os.path.join(meta, "r", ".git"), os.path.join(linked, ".git"))
        self.skip = (os.path.join(self.repo, ".git"), meta)
        self.board.git = NoGit()
        for folder in (wt, linked):
            with self.subTest(folder=os.path.basename(folder)):
                self.run_command("aaaa", lambda: write(os.path.join(folder, "x.py"), "x\n"), cwd=folder)
                self.board.handle({"v": 1, "op": "post_edit", "agent": "claude", "event": {
                    "session_id": "bbbb", "cwd": folder, "tool_name": "Edit",
                    "tool_input": {"file_path": os.path.join(folder, "y.py")}}})
                self.board.sweep()

    def test_a_worktree_whose_metadata_is_not_skipped_is_tracked(self):
        wt = os.path.join(os.path.dirname(self.repo), "wt")
        git("-C", self.repo, "worktree", "add", "-q", wt)
        self.run_command("aaaa", cwd=wt)
        self.run_command("aaaa", lambda: write(os.path.join(wt, "x.py"), "x\n"), cwd=wt)
        self.assertIn("x.py", {c[0] for c in self.claimed("aaaa")})

    def _looks_under(self, inside, fn):
        """The looks (os.lstat calls) fn makes at or under the folder inside."""
        seen, real_lstat = [], os.lstat

        def recording(p, *a, **k):
            seen.append(os.fspath(p))
            return real_lstat(p, *a, **k)
        with mock.patch("os.lstat", side_effect=recording):
            fn()
        return [p for p in seen if p == inside or p.startswith(inside + "/")]

    def _edit_event(self, op, sid, name, call=None, failed=False):
        event = {"session_id": sid, "cwd": self.repo, "tool_name": "Edit",
                 "tool_input": {"file_path": os.path.join(self.repo, name)}}
        if call:
            event["tool_use_id"] = call
        if failed:
            event["hook_event_name"] = "PostToolUseFailure"
        return self.board.handle({"v": 1, "op": op, "agent": "claude", "event": event})

    def _seen_lstat(self, fn):
        """Every path fn hands to os.lstat."""
        seen, real_lstat = [], os.lstat

        def recording(p, *a, **k):
            seen.append(os.fspath(p))
            return real_lstat(p, *a, **k)
        with mock.patch("os.lstat", side_effect=recording):
            fn()
        return seen

    @staticmethod
    def _at_or_under(paths, *folders):
        return [p for p in paths if any(p == f or p.startswith(f + "/") for f in folders)]

    def test_a_checkout_that_became_a_link_is_not_swept_under_its_old_name(self):
        base = os.path.dirname(self.repo)
        work, backup = os.path.join(base, "work"), os.path.join(base, "backup")
        os.makedirs(work)
        os.makedirs(backup)
        repo = os.path.join(work, "repo")
        git("init", "-q", repo)
        self.run_command("aaaa", cwd=repo)
        self.run_command("aaaa", lambda: write(os.path.join(repo, "x.py"), "x\n"), cwd=repo)   # a claim there
        os.rename(repo, os.path.join(backup, "repo"))
        os.symlink(os.path.join(backup, "repo"), repo)                # the checkout is now a link elsewhere
        meta = os.path.join(backup, "repo", ".git")
        self.skip = (meta,)
        self.board.git = NoGit()
        seen = self._seen_lstat(self.board.sweep)
        self.assertEqual(self._at_or_under(seen, meta, os.path.join(repo, ".git")), [])
        self.assertIn("x.py", {c[0] for c in self.claimed("aaaa")})

    def test_a_checkout_that_became_a_link_to_another_repo_keeps_its_claims(self):
        base = os.path.dirname(self.repo)
        repo, other = os.path.join(base, "work-repo"), os.path.join(base, "other-repo")
        for r in (repo, other):
            git("init", "-q", r)
        self.run_command("aaaa", cwd=repo)
        self.run_command("aaaa", lambda: write(os.path.join(repo, "x.py"), "x\n"), cwd=repo)
        os.rename(repo, repo + "-moved")
        os.symlink(other, repo)                           # the old key now names a clean, unrelated checkout
        self.board.sweep()
        self.assertIn("x.py", {c[0] for c in self.claimed("aaaa")})

    def test_a_checkout_whose_git_dir_moved_into_a_skip_folder_meanwhile_gets_no_git(self):
        nas = os.path.join(os.path.dirname(self.repo), "nas")
        os.makedirs(nas)
        self.skip = (nas,)
        self.run_command("aaaa")                          # the checkout is looked up, and the answer kept
        self.shell("pre_shell", "aaaa")
        os.rename(os.path.join(self.repo, ".git"), os.path.join(nas, "shop.git"))
        write(os.path.join(self.repo, ".git"), f"gitdir: {os.path.join(nas, 'shop.git')}\n")
        self.board.git = NoGit()
        self.shell("post_shell", "aaaa")
        self.shell("pre_shell", "aaaa")

    def test_a_folder_replaced_by_a_link_into_a_skip_folder_is_never_looked_through(self):
        nas = os.path.join(os.path.dirname(self.repo), "nas")
        write(os.path.join(nas, "file"), "on the mount\n")
        sub = os.path.join(self.repo, "sub")
        write(os.path.join(sub, "file"), "tracked\n")
        git("-C", self.repo, "add", "-A")
        git("-C", self.repo, "commit", "-qm", "sub")
        self.skip = (nas,)
        self.run_command("aaaa")

        def replace():
            os.remove(os.path.join(sub, "file"))
            os.rmdir(sub)
            os.symlink(nas, sub)                          # git now lists sub/file as deleted
        seen = self._seen_lstat(lambda: self.run_command("aaaa", replace))
        self.assertEqual([p for p in seen if p.startswith(sub + "/")] + self._at_or_under(seen, nas), [])

    def test_git_metadata_files_linked_into_a_skip_folder_stop_git(self):
        base = os.path.dirname(self.repo)
        nas = os.path.join(base, "nas")
        os.makedirs(nas)
        self.skip = (nas,)
        for name in ("config", "index", "HEAD", "packed-refs", "refs", os.path.join("info", "exclude"),
                     os.path.join("objects", "pack")):
            with self.subTest(file=name):
                label = "r-" + name.replace("/", "-")
                repo = os.path.join(base, label)
                git("init", "-q", repo)
                write(os.path.join(repo, "a"), "a\n")
                git("-C", repo, "add", "-A")
                git("-C", repo, "commit", "-qm", "a")
                git("-C", repo, "pack-refs", "--all")      # so packed-refs is there
                f = os.path.join(repo, ".git", name)
                os.rename(f, os.path.join(nas, label))
                os.symlink(os.path.join(nas, label), f)
                self.board.git = NoGit()
                self.run_command("aaaa", cwd=repo)

    def test_an_empty_git_folder_is_climbed_past_to_the_checkout_git_would_use(self):
        # git climbs past a .git folder that isn't one (no HEAD; or a HEAD but no objects or refs): so does the check
        self.skip = (os.path.join(self.repo, ".git"),)
        self.board.git = NoGit()
        for name, head in (("empty", None), ("head-only", "ref: refs/heads/main\n")):
            with self.subTest(case=name):
                sub = os.path.join(self.repo, name)
                os.makedirs(os.path.join(sub, ".git"))
                if head:
                    write(os.path.join(sub, ".git", "HEAD"), head)
                self.run_command("aaaa", cwd=sub)

    def test_a_git_folder_with_a_broken_head_is_climbed_past(self):
        # git judges a .git folder by its HEAD too: an empty one (after a crash) is climbed past, so the next counts
        sub = os.path.join(self.repo, "sub")
        git("init", "-q", sub)
        write(os.path.join(sub, ".git", "HEAD"), "")
        self.skip = (os.path.join(self.repo, ".git"),)
        self.board.git = NoGit()
        self.run_command("aaaa", cwd=sub)

    def test_a_worktrees_own_git_folder_is_judged_by_its_common_folder(self):
        # a worktree's own folder has no objects of its own: git takes it as a repo all the same, through commondir
        base = os.path.dirname(self.repo)
        nas = os.path.join(base, "nas")
        main, wt, admin = os.path.join(nas, "main"), os.path.join(base, "wt"), os.path.join(base, "wt-admin")
        git("init", "-q", main)
        write(os.path.join(main, "a"), "a\n")
        git("-C", main, "add", "-A")
        git("-C", main, "commit", "-qm", "a")
        git("-C", main, "worktree", "add", "-q", wt)
        shutil.copytree(os.path.join(main, ".git", "worktrees", "wt"), admin)
        write(os.path.join(admin, "commondir"), os.path.join(main, ".git") + "\n")
        os.remove(os.path.join(wt, ".git"))
        os.symlink(admin, os.path.join(wt, ".git"))
        self.skip = (nas,)
        self.board.git = NoGit()
        self.run_command("aaaa", cwd=wt)

    def test_a_relative_pointer_read_through_a_git_link_counts_from_the_checkout(self):
        # git reads "gitdir: ../x" from the checkout's folder, not from where the pointer file sits
        base = os.path.dirname(self.repo)
        meta, proj = os.path.join(base, "meta-rel.git"), os.path.join(base, "rel-proj")
        git("init", "-q", "--separate-git-dir", meta, proj)
        pointer = os.path.join(base, "pointers-rel", "deeper", "proj")
        write(pointer, "gitdir: ../meta-rel.git\n")       # from rel-proj: meta; from deeper: nothing
        os.remove(os.path.join(proj, ".git"))
        os.symlink(pointer, os.path.join(proj, ".git"))
        self.run_command("aaaa", cwd=proj)
        self.run_command("aaaa", lambda: write(os.path.join(proj, "x.py"), "x\n"), cwd=proj)
        self.assertIn("x.py", {c[0] for c in self.claimed("aaaa")})
        self.skip = (meta,)
        self.board.git = NoGit()
        self.run_command("aaaa", cwd=proj)

    def test_a_git_link_to_a_pointer_file_is_followed(self):
        base = os.path.dirname(self.repo)
        meta, pointers, proj = (os.path.join(base, n) for n in ("meta.git", "pointers", "linked-proj"))
        git("init", "-q", "--separate-git-dir", meta, proj)
        os.makedirs(pointers)
        os.rename(os.path.join(proj, ".git"), os.path.join(pointers, "proj"))   # "gitdir: <meta>"
        os.symlink(os.path.join(pointers, "proj"), os.path.join(proj, ".git"))
        self.run_command("aaaa", cwd=proj)
        self.run_command("aaaa", lambda: write(os.path.join(proj, "x.py"), "x\n"), cwd=proj)
        self.assertIn("x.py", {c[0] for c in self.claimed("aaaa")})       # tracked, not skipped by mistake
        self.skip = (meta,)
        self.board.git = NoGit()
        self.run_command("aaaa", cwd=proj)                                 # and its target still counts

    def test_a_claim_in_a_folder_replaced_by_a_link_into_a_skip_folder_is_kept(self):
        nas = os.path.join(os.path.dirname(self.repo), "nas")
        write(os.path.join(nas, "file"), "on the mount\n")
        sub = os.path.join(self.repo, "sub")
        write(os.path.join(sub, "file"), "tracked\n")
        git("-C", self.repo, "add", "-A")
        git("-C", self.repo, "commit", "-qm", "sub")
        self.skip = (nas,)
        self.run_command("aaaa")
        self.run_command("aaaa", lambda: write(os.path.join(sub, "file"), "changed\n"))
        self.assertIn("file", {c[0] for c in self.claimed("aaaa")})
        os.remove(os.path.join(sub, "file"))
        os.rmdir(sub)
        os.symlink(nas, sub)                          # git now lists sub/file as deleted, and sub as a new link
        self.board.sweep()
        self.run_command("bbbb")
        self.assertIn("file", {c[0] for c in self.claimed("aaaa")})

    def test_another_sessions_claim_behind_a_folder_now_linked_into_a_skip_folder_is_never_looked_through(self):
        nas = os.path.join(os.path.dirname(self.repo), "nas")
        write(os.path.join(nas, "new.py"), "on the mount\n")
        sub = os.path.join(self.repo, "sub")
        write(os.path.join(sub, "new.py"), "untracked\n")
        self.skip = (nas,)
        self.edit("post_edit", "bbbb", os.path.join("sub", "new.py"))
        self.run_command("aaaa")

        def replace():
            os.remove(os.path.join(sub, "new.py"))
            os.rmdir(sub)
            os.symlink(nas, sub)                      # git now lists only the link: bbbb's claim is checked as undone
        seen = self._seen_lstat(lambda: self.run_command("aaaa", replace))
        self.assertEqual([p for p in seen if p.startswith(sub + "/")] + self._at_or_under(seen, nas), [])
        self.assertIn("new.py", {c[0] for c in self.claimed("bbbb")})   # its path is now skipped: not ended unlooked

    def test_borrowed_object_stores_are_followed_to_the_end(self):
        base = os.path.dirname(self.repo)
        nas = os.path.join(base, "nas")
        os.makedirs(os.path.join(nas, "objects"))
        self.skip = (nas,)
        ref, two, quoted = (os.path.join(base, n) for n in ("ref", "two-hops", "quoted"))
        for r in (ref, two, quoted):
            git("init", "-q", r)
        write(os.path.join(ref, ".git", "objects", "info", "alternates"), f"{nas}/objects\n")
        write(os.path.join(two, ".git", "objects", "info", "alternates"), f"{ref}/.git/objects\n")
        write(os.path.join(quoted, ".git", "objects", "info", "alternates"), f'"{nas}/objects"\n')
        # a record through a link and "..": older git tidies it (a local store), newer git follows the link first
        local, dotdot = os.path.join(base, "local"), os.path.join(base, "dotdot-alt")
        os.makedirs(os.path.join(local, "objects"))
        os.makedirs(os.path.join(nas, "deep"))
        os.symlink(os.path.join(nas, "deep"), os.path.join(local, "link"))
        git("init", "-q", dotdot)
        write(os.path.join(dotdot, ".git", "objects", "info", "alternates"), f"{local}/link/../objects\n")
        # a CR before the LF is part of the name for git: "lender\r" leads into the skip folder, "lender" doesn't
        cr = os.path.join(base, "cr-alt")
        os.makedirs(os.path.join(base, "cr-lender"))
        os.symlink(os.path.join(nas, "objects"), os.path.join(base, "cr-lender\r"))
        git("init", "-q", cr)
        write(os.path.join(cr, ".git", "objects", "info", "alternates"), os.path.join(base, "cr-lender") + "\r\n")
        # a borrowed store that holds a skip folder (git reads its objects there)
        lender, borrower = os.path.join(base, "lender"), os.path.join(base, "borrower")
        for r in (lender, borrower):
            git("init", "-q", r)
        self.skip += (os.path.join(lender, ".git", "objects", "ab"),)    # a fan-out folder: only "holds one" sees it
        write(os.path.join(borrower, ".git", "objects", "info", "alternates"), f"{lender}/.git/objects\n")
        self.board.git = NoGit()
        for folder in (two, quoted, borrower, dotdot, cr):
            with self.subTest(folder=os.path.basename(folder)):
                self.run_command("aaaa", cwd=folder)
        # stores that borrow from each other: the check ends, and git may run (no skip folder on the way)
        c1, c2 = os.path.join(base, "c1"), os.path.join(base, "c2")
        for r in (c1, c2):
            git("init", "-q", r)
        write(os.path.join(c1, ".git", "objects", "info", "alternates"), f"{c2}/.git/objects\n")
        write(os.path.join(c2, ".git", "objects", "info", "alternates"), f"{c1}/.git/objects\n")
        asked = []

        class TopOnly:
            GitUnavailable = board_git.GitUnavailable

            def checkout_top(self, path):
                asked.append(path)
                return ""

            def __getattr__(self, name):
                raise AssertionError(f"git.{name} was called")
        self.board.git = TopOnly()
        self.run_command("aaaa", cwd=c1)
        self.assertTrue(asked)

    def test_a_git_file_pointer_ending_in_crlf_still_works(self):
        base = os.path.dirname(self.repo)
        gd, proj = os.path.join(base, "sep.git"), os.path.join(base, "sep")
        git("init", "-q", "--separate-git-dir", gd, proj)
        write(os.path.join(proj, ".git"), f"gitdir: {gd}\r\n")
        self.run_command("aaaa", cwd=proj)
        self.run_command("aaaa", lambda: write(os.path.join(proj, "x.py"), "x\n"), cwd=proj)
        self.assertIn("x.py", {c[0] for c in self.claimed("aaaa")})

    def test_a_skip_folder_spelled_in_another_case_inside_a_checkout_stops_git(self):
        # on a disk that ignores case, git status in the checkout would walk into it by either spelling
        self.skip = (os.path.join(self.repo.swapcase(), "mount"),)
        self.board.git = NoGit()
        self.run_command("aaaa")

    def test_a_metadata_folder_that_is_itself_skipped_is_never_looked_at(self):
        meta = os.path.join(self.repo, ".git")
        self.skip = (meta,)
        self.board.git = NoGit()
        self.assertEqual(self._looks_under(meta, lambda: self.run_command("aaaa")), [])

    def test_git_metadata_that_leads_into_a_skip_folder_stops_git(self):
        base = os.path.dirname(self.repo)
        skip, common2 = os.path.join(base, "mount"), os.path.join(base, "common2")
        os.makedirs(skip)
        os.makedirs(os.path.join(common2, "objects"))
        self.skip = (skip, os.path.join(common2, "objects"))
        self.board.git = NoGit()
        # a .git file whose worktree's commondir is a link into the skip folder
        p1, gd1 = os.path.join(base, "p1"), os.path.join(base, "gd1")
        os.makedirs(gd1)
        write(os.path.join(p1, ".git"), f"gitdir: {gd1}\n")
        os.symlink(os.path.join(skip, "pointer"), os.path.join(gd1, "commondir"))
        # one whose common folder holds a skip folder
        p2, gd2 = os.path.join(base, "p2"), os.path.join(base, "gd2")
        write(os.path.join(p2, ".git"), f"gitdir: {gd2}\n")
        write(os.path.join(gd2, "commondir"), f"{common2}\n")
        # a repo that borrows its objects from inside the skip folder
        p3 = os.path.join(base, "p3")
        git("init", "-q", p3)
        write(os.path.join(p3, ".git", "objects", "info", "alternates"), f"{skip}/objects\n")
        # a .git file leading to a git dir (no worktree, no commondir) that holds a skip folder
        p4, meta4 = os.path.join(base, "p4"), os.path.join(base, "meta4.git")
        os.makedirs(os.path.join(meta4, "modules"))
        write(os.path.join(p4, ".git"), f"gitdir: {meta4}\n")
        self.skip += (os.path.join(meta4, "modules"),)
        for folder in (p1, p2, p3, p4):
            with self.subTest(folder=os.path.basename(folder)):
                self.run_command("aaaa", cwd=folder)

    def test_a_skip_folder_added_later_stops_git_at_once(self):
        wt = os.path.join(os.path.dirname(self.repo), "wt")
        git("-C", self.repo, "worktree", "add", "-q", wt)
        self.run_command("aaaa", cwd=wt)                  # the worktree's checkout is now looked up and kept
        self.skip = (os.path.join(self.repo, ".git"),)
        self.board.git = NoGit()
        self.run_command("aaaa", lambda: write(os.path.join(wt, "x.py"), "x\n"), cwd=wt)

    def test_the_sweep_runs_no_git_where_metadata_became_skipped(self):
        wt = os.path.join(os.path.dirname(self.repo), "wt")
        git("-C", self.repo, "worktree", "add", "-q", wt)
        self.run_command("aaaa", cwd=wt)
        self.run_command("aaaa", lambda: write(os.path.join(wt, "x.py"), "x\n"), cwd=wt)   # a claim in that repo
        self.skip = (os.path.join(self.repo, ".git"),)
        self.board.git = NoGit()
        self.board.sweep()

    def test_a_long_call_closed_as_stale_takes_its_window_back(self):
        T = self.fake_time()
        self.run_command("aaaa")
        self.t = T + 10
        self.shell("pre_shell", "aaaa", call="long")      # a sub-agent's long command, under the same session
        self.t = T + 50
        self.run_command("aaaa", call="short")            # its end closes "long" as stale
        write(os.path.join(self.repo, "x.py"), "x\n", mtime=T + 60)
        self.t = T + 70
        self.shell("post_shell", "aaaa", call="long")
        self.assertIn("x.py", {c[0] for c in self.claimed("aaaa")})

    def test_an_untagged_end_takes_one_untagged_window_and_never_a_tagged_one(self):
        T = self.fake_time()
        self.run_command("aaaa")
        self.t = T + 9
        self.shell("pre_shell", "aaaa", call="tagged")
        self.t = T + 10
        self.shell("pre_shell", "aaaa")
        self.t = T + 11
        self.shell("pre_shell", "aaaa")
        self.t = T + 12
        self.shell("post_shell", "aaaa")                  # which untagged one ended can't be told: one is taken
        still = self.store._q("SELECT call FROM commands WHERE end IS NULL ORDER BY id")
        self.assertEqual([r["call"] for r in still], ["tagged", ""])

    def test_an_end_with_an_id_its_start_lacked_still_pairs(self):
        self.run_command("aaaa")
        self.shell("pre_shell", "aaaa")
        write(os.path.join(self.repo, "a.py"), "a's change\n")
        self.shell("post_shell", "aaaa", call="late-id")
        self.assertIn("a.py", {c[0] for c in self.claimed("aaaa")})

    def test_an_ended_windows_starting_state_is_not_kept(self):
        self.run_command("aaaa", call="c1")
        self.run_command("aaaa", call="c2")
        rows = self.store._q("SELECT baseline FROM commands WHERE end IS NOT NULL")
        self.assertEqual([r["baseline"] for r in rows], [None, None])

    def test_a_failed_edit_stops_counting_as_about_to_land(self):
        a = os.path.join(self.repo, "a.py")
        self.run_command("aaaa")
        self._edit_event("pre_edit", "bbbb", "a.py", call="e1")
        self._edit_event("post_edit", "bbbb", "a.py", call="e1", failed=True)    # its old text was not found
        self.run_command("aaaa", lambda: write(a, "a's change\n"))
        self.assertIn("a.py", {c[0] for c in self.claimed("aaaa")})
        self.assertEqual(self.claimed("bbbb"), set())

    def test_a_refused_edit_stops_counting_at_its_sessions_next_prompt(self):
        a = os.path.join(self.repo, "a.py")
        self.run_command("aaaa")
        self._edit_event("pre_edit", "bbbb", "a.py", call="e1")                  # refused: no end hook comes
        self.board.handle({"v": 1, "op": "prompt", "agent": "claude",
                           "event": {"session_id": "bbbb", "cwd": self.repo, "prompt": "next"}})
        self.run_command("aaaa", lambda: write(a, "a's change\n"))
        self.assertIn("a.py", {c[0] for c in self.claimed("aaaa")})

    def test_two_edits_of_one_file_by_one_session_each_count_until_their_own_end(self):
        a = os.path.join(self.repo, "a.py")
        T = self.fake_time()
        self.run_command("aaaa")
        self.t = T + 10
        self.shell("pre_shell", "aaaa", call="c")
        self.t = T + 11
        self._edit_event("pre_edit", "bbbb", "a.py", call="e1")
        self._edit_event("pre_edit", "bbbb", "a.py", call="e2")
        write(a, "e1\n", mtime=T + 12)
        self.t = T + 12.5
        self._edit_event("post_edit", "bbbb", "a.py", call="e1")
        write(a, "e2 has landed, its end hook not yet\n", mtime=T + 13)
        self.t = T + 14
        self.shell("post_shell", "aaaa", call="c")
        self.assertEqual([c for c in self.claimed("aaaa") if c[0] == "a.py"], [])

    def test_an_edit_whose_repo_lookup_failed_is_not_credited_to_a_command(self):
        a = os.path.join(self.repo, "a.py")
        self.run_command("aaaa")
        self.shell("pre_shell", "aaaa", call="c")
        write(a, "b's change\n")

        class Slow:
            GitUnavailable = board_git.GitUnavailable

            def checkout_top(self, path):
                raise board_git.GitUnavailable("timed out")

            def __getattr__(self, name):
                return getattr(board_git, name)
        self.board._tops.clear()
        self.board.git = Slow()
        self.edit("post_edit", "bbbb", "a.py")            # claimed with no repo: the lookup timed out
        self.board.git = board_git
        self.board._tops.clear()
        post = self.shell("post_shell", "aaaa", call="c")
        self.assertEqual([c for c in self.claimed("aaaa") if c[0] == "a.py"], [])
        self.assertNotIn("tell the user now", post.get("context") or "")

    def _claim_with_no_repo(self, sid, name):
        """sid's edit of name, its repo lookup timed out: claimed with no repo."""
        class Slow:
            GitUnavailable = board_git.GitUnavailable

            def checkout_top(self, path):
                raise board_git.GitUnavailable("timed out")

            def __getattr__(self, attr):
                return getattr(board_git, attr)
        self.board._tops.clear()
        self.board.git = Slow()
        self.edit("post_edit", sid, name)
        self.board.git = board_git
        self.board._tops.clear()

    def test_a_claim_with_no_repo_still_warns_at_add_and_when_undone(self):
        a = os.path.join(self.repo, "a.py")
        self.run_command("aaaa")
        write(a, "b's change\n")
        self._claim_with_no_repo("bbbb", "a.py")
        pre, _ = self.run_command("aaaa", command="git add -A")
        self.assertIn("would also take these files", pre["context"])
        self.assertIn("a.py", pre["context"])
        _, post = self.run_command("aaaa", lambda: git("-C", self.repo, "checkout", "--", "a.py"))
        self.assertIn("undid changes", post["context"])

    def test_a_claim_with_no_repo_ends_when_committed(self):
        a = os.path.join(self.repo, "a.py")
        self.run_command("aaaa")
        write(a, "b's change\n")
        self._claim_with_no_repo("bbbb", "a.py")
        self.run_command("bbbb", lambda: git("-C", self.repo, "commit", "-qam", "b"), command="git commit -am b")
        self.assertEqual(self.claimed("bbbb"), set())
        self.assertEqual(self.edit("pre_edit", "aaaa", "a.py")["decision"], "allow")

    def test_an_untagged_end_after_a_refused_untagged_command_still_claims(self):
        T = self.fake_time()
        self.run_command("aaaa")
        self.t = T + 10
        self.shell("pre_shell", "aaaa")                   # refused: its end never comes
        self.t = T + 30
        self.shell("pre_shell", "aaaa")
        write(os.path.join(self.repo, "a.py"), "a's change\n", mtime=T + 31)
        self.t = T + 32
        self.shell("post_shell", "aaaa")
        self.assertIn("a.py", {c[0] for c in self.claimed("aaaa")})

    def test_a_window_that_spans_a_restart_gives_only_uncertain_claims(self):
        self.run_command("aaaa")
        self.shell("pre_shell", "aaaa", call="c")
        self.store.close_open_commands()                  # the service restarted while the command ran
        write(os.path.join(self.repo, "a.py"), "made while the board was down\n")
        self.shell("post_shell", "aaaa", call="c")
        self.assertIn(("a.py", "shell", 1), self.claimed("aaaa"))
        self.assertEqual(self.edit("pre_edit", "bbbb", "a.py")["decision"], "allow")

    def test_an_edit_landing_just_before_a_window_is_not_counted_as_outside(self):
        T = self.fake_time()
        self.run_command("aaaa")
        self.t = T + 10
        self._edit_event("pre_edit", "bbbb", "a.py", call="e1")
        write(os.path.join(self.repo, "a.py"), "b's change\n", mtime=T + 11)
        self.t = T + 20
        self.run_command("aaaa")                          # bbbb's end hook has not come yet
        self.assertEqual(self.store.outside_changes(0), [])

    def test_a_command_that_changed_folder_still_takes_its_window(self):
        plain = os.path.join(os.path.dirname(self.repo), "plain")
        os.makedirs(plain)
        self.run_command("aaaa")
        self.shell("pre_shell", "aaaa", call="c")
        write(os.path.join(self.repo, "a.py"), "a's change\n")
        self.shell("post_shell", "aaaa", cwd=plain, call="c")      # the command ended in another folder (cd)
        self.assertIn("a.py", {c[0] for c in self.claimed("aaaa")})

    def test_a_stale_scan_does_not_count_an_outside_change_twice(self):
        f = os.path.join(self.repo, "f.py")
        self.run_command("aaaa")                          # a baseline
        board, shell = self.board, self.shell

        class Racing:
            GitUnavailable = board_git.GitUnavailable

            def dirty(self, top, cfg=None):
                board.git = board_git
                seen = board_git.dirty(top)               # this scan reads before the change...
                write(f, "changed by an editor\n", mtime=time.time() - 1000)
                shell("pre_shell", "bbbb")                # ...which another session's command then sees
                shell("post_shell", "bbbb")
                return seen

            def __getattr__(self, name):
                return getattr(board_git, name)
        self.shell("pre_shell", "aaaa")
        self.board.git = Racing()
        self.shell("post_shell", "aaaa")                  # would save its older view over the newer one
        self.run_command("cccc")
        self.assertEqual(len([o for o in self.store.outside_changes(0) if o["path"] == f]), 1)

    def test_the_status_check_never_resolves_a_peers_folder(self):
        base = os.path.dirname(self.repo)
        other, never = os.path.join(base, "elsewhere"), os.path.join(base, "never-looked-up")
        os.makedirs(other)
        os.makedirs(never)
        # bbbb's claim is elsewhere, so only its folder could say it is here, and that folder was never looked up
        self.board.handle({"v": 1, "op": "post_edit", "agent": "claude", "event": {
            "session_id": "bbbb", "cwd": never, "tool_name": "Edit",
            "tool_input": {"file_path": os.path.join(other, "z.txt")}}})
        resolved, real = [], board_config.resolve

        def recording(p, c):
            resolved.append(p)
            return real(p, c)
        with mock.patch.object(board_config, "resolve", side_effect=recording):
            self.board.handle({"v": 1, "op": "status", "cwd": self.repo, "session": "claude:aaaa"})
        self.assertNotIn(never, resolved)

    def test_the_status_check_answers_for_a_peer_it_never_looked_up(self):
        sub = os.path.join(self.repo, "sub")
        os.makedirs(sub)
        self.board.handle({"v": 1, "op": "post_edit", "agent": "claude", "event": {
            "session_id": "bbbb", "cwd": sub, "tool_name": "Edit",
            "tool_input": {"file_path": os.path.join(self.repo, "a.py")}}})
        self.board._tops.clear()                          # a restarted service: nothing looked up yet
        looked = []

        class Counting:
            GitUnavailable = board_git.GitUnavailable

            def checkout_top(self, path):
                looked.append(path)
                return board_git.checkout_top(path)

            def __getattr__(self, name):
                return getattr(board_git, name)
        self.board.git = Counting()
        r = self.board.handle({"v": 1, "op": "status", "cwd": self.repo, "session": "claude:aaaa"})
        self.assertEqual(r["others_here"], 1)             # its claim says where it works
        self.assertNotIn(sub, looked)

    def test_the_status_check_runs_no_git_for_other_sessions_places(self):
        sub = os.path.join(self.repo, "sub")
        os.makedirs(sub)
        self.board.handle({"v": 1, "op": "post_edit", "agent": "claude", "event": {
            "session_id": "bbbb", "cwd": sub, "tool_name": "Edit",
            "tool_input": {"file_path": os.path.join(self.repo, "a.py")}}})
        status = {"v": 1, "op": "status", "cwd": self.repo, "session": "claude:aaaa"}
        self.assertEqual(self.board.handle(status)["others_here"], 1)     # bbbb's folder looked up once
        looked = []

        class Counting:
            GitUnavailable = board_git.GitUnavailable

            def checkout_top(self, path):
                looked.append(path)
                return board_git.checkout_top(path)

            def __getattr__(self, name):
                return getattr(board_git, name)
        self.board.git = Counting()
        later = time.monotonic() + 3600                   # every folder lookup has lapsed
        with mock.patch.object(board_core.time, "monotonic", return_value=later):
            r = self.board.handle(status)
        self.assertEqual(r["others_here"], 1)
        self.assertNotIn(sub, looked)                     # bbbb's own requests refresh its folder; this never does

    def test_no_repo_or_a_skipped_repo_means_no_git(self):
        plain = os.path.join(self.tmp.name, "plain")
        os.makedirs(plain)
        self.run_command("aaaa", lambda: write(os.path.join(plain, "x.txt"), "x"), cwd=plain)
        self.assertEqual(self.claimed("aaaa"), set())
        self.skip = (self.repo,)
        self.board.git = NoGit()
        self.run_command("aaaa", lambda: write(os.path.join(self.repo, "a.py"), "x"))
        self.assertEqual(self.claimed("aaaa"), set())


if __name__ == "__main__":
    unittest.main()
