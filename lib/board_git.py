"""The board's git calls. Standard library only.

Every call: --no-optional-locks (never takes index.lock, so it can't make a session's commit fail), LC_ALL=C,
inherited GIT_DIR / GIT_COMMON_DIR / GIT_WORK_TREE / GIT_IMPLICIT_WORK_TREE dropped (discovery starts from the folder
given), and a 2 s time limit. Callers check board_config.skipped() first: the board never runs git in a skipped
folder.
"""
import os
import re
import shlex
import subprocess

TIMEOUT = 2.0
NOT_A_REPO = ("fatal: not a git repository (or any of the parent directories)",
              "fatal: not a git repository (or any parent up to mount point ")


class GitUnavailable(Exception):
    """Git could not answer: a timeout, a repo it refuses to read, or no git at all."""


def _git(where, *args):
    env = dict(os.environ, LC_ALL="C")
    for key in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_IMPLICIT_WORK_TREE"):
        env.pop(key, None)
    try:
        r = subprocess.run(["git", "--no-optional-locks", "-C", where, *args], capture_output=True,
                           timeout=TIMEOUT, env=env)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise GitUnavailable(str(e)) from None
    return r


def _existing_dir(path):
    d = path if os.path.isdir(path) else os.path.dirname(path)
    while d and not os.path.isdir(d):
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return d or "/"


def checkout_top(path):
    """The top of the checkout holding path (a worktree's own top), or "" outside any repo."""
    r = _git(_existing_dir(os.path.abspath(path)), "rev-parse", "--show-toplevel")
    if r.returncode != 0:
        if os.fsdecode(r.stderr).startswith(NOT_A_REPO):
            return ""
        raise GitUnavailable(os.fsdecode(r.stderr).strip()[:200])
    out = r.stdout[:-1] if r.stdout.endswith(b"\n") else r.stdout
    return os.fsdecode(out)


def dirty(top):
    """Every changed, new or deleted file of the checkout: absolute path -> mtime (-1.0 when deleted)."""
    r = _git(top, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if r.returncode != 0:
        raise GitUnavailable(os.fsdecode(r.stderr).strip()[:200])
    out, fields, i = {}, r.stdout.split(b"\0"), 0
    while i < len(fields):
        entry = fields[i]
        i += 1
        if len(entry) < 4:
            continue
        status, rel = entry[:2], os.fsdecode(entry[3:])
        if status[:1] in (b"R", b"C"):            # a rename or copy: the next field is the old name
            old = os.fsdecode(fields[i]) if i < len(fields) else ""
            i += 1
            if old:
                out[os.path.join(top, old)] = -1.0
        path = os.path.join(top, rel)
        try:
            out[path] = os.lstat(path).st_mtime
        except OSError:
            out[path] = -1.0
    return out


def head(top):
    r = _git(top, "rev-parse", "--verify", "-q", "HEAD")
    return os.fsdecode(r.stdout).strip() if r.returncode == 0 else ""


def new_commits(top, old, new, since=None, until=None):
    """(hash, subject) of the commits from old (exclusive) to new, oldest first; with since and until, only those
    committed between them (a commit made outside a command's window is not that command's). With no old (a repo
    that had no commit yet), every commit up to new, at most 1000. [] without new."""
    if not new or old == new:
        return []
    span = [f"{old}..{new}"] if old else ["--max-count=1000", new]
    r = _git(top, "log", "--reverse", "--format=%H%x00%ct%x00%s", *span)
    if r.returncode != 0:
        return []
    commits = []
    for line in os.fsdecode(r.stdout).splitlines():
        h, _, rest = line.partition("\0")
        ct, _, subject = rest.partition("\0")
        if not h:
            continue
        if since is not None or until is not None:
            if not ct.isdigit():
                continue
            if (since is not None and int(ct) < since) or (until is not None and int(ct) > until):
                continue
        commits.append((h, subject))
    return commits


_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]*")
# flags that don't change which branch is sent where (force flags change only whether the remote accepts it)
_QUIET_FLAGS = {"-u", "--set-upstream", "-q", "--quiet", "-v", "--verbose", "--no-verify", "-f", "--force",
                "--force-with-lease", "--force-if-includes"}


def _pushed_branch(command):
    """(remote, source ref, remote branch) for "git push [flags] REMOTE SRC[:DST]", or None for anything else."""
    try:
        words = shlex.split(command)
    except ValueError:
        return None
    if words[:2] != ["git", "push"]:
        return None
    args = [w for w in words[2:] if w not in _QUIET_FLAGS and not w.startswith("--force-with-lease=")]
    if len(args) != 2:
        return None
    remote, spec = args
    source, _, target = spec.removeprefix("+").partition(":")
    source, target = source.removeprefix("refs/heads/"), (target or source).removeprefix("refs/heads/")
    if not all(_NAME.fullmatch(x) for x in (remote, source, target)) or source == "HEAD" or target == "HEAD":
        return None
    return remote, f"refs/heads/{source}", target


def push_hashes(top, command):
    """The commits a push would send. "git push REMOTE BRANCH[:DST]": BRANCH's commits that REMOTE's copy of DST
    lacks (or, a new DST, that no branch of REMOTE has). Otherwise the push of HEAD: for a plain "git push", what
    the branch's push destination lacks (@{push}); else upstream..HEAD; with neither (a first push), HEAD's commits
    that no remote-tracking branch has. At most 1000."""
    named = _pushed_branch(command)
    if named:
        remote, source, target = named
        r = _git(top, "rev-list", "--max-count=1000", f"refs/remotes/{remote}/{target}..{source}", "--")
        if r.returncode != 0:
            r = _git(top, "rev-list", "--max-count=1000", source, "--not", f"--remotes={remote}", "--")
        return [h for h in os.fsdecode(r.stdout).split() if h] if r.returncode == 0 else []
    r = None
    if command.split() == ["git", "push"]:
        # a plain push goes where the branch pushes, which may not be where it pulls from (a fork, a mirror)
        r = _git(top, "rev-list", "--max-count=1000", "@{push}..HEAD")
    if r is None or r.returncode != 0:
        r = _git(top, "rev-list", "--max-count=1000", "@{u}..HEAD")
    if r.returncode != 0:
        r = _git(top, "rev-list", "--max-count=1000", "HEAD", "--not", "--remotes")
        if r.returncode != 0:
            return []
    return [h for h in os.fsdecode(r.stdout).split() if h]


def ignored_by_git(top, path):
    """True when git ignores path in this checkout: it never shows in status, so no commit can end its claim."""
    return _git(top, "check-ignore", "-q", "--", path).returncode == 0
