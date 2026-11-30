"""Hook payloads from each agent, normalised to one Event the board's core works with. Standard library only.

One reader per agent, so a new agent (later stages) adds a function, not a special case elsewhere.
Paths come out absolute (relative ones joined to the session's folder) and as written: ".." and symlinks are
resolved later, together, by the core.
"""
import os
from dataclasses import dataclass, field

# The tools that change files, and the input fields that name the file. Grok's names come from its hook docs and are
# provisional until real payloads are captured.
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit", "search_replace", "write_file", "hashline_edit",
              "EditNotebook"}
SHELL_TOOLS = {"Bash", "run_terminal_command"}
PATH_FIELDS = ("file_path", "notebook_path", "path", "target_file", "filePath")


@dataclass
class Event:
    agent: str
    session: str = ""
    cwd: str = ""
    tool: str = ""
    paths: list = field(default_factory=list)
    command: str = ""
    kind: str = "other"           # "edit", "shell" or "other"
    call: str = ""                # the tool call's id, pairing a command's start with its end ("" when not sent)


def _absolute(cwd, p):
    if not isinstance(p, str) or not p:
        return None
    p = os.path.expanduser(p)
    # not tidied: "link/.." is where the link's target's parent is, which only the core's resolving knows
    return p if os.path.isabs(p) else os.path.join(cwd or "/", p)


def _event(agent, sid, cwd, tool, tool_input):
    sid = str(sid or "").strip()
    e = Event(agent=agent, session=f"{agent}:{sid}" if sid else "", cwd=str(cwd or ""), tool=str(tool or ""))
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    if e.tool in EDIT_TOOLS:
        e.kind = "edit"
        for key in PATH_FIELDS:
            p = _absolute(e.cwd, tool_input.get(key))
            if p:
                e.paths.append(p)
                break
    elif e.tool in SHELL_TOOLS:
        e.kind = "shell"
        e.command = str(tool_input.get("command") or "")
    return e


def _claude(payload):
    return _event("claude", payload.get("session_id"), payload.get("cwd"), payload.get("tool_name"),
                  payload.get("tool_input"))


def _grok(payload):
    return _event("grok", payload.get("sessionId") or payload.get("session_id"), payload.get("cwd"),
                  payload.get("toolName") or payload.get("tool_name"),
                  payload.get("toolInput") if "toolInput" in payload else payload.get("tool_input"))


READERS = {"claude": _claude, "grok": _grok}


def normalize(agent, payload):
    if not isinstance(payload, dict):
        return Event(agent=str(agent))
    e = READERS.get(agent, _claude)(payload)
    call = payload.get("tool_use_id") or payload.get("toolUseId")      # Grok's spelling is unconfirmed
    e.call = str(call)[:200] if isinstance(call, (str, int)) else ""
    return e
