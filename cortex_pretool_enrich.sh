#!/bin/bash
# PreToolUse hook: enrich cortex operations with project context + audit trail
# For plan_create only: an empty project becomes the current repo's name, injected via updatedInput. Never for
# memory_store (an empty project there means "global", as the tool documents) or memory_update (an empty project there
# means "keep the memory's own"): filling either in would re-tag the memory to this folder.
# For ALL cortex tools: log operation to audit trail
# Every other call gets no output at all, so the normal permission rules decide it. The only approval is the "allow"
# sent with an enriched plan_create's updatedInput: it skips the prompt for that one call, and deny and ask rules
# still apply.

INPUT=$(cat)

/usr/bin/python3 -W ignore - "$INPUT" 2>/dev/null <<'PYEOF'
import sys, json, os, time

OPS_LOG = os.environ.get("CORTEX_OPS_LOG") or os.path.expanduser("~/.claude/.cortex_ops_log.jsonl")

raw = sys.argv[1] if len(sys.argv) > 1 else ""
try:
    d = json.loads(raw)
except Exception:
    sys.exit(0)

tool_name = d.get("tool_name", "")
tool_input = d.get("tool_input", {})
cwd = d.get("cwd", "") or os.getcwd()

if not tool_name.startswith("mcp__cortex__"):
    sys.exit(0)

# Extract the specific tool (memory_store, memory_search, etc.)
tool_short = tool_name.replace("mcp__cortex__", "")

# ================================================================
# Audit: log every cortex operation
# ================================================================
try:
    entry = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "tool": tool_short,
        "cwd": cwd,
    }
    # Include memory_id if available
    if "memory_id" in tool_input:
        entry["memory_id"] = tool_input["memory_id"]
    if "plan_id" in tool_input:
        entry["plan_id"] = tool_input["plan_id"]
    if "query" in tool_input:
        entry["query"] = tool_input["query"][:100]

    with open(OPS_LOG, "a") as f:
        f.write(json.dumps(entry) + "\n")
    # Rotate if >500KB (keep last 7 days) — atomic write
    if os.path.getsize(OPS_LOG) > 500_000:
        import tempfile
        cutoff = time.strftime("%Y-%m-%d", time.localtime(time.time() - 7 * 86400))
        def day(line):
            try:
                return json.loads(line).get("timestamp", "")[:10]
            except Exception:
                return ""
        with open(OPS_LOG) as f:
            recent = [l for l in f if day(l) >= cutoff]
        # the last 7 days, cut to the newest ~250 KB, so a busy week is not rewritten on every call
        lines, size = [], 0
        for l in reversed(recent):
            size += len(l.encode("utf-8"))
            if size > 250_000:
                break
            lines.append(l)
        lines.reverse()
        tmp_fd, tmp_path = tempfile.mkstemp(dir=os.path.dirname(OPS_LOG))
        try:
            with os.fdopen(tmp_fd, "w") as f:
                f.writelines(lines)
            os.replace(tmp_path, OPS_LOG)
        except Exception:
            try: os.unlink(tmp_path)
            except OSError: pass
except Exception:
    pass

# ================================================================
# Enrich: an empty plan_create project becomes the current repo
# ================================================================
if tool_short == "plan_create" and not tool_input.get("project", ""):
    detected = ""
    in_repo = False
    skip = {"home", "users", "projects", "src", "work", "dev", "repos", "code", ".claude", ""}
    # The home folder's name is the user's login, and plans.sh matches a plan's project against every folder of the
    # cwd, so a plan named after it would surface in every session below home. Both spellings of home are checked, as
    # HOME may be a symlink; the cwd itself is used as given, since plans.sh matches it as given. plans.sh matches
    # without regard to case, so skip names and the login are refused in any case, wherever they appear.
    home = os.path.expanduser("~")
    homes = {h.rstrip("/") for h in (home, os.path.realpath(home))} - {""}
    logins = {os.path.basename(h).lower() for h in homes} - {""}
    def usable(name):
        low = name.lower()
        return low not in skip and low not in logins and len(name) > 2 and not name.startswith(".")
    # A plan is surfaced by matching its project against the cwd, so name it after
    # the repo, not whichever subdirectory the session happens to be in. The common
    # git dir's parent is the MAIN checkout, so a plan made in a worktree still
    # surfaces in the repo itself; submodules keep their own top level. A repo whose
    # name can't be used (a dotted name, a generic one, the home folder itself) names nothing.
    try:
        import subprocess
        def git(*args):
            r = subprocess.run(["git", "-C", cwd, "rev-parse", *args], capture_output=True, text=True,
                               timeout=2, env=dict(os.environ, LC_ALL="C"))
            if r.returncode != 0:
                if "not a git repository" in r.stderr:
                    return ""
                raise RuntimeError("git could not tell")   # e.g. a repo owned by someone else that git won't read
            return r.stdout.strip()
        out = git("--path-format=absolute", "--git-common-dir").splitlines()
        # git before 2.31 does not know --path-format: it echoes the option back, then prints a path relative to cwd
        common = os.path.normpath(os.path.join(cwd, out[-1])) if out else ""
        in_repo = bool(common)
        if os.path.basename(common) == ".git":
            top = os.path.dirname(common)
        else:
            top = git("--show-toplevel")
        name = os.path.basename(top)
        if top not in homes and usable(name):
            detected = name
    except FileNotFoundError:
        detected = ""                       # no git at all: the folder walk below is the only guess
    except Exception:
        detected, in_repo = "", True        # a repo git won't read, or no answer in time: stay global, don't guess
    # Outside a repo only: the nearest usable folder name; below home, never home's own name or anything above it
    if not detected and not in_repo and cwd:
        path = cwd.replace("\\", "/").rstrip("/")
        for h in homes:
            if path == h or path.startswith(h + "/"):
                path = path[len(h):]
                break
        for p in reversed(path.split("/")):
            if p.lower() in logins:
                break                       # a per-user folder outside home: nothing at or above it names a plan
            if usable(p):
                detected = p
                break

    if detected:
        updated_input = dict(tool_input)
        updated_input["project"] = detected
        # "allow" is the documented pairing for updatedInput. It skips the prompt for this one plan_create
        # call only; deny and ask rules still win over it.
        print(json.dumps({
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "allow",
                "updatedInput": updated_input
            }
        }))
PYEOF
