"""Planted-bug check for the hygiene's path check (phase_path_validation and skip_folders in lib/memory_hygiene.py): each
mutant is a copy of this repository with one bug planted; tests/test_memory_hygiene.py, run from that copy, must FAIL a
test on every one (a suite that breaks some other way is reported BROKEN and counts as not caught). A control run of
the unchanged copy must pass first. The original is never changed.

Run: cd ~/.claude/skills/cortex && LD_LIBRARY_PATH="" python3 -I tests/run_hygiene_mutants.py [TEXT]
(TEXT runs only the mutants whose name contains it.)
"""
import os
import shutil
import site
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = "lib/memory_hygiene.py"
TESTS = "tests/test_memory_hygiene.py"
USER_BASE = os.environ.get("PYTHONUSERBASE") or site.getuserbase()     # read before the tests' HOME replaces it

MUTANTS = [  # (name, old, new): old must be found exactly once
    ("a '..' reaches a skipped folder", "            if _in_folder(os.path.normpath(path), folders):",
     "            if _in_folder(path, folders):"),
    ("a '..' collapsed before the links are followed", "            if _probe(path, folders) is False:",
     "            if _probe(os.path.normpath(path), folders) is False:"),
    ("a skip entry through '..' accepted", '    if any(".." in v.split("/") for v in value):', "    if False:"),
    ("a part named like a listed folder looked at", '        if _key(part) in blocked:\n            return None, "blocked"',
     '        if False:\n            return None, "blocked"'),
    ("a known real name not passed in as a folder",
     "BUILTIN_SKIP + tuple(o for o in listed if o != f) + tuple(real), blocked)",
     "BUILTIN_SKIP + tuple(o for o in listed if o != f), blocked)"),
    ("a pass that finds no real name taken as done", "        if len(left) == len(pending):\n            return None, (",
     "        if len(left) == len(pending):\n            break\n            return None, ("),
    # round 11's blocking of an absent or nested entry's name; round 12's "unknown" stop is kept (it has its own
    # planted bug)
    ("an absent or nested entry's name kept blocked", '    real, pending = [], list(listed)\n    while pending:\n        blocked = {_key(os.path.basename(f)) for f in pending}\n        left = []\n        for f in pending:\n            alias, why = _real_parent(f, BUILTIN_SKIP + tuple(o for o in listed if o != f) + tuple(real), blocked)\n            if why == "blocked":\n                left.append(f)\n            elif why == "unknown":\n                return None, ("%s in %s: where %s really is cannot be known: a part on the way to it could not be "\n                              "looked at, a link on the way leads to nothing or through too many links, or the way "\n                              "meets another listed folder with a \'..\' still to come" % (SKIP_KEY, path, f))\n            elif alias:          # "gone" and "inside" give none and need no block\n                real.append(alias)\n',
     '    real, pending, unsure = [], list(listed), set()\n    while pending:\n        blocked = unsure | {_key(os.path.basename(f)) for f in pending}\n        left = []\n        for f in pending:\n            alias, why = _real_parent(f, BUILTIN_SKIP + tuple(o for o in listed if o != f) + tuple(real), blocked)\n            if why == "blocked":\n                left.append(f)\n            elif why == "unknown":\n                return None, ("%s in %s: where %s really is cannot be known: a part on the way to it could not be "\n                              "looked at, a link on the way leads to nothing or through too many links, or the way "\n                              "meets another listed folder with a \'..\' still to come" % (SKIP_KEY, path, f))\n            elif why in ("gone", "inside"):\n                unsure.add(_key(os.path.basename(f)))\n            elif alias:\n                real.append(alias)\n'),
    ("a link that goes between two looks taken as not there", '            links += 1\n            if links > MAX_LINKS:                # a loop, or a chain too long: os.path.exists says not there too\n                return None, ("unknown" if strict else "gone")\n            target = os.readlink(here)\n',
     '            target = os.readlink(here)\n            links += 1\n            if links > MAX_LINKS:                # a loop, or a chain too long: os.path.exists says not there too\n                return None, ("unknown" if strict else "gone")\n'),
    ("a folder matched only by ignoring case stops at once",
     '            if strict and not _in_folder(here, folders, fold=False):\n                return None, "blocked"',
     '            if strict and not _in_folder(here, folders, fold=False):\n                return None, "unknown"'),
    ("the summary not written where the hook asks", 'if sys.argv[1:] == ["--summary-fd=3"]:', 'if False:'),
    ("strict resolution not asked for", "others, blocked=blocked, strict=True)", "others, blocked=blocked, strict=False)"),
    ("a '..' after a listed folder taken as inside it", '            if strict and ".." in todo:\n                return None, "unknown"',
     '            if False:\n                return None, "unknown"'),
    ("a folder matched only by ignoring case taken as it",
     '            if strict and not _in_folder(here, folders, fold=False):\n                return None, "blocked"',
     '            if False:\n                return None, "blocked"'),
    ("a link chain too long taken as not there", '                return None, ("unknown" if strict else "gone")',
     '                return None, "gone"'),
    ("a link target missing for a moment taken as not there",
     '            return None, ("unknown" if strict and links else "gone")', '            return None, "gone"'),
    ("a part that cannot be looked at taken as not there", '            elif why == "unknown":', "            elif False:"),
    ("a part that cannot be looked at called gone", '        except (OSError, ValueError):\n            return None, "unknown"',
     '        except (OSError, ValueError):\n            return None, "gone"'),
    ("a name collision taken as covered", '        if why == "blocked":', '        if False:'),
    ("a colon starts a path", r"""(?<![^\s`"'(\[<{,;=|*])""", r"""(?<![^\s`"'(\[<{,;:=|*])"""),
    ("the top folder needs no boundary", r"""(/(?:home|app|tmp|local|usr|dev)(?:/[\w.+\-]*)+)""",
     r"""(/(?:home|app|tmp|local|usr|dev)[/\w.+\-]+)"""),
    ("the user's skip folders not read", '    return BUILTIN_SKIP + listed + tuple(real), None',
     "    return BUILTIN_SKIP, None"),
    ("a folder not also listed by its real name", '    return BUILTIN_SKIP + listed + tuple(real), None',
     "    return BUILTIN_SKIP + listed, None"),
    ("the skipped folder itself looked at", "    return any(path == f or path.startswith(", "    return any(path.startswith("),
    ("the container folders not skipped", 'BUILTIN_SKIP = ("/app", "/dev")', "BUILTIN_SKIP = ()"),
    ("an unreadable config taken as empty",
     '    if data is None:\n        return None, "the cortex config %s could not be read" % path\n',
     '    if data is None:\n        data = {}\n'),
    ("a list of the wrong shape accepted",
     '    if not isinstance(value, list) or not all(isinstance(v, str) and v.startswith("/") and v == v.strip()\n'
     '                                              and "\\0" not in v for v in value):',
     "    if not isinstance(value, list):"),
    ("a config named on purpose that is not there taken as none",
     '        if os.environ.get("CORTEX_CONFIG") or os.path.lexists(path):\n            return None\n',
     "        if False:\n            return None\n"),
    ("a link to nothing where the config goes taken as none",
     '        if os.environ.get("CORTEX_CONFIG") or os.path.lexists(path):',
     '        if os.environ.get("CORTEX_CONFIG"):'),
    ("a FIFO where the config goes waited on", "        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)",
     "        fd = os.open(path, os.O_RDONLY)"),
    ("a symlink followed into a skipped folder", "            if _probe(path, folders) is False:",
     "            if not os.path.exists(path):"),
    ("a link's target not checked against the folders",
     '        here = os.path.join(done, part)\n        if _in_folder(here, folders):\n',
     '        here = os.path.join(done, part)\n        if False:\n'),
    ("a relative link resolved from the top", '        if target.startswith("/"):\n            done = "/"\n',
     '        done = "/"\n'),
    ("case not folded", '    return unicodedata.normalize("NFC", path).casefold()',
     '    return unicodedata.normalize("NFC", path)'),
    ("accents not folded", '    return unicodedata.normalize("NFC", path).casefold()', "    return path.casefold()"),
    ("the check runs when the list cannot be read",
     '        print(f"[hygiene] path check skipped: {why}")\n        return 0\n',
     '        print(f"[hygiene] path check skipped: {why}")\n        folders = BUILTIN_SKIP\n'),
    ("a folder inside a longer path read as a path", r"""(?<![^\s`"'(\[<{,;=|*])(/(?:home|""", "(/(?:home|"),
    ("a path taken where a word goes on", r"""(?:/[\w.+\-]*)+)(?![^\s`"')\]>},;:|*!?])""", r"""(?:/[\w.+\-]*)+)"""),
    ("the config's path override ignored",
     '    return os.environ.get("CORTEX_CONFIG") or os.path.expanduser("~/.claude/.cortex_config")',
     '    return os.path.expanduser("~/.claude/.cortex_config")'),
]
# (no planted bug for a skip folder of "/" or for a folder whose name merely starts like a skipped one: both would only
# skip more, never look anywhere new; and none for phase_path_validation's own early skip, which _probe repeats on every
# part of the path, so removing it changes nothing a test can see; and none for the "//" a folder keeps through normpath
# since round 8: the folder is also listed by its real name, which has one slash, so that alone already matches)


