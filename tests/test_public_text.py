"""Cortex is public: nothing in it may name a real home folder (this machine's own anywhere in a line), nor anything the
user's own local list forbids (their organisation, machines, mounts, people or tools). That list lives OUTSIDE the repo,
in ~/.claude/.cortex_public_guard.json (CORTEX_PUBLIC_GUARD overrides the path), so the guard never publishes the names
it guards; without the file only the generic checks run, and a file that cannot be read, or a CORTEX_PUBLIC_GUARD that
names no file, is an error.

Two things are checked, file names included: the files git would publish as they are now (tracked ones and new ones not
ignored, this one included), and what a push would send: every line the commits not yet on a remote branch add, and
those commits' messages. Run it before every push.

Local file: {"forbidden": [["what it names", "pattern"], ...], "allowed": [["file", "exact text", "why"], ...]}
(patterns ignore case and use (?<![a-z]) / (?![a-z]) rather than \\b, which counts _ and digits as part of a word; an
allowed text exempts only itself in that file, never the rest of its line).

Run: cd ~/.claude/skills/cortex && LD_LIBRARY_PATH="" python3 -m pytest tests/test_public_text.py -q -p no:qt
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOCAL = os.environ.get("CORTEX_PUBLIC_GUARD") or os.path.expanduser("~/.claude/.cortex_public_guard.json")

GENERIC = [  # safe to publish: (what it names, pattern; case is ignored)
    ("a real home folder", r"(?<![\w.\-/])/home/(?!YOUR_USERNAME\b)[a-z]"),   # where a path starts, not inside one
]


def own_home():
    """This machine's home folder, matched anywhere in a line (a file:// address, a -v mount option)."""
    home = os.path.expanduser("~")
    if not re.fullmatch(r"/(home|Users)/[^/]+", home):
        return []
    return [("this machine's home folder", re.escape(home) + r"(?![\w.\-])")]


def local_rules():
    """(forbidden, allowed) from LOCAL, or None when the default file is not there. A file that cannot be read, or a
    CORTEX_PUBLIC_GUARD that names no file, raises: the test errors rather than check less."""
    try:
        with open(LOCAL) as fh:
            data = json.load(fh)
    except FileNotFoundError:
        if os.environ.get("CORTEX_PUBLIC_GUARD"):
            raise                                    # a path given on purpose that is not there: an error, not a skip
        return None
    return [tuple(x) for x in data["forbidden"]], [tuple(x) for x in data.get("allowed", [])]


def _git(*args):
    r = subprocess.run(["git", "-C", ROOT] + list(args), capture_output=True)
    if r.returncode != 0:
        raise unittest.SkipTest("not a git checkout: what git would publish cannot be listed")
    return r.stdout.decode("utf-8", errors="replace")


def published_files():
    return [f for f in _git("ls-files", "-co", "--exclude-standard", "-z").split("\0") if f]


def text_lines(rel):
    try:
        with open(os.path.join(ROOT, rel), "rb") as fh:
            data = fh.read()
    except OSError:                                  # tracked but deleted in the working tree
        return []
    if b"\0" in data[:8192]:                         # an image or other binary file
        return []
    return data.decode("utf-8", errors="replace").splitlines()


def unpushed_lines():
    """{name: [line, ...]} of what a push would send: the lines each commit on HEAD that no remote branch has adds, by
    file, and those commits' messages under "(commit message)"."""
    if not _git("for-each-ref", "--count=1", "refs/remotes").strip():
        raise unittest.SkipTest("no remote branch: what a push would send cannot be told from what is already out")
    lines = {"(commit message)": _git("log", "--format=%B", "HEAD", "--not", "--remotes").splitlines()}
    rel, in_hunk = None, False
    for ln in _git("log", "-p", "--format=", "--no-color", "--no-ext-diff", "--no-renames",
                   "HEAD", "--not", "--remotes").splitlines():
        if ln.startswith("diff --git "):
            rel, in_hunk = None, False
        elif not in_hunk and ln.startswith("+++ "):
            rel = ln[6:] if ln.startswith("+++ b/") else None      # "+++ /dev/null": a deleted file
            if rel is not None:
                lines.setdefault(rel, [])                          # a new file's name is checked even when empty
        elif ln.startswith("@@"):
            in_hunk = True
        elif in_hunk and rel is not None and ln.startswith("+"):
            lines[rel].append(ln[1:])
    return lines


