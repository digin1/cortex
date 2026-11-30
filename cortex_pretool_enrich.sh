#!/bin/bash
# PreToolUse hook: enrich cortex operations with project context + audit trail
# For plan_create only: an empty project becomes the current repo's name (lib/plan_scope.py), injected via
# updatedInput. Never for memory_store (an empty project there means "global", as the tool documents) or memory_update
# (an empty project there means "keep the memory's own"): filling either in would re-tag the memory to this folder.
# For the user's own cortex server's tools: log the operation to the audit trail
# The hook never makes a permission decision: it prints nothing, or only updatedInput, so the user's own permission
# rules decide every call. When the host names the tool's server (mcp_server, Claude Code 2.1.274+), only the
# user-installed cortex server's calls are logged or changed; a server of the same name defined by a project or plugin
# is left alone. A host that doesn't say (older clients, other agents) is treated as the user's server.

# The hook's input comes in on fd 3, not as an argument: a large checklist could pass the per-argument size limit
# and stop Python from starting at all. The heredoc on stdin is the program.
CORTEX_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

/usr/bin/python3 -W ignore - "$CORTEX_DIR" 3<&0 2>/dev/null <<'PYEOF'
import sys, json, os, time

OPS_LOG = os.environ.get("CORTEX_OPS_LOG") or os.path.expanduser("~/.claude/.cortex_ops_log.jsonl")

try:
    with os.fdopen(3, "r", encoding="utf-8") as hook_input:
        d = json.load(hook_input)
except Exception:
    sys.exit(0)

tool_name = d.get("tool_name", "")
tool_input = d.get("tool_input", {})
if not isinstance(tool_input, dict):
    tool_input = {}
cwd = d.get("cwd", "") or os.getcwd()

if not tool_name.startswith("mcp__cortex__"):
    sys.exit(0)

# Extract the specific tool (memory_store, memory_search, etc.)
tool_short = tool_name[len("mcp__cortex__"):]

# Which server the host says this tool came from (Claude Code 2.1.274+). Absent on older clients and other agents.
mcp_server = d.get("mcp_server")
user_cortex = (isinstance(mcp_server, dict) and mcp_server.get("name") == "cortex"
               and mcp_server.get("source") == "user")
# The host says the tool is another server's (a project's or a plugin's own "cortex"): not ours to log or change.
if mcp_server is not None and not user_cortex:
    sys.exit(0)

# ================================================================
# Audit: log every cortex operation
# ================================================================
try:
    import fcntl, stat
    entry = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "tool": tool_short,
        "cwd": cwd,
    }
    # Ids are logged at most 512 characters long: one huge row would outgrow what rotation keeps
    for field in ("memory_id", "plan_id"):
        value = tool_input.get(field)
        if isinstance(value, str):
            entry[field] = value[:512] + ("..." if len(value) > 512 else "")
    if "query" in tool_input:
        entry["query"] = str(tool_input["query"])[:100]

    # One lock on a file beside the log covers the append and the rotation, so a rotation can't drop a line another
    # hook appended meanwhile. The log holds queries: it is created, and kept, owner-only.
    # A log path that is not a regular file (CORTEX_OPS_LOG=/dev/null when the hook is run by hand) gets nothing: the
    # lock would be created beside it, and the chmod below would change the device's own mode when run as root.
    if os.path.lexists(OPS_LOG) and not os.path.isfile(OPS_LOG):
        raise OSError("the ops log is not a regular file")     # a dangling symlink too: lexists sees it
    # Opened without blocking and checked to be a regular file: a FIFO there would hang the hook before it enriches
    lock_fd = os.open(OPS_LOG + ".lock", os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NONBLOCK, 0o600)
    with os.fdopen(lock_fd, "a") as lock:
        if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
            raise OSError("the ops log lock is not a regular file")
        fcntl.flock(lock, fcntl.LOCK_EX)
        fd = os.open(OPS_LOG, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(json.dumps(entry) + "\n")
        # Rotate if >500KB: keep the last 7 days, cut to the newest ~250 KB — atomic write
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
            # the newest ~250 KB, so a busy week is not rewritten on every call
            lines, size = [], 0
            for l in reversed(recent):
                row = len(l.encode("utf-8"))
                if row > 250_000:
                    continue                # one oversized row (from before ids were capped) must not empty the log
                if size + row > 250_000:
                    break
                lines.append(l)
                size += row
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
# Only for the user-installed cortex server, or a host that doesn't say which server (Claude Code before 2.1.274,
# other agents reading these hooks): the hook approves nothing, so the most such a call gains is this field. The name
# rules live in lib/plan_scope.py, shared with plans.sh so a plan is found where it was made.
if tool_short == "plan_create" and not tool_input.get("project", "") and (user_cortex or mcp_server is None):
    try:
        sys.path.insert(0, os.path.join(sys.argv[1], "lib"))
        from plan_scope import plan_project
        detected = plan_project(cwd)
    except Exception:
        detected = ""
    if detected:
        updated_input = dict(tool_input)
        updated_input["project"] = detected
        # No permissionDecision: the user's own permission rules decide the call, on the input as changed here.
        print(json.dumps({
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "updatedInput": updated_input
            }
        }))
PYEOF