def run_tests(copy, d):
    home = os.path.join(d, "home")                   # never the real home: its config would decide what is skipped
    os.makedirs(os.path.join(home, ".claude"), exist_ok=True)
    env = dict(os.environ, HOME=home, LD_LIBRARY_PATH="", TMPDIR=d, PYTHONDONTWRITEBYTECODE="1",
               PYTHONUSERBASE=USER_BASE)         # the packages installed for the user (pytest) are still found
    try:
        r = subprocess.run([sys.executable, "-m", "pytest", os.path.join(copy, TESTS), "-q", "-x", "-p", "no:qt",
                            "-p", "no:cacheprovider"], env=env, cwd=copy, capture_output=True, text=True, timeout=300)
    except subprocess.TimeoutExpired:
        return None, ""
    failed = (ln for ln in r.stdout.splitlines() if ln.startswith(("FAILED ", "SUBFAILED")))   # a failing subTest
    return r.returncode, next((ln.split(" ", 1)[1] for ln in failed if " " in ln), "")        # prints SUBFAILED(...)


def in_copy(text):
    """(exit code, first FAILED line) of the tests in a fresh copy whose LIB holds text."""
    with tempfile.TemporaryDirectory() as d:
        copy = os.path.join(d, "cortex")
        shutil.copytree(ROOT, copy, ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc", ".retired",
                                                                   "vector-memory-db", "*.log"))
        with open(os.path.join(copy, LIB), "w") as fh:
            fh.write(text)
        return run_tests(copy, d)