def findings(forbidden, allowed, files=None):
    """Each file name and line naming something forbidden outside the allowed texts. files: {name: [line, ...]}; by
    default every file git would publish, as it is in the working tree."""
    found = []
    for rel in (published_files() if files is None else files):
        for what, pattern in forbidden:
            if re.search(pattern, rel, re.I):
                found.append("%s: %s: (in the file's name)" % (rel, what))
        exempt = [text for f, text, _why in allowed if f == rel]
        for n, line in enumerate(text_lines(rel) if files is None else files[rel], 1):
            rest = line
            for text in exempt:                      # only the allowed text is exempt, never the rest of its line
                rest = rest.replace(text, " ")
            for what, pattern in forbidden:
                if re.search(pattern, rest, re.I):
                    found.append("%s:%d: %s: %s" % (rel, n, what, line.strip()[:120]))
    return found


class PublicText(unittest.TestCase):
    def rules(self):
        rules = local_rules()
        if rules is None:
            self.skipTest("no local list of forbidden names at %s" % LOCAL)
        return rules

    def test_no_file_names_a_real_home_folder(self):
        found = findings(GENERIC + own_home(), [])
        self.assertEqual(found, [], "\n" + "\n".join(found))

    def test_no_file_names_what_the_local_list_forbids(self):
        forbidden, allowed = self.rules()
        found = findings(forbidden, allowed)
        self.assertEqual(found, [], "\n" + "\n".join(found))

    def test_no_commit_a_push_would_send_adds_a_real_home_folder(self):
        found = findings(GENERIC + own_home(), [], unpushed_lines())
        self.assertEqual(found, [], "\n" + "\n".join(found))

    def test_no_commit_a_push_would_send_adds_what_the_local_list_forbids(self):
        forbidden, allowed = self.rules()
        found = findings(forbidden, allowed, unpushed_lines())
        self.assertEqual(found, [], "\n" + "\n".join(found))

    def test_every_allowed_text_is_still_there_and_still_needs_it(self):
        forbidden, allowed = self.rules()
        for rel, text, _why in allowed:
            with self.subTest(file=rel, text=text):
                self.assertTrue(any(text in ln for ln in text_lines(rel)), "no line holds it any more: drop the entry")
                self.assertTrue(any(re.search(p, text, re.I) for _w, p in forbidden),
                                "it no longer names anything forbidden: drop the entry")

    def test_the_local_patterns_do_not_rely_on_word_boundaries(self):
        for what, pattern in self.rules()[0]:
            with self.subTest(what=what):
                self.assertNotIn("\\b", pattern, "\\b counts _ and digits as part of a word, so a name inside a "
                                 "variable or file name slips through: use (?<![a-z]) and (?![a-z])")

    def test_an_allowed_text_exempts_only_itself(self):
        found = findings([("a made-up host", r"xyzzy-host"), ("a made-up client", r"client x")],
                         [("README.md", "**Client X** (`~/.x/config.toml`)", "the client")],
                         {"README.md": ["**Client X** (`~/.x/config.toml`) on xyzzy-host"]})
        self.assertEqual([f.split(": ")[1] for f in found], ["a made-up host"])

    def test_a_forbidden_name_in_a_file_name_is_found(self):
        found = findings([("a made-up host", r"xyzzy-host")], [], {"docs/xyzzy-host-notes.md": ["clean text"]})
        self.assertEqual(found, ["docs/xyzzy-host-notes.md: a made-up host: (in the file's name)"])

    def test_a_name_added_and_removed_again_before_the_push_is_still_found(self):
        global ROOT
        d = tempfile.mkdtemp(prefix="cortex-guard-")
        self.addCleanup(shutil.rmtree, d, True)

        def git(*args):
            subprocess.run(["git", "-C", d, "-c", "user.email=t@example.org", "-c", "user.name=t",
                            "-c", "commit.gpgsign=false"] + list(args), check=True, capture_output=True)

        def commit(text, message):
            with open(os.path.join(d, "README.md"), "w") as fh:
                fh.write(text + "\n")
            git("add", "README.md")
            git("commit", "-q", "-m", message)

        git("init", "-q")
        commit("base", "base")
        git("update-ref", "refs/remotes/origin/main", "HEAD")       # what the remote already has
        commit("runs on xyzzy-host", "add the host")
        commit("runs on a host", "drop it again (xyzzy-host)")
        saved, ROOT = ROOT, d
        try:
            tree = findings([("a made-up host", r"xyzzy-host")], [])
            pushed = findings([("a made-up host", r"xyzzy-host")], [], unpushed_lines())
        finally:
            ROOT = saved
        self.assertEqual(tree, [])
        self.assertEqual(sorted(f.split(":")[0] for f in pushed), ["(commit message)", "README.md"])


if __name__ == "__main__":
    unittest.main()
