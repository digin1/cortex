"""The board's settings, read from the cortex config (~/.claude/.cortex_config; CORTEX_CONFIG overrides).

Standard library only: the board service and its hooks never load the memory store's libraries.

Keys (a bad value means its default, except the skip lists, which fail closed):
  board_enabled       true
  board_mode          "warn" (a trial: overlaps are shown, nothing is refused) or "stop"
  board_live_minutes  30   a session counts as live while it was active within this many minutes
  board_skip_paths    []   absolute folders the board never runs git in, never stats and never sweeps; every folder
                           in hygiene_skip_paths (the memory hygiene's list) counts too, so one list serves both
  board_ignore_paths  []   more files and folders never claimed, added to DEFAULT_IGNORE

When the config can't be read (a FIFO is never waited on), or a skip list is malformed, the folders never to look in
are unknown, so the board looks in none: every path counts as skipped (edit claims, which need no look, still work).
"""
import json
import os
import stat
from dataclasses import dataclass

# Files many sessions write as routine (memory files, todo lists, plan notes, the board's own folder, other agents'
# state): never claimed. A trailing "/" means a folder; otherwise it is a prefix of a file name.
DEFAULT_IGNORE = ("~/.claude/projects/", "~/.claude/todos/", "~/.claude/cortex-plan-notes/", "~/.claude/cortex-board/",
                  "~/.claude/.cortex_", "~/.grok/", "~/.local/share/opencode/")
SKIP_KEYS = ("board_skip_paths", "hygiene_skip_paths")


@dataclass(frozen=True)
class BoardConfig:
    enabled: bool = True
    mode: str = "warn"
    live_minutes: int = 30
    skip_paths: tuple = ()
    ignore_paths: tuple = ()
    skip_all: bool = False         # the folders never to look in are unknown: look in none


def config_path():
    return os.environ.get("CORTEX_CONFIG") or os.path.expanduser("~/.claude/.cortex_config")


def board_dir():
    return os.environ.get("CORTEX_BOARD_DIR") or os.path.expanduser("~/.claude/cortex-board")


