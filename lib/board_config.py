"""The board's settings, read from the cortex config (~/.claude/.cortex_config; CORTEX_CONFIG overrides).

Standard library only: the board service and its hooks never load the memory store's libraries.

Keys (a bad value means its default, except the skip lists, which fail closed):
  board_enabled       true
  board_mode          "warn" (a trial: overlaps are shown, nothing is refused) or "stop"
  board_live_minutes  30   a session counts as live while it was active within this many minutes
  board_skip_paths    []   absolute folders the board never runs git in, never stats and never sweeps; every folder
                           in hygiene_skip_paths (the memory hygiene's list) counts too, so one list serves both
  board_ignore_paths  []   more files and folders never claimed, added to DEFAULT_IGNORE

When the config can't be read (a FIFO is never waited on), a skip list is malformed (an entry with "..", or spaces
around it), or a skip folder's real place can't be told, the folders never to look in are unknown, so the board looks
in none: every path counts as skipped (edit claims, which need no look, still work), and board_show says why
(BoardConfig.skip_why). A real place can't be told, as the memory hygiene judges it, when a part on the way can't be
looked at; a link on the way goes round, leads to nothing or changes while read; a listed folder is met with a ".."
still to come, or only by case with no entry giving its exact real name; or no entry's real name can be found without
looking at a folder named like a listed one whose real name is not known yet (its own name included, as in
/srv/backup/backup). An event's path whose way can't be looked at, or whose links go round or change while read,
counts as skipped on its own (a link to nothing there is kept as written: nothing is there to look at).
Skip folders are compared with case and the two ways of writing an accented letter folded together, as the memory
hygiene compares them: a disk that ignores them is never reached by another spelling (skipping more, never less).
"""
import json
import os
import stat
import unicodedata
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
    skip_why: str = ""             # why, when skip_all (said by board_show)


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
        if not expand and (".." in p.split("/") or p != p.strip()):
            # a skip folder: "link/.." is not the folder the spelling suggests, and spaces around it are a typo for
            # another folder (the hygiene refuses both), so the folder meant can't be told
            return None
        p = os.path.normpath(p)
        out.append(p if expand else "/" + p.lstrip("/"))    # "//x" is "/x" (normpath keeps a leading pair)
    return out


def _with_real_parent(paths):
    """Each folder as written, and with only its parent resolved (never the folder itself, which may be a mount
    that hangs, nor a parent inside another skip folder): a cwd reached through a symlinked parent still matches."""
    # Found in passes, as the memory hygiene finds them: no part named like a listed folder whose real name is not known
    # yet is looked at meanwhile (it may be that very folder, reached by its real name); each real name found goes in
    # as a folder, and a pass that finds none raises _Unknown (each entry waits for another's), as does a part on the
    # way whose real place can't be told (strict _walk). load then looks in no folder: a folder known only as written
    # could be looked inside by its real name.
    out, pending = list(dict.fromkeys(paths)), list(dict.fromkeys(paths))
    while pending:
        blocked = {_key(os.path.basename(q)) for q in pending}
        left = []
        for p in pending:
            parent, name = os.path.split(p)
            if not name:                          # "/" itself
                continue
            try:
                real, inside = _walk(parent, out, strict=True, blocked=blocked)
            except _Blocked:
                left.append(p)
                continue
            except _Unknown as e:
                at, what = (list(e.args) + ["", ""])[:2]
                raise _Unknown(p, "at %s: %s" % (at, what)) from None
            if not inside:
                out.append(os.path.join(real, name))
        if len(left) == len(pending):
            raise _Unknown(left[0], "its real name can't be found without looking at a folder named like a listed "
                                    "one whose real name is not known yet (its own name included)")
        pending = left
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
    skip, why = [], "the cortex config %s could not be read" % (path or config_path()) if unknown else ""
    for key in SKIP_KEYS:
        if key in raw:
            got = _paths(raw.get(key), expand=False)
            if got is None:
                why = why or "%s is not a list of absolute folders (written plainly: no '..', no spaces around)" % key
            else:
                skip += got
    skip_paths = ()                                              # unknown folders: resolve nothing at all
    if not why:
        try:
            skip_paths = _with_real_parent(skip)
        except _Unknown as e:                                    # a skip folder's real name can't be found
            entry, where = (list(e.args) + ["", ""])[:2]
            why = "where skip folder %s really is can't be told, %s" % (entry, where)
    skip_all = bool(why)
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
        skip_why=why,
    )


