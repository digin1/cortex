"""Planted-bug check for the board's protective checks: the stop, the go code, fail-open and what is never claimed.

Each mutant is a copy of this repository with one bug planted in one file; the board's tests (tests/test_board_*.py),
run from that copy, must FAIL a test on every one (a suite that breaks some other way is reported BROKEN and counts as
not caught). A control run of the unchanged copy must pass first. The original is never changed.

Run: cd ~/.claude/skills/cortex && LD_LIBRARY_PATH="" python3 -I tests/run_board_mutants.py [TEXT]
(TEXT runs only the mutants whose name contains it.)
"""
import glob
import os
import shutil
import site
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
USER_BASE = os.environ.get("PYTHONUSERBASE") or site.getuserbase()     # read before the tests' HOME replaces it
CORE, STORE, HOOK, CONFIG = "lib/board_core.py", "lib/board_store.py", "board_hook.sh", "lib/board_config.py"
PAYLOAD, GITLIB = "lib/board_payload.py", "lib/board_git.py"

MUTANTS = [  # (name, file, old, new): old must be found exactly once in file
    ("stop mode lets a conflicting edit through", CORE,
     '        return _reply(decision="deny", context=(', '        return _reply(decision="allow", context=('),
    ("a quiet session's claim still blocks", STORE,
     "AND s.ended IS NULL AND s.last_seen >= ? ORDER BY c.id\",\n            (*paths,",
     "AND s.ended IS NULL AND s.last_seen >= ? - 1e12 ORDER BY c.id\",\n            (*paths,"),
    ("a session's own claim blocks it", CORE,
     '            if c["session"] == session or c.get("uncertain"):', '            if c.get("uncertain"):'),
    ("a go without words is accepted", STORE,
     '        if not str(words or "").strip():\n            raise BoardError', "        if False:\n            raise BoardError"),
    ("a used go code works again", STORE,
     '            if row["used"] is not None:', "            if False:"),
    ("a go for one claim clears another session's claim", STORE,
     '"SELECT 1 FROM goes WHERE session=? AND path=? AND claim_id=?", (session, path, claim_id)',
     '"SELECT 1 FROM goes WHERE session=? AND path=?", (session, path)'),
    ("an offline board refuses the edit", HOOK,
     "                emit(OFFLINE)\n", "                emit(OFFLINE, deny=True)\n"),
    ("the hook fails when the board is offline", HOOK, "PYEOF\nexit 0\n", "PYEOF\nexit 3\n"),
    ("an ignored file is checked", CORE,
     "        return [p for p in (self._resolve(p, cfg) for p in paths) if not board_config.ignored(p, cfg)]",
     "        return [self._resolve(p, cfg) for p in paths]"),
    ("an uncertain shell claim refuses", CORE,
     '            if c["session"] == session or c.get("uncertain"):', '            if c["session"] == session:'),
    # (resolve()'s first check, a path written inside a skip folder, is a shortcut: _walk makes the same check on every
    # part before looking at it, so removing the shortcut changes nothing and is not planted. The walk's check is.)
    ("a link into a skip folder is followed inside it", CONFIG,
     "        if _under(here, roots):\n            if strict and", "        if False:\n            if strict and"),
    ("a skip folder's parent inside another is resolved", CONFIG,
     "                real, inside = _walk(parent, out, strict=True, blocked=blocked)\n",
     "                real, inside = os.path.realpath(parent), False\n"),
    ("a config link to nothing skips nothing", CONFIG,
     '        if os.environ.get("CORTEX_CONFIG") or os.path.lexists(path):\n            return None\n',
     "        if False:\n            return None\n"),
    ("a repo holding a skip folder runs git", CORE,
     "        return any(board_config._key(s).startswith(prefix) for s in cfg.skip_paths)", "        return False"),
    ("another session's own change is credited to a command", CORE,
     "        if any(s != session for s in left.get(path, {}).get(mtime, ())):\n            return True",
     "        if False:\n            return True"),
    ("an allowed edit whose end hook is late is taken by a command", CORE,
     "        return at is not None and at <= mtime + self.WINDOW_SLACK", "        return False"),
    # (_git_reaches_skip's check that .git leads inside a skip folder is not planted: the pointer reads after it
    # resolve through the same folder and refuse, so removing it changes nothing. Its other half, a git dir that
    # holds a skip folder, is: nothing after it looks there.)
    ("git runs where the repo's git dir holds a skip folder", CORE,
     "        if self._holds_skip(gitdir, cfg):\n            return True", "        if False:\n            return True"),
    ("git reads a pointer that leads into a skip folder", CORE,
     '            raise ValueError("a pointer inside a skip folder")', "            pass"),
    ("a .git that is itself a skip folder is looked at", CORE,
     "            if board_config._under(marker, cfg.skip_paths):\n                return True",
     "            if False:\n                return True"),
    # (a borrowed store inside a skip folder is not planted: reading its info/alternates is refused there too. A
    # store that holds a skip folder is.)
    ("a borrowed object store holding a skip folder is read", CORE,
     "            if inside or self._holds_skip(objects, cfg) or board_config.skipped(",
     "            if inside or board_config.skipped("),
    ("a borrowed store's packs in a skip folder are read", CORE,
     ' or board_config.skipped(os.path.join(objects, "pack"), cfg):', ":"),
    # (the folder cache keyed by the skip list is not planted: every cached checkout is checked again with _repo_ok
    # before git runs, so a skip folder added since is caught either way)
    ("a failed edit stays about to land", CORE,
     "                self._finish_edit(event, board_config.resolve(given, cfg)[0])\n            return _reply()",
     "                pass\n            return _reply()"),
    ("a stale scan writes over a newer snapshot", CORE,
     "        published = self.store.save_repo_state(top, dirty, head, now, expected=prev)",
     "        published = self.store.save_repo_state(top, dirty, head, now)"),
    ("a go outlives its claims", STORE,
     "            if not active:\n                raise BoardError(", "            if False:\n                raise BoardError("),
    ("a claim number is given out again", STORE,
     "    id INTEGER PRIMARY KEY AUTOINCREMENT, session TEXT,", "    id INTEGER PRIMARY KEY, session TEXT,"),
    ("uncertain evidence weakens a sure claim", STORE, "uncertain=MIN(uncertain, ?)", "uncertain=?"),
    ("a stale scan ends a refreshed claim", STORE, "mtime=?, rev=rev+1, ", "mtime=?, "),
    ("a link's '..' is tidied away before the link is followed", PAYLOAD,
     '    return p if os.path.isabs(p) else os.path.join(cwd or "/", p)',
     '    return os.path.normpath(p if os.path.isabs(p) else os.path.join(cwd or "/", p))'),
    ("a skip folder whose real name can't be found is kept as written", CONFIG,
     '                raise _Unknown(here, "could not be looked at (no permission, or a stale or hung mount)") from None',
     "                pass"),
    ("a part that can't be looked at counts as outside every skip folder", CONFIG,
     "            return os.path.normpath(os.path.join(here, *todo)), True     # can't be looked at: counts as skipped",
     "            done = here\n            continue"),
    ("a link to nothing is taken as a skip folder's real name", CONFIG,
     '                raise _Unknown(here, "not there, past a link on the way") from None', "                pass"),
    ("a missing part with no link on the way is looked past", CONFIG,
     "            if strict:\n                # not there, and no link on the way",
     "            if False:\n                # not there, and no link on the way"),
    ("a listed folder met with a '..' to come is taken as resolved", CONFIG,
     """            if strict and ".." in todo:""", "            if False:"),
    ("a listed folder met only by case is taken as resolved", CONFIG,
     "            if strict and not _under_exactly(here, roots):", "            if False:"),
    ("a skip folder spelled another way is looked inside", CONFIG,
     '    return unicodedata.normalize("NFC", path).casefold()', "    return path"),
    ("a part named like a listed folder not yet found is looked at", CONFIG,
     "        if blocked and _key(part) in blocked:\n            raise _Blocked(here)",
     "        if False:\n            raise _Blocked(here)"),
    # ("//x" written as "/x" is not planted: the real-name passes add "/x" from the walk of its parent anyway)
    ("spaces around a skip entry are kept as part of its name", CONFIG,
     """(".." in p.split("/") or p != p.strip())""", """(".." in p.split("/"))"""),
    ("the root listed is not itself skipped", CONFIG,
     "    return done, _under(done, roots)", "    return done, False"),
    ("a link that changes while read is followed as written", CONFIG,
     "            return os.path.normpath(os.path.join(here, *todo)), True     # changed while read: counts as skipped",
     "            done = here\n            continue"),
    ("a skip folder's real name that can't be found skips nothing", CONFIG,
     '''            why = "where skip folder %s really is can't be told, %s" % (entry, where)''', "            pass"),
    ("links that go round give a skip folder's real name", CONFIG,
     '                raise _Unknown(here, "the links go round, or run through more than %d" % MAX_LINKS)',
     "                pass"),
    ("links that go round count as outside every skip folder", CONFIG,
     "            return os.path.normpath(os.path.join(here, *todo)), True     # a loop: counts as skipped",
     "            return os.path.normpath(os.path.join(here, *todo)), False"),
    ("a link that changed while read gives a skip folder's real name", CONFIG,
     '                raise _Unknown(here, "the link changed while it was read") from None', "                pass"),
    ("a checkout key that now leads elsewhere is swept", CORE,
     "        return not inside and real == top and not", "        return not inside and not"),
    ("a cached checkout is not looked at again before git runs", CORE,
     '        return top if top and self._repo_ok(top, cfg) else ""', "        return top"),
    ("a changed file is looked at through a link into a skip folder", GITLIB,
     "            info = board_config.lstat(path, cfg) if cfg is not None else os.lstat(path)",
     "            info = os.lstat(path)"),
    ("git metadata files linked into a skip folder are opened", CORE,
     "            if board_config.skipped(f, cfg):\n                return True",
     "            if False:\n                return True"),
    ("a quoted borrowed store is taken as safe", CORE,
     "                if line.startswith('\"'):\n                    return True",
     "                if False:\n                    return True"),
    ("a borrowed store's own borrowed stores are not followed", CORE,
     "                pending += [joined, os.path.normpath(joined)]", "                pass"),
    ("a borrowed store is checked only as tidied", CORE,
     "                pending += [joined, os.path.normpath(joined)]", "                pending += [os.path.normpath(joined)]"),
    ("a CR before a borrowed store's line end is dropped", CORE,
     '            for line in self._read_pointer(os.path.join(objects, "info", "alternates"), cfg).split("\\n"):\n',
     '            for line in self._read_pointer(os.path.join(objects, "info", "alternates"), cfg).split("\\n"):\n'
     '                line = line.rstrip("\\r")\n'),
    ("an empty .git folder is taken as the checkout's", CORE,
     '        except (FileNotFoundError, NotADirectoryError):\n            return ""',
     '        except (FileNotFoundError, NotADirectoryError):\n            return "repo"'),
    ("a .git folder with no objects or refs is taken as the checkout's", CORE,
     '                return ""\n        return "repo"', '                return "repo"\n        return "repo"'),
    ("a .git link is not classified by what it leads to", CORE,
     "                        mode = os.lstat(where).st_mode", "                        mode = stat.S_IFDIR"),
    ("a clean scan ends a claim whose path is now skipped", CORE,
     '''                                         and not board_config.skipped(c["path"], cfg)], now)''', "], now)"),
    ("git inherits a variable that points it elsewhere", GITLIB,
     '''    for key in [k for k in env if k.startswith("GIT_") and k not in _KEEP_ENV]:''', "    for key in []:"),
    ("git loses an opt-out that makes it read less", GITLIB,
     '''    for key in [k for k in env if k.startswith("GIT_") and k not in _KEEP_ENV]:''',
     '''    for key in [k for k in env if k.startswith("GIT_")]:'''),
    ("a relative gitdir read through a .git link counts from the pointer's folder", CORE,
     "                        gitdir, inside = board_config.resolve(os.path.join(d, text[8:]), cfg)",
     "                        gitdir, inside = board_config.resolve(os.path.join(os.path.dirname(where), text[8:]), cfg)"),
    ("a broken HEAD is taken as a repo", CORE,
     '''            if not ref.startswith("refs/") and not re.match(r"[0-9a-fA-F]{40}", text):\n                return ""''',
     '''            if False:\n                return ""'''),
    ("a worktree's own folder is judged without its common folder", CORE,
     "        common = path\n        pointer = self._read_pointer(", "        common = path\n        pointer = '' and self._read_pointer("),
    ("the all-sessions view does not say why no folder is looked in", CORE,
     "        if scope == \"all\" and cfg.skip_all:", "        if False:"),
    ("an unreadable config skips nothing", CONFIG,
     '''    skip, why = [], "the cortex config %s could not be read" % (path or config_path()) if unknown else ""''',
     '''    skip, why = [], ""'''),
    ("a malformed skip list skips nothing", CONFIG,
     "            if got is None:\n                why = why or", "            if got is None:\n                pass\n                why = why and"),
    ("a returning quiet session revives its claims", CORE,
     "            self.store.end_quiet_claims(now, cfg.live_minutes, session=event.session)\n", ""),
    ("a window whose end never came counts forever", STORE,
     '"(end>=? OR (end IS NULL AND start>=?)) LIMIT 1",', '"(end>=? OR (end IS NULL AND start>=? - 1e12)) LIMIT 1",'),
    ("a huge payload loses its check", HOOK,
     'for key in ("tool_response", "toolResponse"):\n    event.pop(key, None)\n',
     'for key in ():\n    event.pop(key, None)\n'),
]


