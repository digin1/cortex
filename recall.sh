#!/bin/bash
# Auto-recall: searches vector memory for context relevant to user's prompt
# Called by UserPromptSubmit hook — reads JSON from stdin
# Outputs JSON with additionalContext for silent injection into Claude's context
#
# Two modes:
#   FIRST MESSAGE  — comprehensive project-aware context load
#                    (user/feedback/preferences — another project's only on a close
#                    match — + project-specific + global memories)
#   SUBSEQUENT     — targeted semantic search with project boost

# The hook's input comes in on fd 3, not as an argument: a long pasted prompt could pass the per-argument size limit
# and stop Python from starting at all. The heredoc on stdin is the program.
/usr/bin/python3 -W ignore - 3<&0 2>/dev/null <<'PYEOF'
import sys, json, os, time, warnings
warnings.filterwarnings("ignore")
os.environ["ONNXRUNTIME_DISABLE_TELEMETRY"] = "1"
os.environ["ORT_LOG_LEVEL"] = "ERROR"
# Throttle onnxruntime threads — prevents each hook from saturating all cores
os.environ["OMP_NUM_THREADS"] = "2"
os.environ["ONNXRUNTIME_SESSION_THREAD_POOL_SIZE"] = "2"
os.environ["TOKENIZERS_PARALLELISM"] = "false"

# Suppress onnxruntime noise
_fd = os.dup(2)
_dn = os.open(os.devnull, os.O_WRONLY)
os.dup2(_dn, 2)
os.close(_dn)
try:
    import onnxruntime
    onnxruntime.set_default_logger_severity(3)
    import chromadb
except Exception:
    pass                     # the store's libraries are missing or broken: the store step below says so and exits
finally:
    os.dup2(_fd, 2)
    os.close(_fd)

ACTIVITY_FILE = os.path.expanduser("~/.claude/.cortex_activity")

try:
    with os.fdopen(3, "r", encoding="utf-8", errors="replace") as _hook_input:
        raw = _hook_input.read()
except Exception:
    raw = ""

# Parse hook input
try:
    d = json.loads(raw)
except Exception:
    d = {}

user_prompt = d.get("prompt", "") or d.get("content", "") or raw
transcript_path = d.get("transcript_path", "")
cwd = d.get("cwd", "") or os.getcwd()

# Skip recall for automated claude -p subprocess prompts
_skip_patterns = [
    "you are a memory extraction system",
    "you identify reusable workflow patterns",
    "you evaluate and reconcile an existing fleet",
    "you are an agent architect",
    "summarize this session in one sentence",
    "extract learnings from this coding session",
    "analyze this coding session for skill",
    "analyze this coding session for specialized agent",
    "output a json array of memories",
    "output a json array of agents",
    "output only the json array",
    "consolidate these related memories",
]
_prompt_lower = user_prompt[:500].lower()
for _pat in _skip_patterns:
    if _pat in _prompt_lower:
        sys.exit(0)

# ================================================================
# Detect first message (no assistant replies in transcript yet)
# ================================================================
def is_first_message(transcript_path):
    if not transcript_path or not os.path.exists(transcript_path):
        return True
    try:
        with open(transcript_path, 'r') as f:
            for line in f:
                try:
                    entry = json.loads(line.strip())
                except Exception:
                    continue
                msg = entry.get('message', entry)
                if msg.get('role') != 'assistant':
                    continue
                content = msg.get('content', '')
                if isinstance(content, str) and len(content) > 10:
                    return False
                elif isinstance(content, list):
                    for part in content:
                        if isinstance(part, dict) and part.get('type') == 'text':
                            if len(part.get('text', '')) > 10:
                                return False
    except Exception:
        pass
    return True


# A settings program's line (lib/settings_program.py) on a session's first prompt, worked out before the memory store
# is reached, so a short prompt, a store that is empty, cannot be loaded or cannot be reached, and a first prompt with
# nothing else to show still show it
sys.path.insert(0, os.path.expanduser("~/.claude/skills/cortex/lib"))
_settings_line = None
first_msg = is_first_message(transcript_path)
try:
    if first_msg:
        import settings_program
        _settings_line = settings_program.first_prompt_line(cwd=cwd if os.path.isdir(cwd) else None)
