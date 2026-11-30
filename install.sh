#!/bin/bash
# Cortex installer — sets up vector memory + agent fleet for Claude Code
# Usage: bash ~/.claude/skills/cortex/install.sh

set -e

CORTEX_DIR="$(cd "$(dirname "$0")" && pwd)"
CLAUDE_DIR="$HOME/.claude"

echo "=== Cortex Installer ==="
echo "Cortex directory: $CORTEX_DIR"
echo ""

# Step 1: Check prerequisites
echo "[1/6] Checking prerequisites..."

if ! command -v claude &>/dev/null; then
    echo "  WARNING: claude CLI not found — cortex requires Claude Code v2.1.9+"
fi

if ! command -v python3 &>/dev/null; then
    echo "  ERROR: python3 not found. Install Python 3.10+ first."
    exit 1
fi

PYTHON_VERSION=$(python3 -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')")
if ! python3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)"; then
    echo "  ERROR: Python $PYTHON_VERSION found; cortex needs 3.10+ (the MCP SDK requires it)."
    exit 1
fi
echo "  Python: $PYTHON_VERSION"

# Step 2: Install ChromaDB
echo ""
echo "[2/6] Installing ChromaDB..."

if python3 -c "import chromadb" 2>/dev/null; then
    echo "  ChromaDB already installed."
else
    if python3 -m pip install chromadb 2>/dev/null; then
        echo "  ChromaDB installed successfully."
    elif python3 -m pip install --break-system-packages chromadb 2>/dev/null; then
        echo "  ChromaDB installed successfully."
    elif pip3 install chromadb 2>/dev/null; then
        echo "  ChromaDB installed successfully."
    elif pip3 install --break-system-packages chromadb 2>/dev/null; then
        echo "  ChromaDB installed successfully."
    else
        echo "  ERROR: Could not install ChromaDB. Install manually: pip install chromadb"
        exit 1
    fi
fi

# mcp is the MCP SDK that mcp_server.py is built on (FastMCP). Without it the cortex
# server cannot start, so every memory, reminder and plan tool is missing. Pinned below 2:
# mcp 2.x renamed FastMCP to MCPServer and removed mcp.server.fastmcp.
if python3 -c "import mcp.server.fastmcp" 2>/dev/null; then
    echo "  MCP SDK already installed."
else
    if python3 -m pip install --user "mcp>=1.2,<2" 2>/dev/null \
       || python3 -m pip install "mcp>=1.2,<2" 2>/dev/null \
       || python3 -m pip install --break-system-packages "mcp>=1.2,<2" 2>/dev/null; then
        echo "  MCP SDK installed."
    else
        echo "  ERROR: Could not install the MCP SDK. Install manually: pip install 'mcp>=1.2,<2'"
        exit 1
    fi
fi

# sentence-transformers powers the semantic embedder (gte-modernbert-base) used by
# the embed sidecar. Required for the 768-dim collection; without it cortex falls
# back to the legacy 384-dim MiniLM collection.
if python3 -c "import sentence_transformers" 2>/dev/null; then
    echo "  sentence-transformers already installed."
else
    if python3 -m pip install --user sentence-transformers 2>/dev/null \
       || python3 -m pip install sentence-transformers 2>/dev/null \
       || python3 -m pip install --break-system-packages sentence-transformers 2>/dev/null; then
        echo "  sentence-transformers installed."
    else
        echo "  WARN: could not install sentence-transformers — cortex will run on the"
        echo "        legacy 384-dim embedder until it is installed."
    fi
fi

# rank-bm25 powers the BM25 keyword half of hybrid retrieval. Without it, search
# degrades to dense+rerank only (no crash) — so it's a soft dependency.
if python3 -c "import rank_bm25" 2>/dev/null; then
    echo "  rank-bm25 already installed."
else
    if python3 -m pip install --user rank-bm25 2>/dev/null \
       || python3 -m pip install rank-bm25 2>/dev/null \
       || python3 -m pip install --break-system-packages rank-bm25 2>/dev/null; then
        echo "  rank-bm25 installed."
    else
        echo "  WARN: could not install rank-bm25 — hybrid search will run dense-only"
        echo "        (no BM25 keyword half) until it is installed."
    fi
