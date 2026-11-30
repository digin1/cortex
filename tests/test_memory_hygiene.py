"""The hygiene's path check (phase_path_validation in lib/memory_hygiene.py): a path a memory names that no longer exists
is flagged; container folders, and every folder listed as hygiene_skip_paths in the cortex config (CORTEX_CONFIG
overrides its path), are never looked at, the folder itself included, also when a path reaches one through '..'; a
config or list that cannot be read stops the check rather than look anywhere, and says why in the summary. Every path
that may be looked at is in a throwaway folder under /tmp; the others are made-up names the check must never look at. No
real mount is named or touched.

Run: cd ~/.claude/skills/cortex && LD_LIBRARY_PATH="" python3 -m pytest tests/test_memory_hygiene.py -q -p no:qt
"""
import io
import json
import os
import shutil
import sys
import tempfile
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


class PathCheck(unittest.TestCase):
    def setUp(self):
        # under /tmp itself, not $TMPDIR (/var/folders/... on macOS): the check reads only a few top-level folders
        self.tmp = tempfile.mkdtemp(prefix="cortex-hygiene-", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.mount = os.path.join(self.tmp, "mount")          # stands in for a folder that must not be looked in
        self.config = os.path.join(self.tmp, "cortex_config.json")
        self.saved = os.environ.get("CORTEX_CONFIG")
        os.environ["CORTEX_CONFIG"] = self.config

    def tearDown(self):
        if self.saved is None:
            os.environ.pop("CORTEX_CONFIG", None)
        else:
            os.environ["CORTEX_CONFIG"] = self.saved

    def write_config(self, data):
        with open(self.config, "w") as fh:
            fh.write(data if isinstance(data, str) else json.dumps(data))

    def check(self, *contents, summary=None):
        """Run the check on one memory per text: (memories flagged, {id: stale paths}, every path looked at, output)."""
        memories = [{"id": "m%d" % i, "content": c, "metadata": {"type": "project", "tags": "x"}}
                    for i, c in enumerate(contents)]
        col, looked, real = FakeCollection(), [], os.path.exists

        def exists(path):
            looked.append(path)
            return real(path)

        out = io.StringIO()
        with mock.patch.object(M.os.path, "exists", side_effect=exists), redirect_stdout(out):
            flagged = M.phase_path_validation(col, memories, summary)
        return flagged, {i: m.get("stale_paths") for i, m in col.updates}, looked, out.getvalue()

    def in_mount(self, looked):
        return [p for p in looked if os.path.normpath(p) == self.mount or os.path.normpath(p).startswith(self.mount + "/")]

    def test_a_path_that_is_gone_is_flagged_with_no_config(self):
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