except Exception:
    _settings_line = None


def _exit_with_settings_line():
    if _settings_line:
        print(json.dumps({"suppressOutput": True, "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit", "additionalContext": _settings_line}}))
    sys.exit(0)


def _exit_with_settings_line_now():
    """The same, from an exception hook, where sys.exit cannot end the run cleanly."""
    if _settings_line:
        print(json.dumps({"suppressOutput": True, "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit", "additionalContext": _settings_line}}))
    sys.stdout.flush()
    os._exit(0)


# Skip very short or empty prompts
if len(user_prompt.strip()) < 5:
    _exit_with_settings_line()

# Connect to ChromaDB (HttpClient with PersistentClient fallback)
try:
    from chroma_client import get_client, get_collection
    col = get_collection()
    # An empty store ends a later prompt here; a first prompt goes on, for the agent and skill inventory
    if not first_msg and col.count() == 0:
        _exit_with_settings_line()
except Exception:
    _exit_with_settings_line()


# ================================================================
# Detect project(s) from working directory
# ================================================================
def detect_projects(cwd, metadatas, whole_folders=False):
    """Known cortex project names (from these memories' metadata) that match cwd.

    whole_folders (the first prompt): a whole folder of cwd, or the name of the repo cwd is in (the main checkout's for
    a linked worktree), in any case, by lib/plan_scope.py as plans.sh matches plans. A substring no longer counts there:
    a project "api" would claim ".../rapid-api-docs". Otherwise (later prompts' boost): a substring of cwd."""
    if not cwd:
        return set()

    known_projects = set()
    for m in metadatas:
        p = (m or {}).get("project", "")          # a memory saved with no metadata (the store allows it)
        if p and p != "global":
            known_projects.add(p)

    if whole_folders:
        from plan_scope import folder_names, repo_name          # repo_name never raises
        parts = folder_names(cwd)
        name = repo_name(cwd)
        if name:
            parts.add(name.lower())
        return {proj for proj in known_projects if proj.lower() in parts}

    # Match: any known project name that appears in the cwd
    cwd_lower = cwd.lower()
    matched = set()
    for proj in known_projects:
        if proj.lower() in cwd_lower:
            matched.add(proj)

    return matched


# A later prompt reads the projects here; a first prompt reads them from the same read as its memories (Step 1), so a
# memory stored in between can't be a candidate whose project was never seen
matched_projects = set()
if not first_msg:
    try:
        matched_projects = detect_projects(cwd, col.get(include=["metadatas"])["metadatas"])
    except Exception:
        _exit_with_settings_line()

# Detect "remember" intent globally — applies to both first and subsequent messages
remember_keywords = ["remember", "recall", "do you know", "have you seen",
                     "did we", "last time", "previously", "earlier session"]
prompt_lower = user_prompt.lower()
is_remember_query = any(kw in prompt_lower for kw in remember_keywords)


