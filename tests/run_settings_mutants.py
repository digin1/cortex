"""Planted-bug check for the settings bridge (lib/settings_program.py) and its line in recall.sh: each mutant is a copy
of this repository with one bug planted; tests/test_settings_program.py, run from that copy, must FAIL a test on every
one (a suite that breaks some other way is reported BROKEN and counts as not caught). The original is never changed.

Run: cd ~/.claude/skills/cortex && LD_LIBRARY_PATH="" python3 -I tests/run_settings_mutants.py [TEXT]
(TEXT runs only the mutants whose name contains it.)
"""
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB, HOOK = "lib/settings_program.py", "recall.sh"

MUTANTS = [  # (name, file, old, new): old must be found exactly once
    ("a hung change killed without a TERM first", LIB,
     "        proc.terminate()                         # SIGTERM first", "        proc.kill()  # SIGTERM first"),
    ("the program not in a group of its own", LIB,
     "stdin=subprocess.DEVNULL, cwd=cwd, start_new_session=True)", "stdin=subprocess.DEVNULL, cwd=cwd)"),
    ("the configured change deadline ignored", LIB,
     "    r, why = _run(args, change_timeout(), cwd)", "    r, why = _run(args, CHANGE_TIMEOUT_S, cwd)"),
    ("a bad configured deadline used", LIB,
     "    return value if type(value) is int and 0 < value <= 3600 else CHANGE_TIMEOUT_S",
     "    return value if isinstance(value, (int, str)) and value else CHANGE_TIMEOUT_S"),
    ("words not required", LIB,
     "    if not isinstance(words, str) or not words.strip():", "    if False:"),
    ("the client name not checked", LIB,
     "    if not CLIENT_RE.fullmatch(client):\n        client = \"model\"", "    if False:\n        client = \"model\""),
    ("the hook's short prompt drops the settings line", HOOK,
     "if len(user_prompt.strip()) < 5:\n    _exit_with_settings_line()", "if len(user_prompt.strip()) < 5:\n    sys.exit(0)"),
    ("the hook's store failure drops the settings line", HOOK,
     "    col = get_collection()\n    if col.count() == 0:\n        _exit_with_settings_line()\nexcept Exception:\n"
     "    _exit_with_settings_line()",
     "    col = get_collection()\n    if col.count() == 0:\n        _exit_with_settings_line()\nexcept Exception:\n"
     "    sys.exit(0)"),
    # ---- review round 3 (2026-11-29) ----
    ('a program that ignores TERM left running', LIB, '            os.killpg(proc.pid, signal.SIGKILL)',
     '            pass'),
    ('a group left when the program goes in the grace', LIB, '        try:\n            os.killpg(proc.pid, signal.SIGKILL)\n        except OSError:\n            pass\n        for pipe',
     '        try:\n            if proc.poll() is None:\n                os.killpg(proc.pid, signal.SIGKILL)\n        except OSError:\n            pass\n        for pipe'),
    ('the wait for the pipes unbounded', LIB, '        for pipe in (proc.stdout, proc.stderr):\n            try:\n                pipe.close()\n            except OSError:\n                pass\n        try:\n            proc.wait(timeout=2)\n        except subprocess.TimeoutExpired:\n            pass',
     '        proc.communicate()'),
    ("the hook's store import unguarded", HOOK, "    import chromadb\nexcept Exception:\n    pass                     # the store's libraries are missing or broken: the store step below says so and exits\n",
     '    import chromadb\n'),
    ("the hook's project scan unguarded", HOOK, 'try:\n    matched_projects = detect_projects(cwd)\nexcept Exception:\n    _exit_with_settings_line()',
     'matched_projects = detect_projects(cwd)'),
    # (no planted bug removes the guard around the first prompt's memory read: the first prompt's exception hook prints
    # the settings line on that failure too, so no test can tell the guard is gone; it stays for clarity)
    ('nothing else to show drops the settings line', HOOK, '    if not (included_count > 0 or agent_lines):\n        _exit_with_settings_line()           # nothing else to show: the settings line alone\n',
     ''),
    ('a memory with no text breaks the first prompt', HOOK, '        doc = all_data["documents"][i] or ""',
     '        doc = all_data["documents"][i]'),
    ('the activity write unguarded', HOOK, '        try:                                     # the status line\'s note: best effort, never the context\'s cost\n            with open(ACTIVITY_FILE, "w") as af:\n                af.write(f"loaded {included_count} (session start)")\n        except OSError:\n            pass',
     '        with open(ACTIVITY_FILE, "w") as af:\n            af.write(f"loaded {included_count} (session start)")'),
    ('no safety net on the first prompt', HOOK, '    sys.excepthook = _settings_line_on_error\n',
     ''),
    # ---- review round 4 (2026-11-29) ----
    ('output that is not text breaks the stop', LIB,
     '                                errors="replace",        # output that is not text never stops the answer or the stop\n',
     ''),
    ('a memory with no metadata breaks the project scan', HOOK, '        p = (m or {}).get("project", "")',
     '        p = m.get("project", "")'),
    ('a memory with no metadata breaks the first prompt', HOOK, '        meta = all_data["metadatas"][i] or {}',
     '        meta = all_data["metadatas"][i]'),
    ('an interrupt answered with the settings line', HOOK, '        if _settings_line and issubclass(kind, Exception):',
     '        if _settings_line:'),
    ('an error hidden when there is no settings line to show', HOOK,
     '        if _settings_line and issubclass(kind, Exception):', '        if issubclass(kind, Exception):'),
]


