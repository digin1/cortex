"""Cortex is public: nothing in it may name a real home folder (this machine's own anywhere in a line), nor anything the
user's own local list forbids (their organisation, machines, mounts, people or tools). That list lives OUTSIDE the repo,
in ~/.claude/.cortex_public_guard.json (CORTEX_PUBLIC_GUARD overrides the path), so the guard never publishes the names
it guards; without the file only the generic checks run, and a file that cannot be read, or a CORTEX_PUBLIC_GUARD that
names no file, is an error.

Three things are checked, file names included:
- the files git would publish as they are now (tracked ones and new ones not ignored, this one included), each read
  as git would take it: a symlink as the text it points with (what it points to is never opened), a binary file
  (a NUL in its first 8 KB) as the runs of 6 or more printable characters in it, read as UTF-8, as `strings` reads
  one (shorter runs in an image's bytes spell short names by chance); a folder that is a link is never read through;
- what is staged, which is what the next commit takes (a staged line cleaned only in the working tree is still there);
- what a push of HEAD to the public remote would send (origin; CORTEX_PUBLIC_REMOTE names another): every file in
  every commit on HEAD that the public remote's branches, as last fetched, do not have, whole (an empty or binary
  file, a merge's result and a name git would quote are all included), those commits' messages, and their authors'
  and committers' names and addresses. Another remote's
  branches never count as sent; with no branch of the public remote at all, the whole history is checked.
Run it before every push, after a fetch. A git command that fails is an error, never a skip; only a folder with no
.git of its own skips the checks that need one. Only a push of HEAD is covered: a tag or another branch
pushed by name is not.

Local file: {"forbidden": [["what it names", "pattern"], ...], "allowed": [["file", "exact text", "why"], ...]}
(patterns ignore case and use (?<![a-z]) / (?![a-z]) rather than \\b, which counts _ and digits as part of a word; an
allowed text exempts only a match that lies wholly inside it in that file, never the rest of its line).

Run: cd ~/.claude/skills/cortex && LD_LIBRARY_PATH="" python3 -m pytest tests/test_public_text.py -q -p no:qt
"""
import errno
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import unittest
from itertools import groupby

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOCAL = os.environ.get("CORTEX_PUBLIC_GUARD") or os.path.expanduser("~/.claude/.cortex_public_guard.json")
REMOTE = os.environ.get("CORTEX_PUBLIC_REMOTE") or "origin"