def _read(path):
    """The config's JSON object; {} when there is none at all; None when it can't be read, as the memory hygiene
    reads it: a config named on purpose (CORTEX_CONFIG) that is not there, a link to nothing, or anything but a plain
    file (a FIFO is never waited on)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        if os.environ.get("CORTEX_CONFIG") or os.path.lexists(path):
            return None
        return {}
    except (OSError, ValueError):
        return None
    try:
        with os.fdopen(fd, encoding="utf-8") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                return None
            data = json.load(fh)
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _paths(value, expand):
    """A list of absolute paths (after ~ for ignore entries), or None when the value is not one."""
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() and "\0" not in v for v in value):
        return None
    out = []
    for v in value:
        p = os.path.expanduser(v) if expand else v
        if not os.path.isabs(p):
            return None
        if not expand and ".." in p.split("/"):
            return None          # a skip folder: "link/.." is not the folder the spelling suggests, so it can't be told
        out.append(os.path.normpath(p))
    return out


def _with_real_parent(paths):
    """Each folder as written, and with only its parent resolved (never the folder itself, which may be a mount
    that hangs, nor a parent inside another skip folder): a cwd reached through a symlinked parent still matches."""
    # Shortest first, each walked against the real spellings found so far: a folder named through a link (its real
    # spelling found first) then stops the walk of a longer entry written by its real path inside it. Not covered: a
    # link entry longer than a real-path entry inside its target; write such pairs both through the link, or both by
    # the real path.
    out = list(paths)
    for p in sorted(paths, key=lambda q: q.count("/")):
        parent = os.path.dirname(p)
        if parent and parent != p:
            real, inside = _walk(parent, out)
            if not inside:
                out.append(os.path.join(real, os.path.basename(p)))
    return tuple(dict.fromkeys(out))


def enabled(path=None):
    """board_enabled alone, read with no path resolved: all the hooks and the status line need, on every call."""
    value = (_read(path or config_path()) or {}).get("board_enabled")
    return value if isinstance(value, bool) else True


def load(path=None):
    raw = _read(path or config_path())
    unknown = raw is None
    raw = raw or {}
    enabled = raw.get("board_enabled")
    mode = raw.get("board_mode")
    live = raw.get("board_live_minutes")
    skip, bad_skip = [], False
    for key in SKIP_KEYS:
        if key in raw:
            got = _paths(raw.get(key), expand=False)
            if got is None:
                bad_skip = True
            else:
                skip += got
    skip_all = unknown or bad_skip
    skip_paths = () if skip_all else _with_real_parent(skip)     # unknown folders: resolve nothing at all
    extra = _paths(raw.get("board_ignore_paths"), expand=True)
    ignore = [os.path.expanduser(p) for p in DEFAULT_IGNORE] + list(extra or ())
    if not skip_all:
        for e in list(ignore):
            real, inside = _walk(os.path.normpath(e), skip_paths)
            if not inside:
                ignore.append(real + ("/" if e.endswith("/") else ""))
    return BoardConfig(
        enabled=enabled if isinstance(enabled, bool) else True,
        mode=mode if mode in ("warn", "stop") else "warn",
        live_minutes=live if isinstance(live, int) and not isinstance(live, bool) and 1 <= live <= 1440 else 30,
        skip_paths=skip_paths,
        ignore_paths=tuple(dict.fromkeys(ignore)),
        skip_all=skip_all,
    )


def _under(path, roots):
    return any(path == r or path.startswith(r.rstrip("/") + "/") for r in roots)


MAX_LINKS = 40


def _walk(path, roots):
    """An absolute path with its links resolved one part at a time (os.lstat, os.readlink), each resolved part checked
    against the skip folders before it is looked at: (the path, False), or once a part is inside one, (that part
    joined with the rest as written, True). os.path.realpath would look at every part, a mount's included."""
    done, todo, links = "/", path.split("/")[1:], 0
    while todo:
        part = todo.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            done = os.path.dirname(done)          # done holds no links, so this is the real parent
            continue
        here = os.path.join(done, part)
        if _under(here, roots):
            return os.path.normpath(os.path.join(here, *todo)), True
        try:
            target = os.readlink(here) if stat.S_ISLNK(os.lstat(here).st_mode) else None
        except (OSError, ValueError):
            target = None                         # not there (yet): kept as written, as realpath does
        if target is None:
            done = here
            continue
        links += 1
        if links > MAX_LINKS:                     # a loop: give up resolving, as realpath does
            return os.path.normpath(os.path.join(here, *todo)), False
        todo = target.split("/") + todo
        if target.startswith("/"):
            done = "/"
    return done, False


def resolve(path, cfg):
    """(the path resolved as far as it may be, is it inside a skip folder?): never a look inside one. Every spelling
    of a file inside one (a link into it included) gives the same path. A ".." is applied where the system applies
    it, after the link before it is followed, so the path is not tidied first."""
    if not os.path.isabs(path):
        path = os.path.join(os.getcwd(), path)
    if cfg.skip_all:
        return os.path.normpath(path), True
    return _walk(path, cfg.skip_paths)          # checks each part against the skip folders before looking at it


def _spellings(path, cfg):
    """The path as written and as resolved (up to any skip folder, never inside one)."""
    return {os.path.abspath(path), resolve(path, cfg)[0]}


def ignored(path, cfg):
    """Never claimed: under an ignore folder ("…/") or starting with an ignore prefix."""
    for p in _spellings(path, cfg):
        for e in cfg.ignore_paths:
            if p.startswith(e) or (e.endswith("/") and p == e.rstrip("/")):
                return True
    return False


def skipped(path, cfg):
    """Inside a folder the board never checks (whole folder names only, reached as written or through links), or
    every path when those folders are unknown. Nothing inside one is ever looked at."""
    return resolve(path, cfg)[1]
