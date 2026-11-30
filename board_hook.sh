#!/bin/bash
# The cortex board's hook, for Claude Code and for Grok (which runs the same hooks from ~/.claude/settings.json).
#
#   board_hook.sh <op> [agent]     op: pre_edit post_edit pre_shell post_shell prompt activity session_end note_code
#                                  agent: claude or grok; by default told from the payload itself
#
# It asks the board service and turns the reply into the agent's hook JSON:
#   pre_edit   deny (stop mode) or a warning (the trial); nothing when allowed
#   pre_shell  a note (never a decision); post_edit, post_shell, note_code, prompt: a note
# It always exits 0 and fails open: with the service down the call goes ahead, and the session is told once that
# overlaps are not being checked. The hook's input comes in on fd 3 (a large payload can't pass the argument limit).

CORTEX_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

/usr/bin/python3 -W ignore - "$CORTEX_DIR" "${1:-}" "${2:-auto}" 3<&0 2>/dev/null <<'PYEOF'
import hashlib
import json
import os
import sys

sys.path.insert(0, os.path.join(sys.argv[1], "lib"))
op, agent = sys.argv[2], sys.argv[3]
try:
    import board_client
    import board_config
except Exception:
    sys.exit(0)

TIMEOUTS = {"pre_edit": 0.5, "post_edit": 0.5, "pre_shell": 3.0, "post_shell": 3.0, "prompt": 1.0,
            "activity": 0.3, "session_end": 0.5, "note_code": 0.5}
EVENTS = {"pre_edit": "PreToolUse", "pre_shell": "PreToolUse", "post_edit": "PostToolUse",
          "post_shell": "PostToolUse", "note_code": "PostToolUse", "prompt": "UserPromptSubmit"}
OFFLINE = "cortex board is offline: overlaps are not being checked."

if op not in TIMEOUTS:
    sys.exit(0)
try:
    with os.fdopen(3, "r", encoding="utf-8", errors="replace") as hook_input:
        event = json.load(hook_input)
except Exception:
    sys.exit(0)
if not isinstance(event, dict) or not board_config.enabled():    # the switch alone: resolves no path
    sys.exit(0)
if agent == "auto":
    # Grok runs these same hooks from ~/.claude/settings.json, so nothing on the command line says which agent
    # called. Grok's payload has camelCase fields (sessionId, hookEventName) that Claude Code's does not.
    agent = "grok" if ("sessionId" in event or "hookEventName" in event) else "claude"


def emit(context, deny=False):
    name = EVENTS[op]
    if op in ("post_shell", "post_edit") and event.get("hook_event_name") == "PostToolUseFailure":
        name = "PostToolUseFailure"               # a failed call's hook answers under its own event
    out = {"hookEventName": name}
    if deny:
        out.update(permissionDecision="deny", permissionDecisionReason=context)
    else:
        out["additionalContext"] = context
    print(json.dumps({"hookSpecificOutput": out}))


# Only what the board reads goes to it: an Edit or Write payload carries whole files (the new content, and the old
# one in the tool's response), which could pass the service's request size limit and lose the check.
for key in ("tool_response", "toolResponse"):
    event.pop(key, None)
for key in ("tool_input", "toolInput"):
    ti = event.get(key)
    if isinstance(ti, dict):
        event[key] = {k: (v[:65536] if k == "command" and isinstance(v, str) else v) for k, v in ti.items()
                      if k == "command" or not (isinstance(v, (str, list)) and len(v) > 4096 or k == "edits")}

reply = board_client.request({"v": 1, "op": op, "agent": agent, "event": event}, TIMEOUTS[op])
if reply is None:
    # Offline: never a refusal. Said once per session, on its first prompt or edit check.
    sid = str(event.get("session_id") or event.get("sessionId") or "")
    if sid and op in ("prompt", "pre_edit"):
        try:
            told = os.path.join(board_config.board_dir(), "offline-told")
            os.makedirs(told, mode=0o700, exist_ok=True)
            marker = os.path.join(told, hashlib.sha256(f"{agent}:{sid}".encode()).hexdigest()[:16])
            if not os.path.exists(marker):
                open(marker, "w").close()
                emit(OFFLINE)
        except OSError:
            pass
    sys.exit(0)

context = reply.get("context") or ""
if op == "pre_edit":
    if reply.get("decision") == "deny" and context:
        emit(context, deny=True)
    elif reply.get("decision") == "warn" and context:
        emit(context)
elif op in EVENTS and context:
    emit(context)
PYEOF
exit 0