fi

# Step 3: Start the embed sidecar, then initialize the database
echo ""
echo "[3/6] Installing embed sidecar service + initializing database..."

# Install the systemd --user unit that keeps the embedding model warm.
if command -v systemctl >/dev/null 2>&1; then
    mkdir -p "$HOME/.config/systemd/user"
    cp "$CLAUDE_DIR/skills/cortex/cortex-embed.service" "$HOME/.config/systemd/user/cortex-embed.service"
    systemctl --user daemon-reload 2>/dev/null || true
    systemctl --user enable --now cortex-embed.service 2>/dev/null \
        && echo "  cortex-embed.service enabled and started." \
        || echo "  NOTE: start the sidecar manually: systemctl --user start cortex-embed.service"
    # Wait briefly for the model to warm before touching the collection.
    for _ in $(seq 1 30); do
        curl -s -m 2 http://127.0.0.1:8110/health 2>/dev/null | grep -q '"status": "ok"' && break
        sleep 2
    done
else
    echo "  NOTE: systemd not available — run the sidecar manually:"
    echo "        nohup python3 $CLAUDE_DIR/skills/cortex/embed_service.py &"
fi

# The board service: which session is changing which file, on an owner-only socket (no network port). It starts
# in its trial mode (board_mode "warn": overlaps are shown, nothing is refused).
if command -v systemctl >/dev/null 2>&1; then
    mkdir -p "$HOME/.config/systemd/user"
    cp "$CLAUDE_DIR/skills/cortex/cortex-board.service" "$HOME/.config/systemd/user/cortex-board.service"
    systemctl --user daemon-reload 2>/dev/null || true
    systemctl --user enable --now cortex-board.service 2>/dev/null \
        && echo "  cortex-board.service enabled and started." \
        || echo "  NOTE: start the board manually: systemctl --user start cortex-board.service"
else
    echo "  NOTE: systemd not available — run the board manually:"
    echo "        python3 $CLAUDE_DIR/skills/cortex/board_service.py"
fi

python3 -W ignore -c "
import sys
sys.path.insert(0, '$CLAUDE_DIR/skills/cortex')
import chromadb
try:
    from lib.embedding import get_embedding_function
    client = chromadb.HttpClient(host='localhost', port=8100)
    col = client.get_or_create_collection(
        'claude_memories_v2', metadata={'hnsw:space': 'cosine'},
        embedding_function=get_embedding_function())
    print(f'  Database ready (768-dim): {col.count()} memories')
except Exception as e:
    client = chromadb.PersistentClient(path='$CLAUDE_DIR/cortex-db')
    col = client.get_or_create_collection('claude_memories')
    print(f'  Database ready (legacy 384-dim fallback: {e}): {col.count()} memories')
"

