"""The board's store: one SQLite file the board service owns (mode 600). Standard library only.

Sessions are keyed "<agent>:<session id>". A session is live while it was seen within the live window and has not
ended. Claims are files a session changed; they end when the file is committed, reverted or the session goes quiet.
Codes tie a refusal ("go") or a note nudge ("note") to one session, so a cortex tool call, which can't tell which
session made it, acts for exactly the session the code was given to.
"""
import json
import os
import secrets
import sqlite3
import threading

WEEK = 7 * 86400
MONTH = 30 * 86400
NOTE_MAX = 120
OPEN_MAX = 15 * 60       # a command window whose end never came (an interrupt, a lost hook) stops counting after this
ANY = object()            # save_repo_state: replace whatever is there

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session TEXT PRIMARY KEY, agent TEXT, cwd TEXT, pid INTEGER, first_seen REAL, last_seen REAL, ended REAL,
    note TEXT DEFAULT '', prompts INTEGER DEFAULT 0, last_prompt REAL, nudged INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS claims (
    id INTEGER PRIMARY KEY AUTOINCREMENT, session TEXT, path TEXT, given TEXT, repo TEXT, how TEXT, first REAL,
    last REAL, uncertain INTEGER DEFAULT 0, ended REAL, mtime REAL, rev INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS claims_path ON claims(path);
CREATE TABLE IF NOT EXISTS codes (
    code TEXT PRIMARY KEY, session TEXT, kind TEXT, paths TEXT, claim_ids TEXT, issued REAL, used REAL, words TEXT);
CREATE TABLE IF NOT EXISTS goes (id INTEGER PRIMARY KEY, session TEXT, path TEXT, claim_id INTEGER, words TEXT, at REAL);
CREATE TABLE IF NOT EXISTS repos (top TEXT PRIMARY KEY, dirty TEXT, head TEXT, taken REAL);
CREATE TABLE IF NOT EXISTS commands (id INTEGER PRIMARY KEY, session TEXT, repo TEXT, start REAL, end REAL,
    call TEXT DEFAULT '', baseline TEXT, base_head TEXT, stale INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS commits (hash TEXT, repo TEXT, session TEXT, at REAL, subject TEXT,
    PRIMARY KEY (hash, repo));
CREATE TABLE IF NOT EXISTS overlaps (id INTEGER PRIMARY KEY, session TEXT, other TEXT, path TEXT, mode TEXT, at REAL,
    claim_id INTEGER);
CREATE TABLE IF NOT EXISTS outside (id INTEGER PRIMARY KEY, repo TEXT, path TEXT, at REAL);
"""


class BoardError(Exception):
    """A request the store refuses (an unknown or used code, no words)."""


class Store:
    def __init__(self, path):
        if not os.path.exists(path):
            os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))   # SQLite gives its side files the same mode
        os.chmod(path, 0o600)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=5)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript(SCHEMA)

    def _q(self, sql, args=()):
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, args).fetchall()]

    def _x(self, sql, args=()):
        with self._lock:
            return self._db.execute(sql, args).lastrowid

    # ── sessions ──
    def touch(self, session, agent, cwd, now, pid=None):
        with self._lock:
            self._db.execute(
                "INSERT INTO sessions (session, agent, cwd, pid, first_seen, last_seen) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(session) DO UPDATE SET last_seen=excluded.last_seen, cwd=excluded.cwd, ended=NULL, "
                "pid=COALESCE(excluded.pid, sessions.pid)", (session, agent, cwd, pid, now, now))

    def end_session(self, session, now):
        self._x("UPDATE sessions SET ended=? WHERE session=?", (now, session))

    def session(self, session):
        rows = self._q("SELECT * FROM sessions WHERE session=?", (session,))
        return rows[0] if rows else None

    def live(self, now, live_minutes):
        return self._q("SELECT * FROM sessions WHERE ended IS NULL AND last_seen >= ? ORDER BY last_seen DESC",
                       (now - live_minutes * 60,))

    def record_prompt(self, session, now):
        """(first prompt?, the previous prompt's time or None)"""
        row = self.session(session) or {}
        self._x("UPDATE sessions SET prompts=prompts+1, last_prompt=? WHERE session=?", (now, session))
        return (not row.get("prompts"), row.get("last_prompt"))

    def mark_nudged(self, session):
        self._x("UPDATE sessions SET nudged=1 WHERE session=?", (session,))

    def set_note(self, session, text):
        note = " ".join(str(text).split())[:NOTE_MAX]
        self._x("UPDATE sessions SET note=? WHERE session=?", (note, session))
        return note

    # ── claims ──
    def add_claim(self, session, path, repo, how, now, uncertain=False, given=None, mtime=None):
        """One open claim per (session, path): a later change updates it, its repo too (a folder that became a repo,
        a lookup that failed before; an empty answer never replaces a known repo). mtime is the file's time as this
        change left it: a file still at that time is as this session left it."""
        with self._lock:
            row = self._db.execute("SELECT id FROM claims WHERE session=? AND path=? AND ended IS NULL",
                                   (session, path)).fetchone()
            if row:
                # uncertain evidence never weakens a sure claim (MIN); a sure change makes an uncertain one sure
                self._db.execute("UPDATE claims SET last=?, how=?, uncertain=MIN(uncertain, ?), mtime=?, rev=rev+1, "
                                 "repo=CASE WHEN ?<>'' THEN ? ELSE repo END WHERE id=?",
                                 (now, how, int(uncertain), mtime, repo, repo, row["id"]))
                return row["id"]
            return self._db.execute(
                "INSERT INTO claims (session, path, given, repo, how, first, last, uncertain, mtime) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (session, path, given or path, repo, how, now, now, int(uncertain), mtime)).lastrowid

    def claims_on(self, paths, now, live_minutes):
        """Open claims on these paths held by live sessions."""
        if not paths:
            return []
        marks = ",".join("?" * len(paths))
        return self._q(
            f"SELECT c.*, s.agent, s.cwd AS session_cwd, s.note FROM claims c JOIN sessions s ON s.session=c.session "
            f"WHERE c.ended IS NULL AND c.path IN ({marks}) AND s.ended IS NULL AND s.last_seen >= ? ORDER BY c.id",
            (*paths, now - live_minutes * 60))

    def live_claims(self, now, live_minutes, repo=None):
        args = [now - live_minutes * 60]
        where = ""
        if repo is not None:
            where, args = " AND c.repo=?", args + [repo]
        return self._q(
            "SELECT c.*, s.agent, s.cwd AS session_cwd, s.note FROM claims c JOIN sessions s ON s.session=c.session "
            "WHERE c.ended IS NULL AND s.ended IS NULL AND s.last_seen >= ?" + where + " ORDER BY c.id", args)

    def end_quiet_claims(self, now, live_minutes, session=None):
        """A session that went quiet or ended gave up its claims then (a claim ends when its session is no longer
        live); one that comes back claims afresh with its next change."""
        sql = ("UPDATE claims SET ended=? WHERE ended IS NULL AND session IN "
               "(SELECT session FROM sessions WHERE ended IS NOT NULL OR last_seen < ?)")
        args = [now, now - live_minutes * 60]
        if session is not None:
            sql, args = sql + " AND session=?", args + [session]
        self._x(sql, args)

    def end_unchanged_claims(self, claims, now):
        """End these claims (rows as read before a scan) only if no change has refreshed them since."""
        with self._lock:
            for c in claims:
                self._db.execute("UPDATE claims SET ended=? WHERE id=? AND rev=? AND ended IS NULL",
                                 (now, c["id"], c.get("rev", 0)))

    def set_claim_repo(self, claim_ids, repo):
        """Open claims recorded with no repo (their repo lookup failed) whose file git lists as changed in repo."""
        with self._lock:
            for cid in claim_ids:
                self._db.execute("UPDATE claims SET repo=? WHERE id=? AND repo='' AND ended IS NULL", (repo, cid))

    def end_claims(self, claim_ids, now=None):
        for cid in claim_ids:
            self._x("UPDATE claims SET ended=COALESCE(?, last) WHERE id=? AND ended IS NULL", (now, cid))

    def claims_of(self, session):
        return self._q("SELECT * FROM claims WHERE session=? AND ended IS NULL ORDER BY id", (session,))

    # ── codes and goes ──
    def issue_code(self, session, kind, paths, claim_ids, now):
        code = secrets.token_hex(4)
        self._x("INSERT INTO codes (code, session, kind, paths, claim_ids, issued) VALUES (?,?,?,?,?,?)",
                (code, session, kind, json.dumps(list(paths)), json.dumps(list(claim_ids)), now))
        return code

    def use_code(self, code, words, now, live_minutes=30):
        """A go: the owner's own words for the paths the code was given for. Works once, and only for the claims it
        named that are still open and held by a live session (it lapses with them)."""
        if not str(words or "").strip():
            raise BoardError("a go needs the user's own words")
        with self._lock:
            row = self._db.execute("SELECT * FROM codes WHERE code=? AND kind='go'", (str(code),)).fetchone()
            if not row:
                raise BoardError("no such go code")
            if row["used"] is not None:
                raise BoardError("this go code was already used")
            active = [(path, cid) for path, cid in zip(json.loads(row["paths"]), json.loads(row["claim_ids"]))
                      if self._db.execute(
                          "SELECT 1 FROM claims c JOIN sessions s ON s.session=c.session WHERE c.id=? AND c.path=? "
                          "AND c.ended IS NULL AND s.ended IS NULL AND s.last_seen>=?",
                          (cid, path, now - live_minutes * 60)).fetchone()]
            if not active:
                raise BoardError("the change this go code was for is no longer being worked on: just retry")
            paths, claim_ids = [p for p, _ in active], [c for _, c in active]
            self._db.execute("UPDATE codes SET used=?, words=? WHERE code=?", (now, str(words).strip(), code))
            for path, cid in zip(paths, claim_ids):
                self._db.execute("INSERT INTO goes (session, path, claim_id, words, at) VALUES (?,?,?,?,?)",
                                 (row["session"], path, cid, str(words).strip(), now))
        return {"session": row["session"], "paths": paths, "claim_ids": claim_ids}

    def has_go(self, session, path, claim_id):
        return bool(self._q("SELECT 1 FROM goes WHERE session=? AND path=? AND claim_id=?", (session, path, claim_id)))

    def note_code(self, session, now):
        """This session's note code (one per session, issued on first need)."""
        rows = self._q("SELECT code FROM codes WHERE session=? AND kind='note'", (session,))
        return rows[0]["code"] if rows else self.issue_code(session, "note", [], [], now)

    def session_for_note_code(self, code):
        rows = self._q("SELECT session FROM codes WHERE code=? AND kind='note'", (str(code),))
        return rows[0]["session"] if rows else None

    # ── repos, commands, commits ──
    @staticmethod
    def _snapshot(row):
        return None if row is None else {"dirty": json.loads(row["dirty"]), "head": row["head"], "taken": row["taken"]}

    def repo_state(self, top):
        rows = self._q("SELECT * FROM repos WHERE top=?", (top,))
        return self._snapshot(rows[0] if rows else None)

    def save_repo_state(self, top, dirty, head, now, expected=ANY):
        """Replace the repo's known state. With expected (a repo_state() result, or None for none yet), only if it is
        still that one: a scan that read an older state never writes over a newer one. True when it was written."""
        with self._lock:
            if expected is not ANY and self._snapshot(
                    self._db.execute("SELECT * FROM repos WHERE top=?", (top,)).fetchone()) != expected:
                return False
            self._db.execute("INSERT OR REPLACE INTO repos (top, dirty, head, taken) VALUES (?,?,?,?)",
                             (top, json.dumps(dirty), head, now))
            return True

    def note_change(self, top, path, mtime):
        """An edit tool changed path: the repo's last known state takes its new time, so a command's window running
        meanwhile doesn't count it as that command's change."""
        with self._lock:
            row = self._db.execute("SELECT dirty FROM repos WHERE top=?", (top,)).fetchone()
            if row:
                dirty = json.loads(row["dirty"])
                dirty[path] = mtime
                self._db.execute("UPDATE repos SET dirty=? WHERE top=?", (json.dumps(dirty), top))

    def forget_repo_states(self):
        """At service start: snapshots from before may predate changes made while it was down."""
        self._x("DELETE FROM repos")

    def command_start(self, session, repo, now, call="", baseline=None, base_head=None):
        """A command's window opens: its tool call's id, and the repo's known state as the command started (what
        it is compared with at its end, whatever other commands saved meanwhile)."""
        return self._x("INSERT INTO commands (session, repo, start, call, baseline, base_head) VALUES (?,?,?,?,?,?)",
                       (session, repo, now, call or "", None if baseline is None else json.dumps(baseline),
                        base_head))

    def take_command(self, session, repo, call, now):
        """The window of the command that just ended, closed at now. With a tool call id: that call's window, even
        one closed meanwhile as stale or by a restart (a long call beside others of its session, such as a
        sub-agent's). Otherwise, or when the id finds none (a start sent without it): the session's newest untagged
        open window in this repo. All of those are the session's own, so taking the newest at worst shifts a start
        by moments, while taking none would leave the change unclaimed; the rest are taken by their own ends or
        closed as stale. An untagged end never takes a tagged window. Its starting state is dropped once taken."""
        with self._lock:
            row = None
            if call:
                row = self._db.execute("SELECT * FROM commands WHERE session=? AND call=? AND (end IS NULL OR stale>0) "
                                       "ORDER BY id DESC LIMIT 1", (session, call)).fetchone()
            if not row:
                row = self._db.execute("SELECT * FROM commands WHERE session=? AND repo=? AND call='' AND "
                                       "end IS NULL AND start>=? ORDER BY start DESC LIMIT 1",
                                       (session, repo, now - OPEN_MAX)).fetchone()
            if not row:
                return None
            self._db.execute("UPDATE commands SET end=?, stale=0, baseline=NULL WHERE id=?", (now, row["id"]))
        cmd = dict(row)
        cmd["baseline"] = None if cmd["baseline"] is None else json.loads(cmd["baseline"])
        return cmd

    def command_covers(self, repo, when, now, slack, except_id):
        """Did any other command window in this repo (an open one only for OPEN_MAX) span the time when?"""
        return bool(self._q(
            "SELECT 1 FROM commands WHERE repo=? AND id<>? AND start-?<=? AND "
            "(end+?>=? OR (end IS NULL AND start>=?)) LIMIT 1",
            (repo, except_id, slack, when, slack, when, now - OPEN_MAX)))

    def close_older_commands(self, session, repo, start):
        """A session's windows opened before start whose end never came (refused at the permission prompt, or
        stopped by another hook): over, so they make no other session's claim uncertain. The caller passes a start
        well before its own command's, so calls of one message, running side by side, are left alone."""
        self._x("UPDATE commands SET end=start, stale=1 WHERE session=? AND repo=? AND end IS NULL AND start<?",
                (session, repo, start))

    def windows_overlap(self, repo, start, end, other_than):
        """Did another session have a command running in this repo during [start, end]? A window whose end never
        came counts only for OPEN_MAX."""
        return bool(self._q(
            "SELECT 1 FROM commands WHERE repo=? AND session<>? AND start<=? AND "
            "(end>=? OR (end IS NULL AND start>=?)) LIMIT 1",
            (repo, other_than, end, start, end - OPEN_MAX)))

    def close_open_commands(self):
        """At service start: the end of every command still open was lost with the old process. stale=2: its own end
        may still come, but its starting state predates the restart, when edits went unrecorded."""
        self._x("UPDATE commands SET end=start, stale=2 WHERE end IS NULL")

    def record_commits(self, repo, session, commits, now):
        for h, subject in commits:
            self._x("INSERT OR IGNORE INTO commits (hash, repo, session, at, subject) VALUES (?,?,?,?,?)",
                    (h, repo, session, now, subject))

    def commit_sessions(self, repo, hashes):
        """Which session made each of these commits; looked up 500 at a time (SQLite caps a query's variables)."""
        out, hashes = {}, list(hashes)
        for i in range(0, len(hashes), 500):
            part = hashes[i:i + 500]
            rows = self._q(f"SELECT hash, session, subject FROM commits WHERE repo=? AND hash IN "
                           f"({','.join('?' * len(part))})", (repo, *part))
            out.update({r["hash"]: r for r in rows})
        return out

    # ── records for the owner's trial review ──
    def record_overlap(self, session, other, path, mode, now, claim_id=None):
        """Recorded once per (session, the other's claim): True when this is the first time."""
        with self._lock:
            if claim_id is not None and self._db.execute(
                    "SELECT 1 FROM overlaps WHERE session=? AND claim_id=?", (session, claim_id)).fetchone():
                return False
            self._db.execute("INSERT INTO overlaps (session, other, path, mode, at, claim_id) VALUES (?,?,?,?,?,?)",
                             (session, other, path, mode, now, claim_id))
            return True

    def overlaps(self, since=0.0):
        return self._q("SELECT * FROM overlaps WHERE at >= ? ORDER BY id", (since,))

    def record_outside(self, repo, path, now):
        self._x("INSERT INTO outside (repo, path, at) VALUES (?,?,?)", (repo, path, now))

    def outside_changes(self, since=0.0):
        return self._q("SELECT * FROM outside WHERE at >= ? ORDER BY id", (since,))

    # ── retention ──
    def prune(self, now):
        with self._lock:
            old = [r[0] for r in self._db.execute(
                "SELECT session FROM sessions WHERE COALESCE(ended, last_seen) < ?", (now - WEEK,)).fetchall()]
            for s in old:
                self._db.execute("DELETE FROM claims WHERE session=?", (s,))
                self._db.execute("DELETE FROM codes WHERE session=?", (s,))
                self._db.execute("DELETE FROM sessions WHERE session=?", (s,))
            self._db.execute("DELETE FROM claims WHERE ended IS NOT NULL AND ended < ?", (now - WEEK,))
            self._db.execute("DELETE FROM goes WHERE at < ?", (now - MONTH,))
            self._db.execute("DELETE FROM codes WHERE issued < ? AND kind='go'", (now - MONTH,))
            self._db.execute("DELETE FROM commands WHERE COALESCE(end, start) < ?", (now - WEEK,))
            for table in ("overlaps", "outside", "commits"):
                self._db.execute(f"DELETE FROM {table} WHERE at < ?", (now - MONTH,))
            self._db.execute("DELETE FROM repos WHERE taken < ?", (now - WEEK,))