GENERIC = [  # safe to publish: (what it names, pattern; case is ignored)
    ("a real home folder", r"(?<![\w.\-/])/home/(?!YOUR_USERNAME(?![\w-]|\.\w))\w"),   # where a path starts, not inside one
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
        fd = os.open(LOCAL, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        if os.environ.get("CORTEX_PUBLIC_GUARD") or os.path.lexists(LOCAL):
            raise                    # a path given on purpose, or a link to nothing (review round 9): an error, not a skip
        return None
    with os.fdopen(fd, encoding="utf-8") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise AssertionError("the local list %s is not a plain file" % LOCAL)
        data = json.load(fh)
    return [tuple(x) for x in data["forbidden"]], [tuple(x) for x in data.get("allowed", [])]


def _git_bytes(*args, stdin=None):
    """git's output; a git command that fails is an error (the checks would otherwise pass on nothing read)."""
    r = subprocess.run(["git", "-C", ROOT] + list(args), input=stdin, capture_output=True,
                       env=dict(os.environ, GIT_NO_REPLACE_OBJECTS="1"))
    if r.returncode != 0:
        raise AssertionError("git %s failed (exit %d): %s"
                             % (args[0], r.returncode, r.stderr.decode("utf-8", errors="replace").strip()[:200]))
    return r.stdout


def _git(*args):
    return _git_bytes(*args).decode("utf-8", errors="replace")


def _checkout():
    """Skip only when ROOT is not a git checkout of its own: no .git there (a copy unpacked from an archive publishes
    nothing from here). Git failing on a checkout, or putting its top elsewhere, is an error, never a skip."""
    if not os.path.lexists(os.path.join(ROOT, ".git")):
        raise unittest.SkipTest("not a git checkout of its own: nothing is published from here")
    top = _git("rev-parse", "--show-toplevel").strip()
    if os.path.realpath(top) != os.path.realpath(ROOT):
        raise AssertionError("git puts this checkout's top at %s, not here" % top)


def published_files():
    _checkout()
    return [os.fsdecode(f) for f in _git_bytes("ls-files", "-co", "--exclude-standard", "-z").split(b"\0") if f]


def _text(data):
    """A file's lines; for a binary one, its printable runs of 6 or more characters, read as UTF-8 so an accented name
    is not split (review round 9; bytes that are not UTF-8 end a run)."""
    if b"\0" not in data[:8192]:
        return data.decode("utf-8", errors="replace").splitlines()
    runs = ("".join(chars) for printable, chars in groupby(data.decode("utf-8", errors="surrogateescape"),
                                                           key=lambda c: c.isprintable() or c == "\t") if printable)
    return [run for run in runs if len(run) >= 6]


def text_lines(rel):
    """A file as git would publish it from the working tree: a symlink's own text, never what it points to, and
    never through a folder that is a link (review round 9: a tracked folder replaced by a link outside the checkout
    had its files read). Each folder is opened without following links; one that is missing or a link means no
    working-tree copy (the staged one is still checked)."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY)
    try:
        *parts, name = rel.split("/")
        for part in parts:
            try:
                child = os.open(part, flags, dir_fd=parent)
            except OSError as e:
                if e.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                    return []
                raise
            os.close(parent)
            parent = child
        try:
            mode = os.lstat(name, dir_fd=parent).st_mode
        except FileNotFoundError:                    # deleted in the working tree: its staged copy is still checked
            return []
        if stat.S_ISLNK(mode):
            return os.readlink(name, dir_fd=parent).splitlines()
        if not stat.S_ISREG(mode):                   # a submodule's folder: only its name is published
            return []
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)   # unreadable: the test fails
        with os.fdopen(fd, "rb") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                raise AssertionError("%s changed while it was read" % rel)
            return _text(fh.read())
    finally:
        os.close(parent)


def _read_blobs(oids):
    """{object id: bytes}, read in one git call."""
    oids = sorted(oids)
    if not oids:
        return {}
    out, i, data = _git_bytes("cat-file", "--batch", stdin="".join(o + "\n" for o in oids).encode()), 0, {}
    for oid in oids:                                 # answered in the order asked: "<id> <type> <size>\n<bytes>\n"
        nl = out.index(b"\n", i)
        header = out[i:nl].split()
        if len(header) != 3:
            raise AssertionError("git cat-file could not read %s" % oid)
        size = int(header[2])
        data[oid] = out[nl + 1:nl + 1 + size]
        i = nl + 1 + size + 1
    return data


def _lines_of(entries, lines):
    """Add each (name, blob id or None for a submodule) to lines, the blob's text in full under its name."""
    wanted = {}
    for rel, oid in entries:
        lines.setdefault(rel, [])
        if oid:
            wanted.setdefault(oid, set()).add(rel)
    for oid, data in _read_blobs(wanted).items():
        text = _text(data)
        for rel in sorted(wanted[oid]):
            lines[rel].extend(text)
    return lines


def index_lines():
    """{name: [line, ...]} of what is staged: what the next commit takes."""
    _checkout()
    entries = []
    for entry in _git_bytes("ls-files", "--stage", "-z").split(b"\0"):
        if entry:
            head, raw = entry.split(b"\t", 1)
            mode, oid, _stage = head.decode().split()
            entries.append((os.fsdecode(raw), None if mode == "160000" else oid))
    return _lines_of(entries, {})


def unpushed_commits():
    """The commits a push of HEAD to REMOTE would send: HEAD's history less what REMOTE's branches have (as last
    fetched); all of it when REMOTE has no branch. Another remote's branches never count as sent."""
    # HEAD must resolve: a branch with no commit, or a HEAD git cannot read, is an error, never "nothing to push"
    _checkout()
    have = _git("for-each-ref", "--format=%(objectname)", "refs/remotes/%s/" % REMOTE).split()
    return _git("rev-list", "HEAD", *(["--not"] + have if have else [])).split()


def unpushed_lines():
    """{name: [line, ...]} of what a push would send: every file in each unpushed commit's tree, whole, the commits'
    messages under "(commit message)", and their authors and committers, names and addresses, under
    "(commit author)"."""
    commits = unpushed_commits()
    lines = {"(commit message)": [], "(commit author)": []}
    entries = set()
    for c in commits:
        lines["(commit message)"].extend(_git("show", "-s", "--format=%B", c).splitlines())
        lines["(commit author)"].extend(_git("show", "-s", "--format=%an <%ae>%n%cn <%ce>", c).splitlines())
        for entry in _git_bytes("ls-tree", "-r", "-z", c).split(b"\0"):
            if entry:
                head, raw = entry.split(b"\t", 1)
                _mode, kind, oid = head.decode().split()
                entries.add((os.fsdecode(raw), oid if kind == "blob" else None))
    return _lines_of(sorted(entries, key=lambda e: (e[0], e[1] or "")), lines)


def findings(forbidden, allowed, files=None):
    """Each file name and line naming something forbidden outside the allowed texts. files: {name: [line, ...]}; by
    default every file git would publish, as it is in the working tree. A match is exempt only when it lies wholly
    inside an allowed text in that file."""
    found = []
    for rel in (published_files() if files is None else files):
        for what, pattern in forbidden:
            if re.search(pattern, rel, re.I):
                found.append("%s: %s: (in the file's name)" % (rel, what))
        exempt = [text for f, text, _why in allowed if f == rel and text]
        for n, line in enumerate(text_lines(rel) if files is None else files[rel], 1):
            spans = [m.span(1) for text in exempt for m in re.finditer("(?=(%s))" % re.escape(text), line)]
            for what, pattern in forbidden:
                if any(not any(s <= m.start() and m.end() <= e for s, e in spans)
                       for m in re.finditer(pattern, line, re.I)):
                    found.append("%s:%d: %s: %s" % (rel, n, what, line.strip()[:120]))
    return found


class PublicText(unittest.TestCase):
    def rules(self):
        rules = local_rules()
        if rules is None:
            self.skipTest("no local list of forbidden names at %s" % LOCAL)
        return rules

    def test_no_file_names_a_real_home_folder(self):
        found = findings(GENERIC + own_home(), []) + findings(GENERIC + own_home(), [], index_lines())
        self.assertEqual(found, [], "\n" + "\n".join(found))

    def test_no_file_names_what_the_local_list_forbids(self):
        forbidden, allowed = self.rules()
        found = findings(forbidden, allowed) + findings(forbidden, allowed, index_lines())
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

    def test_an_allowed_text_does_not_hide_a_longer_match_it_is_part_of(self):
        rules = [("a made-up site", r"team(?:/site)?")]
        self.assertEqual(len(findings(rules, [("README.md", "team", "a word")], {"README.md": ["the team/site page"]})), 1)
        self.assertEqual(findings(rules, [("README.md", "team", "a word")], {"README.md": ["the team page"]}), [])
        self.assertEqual(len(findings(rules, [("README.md", "a team", "a word")],
                                      {"README.md": ["a team, then team/site"]})), 1)

    def test_a_home_folder_whose_name_starts_with_a_digit_or_underscore_is_found(self):
        home = "/home/"                                  # put together, so this file names no home folder itself
        for line, hits in ((home + "123example/work", 1), (home + "_example/work", 1), (home + "YOUR_USERNAME/work", 0),
                           (home + "YOUR_USERNAMEx/work", 1), ("see " + home + "YOUR_USERNAME.", 0)):
            with self.subTest(line=line):
                self.assertEqual(len(findings(GENERIC, [], {"README.md": [line]})), hits)

    def test_a_forbidden_name_in_a_file_name_is_found(self):
        found = findings([("a made-up host", r"xyzzy-host")], [], {"docs/xyzzy-host-notes.md": ["clean text"]})
        self.assertEqual(found, ["docs/xyzzy-host-notes.md: a made-up host: (in the file's name)"])

    def test_a_link_to_nothing_where_the_local_list_goes_is_an_error(self):
        # review round 9: a dangling link at the default path read as "no local list" and every local rule was skipped
        global LOCAL
        d = tempfile.mkdtemp(prefix="cortex-guard-list-")
        self.addCleanup(shutil.rmtree, d, True)
        saved, saved_env = LOCAL, os.environ.pop("CORTEX_PUBLIC_GUARD", None)
        try:
            LOCAL = os.path.join(d, "guard.json")
            self.assertIsNone(local_rules())                     # no file at all: only the generic checks
            os.symlink(os.path.join(d, "moved.json"), LOCAL)
            with self.assertRaises(Exception):
                local_rules()
        finally:
            LOCAL = saved
            if saved_env is not None:
                os.environ["CORTEX_PUBLIC_GUARD"] = saved_env

    def test_a_git_command_that_fails_is_an_error_not_a_skip(self):
        try:
            _git("not-a-git-command-xyzzy")
        except AssertionError:
            pass
        except unittest.SkipTest:
            self.fail("a git command that failed was taken as a reason to skip")
        else:
            self.fail("a git command that failed was taken as an answer")


class ScratchRepo(unittest.TestCase):
    """The checks run on a throwaway repository with made-up names, never on this one's history."""
    HOST = [("a made-up host", r"xyzzy-host")]

    def setUp(self):
        global ROOT
        self.d = tempfile.mkdtemp(prefix="cortex-guard-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.saved_root, ROOT = ROOT, self.d
        self.git("init", "-q")

    def tearDown(self):
        global ROOT
        ROOT = self.saved_root

    def git(self, *args, email="t@example.org", **env):
        subprocess.run(["git", "-C", self.d, "-c", "user.email=" + email, "-c", "user.name=t",
                        "-c", "commit.gpgsign=false"] + list(args), check=True, capture_output=True,
                       env=dict(os.environ, **env))

    def write(self, rel, data):
        path = os.path.join(self.d, rel)
        with open(path, "wb" if isinstance(data, bytes) else "w") as fh:
            fh.write(data)

    def commit(self, message, **files):
        """Write each name=text (None removes it), stage everything and commit."""
        for rel, data in files.items():
            rel = rel.replace("__", ".")
            if data is None:
                os.unlink(os.path.join(self.d, rel))
            else:
                self.write(rel, data)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)

    def pushed(self, remote="origin"):
        self.git("update-ref", "refs/remotes/%s/main" % remote, "HEAD")        # what that remote already has

    def names(self, found):
        return sorted({f.split(":")[0] for f in found})

    def test_a_name_added_and_removed_again_before_the_push_is_still_found(self):
        self.commit("base", README__md="base\n")
        self.pushed()
        self.commit("add the host", README__md="runs on xyzzy-host\n")
        self.commit("drop it again (xyzzy-host)", README__md="runs on a host\n")
        self.assertEqual(findings(self.HOST, []), [])
        self.assertEqual(self.names(findings(self.HOST, [], unpushed_lines())), ["(commit message)", "README.md"])

    def test_empty_binary_and_oddly_named_files_in_an_unpushed_commit_are_read(self):
        self.commit("base", README__md="base\n")
        self.pushed()
        self.commit("add them", **{"xyzzy-host-notes__md": "", "data__bin": b"\0\0 on xyzzy-host \0",
                                   "tab\tname__md": "on xyzzy-host\n"})
        self.commit("drop them", **{"xyzzy-host-notes__md": None, "data__bin": None, "tab\tname__md": None})
        self.assertEqual(self.names(findings(self.HOST, [], unpushed_lines())),
                         ["data.bin", "tab\tname.md", "xyzzy-host-notes.md"])

    def test_a_line_only_a_merge_adds_is_found(self):
        self.commit("base", README__md="base\n")
        self.pushed()
        self.git("checkout", "-q", "-b", "side")
        self.commit("side", README__md="side\n")
        self.git("checkout", "-q", "-")
        self.commit("main", README__md="main\n")
        subprocess.run(["git", "-C", self.d, "merge", "-q", "--no-commit", "side"], capture_output=True)   # conflicts:
        # the merge's own result is written by hand
        self.write("README.md", "merged on xyzzy-host\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "merge")
        self.commit("clean", README__md="merged\n")
        self.assertIn("README.md", self.names(findings(self.HOST, [], unpushed_lines())))

    def test_another_remotes_branch_does_not_count_as_sent(self):
        self.commit("base", README__md="base\n")
        self.pushed("origin")
        self.commit("add the host", README__md="runs on xyzzy-host\n")
        self.pushed("private")                           # a private remote has it; the public one does not
        self.commit("drop it", README__md="runs on a host\n")
        self.assertIn("README.md", self.names(findings(self.HOST, [], unpushed_lines())))

    def test_with_no_branch_of_the_public_remote_the_whole_history_is_checked(self):
        self.commit("add the host", README__md="runs on xyzzy-host\n")
        self.commit("drop it", README__md="runs on a host\n")
        self.assertIn("README.md", self.names(findings(self.HOST, [], unpushed_lines())))

    def test_what_is_staged_is_checked_as_well_as_the_working_tree(self):
        self.commit("base", README__md="base\n")
        self.write("README.md", "runs on xyzzy-host\n")
        self.git("add", "README.md")
        self.write("README.md", "runs on a host\n")       # cleaned in the working tree only
        self.assertEqual(findings(self.HOST, []), [])
        self.assertEqual(self.names(findings(self.HOST, [], index_lines())), ["README.md"])

    def test_a_checkout_git_cannot_read_is_an_error_not_a_skip(self):
        # review round 8: any git failure on a real checkout used to read as "not a checkout" and skip every check
        self.commit("base", README__md="base\n")
        with open(os.path.join(self.d, ".git", "HEAD"), "w") as fh:
            fh.write("garbage\n")
        for check in (published_files, index_lines, unpushed_commits):
            with self.subTest(check=check.__name__):
                try:
                    check()
                except AssertionError:
                    pass
                except unittest.SkipTest:
                    self.fail("a checkout git could not read was taken as a reason to skip")
                else:
                    self.fail("a checkout git could not read was read as if it were fine")

    def test_an_unpushed_commits_author_and_committer_are_each_checked(self):
        # review round 8: a push publishes each commit's author and committer too; round 9: each on its own
        self.commit("base", README__md="base\n")
        self.pushed()
        for n, who in enumerate(("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL")):
            with self.subTest(who=who):
                self.write("README.md", "clean %d\n" % n)
                self.git("add", "-A")
                self.git("commit", "-q", "-m", "clean", **{who: "someone@xyzzy-host.example"})
                self.assertIn("(commit author)", self.names(findings(self.HOST, [], unpushed_lines())))
                self.pushed()                            # the next round sees only the next commit

    def test_a_linked_folder_in_the_working_tree_is_never_read_through(self):
        # review round 9: a tracked folder replaced by a link outside the checkout had its files read (and printed)
        os.makedirs(os.path.join(self.d, "docs"))
        self.commit("base", **{"docs/note__txt": "clean\n"})
        outside = tempfile.mkdtemp(prefix="cortex-guard-outside-")
        self.addCleanup(shutil.rmtree, outside, True)
        with open(os.path.join(outside, "note.txt"), "w") as fh:
            fh.write("on xyzzy-host\n")
        shutil.rmtree(os.path.join(self.d, "docs"))
        os.symlink(outside, os.path.join(self.d, "docs"))
        self.assertEqual([f for f in findings(self.HOST, []) if "note.txt" in f], [])

    def test_a_name_in_another_script_inside_a_binary_file_is_found(self):
        # review round 9: binary files were read for ASCII runs only, so an accented name of six letters was split
        self.commit("base", README__md="base\n")
        self.pushed()
        self.commit("add it", data__bin=b"\0r\xc3\xa9seau\0")         # the bytes, whatever the locale
        self.commit("drop it", data__bin=None)
        self.assertIn("data.bin", self.names(findings([("a made-up word", "r\u00e9seau")], [], unpushed_lines())))

    def test_a_branch_with_no_commit_is_an_error_not_an_empty_push(self):
        # review round 9: an unresolvable HEAD was read as nothing to push
        try:
            unpushed_commits()
        except AssertionError:
            pass
        else:
            self.fail("a HEAD with no commit was read as nothing to push")

    def test_a_symlink_is_read_as_its_own_text_and_what_it_points_to_is_never_opened(self):
        self.commit("base", README__md="base\n")
        os.symlink("../xyzzy-host/notes.txt", os.path.join(self.d, "link"))   # points nowhere
        outside = os.path.join(self.d, "..", os.path.basename(self.d) + "-outside.txt")
        self.addCleanup(lambda: os.path.exists(outside) and os.unlink(outside))
        with open(outside, "w") as fh:
            fh.write("on xyzzy-host\n")
        os.symlink(outside, os.path.join(self.d, "elsewhere"))               # points at a file outside the checkout
        self.assertEqual(sorted(f.split(":")[0] for f in findings(self.HOST, [])), ["link"])


if __name__ == "__main__":
    unittest.main()