def main():
    original = open(os.path.join(ROOT, LIB)).read()
    code, first = in_copy(original)
    if code != 0:
        print("CONTROL FAILED: the unchanged copy does not pass (exit %s) %s" % (code, first[:110]))
        return 1
    print("control  the unchanged copy passes")
    survived = []
    chosen = [m for m in MUTANTS if not sys.argv[1:] or sys.argv[1] in m[0]]
    for name, old, new in chosen:
        if original.count(old) != 1:
            print("STALE  %s (an anchor is not found exactly once)" % name)
            survived.append(name)
            continue
        mutated = original.replace(old, new)
        try:
            compile(mutated, LIB, "exec")
        except SyntaxError as e:
            print("INVALID  %s (the planted bug does not compile: %s)" % (name, e.msg))
            survived.append(name)
            continue
        code, first = in_copy(mutated)
        caught = code == 1 and bool(first)
        verdict = ("caught" if caught else "SURVIVED" if code == 0 else
                   "BROKEN (the suite timed out)" if code is None else "BROKEN (exit %d)" % code)
        print("%s  %s%s" % (verdict, name, ("   <- " + first[:110]) if first else ""))
        if not caught:
            survived.append(name)
    print("%d mutants, %d survived" % (len(chosen), len(survived)))
    return 1 if survived else 0


if __name__ == "__main__":
    sys.exit(main())