# Migrate existing memories into the 768-dim collection if they're stranded in the
# legacy one (e.g. upgrading an existing install, or a second machine). Only runs
# when legacy has docs and v2 is still empty, and only if the sidecar is healthy.
MIGRATE_NEEDED=$(python3 -W ignore -c "
import sys
sys.path.insert(0, '$CLAUDE_DIR/skills/cortex')
import chromadb
try:
    from lib.embedding import get_embedding_function
    c = chromadb.HttpClient(host='localhost', port=8100)
    legacy = c.get_or_create_collection('claude_memories').count()
    v2 = c.get_or_create_collection('claude_memories_v2',
                                     embedding_function=get_embedding_function()).count()
    print('yes' if (legacy > 0 and v2 == 0) else 'no')
except Exception:
    print('no')
" 2>/dev/null)
if [ "$MIGRATE_NEEDED" = "yes" ] && curl -s -m 2 http://127.0.0.1:8110/health 2>/dev/null | grep -q '"status": "ok"'; then
    echo "  Migrating existing memories into the 768-dim collection (one-time re-embed)..."
    python3 "$CLAUDE_DIR/skills/cortex/rebuild_embeddings.py" \
        --source claude_memories --target claude_memories_v2 2>&1 | tail -2
elif [ "$MIGRATE_NEEDED" = "yes" ]; then
    echo "  NOTE: existing memories are in the legacy collection but the embed sidecar"
    echo "        isn't healthy yet. After it starts, run:"
    echo "        python3 $CLAUDE_DIR/skills/cortex/rebuild_embeddings.py"
fi

# Step 4: Configure MCP server
echo ""
echo "[4/6] Configuring MCP server..."

# Claude Code reads user-scope MCP servers from ~/.claude.json, which `claude mcp add`
# manages; a ~/.claude/.mcp.json file is not read from other projects.
MCP_CMD="claude mcp add --scope user cortex -- python3 -W ignore $CORTEX_DIR/mcp_server.py"
if command -v claude >/dev/null 2>&1; then
    if claude mcp get cortex 2>/dev/null | grep -q "Scope: User config"; then
        echo "  MCP server already registered for all projects."
    elif claude mcp add --scope user cortex -- python3 -W ignore "$CORTEX_DIR/mcp_server.py" >/dev/null 2>&1; then
        echo "  MCP server registered for all projects (user scope)."
    else
        echo "  WARN: could not register the MCP server. Run:"
        echo "        $MCP_CMD"
    fi
else
    echo "  NOTE: claude CLI not found. Once Claude Code is installed, run:"
    echo "        $MCP_CMD"
fi

# Step 5: Configure hooks and permissions in settings.json
echo ""
echo "[5/6] Configuring hooks and permissions..."

SETTINGS_FILE="$CLAUDE_DIR/settings.json"

python3 -W ignore -c "
import json, os, re

settings_path = '$SETTINGS_FILE'

if os.path.exists(settings_path):
    with open(settings_path, 'r') as f:
        settings = json.load(f)
else:
    settings = {}

# Add permissions (merge with existing)
perms = settings.setdefault('permissions', {})
allow = set(perms.get('allow', []))
allow.update([
    'mcp__cortex__memory_store',
    'mcp__cortex__memory_search',
    'mcp__cortex__memory_get',
    'mcp__cortex__memory_list',
    'mcp__cortex__memory_delete',
    'mcp__cortex__memory_update',
    'mcp__cortex__memory_merge',
    'mcp__cortex__memory_stats',
    'mcp__cortex__reminder_add',
    'mcp__cortex__reminder_list',
    'mcp__cortex__reminder_done',
    'mcp__cortex__reminder_snooze',
    'mcp__cortex__reminder_drop',
    'mcp__cortex__plan_create',
    'mcp__cortex__plan_list',
    'mcp__cortex__plan_get',
    'mcp__cortex__plan_check',
    'mcp__cortex__plan_update',
    'mcp__cortex__plan_delete',
    'mcp__cortex__board_show',
    'mcp__cortex__board_note',
    # board_go stays unlisted on purpose: in default mode its permission prompt is a second check of the user's go
])
perms['allow'] = sorted(allow)

# Add status line
settings['statusLine'] = {
    'type': 'command',
    'command': 'bash $CORTEX_DIR/statusline.sh 2>/dev/null',
    'padding': 0,
}

# Define hooks
cortex_hooks = {
    'UserPromptSubmit': [
        {'hooks': [{'type': 'command', 'command': 'bash $CORTEX_DIR/recall.sh 2>/dev/null', 'statusMessage': 'Recalling relevant memories...'}]},
        # Separate from recall.sh on purpose: recall runs on every prompt in every
        # session, and a reminder bug must not be able to cost the user their memory
        # recall. Both hooks inject independently.
        {'hooks': [{'type': 'command', 'command': 'bash $CORTEX_DIR/reminders.sh 2>/dev/null', 'statusMessage': 'Checking reminders...'}]},
        # Plans get their own hook for the same reason: a plans bug must not cost the
        # user recall or reminders. Hooks on one event run in parallel.
        {'hooks': [{'type': 'command', 'command': 'bash $CORTEX_DIR/plans.sh 2>/dev/null', 'statusMessage': 'Checking plans...'}]},
        # The board's own hook, for the same reason: a board bug must not cost recall, reminders or plans.
        {'hooks': [{'type': 'command', 'command': 'bash $CORTEX_DIR/board_hook.sh prompt 2>/dev/null', 'timeout': 5}]},
    ],
    # The enrich hook stays first: the upgrade step below finds it as PreToolUse[0]. The board's hooks follow (no
    # status message: they run on every edit, shell command and tool call). Grok runs these same hooks.
    'PreToolUse': [
        {'matcher': 'mcp__cortex__.*', 'hooks': [{'type': 'command', 'command': 'bash $CORTEX_DIR/cortex_pretool_enrich.sh 2>/dev/null', 'statusMessage': 'Enriching cortex operation...'}]},
        {'matcher': 'Edit|Write|MultiEdit|NotebookEdit|search_replace|write_file|hashline_edit|EditNotebook', 'hooks': [{'type': 'command', 'command': 'bash $CORTEX_DIR/board_hook.sh pre_edit 2>/dev/null', 'timeout': 5}]},
        {'matcher': 'Bash|run_terminal_command', 'hooks': [{'type': 'command', 'command': 'bash $CORTEX_DIR/board_hook.sh pre_shell 2>/dev/null', 'timeout': 10}]},
    ],
    'PostToolUse': [
        {'matcher': 'Agent', 'hooks': [{'type': 'command', 'command': 'bash $CORTEX_DIR/agent_track.sh 2>/dev/null', 'statusMessage': 'Tracking agent usage...'}]},
        {'matcher': 'Edit|Write|MultiEdit|NotebookEdit|search_replace|write_file|hashline_edit|EditNotebook', 'hooks': [{'type': 'command', 'command': 'bash $CORTEX_DIR/board_hook.sh post_edit 2>/dev/null', 'timeout': 5}]},
        {'matcher': 'Bash|run_terminal_command', 'hooks': [{'type': 'command', 'command': 'bash $CORTEX_DIR/board_hook.sh post_shell 2>/dev/null', 'timeout': 10}]},
        {'matcher': 'mcp__cortex__board_show', 'hooks': [{'type': 'command', 'command': 'bash $CORTEX_DIR/board_hook.sh note_code 2>/dev/null', 'timeout': 5}]},
        {'matcher': '.*', 'hooks': [{'type': 'command', 'command': 'bash $CORTEX_DIR/board_hook.sh activity 2>/dev/null', 'timeout': 5, 'async': True}]},
    ],
    # A Bash call that exits non-zero (or is interrupted) fires PostToolUseFailure, not PostToolUse: without this
    # the board would never close that command's window or see what it changed.
    'PostToolUseFailure': [
        {'matcher': 'Bash|run_terminal_command', 'hooks': [{'type': 'command', 'command': 'bash $CORTEX_DIR/board_hook.sh post_shell 2>/dev/null', 'timeout': 10}]},
        # an edit that fails changed nothing: the board stops counting it as about to land
        {'matcher': 'Edit|Write|MultiEdit|NotebookEdit|search_replace|write_file|hashline_edit|EditNotebook', 'hooks': [{'type': 'command', 'command': 'bash $CORTEX_DIR/board_hook.sh post_edit 2>/dev/null', 'timeout': 5}]},
    ],
    'PreCompact': [{'hooks': [{'type': 'command', 'command': 'bash $CORTEX_DIR/compact_save.sh 2>/dev/null', 'statusMessage': 'Extracting learnings + managing agent fleet...'}]}],
    'SubagentStart': [{'hooks': [{'type': 'command', 'command': 'bash $CORTEX_DIR/agent_context_inject.sh 2>/dev/null', 'statusMessage': 'Injecting cortex context into agent...'}]}],
    'SessionStart': [
        {'hooks': [{'type': 'command', 'command': 'bash $CORTEX_DIR/cleanup.sh 2>/dev/null', 'statusMessage': 'Cleaning stale memory snapshots...', 'async': True}]},
        {'hooks': [{'type': 'command', 'command': 'bash $CORTEX_DIR/agent_bootstrap.sh 2>/dev/null', 'statusMessage': 'Bootstrapping agents from cortex...', 'async': True}]},
        {'hooks': [{'type': 'command', 'command': 'bash $CORTEX_DIR/memory_hygiene.sh 2>/dev/null', 'statusMessage': 'Memory hygiene check...', 'async': True}]},
        {'hooks': [{'type': 'command', 'command': 'bash $CORTEX_DIR/skill_discover.sh 2>/dev/null', 'statusMessage': 'Discovering project skills...', 'async': True}]},
    ],
    'SessionEnd': [
        {'hooks': [{'type': 'command', 'command': 'bash $CORTEX_DIR/session_end_cleanup.sh 2>/dev/null', 'statusMessage': 'Saving session summary...'}]},
        {'hooks': [{'type': 'command', 'command': 'bash $CORTEX_DIR/board_hook.sh session_end 2>/dev/null', 'timeout': 5}]},
    ],
    'Stop': [
        {'hooks': [{'type': 'command', 'command': 'bash $CORTEX_DIR/learn.sh 2>/dev/null', 'statusMessage': 'Saving session learnings...'}]},
        {'hooks': [{'type': 'command', 'command': 'bash $CORTEX_DIR/fleet_eval_stop.sh 2>/dev/null', 'statusMessage': 'Evaluating agent fleet health...'}]},
    ],
}

# Merge hooks (don't overwrite non-cortex hooks)
existing_hooks = settings.get('hooks', {})

# Earlier versions registered post_compact_save.sh, which has since been removed;
# drop that entry so an upgrade doesn't keep calling a missing script.
for event in list(existing_hooks):
    kept = []
    for group in existing_hooks[event]:
        inner = group.get('hooks', [])
        live = [h for h in inner if not re.search(r'(^|[\s/])skills/cortex/post_compact_save\.sh', h.get('command', ''))]
        if len(live) == len(inner):
            kept.append(group)
        elif live:
            kept.append({**group, 'hooks': live})
    if kept:
        existing_hooks[event] = kept
    elif existing_hooks[event]:
        del existing_hooks[event]

# Earlier versions gave the enrich hook the matcher mcp__cortex, which matches no tool (a matcher of
# letters and underscores only must equal the whole tool name), so it never ran. The merge below
# keys on the command and would keep that matcher: correct it here.
# Only the enrich hook moves: another handler that shared its group keeps the old matcher, so the upgrade never
# starts running someone else's hook on every cortex call.
# The enrich hook is recognised by the exact commands the installer and the README write (the installer's own path,
# the README's ~ spelling, and that spelling expanded), and rewritten to the installer's command, so the merge that
# follows sees it and adds no second copy. A wrapper that merely names the script is someone else's hook.
enrich_command = cortex_hooks['PreToolUse'][0]['hooks'][0]['command']
enrich_commands = {'bash ' + s + ' 2>/dev/null' for s in (
    '$CORTEX_DIR/cortex_pretool_enrich.sh',
    '~/.claude/skills/cortex/cortex_pretool_enrich.sh',
    os.path.expanduser('~/.claude/skills/cortex/cortex_pretool_enrich.sh'))}
def is_enrich(h):
    return h.get('type', 'command') == 'command' and h.get('command') in enrich_commands
pretool_groups = existing_hooks.get('PreToolUse', [])
for group in list(pretool_groups):
    matcher = group.get('matcher')
    if matcher not in ('mcp__cortex', 'mcp__cortex__.*'):
        continue
    hooks = group.get('hooks', [])
    if matcher == 'mcp__cortex__.*':
        group['hooks'] = [dict(h, command=enrich_command) if is_enrich(h) else h for h in hooks]
        continue
    enrich = [dict(h, command=enrich_command) for h in hooks if is_enrich(h)]
    other = [h for h in hooks if not is_enrich(h)]
    if enrich and other:
        group['hooks'] = other
        pretool_groups.append({**group, 'matcher': 'mcp__cortex__.*', 'hooks': enrich})
    elif enrich:
        group['matcher'] = 'mcp__cortex__.*'
        group['hooks'] = enrich
# One enrich hook under the working matcher: a later copy there (two spellings of the same install) goes. Groups
# under any other matcher are the user's own and stay as they are.
seen_enrich = False
for group in pretool_groups:
    if group.get('matcher') != 'mcp__cortex__.*':
        continue
    kept = []
    for h in group.get('hooks', []):
        if h.get('type', 'command') == 'command' and h.get('command') == enrich_command:
            if seen_enrich:
                continue
            seen_enrich = True
        kept.append(h)
    group['hooks'] = kept
if 'PreToolUse' in existing_hooks:
    existing_hooks['PreToolUse'] = [g for g in pretool_groups if g.get('hooks')]

for event, hook_list in cortex_hooks.items():
    if event == 'PreToolUse':
        # The enrich hook (first): installed when none is under the working matcher, whatever other matchers hold.
        # The rest (the board's) go by their exact commands, like every other event's hooks.
        if not seen_enrich:
            existing_hooks.setdefault(event, []).append(hook_list[0])
        hook_list = hook_list[1:]
    if event not in existing_hooks:
        existing_hooks[event] = list(hook_list)
    else:
        # Check if cortex hooks already present (by checking command substring)
        existing_cmds = set()
        for h in existing_hooks[event]:
            for inner in h.get('hooks', []):
                existing_cmds.add(inner.get('command', ''))
        for new_hook in hook_list:
            for inner in new_hook.get('hooks', []):
                if inner.get('command', '') not in existing_cmds:
                    existing_hooks[event].append(new_hook)
                    break
settings['hooks'] = existing_hooks

with open(settings_path, 'w') as f:
    json.dump(settings, f, indent=2)

print('  Hooks and permissions configured.')
"

# Step 6: Install global behavioral rules
echo ""
echo "[6/6] Installing global behavioral rules..."

# CLAUDE.md
if [ -f "$CLAUDE_DIR/CLAUDE.md" ]; then
    if grep -q "Cortex Memory System" "$CLAUDE_DIR/CLAUDE.md" 2>/dev/null; then
        echo "  CLAUDE.md already contains cortex rules."
    else
        echo "" >> "$CLAUDE_DIR/CLAUDE.md"
        cat "$CORTEX_DIR/config/CLAUDE.md" >> "$CLAUDE_DIR/CLAUDE.md"
        echo "  Appended cortex rules to existing CLAUDE.md."
    fi
else
    cp "$CORTEX_DIR/config/CLAUDE.md" "$CLAUDE_DIR/CLAUDE.md"
    echo "  Created ~/.claude/CLAUDE.md."
fi

# Rules directory
mkdir -p "$CLAUDE_DIR/rules"
cp "$CORTEX_DIR/config/cortex-memory.md" "$CLAUDE_DIR/rules/cortex-memory.md"
cp "$CORTEX_DIR/config/skill-discovery.md" "$CLAUDE_DIR/rules/skill-discovery.md"
cp "$CORTEX_DIR/config/cortex-plans.md" "$CLAUDE_DIR/rules/cortex-plans.md"
cp "$CORTEX_DIR/config/cortex-board.md" "$CLAUDE_DIR/rules/cortex-board.md"
echo "  Installed rules to ~/.claude/rules/."

# Global agents
mkdir -p "$CLAUDE_DIR/agents"
if [ -d "$CORTEX_DIR/config/agents" ]; then
    for agent_file in "$CORTEX_DIR/config/agents"/*.md; do
        [ -f "$agent_file" ] || continue
        dest="$CLAUDE_DIR/agents/$(basename "$agent_file")"
        if [ -f "$dest" ]; then
            echo "  Agent $(basename "$agent_file") already exists, skipping."
        else
            cp "$agent_file" "$dest"
            echo "  Installed agent: $(basename "$agent_file")"
        fi
    done
fi

echo ""
echo "=== Installation complete ==="
echo ""
echo "Restart Claude Code to activate cortex."
echo "Run 'bash $CORTEX_DIR/test.sh' to verify."
