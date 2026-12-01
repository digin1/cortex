"""The hygiene's path check (phase_path_validation in lib/memory_hygiene.py): a path a memory names that no longer exists
is flagged; container folders, and every folder listed as hygiene_skip_paths in the cortex config (CORTEX_CONFIG
overrides its path), are never looked at, the folder itself included, also when a path reaches one through '..', a
symlink or another spelling of its case; a config or list that cannot be read (a CORTEX_CONFIG that names nothing, a
link to nothing, a FIFO) stops the check rather than look anywhere, and says why in the summary. "Looked at" is where
the filesystem goes: every os.stat and os.lstat the check makes is recorded and resolved afterwards. Every path
that may be looked at is in a throwaway folder under /tmp; the others are made-up names the check must never look at. No
real mount is named or touched.

Run: cd ~/.claude/skills/cortex && LD_LIBRARY_PATH="" python3 -m pytest tests/test_memory_hygiene.py -q -p no:qt
"""
import errno
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))

import memory_hygiene as M  # noqa: E402


class FakeCollection:
    def __init__(self):
        self.updates = []

    def update(self, ids, metadatas):
        self.updates.append((ids[0], metadatas[0]))


class DocumentedWriter(unittest.TestCase):
    """The config writer SKILL.md gives Claude stores a value exactly as given: a folder name that bash or Python would
    read as code (a $, a backtick, a quote) is kept as it is, and a config that is not a JSON object is left alone."""

    def writer(self):
        text = open(os.path.join(ROOT, "SKILL.md")).read()
        start = text.index("python3 - KEY 'VALUE' <<'PY'\n")
        return text[start:text.index("\nPY\n", start) + 4]

    def run_writer(self, config, key, value):
        import shlex
        import subprocess
        home = tempfile.mkdtemp(prefix="cortex-writer-home-", dir="/tmp")   # never the real home: a writer that
        self.addCleanup(shutil.rmtree, home, True)                          # ignored CORTEX_CONFIG would write there
        os.makedirs(os.path.join(home, ".claude"))                          # (review round 8)
        script = self.writer().replace("KEY 'VALUE'", "%s %s" % (shlex.quote(key), shlex.quote(value)), 1)
        r = subprocess.run(["bash", "-c", script], env=dict(os.environ, CORTEX_CONFIG=config, HOME=home),
                           capture_output=True, text=True, timeout=60)
        self.assertFalse(os.path.lexists(os.path.join(home, ".claude", ".cortex_config")),
                         "the writer wrote the default config, not CORTEX_CONFIG")
        return r

    def test_a_list_is_stored_as_given_and_the_rest_is_kept(self):
        d = tempfile.mkdtemp(prefix="cortex-writer-", dir="/tmp")
        self.addCleanup(shutil.rmtree, d, True)
        config = os.path.join(d, "cortex_config.json")
        with open(config, "w") as fh:
            json.dump({"auto_skills": False}, fh)
        folders = ["/made-up/$HOME/x", "/made-up/`date`", "/made-up/it's", '/made-up/"q" r']
        r = self.run_writer(config, "hygiene_skip_paths", json.dumps(folders))
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(config) as fh:
            self.assertEqual(json.load(fh), {"auto_skills": False, "hygiene_skip_paths": folders})

    def test_a_linked_config_stays_a_link_and_keeps_its_mode(self):
        # review round 8: os.replace put a plain 0600 file where a link to the config had been (a dotfiles setup)
        d = tempfile.mkdtemp(prefix="cortex-writer-", dir="/tmp")
        self.addCleanup(shutil.rmtree, d, True)
        os.makedirs(os.path.join(d, "dotfiles"))
        target = os.path.join(d, "dotfiles", "cortex_config.json")
        with open(target, "w") as fh:
            json.dump({"auto_skills": False}, fh)
        os.chmod(target, 0o640)
        link = os.path.join(d, "cortex_config.json")
        os.symlink(target, link)
        r = self.run_writer(link, "auto_agents", "false")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.islink(link))
        with open(target) as fh:
            self.assertEqual(json.load(fh), {"auto_skills": False, "auto_agents": False})
        self.assertEqual(os.stat(target).st_mode & 0o777, 0o640)

    def test_a_writer_waits_for_another_that_holds_the_lock(self):
        # review round 9: two writers could each read the old config and the second undo the first one's change
        import fcntl
        import subprocess
        import time
        d = tempfile.mkdtemp(prefix="cortex-writer-", dir="/tmp")
        self.addCleanup(shutil.rmtree, d, True)
        config = os.path.join(d, "cortex_config.json")
        with open(config, "w") as fh:
            json.dump({"auto_skills": False}, fh)
        home = os.path.join(d, "home")
        os.makedirs(os.path.join(home, ".claude"))
        script = self.writer().replace("KEY 'VALUE'", "auto_agents false", 1)
        with open(config + ".lock", "a") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)          # another writer, between its read and its replace
            p = subprocess.Popen(["bash", "-c", script], env=dict(os.environ, CORTEX_CONFIG=config, HOME=home),
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.addCleanup(lambda: p.poll() is None and p.kill())
            time.sleep(1.0)
            self.assertIsNone(p.poll(), "the writer did not wait for the lock")
            with open(config) as fh:
                self.assertEqual(json.load(fh), {"auto_skills": False})
        out, err = p.communicate(timeout=30)
        self.assertEqual(p.returncode, 0, err)
        with open(config) as fh:
            self.assertEqual(json.load(fh), {"auto_skills": False, "auto_agents": False})

    def test_a_config_that_is_not_an_object_is_left_alone(self):
        d = tempfile.mkdtemp(prefix="cortex-writer-", dir="/tmp")
        self.addCleanup(shutil.rmtree, d, True)
        config = os.path.join(d, "cortex_config.json")
        with open(config, "w") as fh:
            fh.write("[1, 2]")
        self.assertNotEqual(self.run_writer(config, "auto_skills", "false").returncode, 0)
        with open(config) as fh:
            self.assertEqual(fh.read(), "[1, 2]")


class HookActivityLine(unittest.TestCase):
    """memory_hygiene.sh puts the hygiene's summary on the activity line: the hygiene writes the summary to fd 3 alone
    (--summary-fd=3), so nothing else it prints can be read for it (review round 13; round 12's parser read only the
    last line). A copy of the hook runs a stand-in hygiene in a throwaway home."""

    def run_hook(self, body):
        """(the activity line written, the hook's own output) for a stand-in hygiene whose Python source is body.
        flock and timeout are stand-ins too, so the hook runs where they are missing (review round 12)."""
        import subprocess
        d = tempfile.mkdtemp(prefix="cortex-hook-", dir="/tmp")
        self.addCleanup(shutil.rmtree, d, True)
        home, bin_dir = os.path.join(d, "home"), os.path.join(d, "bin")
        for folder in (os.path.join(d, "copy", "lib"), os.path.join(home, ".claude"), bin_dir):
            os.makedirs(folder)
        shutil.copy(os.path.join(ROOT, "memory_hygiene.sh"), os.path.join(d, "copy", "memory_hygiene.sh"))
        with open(os.path.join(d, "copy", "lib", "memory_hygiene.py"), "w") as fh:
            fh.write(body)
        for name, script in (("flock", "exit 0"), ("timeout", 'shift\nexec "$@"')):
            with open(os.path.join(bin_dir, name), "w") as fh:
                fh.write("#!/bin/sh\n" + script + "\n")
            os.chmod(os.path.join(bin_dir, name), 0o755)
        r = subprocess.run(["bash", os.path.join(d, "copy", "memory_hygiene.sh")], capture_output=True, text=True,
                           env=dict(os.environ, HOME=home, PATH=bin_dir + os.pathsep + os.environ.get("PATH", "")),
                           timeout=60)
        activity = os.path.join(home, ".claude", ".cortex_activity")
        return (open(activity).read() if os.path.exists(activity) else ""), r.stdout + r.stderr

    @staticmethod
    def summary(summary, after=""):
        """A stand-in that logs, writes its summary where the hook asks for it (fd 3), then runs after."""
        return ("import json, os, sys\nprint('[hygiene] a log line')\n"
                "assert sys.argv[1:] == ['--summary-fd=3'], sys.argv\n"
                "with os.fdopen(3, 'w') as report:\n    report.write(json.dumps(%r, indent=2) + '\\n')\n%s"
                % (summary, after))

    def test_a_skipped_path_check_reaches_the_activity_line(self):
        line, out = self.run_hook(self.summary({"path_check_skipped": "a reason"}))
        self.assertIn("hygiene: path check skipped", line, out)

    def test_the_counts_reach_the_activity_line(self):
        line, out = self.run_hook(self.summary({"stale_paths_flagged": 2, "duplicates_merged": 0}))
        self.assertIn("hygiene: 2 stale", line, out)

    def test_what_is_printed_after_the_summary_does_not_change_it(self):
        # review round 13: a warning at shutdown (plain text, or JSON-looking) came after the summary on the same
        # stream, so a good run read as failed, or got another run's counts
        for after in ("sys.stderr.write('a warning at shutdown\\n')\n",
                      "sys.stderr.write(json.dumps({'stale_paths_flagged': 99}) + '\\n')\n"):
            with self.subTest(after=after[:40]):
                line, out = self.run_hook(self.summary({"stale_paths_flagged": 2}, after))
                self.assertIn("hygiene: 2 stale", line, out)
                self.assertNotIn("99", line)

    def test_a_skipped_or_quiet_run_is_not_called_failed(self):
        # review round 13: a run that skipped every phase (too few memories) read as "No changes needed"; one with
        # nothing to report must not read as failed either
        line, out = self.run_hook(self.summary({"status": "skipped", "reason": "too few memories"}))
        self.assertEqual(line, "", out)
        self.assertIn("skipped (too few memories)", out)
        self.assertNotIn("failed", out)
        line, out = self.run_hook(self.summary({"duplicates_merged": 0, "stale_paths_flagged": 0}))
        self.assertEqual(line, "", out)
        self.assertIn("No changes needed", out)
        self.assertNotIn("failed", out)

    def test_the_hygiene_writes_its_summary_where_the_hook_asks(self):
        # review round 13: with --summary-fd=3 the summary goes to fd 3 only, as one JSON object
        import subprocess
        r, w = os.pipe()
        code = ("import os, sys\nsys.path.insert(0, %r)\nos.dup2(%d, 3)\nimport memory_hygiene as M\n"
                "M.run_hygiene = lambda: {'stale_paths_flagged': 1}\nsys.argv = ['x', '--summary-fd=3']\nM.main()\n"
                % (os.path.join(ROOT, "lib"), w))
        p = subprocess.run([sys.executable, "-c", code], pass_fds=(w,), capture_output=True, text=True, timeout=120,
                           env=dict(os.environ, LD_LIBRARY_PATH=""))
        os.close(w)
        with os.fdopen(r) as fh:
            self.assertEqual(json.load(fh), {"stale_paths_flagged": 1}, p.stderr[-300:])
        self.assertNotIn("stale_paths_flagged", p.stdout)

    def test_a_run_that_failed_leaves_the_activity_line_alone(self):
        # review round 12: a crash (or a JSON-looking line it printed) read as a run with nothing to report, or worse
        for body in ("import json, sys\nprint(json.dumps({'stale_paths_flagged': 99}))\nsys.exit(1)\n",
                     "raise RuntimeError('a stand-in hygiene that fails, for this test')\n",
                     None,                                       # the error summary, where the hook reads it
                     "import json\nprint(json.dumps({'stale_paths_flagged': 99}))\n"):     # exit 0, no summary
            body = body or self.summary({"status": "error", "message": "x"})
            with self.subTest(body=body.splitlines()[-1][:40]):
                line, out = self.run_hook(body)
                self.assertEqual(line, "", out)
                self.assertIn("failed", out)


class PathCheck(unittest.TestCase):
    def setUp(self):
        # under /tmp itself, not $TMPDIR (/var/folders/... on macOS): the check reads only a few top-level folders
        self.tmp = tempfile.mkdtemp(prefix="cortex-hygiene-", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.mount = os.path.join(self.tmp, "mount")          # stands in for a folder that must not be looked in
        self.config = os.path.join(self.tmp, "cortex_config.json")
        self.home = os.path.join(self.tmp, "home")              # never the real home: its config is not read
        os.makedirs(os.path.join(self.home, ".claude"))
        self.saved = {k: os.environ.get(k) for k in ("CORTEX_CONFIG", "HOME")}
        os.environ.update(CORTEX_CONFIG=self.config, HOME=self.home)

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def write_config(self, data):
        with open(self.config, "w") as fh:
            fh.write(data if isinstance(data, str) else json.dumps(data))

    def check(self, *contents, summary=None):
        """Run the check on one memory per text: (memories flagged, {id: stale paths}, every path looked at, output).
        Each path looked at is kept with whether the look followed its last part (os.stat, os.path.exists) or not
        (os.lstat); in_mount resolves them afterwards, outside the check."""
        memories = [{"id": "m%d" % i, "content": c, "metadata": {"type": "project", "tags": "x"}}
                    for i, c in enumerate(contents)]
        col, self.looks = FakeCollection(), []
        real_stat, real_lstat = os.stat, os.lstat

        def spy_stat(path, *a, **kw):
            self.looks.append((True, os.fspath(path)))
            return real_stat(path, *a, **kw)

        def spy_lstat(path, *a, **kw):
            self.looks.append((False, os.fspath(path)))
            return real_lstat(path, *a, **kw)

        out = io.StringIO()
        with mock.patch.object(M.os, "stat", side_effect=spy_stat), \
                mock.patch.object(M.os, "lstat", side_effect=spy_lstat), redirect_stdout(out):
            flagged = M.phase_path_validation(col, memories, summary)
        self.cfg = M._config_path()                             # the config's own look is not a path's
        looked = [p for _follow, p in self.looks if p != self.cfg]
        return flagged, {i: m.get("stale_paths") for i, m in col.updates}, looked, out.getvalue()

    def in_mount(self, _looked=None):
        """Every look that reached into the mount: where each went, with links resolved (a look that does not follow
        its last part reaches only that part's folder)."""
        def where(follow, p):
            p = os.path.abspath(p)
            return os.path.realpath(p) if follow else os.path.join(os.path.realpath(os.path.dirname(p)),
                                                                   os.path.basename(p))
        mount = os.path.realpath(self.mount)
        return [p for follow, p in self.looks if p != self.cfg
                and (where(follow, p) == mount or where(follow, p).startswith(mount + "/"))]

    def test_a_path_that_is_gone_is_flagged_with_no_config(self):
        os.environ.pop("CORTEX_CONFIG")                         # nothing named, and none in the (temporary) home
        gone = os.path.join(self.tmp, "gone", "notes.txt")
        flagged, stale, _looked, _out = self.check("the notes were in %s until May" % gone)
        self.assertEqual(flagged, 1)
        self.assertEqual(stale, {"m0": gone})

    def test_a_path_that_exists_is_not_flagged(self):
        here = os.path.join(self.tmp, "here.txt")
        open(here, "w").close()
        self.write_config({})
        flagged, stale, looked, _out = self.check("see %s" % here)
        self.assertEqual((flagged, stale), (0, {}))
        self.assertIn(here, looked)

    def test_container_folders_are_never_looked_at(self):
        self.write_config({})
        flagged, stale, looked, _out = self.check("the job reads /app/not-a-real-file-xyzzy.py",
                                                  "and writes /dev/not-a-real-device-xyzzy")
        self.assertEqual((flagged, stale, looked), (0, {}, []))

    def test_a_folder_on_the_skip_list_is_never_looked_at(self):
        inside = os.path.join(self.mount, "data", "table.csv")
        gone = os.path.join(self.tmp, "gone.txt")
        # with its slash, without it, and with the two leading slashes a path keeps through normpath
        for listed in (self.mount + "/", self.mount, "/" + self.mount):
            with self.subTest(listed=listed):
                self.write_config({"hygiene_skip_paths": [listed]})
                flagged, stale, looked, _out = self.check("the table is %s" % inside, "and %s is gone" % gone,
                                                          "the mount itself is %s" % self.mount)
                self.assertEqual(self.in_mount(looked), [])
                self.assertEqual((flagged, stale), (1, {"m1": gone}))   # the check still ran on everything else

    def test_dot_dot_does_not_get_round_the_skip_list(self):
        sideways = os.path.join(self.tmp, "other", "..", "mount", "table.csv")
        self.write_config({"hygiene_skip_paths": [self.mount]})
        flagged, stale, looked, _out = self.check("the table is %s" % sideways)
        self.assertEqual(self.in_mount(looked), [])
        self.assertEqual((flagged, stale), (0, {}))

    def test_a_symlink_never_leads_into_a_skipped_folder(self):
        os.makedirs(self.mount)
        open(os.path.join(self.mount, "table.csv"), "w").close()
        alias = os.path.join(self.tmp, "alias")                 # a link beside the mount, pointing into it
        os.symlink(self.mount, alias)
        deeper = os.path.join(self.tmp, "deeper")               # a link to the link, by a relative name
        os.symlink("alias", deeper)
        gone = os.path.join(self.tmp, "gone.txt")
        self.write_config({"hygiene_skip_paths": [self.mount]})
        flagged, stale, _looked, _out = self.check("the table is %s/table.csv" % alias, "the mount is %s" % alias,
                                                   "or %s/table.csv" % deeper, "and %s is gone" % gone)
        self.assertEqual(self.in_mount(), [])
        self.assertEqual((flagged, stale), (1, {"m3": gone}))   # the links are not flagged, the gone file still is

    def test_a_folder_listed_through_a_linked_parent_is_not_reached_by_its_real_name(self):
        # review round 8: _probe compares the real path so far, but a folder listed through a linked parent (macOS's
        # /tmp is one) never equals it, so a link to the folder's real name led in
        real = os.path.join(self.tmp, "realroot")
        os.makedirs(os.path.join(real, "mount"))
        open(os.path.join(real, "mount", "table.csv"), "w").close()
        os.symlink(real, os.path.join(self.tmp, "linkroot"))
        self.mount = os.path.join(self.tmp, "linkroot", "mount")          # listed through the linked parent
        alias = os.path.join(self.tmp, "alias")
        os.symlink(os.path.join(real, "mount"), alias)                    # points at it by its real name
        self.write_config({"hygiene_skip_paths": [self.mount]})
        flagged, stale, _looked, _out = self.check("the table is %s/table.csv" % alias,
                                                   "or %s/table.csv" % os.path.join(real, "mount"))
        self.assertEqual(self.in_mount(), [])
        self.assertEqual((flagged, stale), (0, {}))

    def test_finding_one_folders_real_name_never_looks_inside_another(self):
        # review round 9: resolving the second entry's parent looked inside the first entry's real location before
        # that real name was known
        real = os.path.join(self.tmp, "realroot")
        os.makedirs(os.path.join(real, "mount", "deep", "archive"))
        os.symlink(real, os.path.join(self.tmp, "linkroot"))
        self.mount = os.path.join(real, "mount")
        entries = [os.path.join(self.tmp, "linkroot", "mount"), os.path.join(real, "mount", "deep", "archive")]
        for order in (entries, entries[::-1]):
            with self.subTest(first=os.path.basename(os.path.dirname(order[0]))):
                self.write_config({"hygiene_skip_paths": order})
                flagged, stale, _looked, _out = self.check("the table is %s/table.csv" % self.mount)
                self.assertEqual(self.in_mount(), [])
                self.assertEqual((flagged, stale), (0, {}))

    def test_a_part_named_like_another_entry_is_looked_at_once_that_entrys_real_name_is_known(self):
        # review round 10: a parent part named like another entry stopped the real-name search and the entry's real
        # name was dropped, so the check then looked inside it by that name. Round 11: the names are found in passes,
        # so once the other entry's real name is known this one's is found too, and the check runs
        srv = os.path.join(self.tmp, "srv", "projects")
        os.makedirs(os.path.join(srv, "data", "raw"))
        open(os.path.join(srv, "data", "raw", "x.csv"), "w").close()
        os.makedirs(os.path.join(self.tmp, "mnt", "data"))
        os.symlink(srv, os.path.join(self.tmp, "projects"))
        self.mount = os.path.join(srv, "data", "raw")
        self.write_config({"hygiene_skip_paths": [os.path.join(self.tmp, "mnt", "data"),
                                                  os.path.join(self.tmp, "projects", "data", "raw")]})
        summary = {}
        flagged, stale, _looked, _out = self.check("the table is %s/x.csv" % self.mount, summary=summary)
        self.assertEqual(self.in_mount(), [])
        self.assertNotIn("path_check_skipped", summary)

    def test_two_unrelated_folders_with_a_name_in_common_do_not_stop_the_check(self):
        # review round 11: listing two folders that merely share a common name (data) switched the check off for good
        os.makedirs(os.path.join(self.tmp, "mnt", "data"))
        os.makedirs(os.path.join(self.tmp, "work", "data", "raw"))
        gone = os.path.join(self.tmp, "gone.txt")
        self.write_config({"hygiene_skip_paths": [os.path.join(self.tmp, "mnt", "data"),
                                                  os.path.join(self.tmp, "work", "data", "raw")]})
        summary = {}
        flagged, stale, _looked, _out = self.check("%s is gone" % gone, summary=summary)
        self.assertNotIn("path_check_skipped", summary)
        self.assertEqual((flagged, stale), (1, {"m0": gone}))

    def test_an_absent_or_nested_entry_with_a_common_name_does_not_stop_the_check(self):
        # review round 12: an entry whose parent is not there, or lies in another listed folder, kept its name blocked
        # for good, so another entry passing a folder of that name stopped the whole check for nothing
        os.makedirs(os.path.join(self.tmp, "work", "data", "raw"))
        os.makedirs(os.path.join(self.tmp, "mnt"))
        gone = os.path.join(self.tmp, "gone.txt")
        for first in ([os.path.join(os.path.realpath(self.tmp), "absent", "data")],               # parent not there
                      [os.path.join(self.tmp, "mnt"), os.path.join(self.tmp, "mnt", "data")]):  # under a listed one
            with self.subTest(first=first[-1]):
                self.write_config({"hygiene_skip_paths": first + [os.path.join(self.tmp, "work", "data", "raw")]})
                summary = {}
                flagged, stale, _looked, _out = self.check("%s is gone" % gone, summary=summary)
                self.assertNotIn("path_check_skipped", summary)
                self.assertEqual((flagged, stale), (1, {"m0": gone}))

    def test_a_part_that_cannot_be_looked_at_while_a_real_name_is_found_stops_the_check(self):
        # review round 12: the entry was then known only as written, and when the part answered again later in the
        # same run the check looked inside the folder by its real name
        real = os.path.join(self.tmp, "realroot")
        os.makedirs(os.path.join(real, "mount"))
        open(os.path.join(real, "mount", "table.csv"), "w").close()
        os.symlink(real, os.path.join(self.tmp, "linkroot"))
        self.mount = os.path.join(real, "mount")
        self.write_config({"hygiene_skip_paths": [os.path.join(self.tmp, "linkroot", "mount")]})
        true_lstat, failed, target = os.lstat, [], os.path.realpath(real)     # realpath: macOS's /tmp is a link

        def flaky(p, *a, **kw):        # the link's target fails once (a stale network handle), then answers
            if os.fspath(p) == target and not failed:
                failed.append(p)
                raise OSError(errno.EIO, "stale handle, for this test")
            return true_lstat(p, *a, **kw)
        summary = {}
        with mock.patch.object(M.os, "lstat", side_effect=flaky):
            self.check("the table is %s/table.csv" % self.mount, summary=summary)
        self.assertEqual(self.in_mount(), [])
        self.assertIn("path_check_skipped", summary)

    def test_a_link_back_out_of_a_listed_folder_stops_the_check(self):
        # review round 12: a parent walk that met a listed folder with a '..' still to come released the entry, though
        # the '..' led back out; a later pass then looked inside the entry by its real name
        os.makedirs(os.path.join(self.tmp, "gate"))
        os.makedirs(os.path.join(self.tmp, "real", "mount", "deep"))
        os.symlink("gate/../real", os.path.join(self.tmp, "via"))
        self.mount = os.path.join(self.tmp, "real", "mount")
        self.write_config({"hygiene_skip_paths": [os.path.join(self.tmp, "gate"), os.path.join(self.tmp, "via", "mount"),
                                                  os.path.join(self.mount, "deep")]})
        summary = {}
        self.check("the table is %s/table.csv" % self.mount, summary=summary)
        self.assertEqual(self.in_mount(), [])
        self.assertIn("path_check_skipped", summary)

    def test_a_folder_matched_only_by_ignoring_case_stops_the_check(self):
        # review round 12: on a disk that tells case apart, a folder named like a listed one but for its case was taken
        # for it, and the entry beyond it released
        os.makedirs(os.path.join(self.tmp, "gate"))       # GATE is only a spelling in the config: no disk is asked
        os.makedirs(os.path.join(self.tmp, "real", "mount", "deep"))
        os.symlink("../real", os.path.join(self.tmp, "gate", "via"))
        self.mount = os.path.join(self.tmp, "real", "mount")
        self.write_config({"hygiene_skip_paths": [os.path.join(self.tmp, "GATE"),
                                                  os.path.join(self.tmp, "gate", "via", "mount"),
                                                  os.path.join(self.mount, "deep")]})
        summary = {}
        self.check("the table is %s/table.csv" % self.mount, summary=summary)
        self.assertEqual(self.in_mount(), [])
        self.assertIn("path_check_skipped", summary)

    def test_a_link_chain_too_long_to_follow_stops_the_check(self):
        # review round 12: a chain longer than the link limit read as "not there" though it leads somewhere
        os.makedirs(os.path.join(self.tmp, "real", "mount"))
        self.mount = os.path.join(self.tmp, "real", "mount")
        previous = os.path.join(self.tmp, "real")
        for n in range(M.MAX_LINKS + 1):
            link = os.path.join(self.tmp, "chain%d" % n)
            os.symlink(previous, link)
            previous = link
        self.write_config({"hygiene_skip_paths": [os.path.join(previous, "mount")]})
        summary = {}
        self.check("the table is %s/table.csv" % self.mount, summary=summary)
        self.assertEqual(self.in_mount(), [])
        self.assertIn("too many links", summary.get("path_check_skipped", ""))

    def test_a_link_target_missing_for_a_moment_stops_the_check(self):
        # review round 12: a link whose target was missing for a moment read as "not there" (the entry known only as
        # written), and the check could then look inside it by its real name
        real = os.path.join(self.tmp, "realroot")
        os.makedirs(os.path.join(real, "mount"))
        os.symlink(real, os.path.join(self.tmp, "linkroot"))
        self.mount = os.path.join(real, "mount")
        self.write_config({"hygiene_skip_paths": [os.path.join(self.tmp, "linkroot", "mount")]})
        true_lstat, failed, target = os.lstat, [], os.path.realpath(real)

        def flaky(p, *a, **kw):
            if os.fspath(p) == target and not failed:
                failed.append(p)
                raise FileNotFoundError(errno.ENOENT, "gone for a moment, for this test")
            return true_lstat(p, *a, **kw)
        summary = {}
        with mock.patch.object(M.os, "lstat", side_effect=flaky):
            self.check("the table is %s/table.csv" % self.mount, summary=summary)
        self.assertEqual(self.in_mount(), [])
        self.assertIn("path_check_skipped", summary)

    def test_a_folder_missing_past_a_link_stops_the_check(self):
        # review round 13: a part after a followed link that was not there (for a moment) read as an ordinary absence,
        # so the entry was known only by its written name and the check could look inside it by its real one
        r = os.path.join(self.tmp, "r")
        os.makedirs(os.path.join(r, "missing", "mount"))
        os.makedirs(os.path.join(self.tmp, "a"))
        os.symlink(r, os.path.join(self.tmp, "a", "link"))
        self.mount = os.path.join(r, "missing", "mount")
        self.write_config({"hygiene_skip_paths": [os.path.join(self.tmp, "a", "link", "missing", "mount")]})
        true_lstat, failed, target = os.lstat, [], os.path.join(os.path.realpath(r), "missing")

        def flaky(p, *a, **kw):
            if os.fspath(p) == target and not failed:
                failed.append(p)
                raise FileNotFoundError(errno.ENOENT, "not there for a moment, for this test")
            return true_lstat(p, *a, **kw)
        summary = {}
        with mock.patch.object(M.os, "lstat", side_effect=flaky):
            self.check("the table is %s/table.csv" % self.mount, summary=summary)
        self.assertTrue(failed)
        self.assertEqual(self.in_mount(), [])
        self.assertIn("path_check_skipped", summary)

    def test_a_link_that_goes_between_two_looks_stops_the_check(self):
        # review round 13: a link seen by os.lstat and gone by os.readlink read as "not there"
        real = os.path.join(self.tmp, "realroot")
        os.makedirs(os.path.join(real, "mount"))
        os.symlink(real, os.path.join(self.tmp, "linkroot"))
        self.mount = os.path.join(real, "mount")
        self.write_config({"hygiene_skip_paths": [os.path.join(self.tmp, "linkroot", "mount")]})
        true_readlink, failed = os.readlink, []
        link = os.path.join(os.path.realpath(self.tmp), "linkroot")       # realpath: macOS's /tmp is a link

        def flaky(p, *a, **kw):
            if os.fspath(p) == link and not failed:
                failed.append(p)
                raise FileNotFoundError(errno.ENOENT, "gone between two looks, for this test")
            return true_readlink(p, *a, **kw)
        summary = {}
        with mock.patch.object(M.os, "readlink", side_effect=flaky):
            self.check("the table is %s/table.csv" % self.mount, summary=summary)
        self.assertTrue(failed)
        self.assertEqual(self.in_mount(), [])
        self.assertIn("path_check_skipped", summary)

    def test_a_folder_matched_only_by_ignoring_case_waits_for_its_exact_real_name(self):
        # review round 13: a match only by ignoring case stopped the check at once, before a later entry could give
        # the exact real name that settles it; it now waits a pass (and stops only if no pass settles it)
        os.makedirs(os.path.join(self.tmp, "gate", "child"))
        os.symlink(self.tmp, os.path.join(self.tmp, "via"))
        self.mount = os.path.join(self.tmp, "gate")
        gone = os.path.join(self.tmp, "gone.txt")
        entries = [os.path.join(self.tmp, "gate", "child"), os.path.join(self.tmp, "GATE"),
                   os.path.join(self.tmp, "via", "gate")]
        for order in (entries, entries[::-1]):
            with self.subTest(first=order[0][-10:]):
                self.write_config({"hygiene_skip_paths": order})
                summary = {}
                flagged, stale, _looked, _out = self.check("%s is gone" % gone, summary=summary)
                self.assertNotIn("path_check_skipped", summary)
                self.assertEqual((flagged, stale), (1, {"m0": gone}))
                self.assertEqual(self.in_mount(), [])

    def test_two_folders_each_named_inside_the_others_parent_stop_the_check(self):
        # review round 11: when no pass can find a real name without looking where another listed folder may be, the
        # folders not to look in are unknown, and the check stops
        for rel in ("p/bb/aa", "q/aa/bb"):
            os.makedirs(os.path.join(self.tmp, *rel.split("/")))
        self.write_config({"hygiene_skip_paths": [os.path.join(self.tmp, "p", "bb", "aa"),
                                                  os.path.join(self.tmp, "q", "aa", "bb")]})
        summary = {}
        flagged, stale, looked, _out = self.check("%s is gone" % os.path.join(self.tmp, "gone.txt"), summary=summary)
        self.assertIn("path_check_skipped", summary)
        self.assertEqual((flagged, stale), (0, {}))

    def test_a_skip_entry_with_dot_dot_stops_the_check(self):
        # review round 9: '..' after a link names another folder than normpath reads it as
        gone = os.path.join(self.tmp, "gone.txt")
        self.write_config({"hygiene_skip_paths": [os.path.join(self.tmp, "alias", "..", "mount")]})
        summary = {}
        flagged, stale, looked, _out = self.check("%s is gone" % gone, summary=summary)
        self.assertEqual((flagged, stale, looked), (0, {}, []))
        self.assertIn("path_check_skipped", summary)

    def test_dot_dot_after_a_link_is_taken_where_the_link_leads(self):
        # review round 9: '..' was collapsed before the link was followed, so the check looked at the wrong place
        real = os.path.join(self.tmp, "real")
        os.makedirs(os.path.join(real, "child"))
        os.makedirs(os.path.join(real, "mount"))
        os.symlink(os.path.join(real, "child"), os.path.join(self.tmp, "alias"))
        self.mount = os.path.join(real, "mount")
        here = os.path.join(real, "here.txt")
        open(here, "w").close()
        self.write_config({"hygiene_skip_paths": [self.mount]})
        flagged, stale, _looked, _out = self.check("the table is %s/alias/../mount/table.csv" % self.tmp,
                                                   "and %s/alias/../here.txt" % self.tmp)
        self.assertEqual(self.in_mount(), [])
        self.assertEqual((flagged, stale), (0, {}))           # neither is gone where the link leads

    def test_a_symlink_outside_the_skipped_folders_is_still_followed(self):
        target = os.path.join(self.tmp, "real")
        os.makedirs(target)
        open(os.path.join(target, "here.txt"), "w").close()
        os.symlink(target, os.path.join(self.tmp, "link"))
        self.write_config({"hygiene_skip_paths": [self.mount]})
        flagged, stale, _looked, _out = self.check("see %s/link/here.txt" % self.tmp, "and %s/link/gone.txt" % self.tmp)
        self.assertEqual((flagged, stale), (1, {"m1": "%s/link/gone.txt" % self.tmp}))

    def test_another_spelling_of_a_skipped_folder_is_never_looked_at(self):
        cafe = os.path.join(self.tmp, "cafe\u0301")            # listed with the accent as two characters
        self.write_config({"hygiene_skip_paths": [self.mount, cafe]})
        flagged, stale, looked, _out = self.check(
            "the table is %s/table.csv" % os.path.join(self.tmp, "MOUNT"),
            "and %s/table.csv" % os.path.join(self.tmp, "caf\u00e9"))        # named with it as one
        self.assertEqual([p for p in looked if "MOUNT" in p or "caf" in p], [])
        self.assertEqual((flagged, stale), (0, {}))

    def test_a_config_named_on_purpose_that_is_not_there_stops_the_check(self):
        gone = os.path.join(self.tmp, "gone.txt")
        dangling = os.path.join(self.home, ".claude", ".cortex_config")
        for case in ("a CORTEX_CONFIG that names nothing", "the default config, a link to nothing"):
            with self.subTest(case=case):
                if case.startswith("the default"):
                    os.environ.pop("CORTEX_CONFIG")
                    os.symlink(os.path.join(self.tmp, "nowhere.json"), dangling)
                summary = {}
                flagged, stale, looked, out = self.check("%s is gone" % gone, summary=summary)
                self.assertEqual((flagged, stale, looked), (0, {}, []))
                self.assertIn("path_check_skipped", summary)

    def test_a_fifo_where_the_config_goes_does_not_hold_the_check_up(self):
        os.mkfifo(self.config)
        answer = []
        t = threading.Thread(target=lambda: answer.append(M.skip_folders()), daemon=True)
        t.start()
        t.join(10)
        self.assertFalse(t.is_alive(), "reading the config waited on a FIFO")
        self.assertEqual(answer[0][0], None)

    def test_a_path_is_taken_only_as_a_whole_word(self):
        # the front of a word that goes on with a character a path here does not take, and a path that starts in the
        # middle of a word, are both paths nobody named
        self.write_config({})
        flagged, stale, looked, _out = self.check("the table is %s/a@b/home/table.csv" % self.tmp,
                                                  "and x+/tmp/not-named-xyzzy.txt",
                                                  "and archive:/tmp/not-named-xyzzy.csv",      # review round 9: a
                                                  "and /tmpfiles-xyzzy/table.csv")             # name, not a path
        self.assertEqual((flagged, stale, looked), (0, {}, []))

    def test_a_folder_inside_a_longer_path_is_not_read_as_a_path_of_its_own(self):
        # a path under a folder the check does not read (a network mount, say) whose inner folder is named like one it
        # does: the inner part must not be looked at on this machine (the outer folder is a made-up name)
        self.write_config({})
        flagged, stale, looked, _out = self.check("the table is /not-a-checked-root/lab/home/table.csv",
                                                  "and in https://example.org/tmp/page.html",
                                                  "and in ~/tmp/notes.txt or ${HOME}/tmp/x.txt")
        self.assertEqual((flagged, stale, looked), (0, {}, []))

    def test_a_skip_list_that_cannot_be_read_stops_the_whole_check(self):
        gone = os.path.join(self.tmp, "gone.txt")
        for config in ("{not json", ["a list, not settings"], {"hygiene_skip_paths": self.mount},
                       {"hygiene_skip_paths": ["relative/folder"]}, {"hygiene_skip_paths": [self.mount + " "]},
                       {"hygiene_skip_paths": [3]}):
            with self.subTest(config=config):
                self.write_config(config)
                summary = {}
                flagged, stale, looked, out = self.check("%s is gone" % gone, summary=summary)
                self.assertEqual((flagged, stale, looked), (0, {}, []))
                self.assertIn("skipped", out)
                self.assertIn("path_check_skipped", summary)


if __name__ == "__main__":
    unittest.main()