def main():
    survived = []
    chosen = [m for m in MUTANTS if not sys.argv[1:] or sys.argv[1] in m[0]]
    for name, rel, old, new in chosen:
        text = open(os.path.join(ROOT, rel)).read()
        if text.count(old) != 1:
            print("STALE  %s (an anchor is not found exactly once)" % name)
            survived.append(name)
            continue
        mutated = text.replace(old, new)
        body = mutated.split("<<'PYEOF'\n", 1)[1].split("\nPYEOF", 1)[0] if rel == HOOK else mutated
        try:                       # a planted bug that does not compile proves only that a broken file prints nothing
            compile(body, rel, "exec")           # (review round 3)
        except SyntaxError as e:
            print("INVALID  %s (the planted bug does not compile: %s)" % (name, e.msg))
            survived.append(name)
            continue
        with tempfile.TemporaryDirectory() as d:
            copy = os.path.join(d, "cortex")
            shutil.copytree(ROOT, copy, ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc"))
            with open(os.path.join(copy, rel), "w") as fh:
                fh.write(mutated)
            env = dict(os.environ, LD_LIBRARY_PATH="", TMPDIR=d, PYTHONDONTWRITEBYTECODE="1")
            try:
                r = subprocess.run([sys.executable, "-m", "pytest", os.path.join(copy, "tests", "test_settings_program.py"),
                                    "-q", "-x", "-p", "no:qt", "-p", "no:cacheprovider"], env=env, cwd=copy,
                                   capture_output=True, text=True, timeout=300)
                first = next((ln for ln in r.stdout.splitlines() if ln.startswith("FAILED")), "")
                caught = r.returncode == 1 and bool(first)
                verdict = "caught" if caught else ("SURVIVED" if r.returncode == 0 else "BROKEN (exit %d)" % r.returncode)
            except subprocess.TimeoutExpired:
                caught, first, verdict = False, "", "BROKEN (the suite timed out)"
        print("%s  %s%s" % (verdict, name, ("   <- " + first[7:110]) if first else ""))
        if not caught:
            survived.append(name)
    print("%d mutants, %d survived" % (len(chosen), len(survived)))
    return 1 if survived else 0


if __name__ == "__main__":
    sys.exit(main())
