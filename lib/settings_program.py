"""Cortex's bridge to a settings program the user names, so models can show and change the settings it manages
(for example which models and accounts a code-review chain uses) through cortex's tools and see them at session start.

Cortex knows nothing about the settings themselves. The program owns them: it checks every value, may try one before
saving it, and keeps its own log. The user names it in ~/.claude/.cortex_config (CORTEX_CONFIG overrides the path):

    {"settings_program": "/absolute/path/to/program", "settings_change_timeout_s": 300}

settings_change_timeout_s (optional, 1 to 3600, default 120) is how long a change may take: a program that tries a
value before it saves it, perhaps more than once, may need longer than the default.

The contract the program must meet (argv only, never a shell string):

    <program> show [--project NAME]       print the settings as they apply (in the folder it runs in, or NAME); exit 0
    <program> set <name> <value> [--project NAME] --by <client> --words <the user's own words>
                                          change one setting, globally or for NAME; exit 0 done, 1 not done,
                                          2 bad argument; what happened on stdout, why not on stderr
    <program> --summary                   one line for the first-prompt block (optional; anything else is ignored)

A change made through cortex always carries the user's own words (required here, before the program runs) and the MCP
client's name as --by (claude-code, opencode, ...; "model" when it gave none), so the program can log who changed what
and why. Nothing here stops a model from calling it without real words from the user: that is a rule the calling
model follows, and the log is what makes each change visible.
"""
import json
import os
import re
import signal
import subprocess

CONFIG_KEY = "settings_program"
SHOW_TIMEOUT_S = 30
CHANGE_TIMEOUT_S = 120                   # a program may try a value before it saves it (the config can raise it)
TIMEOUT_KEY = "settings_change_timeout_s"
SUMMARY_TIMEOUT_S = 5
CLIENT_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,39}")
OUT_MAX = 8000
WORDS_MAX = 2000


def config_path():
    return os.environ.get("CORTEX_CONFIG") or os.path.expanduser("~/.claude/.cortex_config")


def _config():
    """(the cortex config as a dict, None), or (None, "missing" | "unreadable")."""
    try:
        with open(config_path()) as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return None, "missing"
    except (OSError, ValueError):
        return None, "unreadable"
    return (data, None) if isinstance(data, dict) else (None, "unreadable")


def change_timeout():
    """The change deadline: the config's settings_change_timeout_s when it is a whole number of seconds from 1 to
    3600, else CHANGE_TIMEOUT_S."""
    data, _why = _config()
    value = data.get(TIMEOUT_KEY) if data else None
    return value if type(value) is int and 0 < value <= 3600 else CHANGE_TIMEOUT_S


def program():
    """(the program's path, None), or (None, why there is none)."""
    path = config_path()
    missing = "No settings program is configured (%s in %s)." % (CONFIG_KEY, path)
    data, why = _config()
    if why == "missing":
        return None, missing
    if why:
        return None, "The cortex config %s could not be read." % path
    value = data.get(CONFIG_KEY)
    if not value:
        return None, missing
    if not (isinstance(value, str) and os.path.isabs(value) and os.path.isfile(value) and os.access(value, os.X_OK)):
        return None, "The configured settings program %r is not an executable file given by its full path." % (value,)
    return value, None


STOP_GRACE_S = 10                        # after SIGTERM, time for the program to stop what it started


def _run(args, timeout, cwd=None):
    prog, why = program()
    if not prog:
        return None, why
    try:
        proc = subprocess.Popen([prog] + args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                errors="replace",        # output that is not text never stops the answer or the stop
                                stdin=subprocess.DEVNULL, cwd=cwd, start_new_session=True)   # (review round 4)
    except OSError as e:
        return None, "The settings program could not be started (%s)." % (e.strerror or type(e).__name__)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.terminate()                         # SIGTERM first, so it can clean up what it started
        try:
            proc.communicate(timeout=STOP_GRACE_S)
        except subprocess.TimeoutExpired:
            pass
        # Then its whole group, whether it has gone or not: a child it started may still be running (review round 3),
        # or hold the output pipes open; and stop waiting for the pipes (an unbounded wait here would never answer).
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        for pipe in (proc.stdout, proc.stderr):
            try:
                pipe.close()
            except OSError:
                pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        return None, "The settings program did not answer within %gs; nothing is known to have changed." % timeout
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err), None


def _said(r):
    out, err = (r.stdout or "").strip(), (r.stderr or "").strip()
    text = out + ("\n" if out and err else "") + err
    return text if len(text) <= OUT_MAX else text[:OUT_MAX - 1] + "…"


def show(scope="", cwd=None):
    """The program's view of the settings (scope: a project name, "" for its default)."""
    r, why = _run(["show"] + (["--project", scope] if scope else []), SHOW_TIMEOUT_S, cwd)
    if r is None:
        return why
    return _said(r) if r.returncode == 0 else "The settings program refused (exit %d): %s" % (r.returncode, _said(r))


def change(name, value, words, scope="", client="", cwd=None):
    """Change one setting through the program, with the user's words; returns what the program said."""
    if not isinstance(words, str) or not words.strip():
        return "Not changed: a change made through cortex must carry the user's own words (words=...)."
    if not name or not value:
        return "Not changed: name and value are both needed."
    client = (client or "").strip().lower()
    if not CLIENT_RE.fullmatch(client):
        client = "model"
    args = ["set", name, value] + (["--project", scope] if scope else []) + ["--by", client,
                                                                             "--words", words[:WORDS_MAX]]
    r, why = _run(args, change_timeout(), cwd)
    if r is None:
        return why
    if r.returncode == 0:
        return _said(r)
    return "Not changed (exit %d): %s" % (r.returncode, _said(r))


def first_prompt_line(cwd=None):
    """The [cortex] Settings line for a session's first prompt, or None (no program, or nothing said)."""
    text = summary(cwd)
    if not text:
        return None
    return ("[cortex] Settings: " + text
            + " (settings_show for detail; settings_change only on the user's own words)")


def summary(cwd=None):
    """The program's one-line summary for the first-prompt block, or None (no program, an error, nothing said)."""
    prog, _why = program()
    if not prog:
        return None
    try:
        r = subprocess.run([prog, "--summary"], capture_output=True, text=True, timeout=SUMMARY_TIMEOUT_S,
                           errors="replace",   # a stray byte never costs the first prompt its line (review round 5)
                           stdin=subprocess.DEVNULL, cwd=cwd)
    except (subprocess.TimeoutExpired, OSError):
        return None
    lines = (r.stdout or "").strip().splitlines()
    return lines[0][:300] if r.returncode == 0 and lines else None
