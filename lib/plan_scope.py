"""Which project a folder belongs to.

Shared by cortex_pretool_enrich.sh (naming a new plan), plans.sh (finding a folder's plans), recall.sh (the first
prompt's project) and the session-end extractors compact_save.sh and learn.sh (naming a memory's project), so they
all agree.

- Inside a git repo: the repo's name. A linked worktree belongs to its main checkout; a submodule, or a checkout
  whose git folder lives elsewhere, keeps its own top level.
- Outside a repo: the nearest usable folder name, never the home folder, a folder named after the login, anything
  at or above home, or a generic name. plans.sh matches a plan's project against the cwd's folders without regard
  to case, so every check here ignores case too.
- A repo git refuses to read (owned by someone else), a broken worktree, or no answer in time: no name at all
  (the plan stays global), never a guessed subfolder.
"""
import os
import subprocess

SKIP = {"home", "users", "projects", "src", "work", "dev", "repos", "code", ".claude", ""}

# The two messages git gives when a folder simply is not inside a repo. Anything else (a refused repo, a broken
# worktree whose metadata moved) means "a repo git can't read", not "no repo".
NOT_A_REPO = ("fatal: not a git repository (or any of the parent directories)",
              "fatal: not a git repository (or any parent up to mount point ")


class GitUnclear(RuntimeError):
    """Git could not say which repo this is."""


def _rev_parse(cwd, *args):
    """git's answer with only its final newline removed (a path may itself hold a line separator), or None when cwd
    is in no repo."""
    # Discovery starts from cwd: a repo named by inherited git variables (a session started from a git hook) is not it
    env = dict(os.environ, LC_ALL="C")
    for key in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_IMPLICIT_WORK_TREE"):
        env.pop(key, None)
    r = subprocess.run(["git", "-C", cwd, "rev-parse", *args], capture_output=True, timeout=2, env=env)
    if r.returncode != 0:
        stderr = os.fsdecode(r.stderr)
        if stderr.startswith(NOT_A_REPO):
            return None
        raise GitUnclear(stderr.strip()[:200])
    out = r.stdout[:-1] if r.stdout.endswith(b"\n") else r.stdout
    return os.fsdecode(out)


def repo_top(cwd):
    """The top folder of the repo a plan made in cwd belongs to, or "" when cwd is in no repo.

    Raises GitUnclear (or subprocess.TimeoutExpired) when git can't say, and FileNotFoundError when there is no
    git at all. Uses only options git has had since 2.13, so an older git gives the same answer."""
    options = ("--show-toplevel", "--absolute-git-dir", "--git-common-dir")
    out = _rev_parse(cwd, *options)
    if out is None:
        return ""
    fields = out.split("\n")
    if len(fields) != 3:                        # a path with a newline in it: ask for each one on its own
        fields = [_rev_parse(cwd, option) for option in options]
    if not all(fields):
        raise GitUnclear("unexpected rev-parse output")
    top, git_dir, common = (str(f) for f in fields)
    common = os.path.realpath(os.path.join(cwd, common))
    if common == os.path.realpath(git_dir):
        return top                              # a main checkout, a submodule, or a separate git folder
    # A linked worktree: its main checkout is the folder holding the shared .git folder
    if os.path.basename(common) == ".git":
        main = os.path.dirname(common)
        found = _rev_parse(main, "--show-toplevel")
        if found and os.path.realpath(found) == main:
            return found
    raise GitUnclear("the main checkout of this worktree could not be found")


def homes_and_logins():
    home = os.path.abspath(os.path.expanduser("~"))
    homes = {home, os.path.realpath(home)}
    logins = {os.path.basename(h).lower() for h in homes} - {""}
    try:
        import pwd                              # Unix only: on Windows the home folders' names are all there is
        logins.add(pwd.getpwuid(os.getuid()).pw_name.lower())
    except (ImportError, KeyError):
        pass
    return homes, logins


def usable(name, logins):
    """A name plans can be stored and found under: plan storage trims names and reads "global" (any case) as
    everywhere; folder_names() splits on "\\" on Windows, and every match ignores case."""
    low = name.lower()
    return (len(name) > 2 and name == name.strip() and "\\" not in name and not name.startswith(".")
            and low != "global" and low not in SKIP and low not in logins)


def _at_or_above(path, homes):
    return any(os.path.commonpath([p, h]) == p for p in {path, os.path.realpath(path)} for h in homes)


def folder_name(cwd, homes, logins):
    """Outside a repo: the nearest usable folder name, walking up from cwd and stopping at home (or anything at or
    above it) and at a folder named after the login. The name comes from the path as given, since plans.sh matches
    the cwd as given."""
    path = os.path.abspath(cwd)
    while True:
        parent, name = os.path.split(path)
        if not name or name.lower() in logins or _at_or_above(path, homes):
            return ""
        if usable(name, logins):
            return name
        path = parent


def plan_project(cwd):
    """The project name for a plan made in cwd, or "" to leave it global."""
    if not cwd:
        return ""
    homes, logins = homes_and_logins()
    try:
        top = repo_top(cwd)
    except FileNotFoundError:
        top = ""                                # no git installed: the folder walk is the only guess
    except Exception:
        return ""                               # a repo git won't read, or no answer in time: don't guess
    if top:
        name = os.path.basename(top)
        if top in homes or os.path.realpath(top) in homes or not usable(name, logins):
            return ""
        return name
    return folder_name(cwd, homes, logins)


def repo_name(cwd):
    """For readers (plans.sh, recall.sh): the name of the repo cwd belongs to, the main checkout for a linked
    worktree, or "" when it can't be told. Never raises."""
    try:
        top = repo_top(cwd) if cwd else ""
    except Exception:
        return ""
    return os.path.basename(top) if top else ""


def folder_names(cwd):
    """Each whole folder of cwd, lower-cased: how recall.sh (first prompt) and plans.sh tell whether a project is this
    folder's. A backslash separates folders only on Windows; on a POSIX system it is part of a folder's name."""
    path = cwd.replace("\\", "/") if os.name == "nt" else cwd
    return {p.lower() for p in path.split("/") if p}


def session_project(cwd):
    """For the session-end extractors (compact_save.sh, learn.sh): the repo's name under the same refusals as
    plan_project() (never the home folder's repo, a login, a dot-folder such as .claude, "global" or a generic name),
    else the folder's own name. Never raises."""
    folder = os.path.basename(cwd.rstrip(os.sep)) if cwd else ""
    try:
        top = repo_top(cwd) if cwd else ""
    except Exception:
        return folder
    if not top:
        return folder
    homes, logins = homes_and_logins()
    name = os.path.basename(top)
    if top in homes or os.path.realpath(top) in homes or not usable(name, logins):
        return folder
    return name