# ================================================================
# FIRST MESSAGE: Relevance-ranked context load
# ================================================================
if first_msg:
    def _settings_line_on_error(kind, value, tb):
        # An unexpected error below (a store answer of an odd shape, say): the first prompt still shows the settings
        # line, as the guarded steps above do, instead of nothing at all (review round 3). An interrupt is a stop, not
        # an error, and with no settings line there is nothing to show instead: both end as Python ends them
        # (review round 4).
        if _settings_line and issubclass(kind, Exception):
            _exit_with_settings_line_now()
        sys.__excepthook__(kind, value, tb)
    sys.excepthook = _settings_line_on_error

    # Claude Code replaces a hook's additionalContext over 10,000 characters by a file path and a 2,000-character
    # preview, so the whole context (title, memories, inventory, settings line, notices) is kept under this, with a
    # margin. 16,000 before 2026-11-30, when most of a first prompt's memories never reached the model.
    CONTEXT_LIMIT = 9500
    INVENTORY_RESERVE = 2500  # at most this much of it for the agent and skill inventory
    SUMMARY_LIMIT = 600  # 150 was cutting decision-critical clauses out of previews (2026-08-19)

    # ── Step 1: Collect all candidate memories with relevance scores ──
    try:
        all_data = col.get(include=["documents", "metadatas"])
        matched_projects = detect_projects(cwd, all_data["metadatas"], whole_folders=True)
    except Exception:
        _exit_with_settings_line()

    # Score every memory by relevance (lower = more relevant)
    # Tier 0 (first in line, but at most RULE_SHARE of the budget while tiers 1-2 wait, Step 4): user, feedback,
    #        preferences — behavioral rules; one tagged for ANOTHER project only on a close match (Step 2b)
    # Tier 1 (high priority): project memories matching current project
    # Tier 2 (medium): references matching current project
    # Tier 3 (lower): global/untagged project+reference memories
    # Tier 4 (lowest): cross-project memories
    # Within each tier, sort by semantic distance to prompt (tier 0: type user first)

    candidates = []  # [(score, mid, doc, meta, tier)]

    for i in range(len(all_data["ids"])):
        mid = all_data["ids"][i]
        doc = all_data["documents"][i] or ""         # the store can hold a memory with no text or no metadata
        meta = all_data["metadatas"][i] or {}
        mtype = meta.get("type", "general")
        mproject = meta.get("project", "")

        if mtype == "agent_eval":
            continue

        if mtype in ("user", "feedback", "preferences"):
            candidates.append((0, mid, doc, meta, 0))  # tier 0: always, unless tagged for another project (Step 2b)
        elif mtype == "project" and (mproject in matched_projects):
            candidates.append((1, mid, doc, meta, 1))  # tier 1: current project
        elif mtype == "reference" and (mproject in matched_projects):
            candidates.append((2, mid, doc, meta, 2))  # tier 2: project refs
        elif mtype in ("project", "reference") and (mproject in ("", "global")):
            candidates.append((3, mid, doc, meta, 3))  # tier 3: global
        elif mtype == "reference":
            candidates.append((4, mid, doc, meta, 4))  # tier 4: other refs

    # ── Step 2: Get semantic scores for prompt-based ranking within tiers ──
    sem_distances = {}
    if candidates and len(user_prompt) >= 3:
        try:
            n_query = min(col.count(), 30 if is_remember_query else 20)
            sem_results = col.query(query_texts=[user_prompt[:400]], n_results=n_query)
            for i in range(len(sem_results["ids"][0])):
                sem_distances[sem_results["ids"][0][i]] = sem_results["distances"][0][i]
        except Exception:
            pass

    # ── Step 2b: a rule memory tagged for another project comes in only on a close match ──
    # Owner decision 2026-11-29: untagged, "global" and current-project rule memories stay always-included; one tagged
    # for another project must be within this cosine distance of the prompt (the gate later prompts apply to another
    # project's memories when the reranker is unavailable). Its distance comes from a query of rule memories alone, so
    # project and reference memories cannot crowd it out of the hits; with no distance at all it is left out.
    # CORTEX_RECALL_SCOPE_RULES=0 turns the gate off: every rule memory on the first prompt, as before.
    _other_project_rule_max = 0.48 if is_remember_query else 0.40

    # "This project" is matched_projects: on the first prompt a whole folder of the cwd or the repo's own name, any
    # case (detect_projects), the same definition that picks the title and the project tiers.
    _matched_lower = {p.lower() for p in matched_projects}

    def _other_projects_rule(item):
        _score, _mid, _doc, meta, tier = item
        mproject = meta.get("project", "") or ""
        return tier == 0 and mproject not in ("", "global") and mproject.lower() not in _matched_lower

    _held_back = 0
    _rule_distances = {}             # the rule-only query's distances: the gate below, and the ranking in Step 3
    _scope_rules = os.environ.get("CORTEX_RECALL_SCOPE_RULES", "1") != "0"     # off: rules gated and ranked as before
    _n_rules = sum(1 for c in candidates if c[4] == 0)
    if _scope_rules and _n_rules:
        try:
            _r = col.query(query_texts=[user_prompt[:400]], n_results=_n_rules,
                           where={"type": {"$in": ["user", "feedback", "preferences"]}}, include=["distances"])
            for _i, _rid in enumerate(_r["ids"][0]):
                _rule_distances[_rid] = _r["distances"][0][_i]
        except Exception:
            pass                     # no distances of its own: fall back to the general query's, if it has any

    if _scope_rules and any(_other_projects_rule(c) for c in candidates):
        def _rule_in_scope(item):
            if not _other_projects_rule(item):
                return True
            dist = _rule_distances.get(item[1], sem_distances.get(item[1]))
            return dist is not None and dist < _other_project_rule_max

        _before = len(candidates)
        candidates = [c for c in candidates if _rule_in_scope(c)]
        _held_back = _before - len(candidates)

    # A rule the general query's top hits missed is ranked (and its relevance shown) by its rule-only distance: both
    # queries embed the same prompt text against the same collection, so the distances are on one scale. Without this
    # a rule let in above sorts at the default 0.99 behind every unranked rule, and the budget cuts it.
    for _rid, _rdist in _rule_distances.items():
        sem_distances.setdefault(_rid, _rdist)

    # ── Step 3: Sort by (tier, profile first in tier 0, semantic_distance) ──
    def sort_key(item):
        score, mid, doc, meta, tier = item
        dist = sem_distances.get(mid, 0.99)  # default: low relevance
        # profile memories (type user) lead tier 0, so who the owner is loads on every first prompt whatever it is about
        lead = 0 if tier == 0 and meta.get("type") == "user" else 1
        return (tier, lead, dist)

    candidates.sort(key=sort_key)

    # ── Step 4: Fill the context within CONTEXT_LIMIT ──
    # Every length is counted the way the host counts (a JavaScript string's length: UTF-16 units), each line with
    # its newline.
    def _cost(text):
        return len(text.encode("utf-16-le", "surrogatepass")) // 2 + 1

    proj_label = ', '.join(sorted(matched_projects)) if matched_projects else "unknown"
    title = f"[cortex] Session context for: {proj_label[:200]}"

    type_labels = {"user": "user", "feedback": "rule", "preferences": "pref",
                   "project": "proj", "reference": "ref"}

    tier_names = {0: "Profile & Rules", 1: "Project Context",
                  2: "Project References", 3: "Global Context", 4: "Other References"}

    def _entry_text(mid, doc, meta):
        mtype = meta.get("type", "general")
        mproject = meta.get("project", "")
        proj_tag = f" [{mproject}]" if mproject and mtype in ("project", "reference") else ""
        summary = doc[:SUMMARY_LIMIT] + ("..." if len(doc) > SUMMARY_LIMIT else "")
        return f"  [{type_labels.get(mtype, mtype)}] {mid}{proj_tag}: {summary}"

    def _header(tier):
        return f"\n== {tier_names.get(tier, 'Other')} =="

    # The agent and skill inventory comes first in the counting (it is printed after the memories): at most
    # INVENTORY_RESERVE of it, row by row, and a line saying how many rows did not fit.
    import glob as _glob

    def _scan_inventory(dirs, prefix=""):
        items = []
        for scope, d in dirs:
            if not os.path.isdir(d):
                continue
            for f in sorted(_glob.glob(os.path.join(d, "*.md"))):
                name = os.path.splitext(os.path.basename(f))[0]
                desc = ""
                try:
                    with open(f) as fh:
                        in_front = False
                        for line in fh:
                            line = line.strip()
                            if line == "---" and not in_front:
                                in_front = True; continue
                            if line == "---" and in_front:
                                break
                            if in_front and line.lower().startswith("description:"):
                                desc = line.split(":", 1)[1].strip().strip('"').strip("'")
                except Exception:
                    pass
                items.append(f"  [{scope}] {prefix}{name}: {desc[:80]}")
        return items

    agent_lines = _scan_inventory([
        ("project", os.path.join(cwd, ".claude", "agents")),
        ("global", os.path.expanduser("~/.claude/agents")),
    ])
    skill_lines = _scan_inventory([
        ("project", os.path.join(cwd, ".claude", "commands")),
        ("global", os.path.expanduser("~/.claude/commands")),
    ], prefix="/")
    tail = []                                   # printed after the memories
    _inventory_left = INVENTORY_RESERVE
    _not_listed = 0
    for _name, _rows in (("Agents", agent_lines), ("Skills", skill_lines)):
        _head = f"\n[cortex] {_name}:"
        _shown = []
        for _row in _rows:
            _c = _cost(_row) + (0 if _shown else _cost(_head))
            if _c > _inventory_left:
                _not_listed += 1
                continue
            _shown.append(_row)
            _inventory_left -= _c
        if _shown:
            tail += [_head] + _shown
    if _not_listed:
        tail.append(f"[cortex] {_not_listed} more agents and skills are not listed here.")
    if _settings_line:                    # a settings program the user configured (worked out above)
        tail.append("\n" + _settings_line)

    NOTICE_RESERVE = 400                  # the "Showing N/M" and held-back lines, added after the memories
    budget = CONTEXT_LIMIT - _cost(title) - sum(_cost(x) for x in tail) - NOTICE_RESERVE
    mem_lines = []
    included_ids = []
    included_count = 0
    current_tier = -1

    # Rules (tier 0) take at most RULE_SHARE of the budget while the current project's context and references (tiers 1
    # and 2) wait for the rest, so those load on the first prompt too (owner decision 2026-11-30); what they do not need
    # goes back to the rules, and global and other references get what is left. Both sides count what the loop takes:
    # entries and section headers, each with its newline. CORTEX_RECALL_RULE_SHARE sets the share (1 = no limit: the
    # rules may take the whole budget); a value under 0.2, where the profile memories may not fit, means the default.
    try:
        RULE_SHARE = float(os.environ.get("CORTEX_RECALL_RULE_SHARE") or 0.6)
    except ValueError:
        RULE_SHARE = 0.6
    if not 0.2 <= RULE_SHARE <= 1:       # below about 0.2 the profile memories themselves may not fit
        RULE_SHARE = 0.6
    _waiting = [c for c in candidates if c[4] in (1, 2)]
    _others_need = (sum(_cost(_entry_text(c[1], c[2], c[3])) for c in _waiting)
                    + sum(_cost(_header(t)) for t in {c[4] for c in _waiting}))
    _rule_budget = budget - min(_others_need, int(budget * (1 - RULE_SHARE)))
    _rules_used = _cost(_header(0))              # the rules' own header comes out of their share

    for score, mid, doc, meta, tier in candidates:
        entry = _entry_text(mid, doc, meta)
        entry_cost = _cost(entry)
        if tier == 0 and _rules_used + entry_cost > _rule_budget:
            continue                 # the rules' share is full: the rest of the budget is kept for other memories
        header = _header(tier) if tier != current_tier else ""
        cost = entry_cost + (_cost(header) if header else 0)
        if cost > budget:
            continue                 # too long for what is left: a shorter, lower-ranked one may still fit
        if header:
            mem_lines.append(header)
            current_tier = tier
        mem_lines.append(entry)
        budget -= cost
        if tier == 0:
            _rules_used += entry_cost
        included_ids.append(mid)
        included_count += 1

    def _assemble():
        out = [title] + mem_lines + tail
        skipped = len(candidates) - included_count
        if skipped > 0:
            out.append(f"\n[cortex] Showing {included_count}/{included_count + skipped} memories (ranked by relevance). Use mcp__cortex__memory_search for more.")
        if _held_back:
            _what = ("1 rule memory tagged for another project was held back (it loads on a close match)" if _held_back == 1
                     else f"{_held_back} rule memories tagged for other projects were held back (each loads on a close match)")
            out.append(f"\n[cortex] {_what}. Use mcp__cortex__memory_search to find one.")
        return "\n".join(out)

    # The cap is the host's, so the whole text is checked once more: should it still be over, memories go from the
    # end (and a section header left with no entry goes too), never the inventory, the settings line or the notices.
    context_text = _assemble()
    while _cost(context_text) - 1 > CONTEXT_LIMIT and mem_lines:
        mem_lines.pop()
        included_ids.pop()
        included_count -= 1
        if mem_lines and mem_lines[-1].startswith("\n== "):
            mem_lines.pop()
        context_text = _assemble()

    if not (included_count > 0 or agent_lines or skill_lines or _held_back):
        _exit_with_settings_line()           # nothing else to show: the settings line alone
    try:                                     # the status line's note: best effort, never the context's cost
        with open(ACTIVITY_FILE, "w") as af:
            af.write(f"loaded {included_count} (session start)")
    except OSError:
        pass

    # Log recalled IDs
    try:
        recall_log = os.path.expanduser("~/.claude/.cortex_recall_log")
        with open(recall_log, "a") as rl:
            rl.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {','.join(included_ids)}\n")
    except Exception:
        pass

    output = json.dumps({
        "suppressOutput": True,
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": context_text
        }
    })
    print(output)


