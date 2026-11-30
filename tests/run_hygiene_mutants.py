"""Planted-bug check for the hygiene's path check (phase_path_validation and skip_folders in lib/memory_hygiene.py): each
mutant is a copy of this repository with one bug planted; tests/test_memory_hygiene.py, run from that copy, must FAIL a
test on every one (a suite that breaks some other way is reported BROKEN and counts as not caught). A control run of
the unchanged copy must pass first. The original is never changed.

Run: cd ~/.claude/skills/cortex && LD_LIBRARY_PATH="" python3 -I tests/run_hygiene_mutants.py [TEXT]
(TEXT runs only the mutants whose name contains it.)
"""
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = "lib/memory_hygiene.py"
TESTS = "tests/test_memory_hygiene.py"

MUTANTS = [  # (name, old, new): old must be found exactly once
    ("a '..' reaches a skipped folder",
     "            path = os.path.normpath(path)        # so a '..' cannot lead into a skipped folder\n", ""),
    ("the skip list not applied", "            if _in_folder(path, folders):\n                continue\n", ""),
    ("the user's skip folders not read",
     '    return BUILTIN_SKIP + tuple("/" + os.path.normpath(v).lstrip("/") for v in value), None',
     "    return BUILTIN_SKIP, None"),
    ("a '//' folder in the config not matched",
     '    return BUILTIN_SKIP + tuple("/" + os.path.normpath(v).lstrip("/") for v in value), None',
     "    return BUILTIN_SKIP + tuple(os.path.normpath(v) for v in value), None"),
    ("the skipped folder itself looked at", "    return any(path == f or path.startswith(", "    return any(path.startswith("),
    ("the container folders not skipped", 'BUILTIN_SKIP = ("/app", "/dev")', "BUILTIN_SKIP = ()"),
    ("an unreadable config taken as empty",
     '        return None, "the cortex config %s could not be read" % path', "        data = {}"),
    ("a list of the wrong shape accepted",
     '    if not isinstance(value, list) or not all(isinstance(v, str) and v.startswith("/") and v == v.strip()\n'
     "                                              for v in value):",
     "    if not isinstance(value, list):"),
    ("the check runs when the list cannot be read",
     '        print(f"[hygiene] path check skipped: {why}")\n        return 0\n',
     '        print(f"[hygiene] path check skipped: {why}")\n        folders = BUILTIN_SKIP\n'),
    ("a folder inside a longer path read as a path", "PATH_REGEX = re.compile(r'(?<![\\w.\\-/~}])(/(?:home|",
     "PATH_REGEX = re.compile(r'(/(?:home|"),
    ("the config's path override ignored",
     '    return os.environ.get("CORTEX_CONFIG") or os.path.expanduser("~/.claude/.cortex_config")',
     '    return os.path.expanduser("~/.claude/.cortex_config")'),
]
# (no planted bug for a skip folder of "/" or for a folder whose name merely starts like a skipped one: both would only
# skip more, never look anywhere new)


def run_tests(copy, d):
    env = dict(os.environ, LD_LIBRARY_PATH="", TMPDIR=d, PYTHONDONTWRITEBYTECODE="1")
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