def run_tests(copy, d):
    home = os.path.join(d, "home")                   # never the real home or its board
    os.makedirs(os.path.join(home, ".claude"), exist_ok=True)
    env = dict(os.environ, HOME=home, LD_LIBRARY_PATH="", TMPDIR=d, PYTHONDONTWRITEBYTECODE="1",
               PYTHONUSERBASE=USER_BASE, CORTEX_BOARD_DIR=os.path.join(d, "no-board"))
    tests = sorted(glob.glob(os.path.join(copy, "tests", "test_board_*.py")))
    try:
        r = subprocess.run([sys.executable, "-m", "pytest", *tests, "-q", "-x", "-p", "no:qt", "-p",
                            "no:cacheprovider"], env=env, cwd=copy, capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired:
        return None, ""
    failed = (ln for ln in r.stdout.splitlines() if ln.startswith(("FAILED ", "SUBFAILED")))
    return r.returncode, next((ln.split(" ", 1)[1] for ln in failed if " " in ln), "")


def in_copy(path=None, text=None):
    """(exit code, first FAILED line) of the board tests in a fresh copy, with path's content replaced by text."""
    with tempfile.TemporaryDirectory() as d:
        copy = os.path.join(d, "cortex")
        shutil.copytree(ROOT, copy, ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc", ".superpowers",
                                                                   ".claude", "*.log"))
        if path:
            with open(os.path.join(copy, path), "w") as fh:
                fh.write(text)
        return run_tests(copy, d)


def main():
    code, first = in_copy()
    if code != 0:
        print("CONTROL FAILED: the unchanged copy does not pass (exit %s) %s" % (code, first[:110]))
        return 1
    print("control  the unchanged copy passes")
    survived = []
    chosen = [m for m in MUTANTS if not sys.argv[1:] or sys.argv[1] in m[0]]
    for name, path, old, new in chosen:
        original = open(os.path.join(ROOT, path)).read()
        if original.count(old) != 1:
            print("STALE  %s (an anchor is not found exactly once in %s)" % (name, path))
            survived.append(name)
            continue
        mutated = original.replace(old, new)
        if path.endswith(".py"):
            try:
                compile(mutated, path, "exec")
            except SyntaxError as e:
                print("INVALID  %s (the planted bug does not compile: %s)" % (name, e.msg))
                survived.append(name)
                continue
        code, first = in_copy(path, mutated)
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