# ================================================================
# SUBSEQUENT MESSAGES: Semantic search with project boost
# ================================================================
else:
    if len(user_prompt.strip()) < 20 and not is_remember_query:
        sys.exit(0)  # Skip trivial messages like "ok", "yes", "thanks", "do it"

    # Build richer query with assistant context
    assistant_context = ""
    if transcript_path and os.path.exists(transcript_path):
        try:
            last_assistant_msgs = []
            with open(transcript_path, 'r') as f:
                for line in f:
                    try:
                        entry = json.loads(line.strip())
                    except Exception:
                        continue
                    msg = entry.get('message', entry)
                    if msg.get('role') != 'assistant':
                        continue
                    raw_content = msg.get('content', '')
                    text = ''
                    if isinstance(raw_content, str):
                        text = raw_content.strip()
                    elif isinstance(raw_content, list):
                        for part in raw_content:
                            if isinstance(part, dict) and part.get('type') == 'text':
                                t = part.get('text', '').strip()
                                if t:
                                    text += t + ' '
                    text = text.strip()
                    if len(text) > 20:
                        last_assistant_msgs.append(text[:300])
            if last_assistant_msgs:
                assistant_context = ' '.join(last_assistant_msgs[-2:])[:500]
        except Exception:
            pass

    search_query = user_prompt[:400]
    if assistant_context:
        search_query = f"{user_prompt[:300]} {assistant_context[:200]}"

    # ── LLM query expansion via claude -p (DISABLED) ───────────────
    # BUG: claude -p returns empty stdout on v2.1.83 despite generating
    # tokens (output_tokens > 0, result: ""). Filed as:
    #   https://github.com/anthropics/claude-code/issues/38774
    # TODO: Re-enable when the bug is fixed. Test with:
    #   echo "say hello" | claude -p --model haiku --max-turns 1
    # If that produces output, uncomment the block below.
    expanded_query = ""
    # try:
    #     import subprocess as _sp
    #     _expand_prompt = (
    #         "Extract 5-10 search keywords/phrases that would help find "
    #         "stored memories about tools, credentials, APIs, config, or "
    #         "project context needed to fulfil this request. "
    #         "Return ONLY the keywords, comma-separated, nothing else.\n\n"
    #         f"User message: {user_prompt[:300]}\n"
    #     )
    #     if assistant_context:
    #         _expand_prompt += f"Recent conversation context: {assistant_context[:200]}\n"
    #     _proc = _sp.run(
    #         ["claude", "-p", "--model", "haiku", "--max-turns", "1"],
    #         input=_expand_prompt, capture_output=True, text=True, timeout=4
    #     )
    #     if _proc.returncode == 0 and _proc.stdout.strip():
    #         expanded_query = _proc.stdout.strip()[:300]
    # except Exception:
    #     pass  # Timeout or missing claude — fall back to regular search

    # ── Hybrid retrieval (dense + BM25 + cross-encoder rerank) ─────
    # Adds keyword recall + reranking on top of dense search. Falls back to the
    # dense-only path on any error; disable with CORTEX_RECALL_HYBRID=0.
    n_results = min(10 if is_remember_query else 5, col.count())
    relevant = None

    if os.environ.get("CORTEX_RECALL_HYBRID", "1") != "0":
        try:
            from retrieval import hybrid_search, rerank_relevance_pct
            hits = hybrid_search(col, search_query, n_results=max(n_results, 8))
            relevant = []
            for h in hits:
                meta = h.get("metadata") or {}
                mem_type = meta.get("type", "general")
                if mem_type == "agent_eval":
                    continue
                mem_project = meta.get("project", "")
                pct = rerank_relevance_pct(h.get("rerank_score"))
                hdist = h.get("distance")
                # Rerank-relevance gate (relevant hits score ~90%+, noise <10%).
                # Floors map to logits >= ~0 so weak-negative rerank scores drop.
                if pct is not None:
                    if is_remember_query:
                        floor = 30 if mem_project in matched_projects else 40
                    else:
                        floor = 40 if mem_project in matched_projects else 50
                    if pct < floor:
                        continue
                elif hdist is not None:
                    # Reranker unavailable — gate on cosine distance like the dense path.
                    if is_remember_query:
                        thr = 0.55 if mem_project in matched_projects else 0.48
                    else:
                        thr = 0.45 if mem_project in matched_projects else 0.40
                    if hdist >= thr:
                        continue
                relevant.append({
                    "id": h["id"],
                    "content": (h.get("document") or "")[:600],
                    "type": mem_type,
                    "project": mem_project,
                    "distance": round(h["distance"], 3) if h.get("distance") is not None else None,
                })
                if len(relevant) >= n_results:
                    break
        except Exception:
            relevant = None  # fall back to dense-only below

    if relevant is None:
        # ── Fallback: dense-only ChromaDB search + distance gate ──────
        results = col.query(query_texts=[search_query], n_results=n_results)
        best = {}  # mid → (dist, index)
        for i in range(len(results["ids"][0])):
            mid = results["ids"][0][i]
            dist = results["distances"][0][i] if results.get("distances") else 1.0
            if mid not in best or dist < best[mid][0]:
                best[mid] = (dist, i)

        relevant = []
        for mid, (dist, i) in best.items():
            meta = results["metadatas"][0][i]
            mem_type = meta.get("type", "general")
            mem_project = meta.get("project", "")
            if mem_type == "agent_eval":
                continue
            # Recall boost: frequently recalled memories get a distance discount.
            recall_count = int(meta.get("recall_count", "0") or "0")
            if recall_count >= 5:
                dist *= 0.85
            elif recall_count >= 2:
                dist *= 0.92
            # gte-modernbert distance gates (tighter than the old MiniLM model).
            if is_remember_query:
                threshold = 0.55 if mem_project in matched_projects else 0.48
            else:
                threshold = 0.45 if mem_project in matched_projects else 0.40
            if dist < threshold:
                relevant.append({
                    "id": mid,
                    "content": results["documents"][0][i][:600],
                    "type": mem_type,
                    "project": mem_project,
                    "distance": round(dist, 3)
                })

    if relevant:
        with open(ACTIVITY_FILE, "w") as af:
            af.write(f"recalled {len(relevant)}")

        # Log recalled IDs for hygiene tracking
        try:
            recall_log = os.path.expanduser("~/.claude/.cortex_recall_log")
            recalled_ids = [r["id"] for r in relevant]
            with open(recall_log, "a") as rl:
                rl.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {','.join(recalled_ids)}\n")
        except Exception:
            pass

        context_lines = ["[cortex] Recalled memories relevant to this message:"]
        for r in relevant:
            proj_tag = f" [{r['project']}]" if r.get('project') else ""
            context_lines.append(
                f"  [{r['type']}] {r['id']}{proj_tag}: {r['content']}"
            )

        context_text = '\n'.join(context_lines)
        output = json.dumps({
            "suppressOutput": True,
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": context_text
            }
        })
        print(output)

PYEOF