def _key(path):
    """A path as compared with the skip folders: case and the two ways of writing an accented letter folded together
    (as the memory hygiene's _key), so a disk that ignores them never lets another spelling in."""
    return unicodedata.normalize("NFC", path).casefold()


def _under(path, roots):
    p = _key(path)
    return any(p == k or p.startswith(k.rstrip("/") + "/") for k in map(_key, roots))


def _under_exactly(path, roots):
    return any(path == r or path.startswith(r.rstrip("/") + "/") for r in roots)


class _Blocked(Exception):
    """A part named like a listed folder whose real name is not known yet: it may be that folder."""


class _Unknown(Exception):
    """Where a path really leads can't be told: a part on the way can't be looked at (an error other than "not
    there": a hung, stale or refusing mount), its links go round or change while read, a part is not there once a
    link was followed, or a listed folder is met with a ".." still to come."""


MAX_LINKS = 40


def _walk(path, roots, strict=False, blocked=()):
    """An absolute path with its links resolved one part at a time (os.lstat, os.readlink), each resolved part checked
    against the skip folders before it is looked at: (the path, False), or once a part is inside one, (that part
    joined with the rest as written, True). os.path.realpath would look at every part, a mount's included.
    Where it leads can't be told (a part that can't be looked at, or links that go round): with strict, _Unknown;
    otherwise the path counts as inside a skip folder (never looked at further, no git there).
    Strict (finding a skip folder's real name) also refuses to guess, as the memory hygiene does: a listed folder met
    with a ".." still to come, a part not there once a link has been followed, or a link that changed between its two
    looks is _Unknown; a listed folder met only by folding case is _Blocked (it may be another folder: the entry waits
    a pass for an exact real name, and stops the board only if none comes)."""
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
            if strict and ".." in todo:
                raise _Unknown(here, "a listed folder is met with '..' still to come")
            if strict and not _under_exactly(here, roots):
                raise _Blocked(here)              # met only by case: it may be another folder
            return os.path.normpath(os.path.join(here, *todo)), True
        if blocked and _key(part) in blocked:
            raise _Blocked(here)                  # may be a listed folder whose real name is not known yet
        try:
            mode = os.lstat(here).st_mode
        except (FileNotFoundError, NotADirectoryError):
            if strict and links:
                raise _Unknown(here, "not there, past a link on the way") from None
            if strict:
                # not there, and no link on the way: the entry is where it is written (the hygiene's "gone"); no
                # part past it is looked at, blocked or matched
                return os.path.normpath(os.path.join(here, *todo)), False
            done = here                           # not there (yet): kept as written, as realpath does
            continue
        except (OSError, ValueError):
            if strict:
                raise _Unknown(here, "could not be looked at (no permission, or a stale or hung mount)") from None
            return os.path.normpath(os.path.join(here, *todo)), True     # can't be looked at: counts as skipped
        if not stat.S_ISLNK(mode):
            done = here
            continue
        try:
            target = os.readlink(here)
        except (OSError, ValueError):             # the link changed between the two looks
            if strict:
                raise _Unknown(here, "the link changed while it was read") from None
            return os.path.normpath(os.path.join(here, *todo)), True     # changed while read: counts as skipped
        links += 1
        if links > MAX_LINKS:                     # links that go round: where it leads can't be told
            if strict:
                raise _Unknown(here, "the links go round, or run through more than %d" % MAX_LINKS)
            return os.path.normpath(os.path.join(here, *todo)), True     # a loop: counts as skipped
        todo = target.split("/") + todo
        if target.startswith("/"):
            done = "/"
    return done, _under(done, roots)              # "/" itself, when it is listed


def resolve(path, cfg):
    """(the path resolved as far as it may be, is it inside a skip folder?): never a look inside one. Every spelling
    of a file inside one (a link into it included) gives the same path. A ".." is applied where the system applies
    it, after the link before it is followed, so the path is not tidied first."""
    if not os.path.isabs(path):
        path = os.path.join(os.getcwd(), path)
    if cfg.skip_all:
        return os.path.normpath(path), True
    return _walk(path, cfg.skip_paths)          # checks each part against the skip folders before looking at it


def lstat(path, cfg):
    """os.lstat(path), its folder resolved first as resolve() does: None when the folder (or path itself) is in a
    skip folder, so a link anywhere on the way never leads a look into one. Resolved for each call (a folder can turn
    into a link between two files' looks)."""
    folder, name = os.path.split(path)
    real, inside = resolve(folder or "/", cfg)
    target = os.path.join(real, name)
    if inside or _under(target, cfg.skip_paths):
        return None
    return os.lstat(target)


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
