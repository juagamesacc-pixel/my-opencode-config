Two separate answers:

## 1. Clone → MCP: yes, with one required script path check
The registration **is** shipped in the repo — `opencode.json` already contains the `mcp.memory` block pointing to `.config/opencode/tools/memory_mcp.py`.

If you install outside `/content/oc/config/`, update the script path in `~/.config/opencode/opencode.json`:
- **`command`** → point to your cloned `.config/opencode/tools/memory_mcp.py`

Notice `opencode.json` intentionally omits a hardcoded `--root` and `cwd` so that **every project gets its own isolated `.memory/ledger.db`**. Agents pass `project_dir="<active project working directory>"` on every `memory` MCP tool call (and if `project_dir` is omitted, `memory_mcp.py` falls back to `<cwd>/.memory` or `--root` if explicitly supplied).

Save, start opencode — done, the memory and ledger tools appear automatically (it only needs `python3` with stdlib `sqlite3` on PATH, nothing else to install).

One more thing: the repo ships the *tool*, not the *memory*. On first write for a project, `memory_mcp.py` initializes `<project_dir>/.memory/ledger.db` (SQLite in WAL mode with FTS5 full-text search) and automatically syncs human-readable Markdown mirrors (`GOAL.md`, `STATE.md`, `LOG.md`, `DECISIONS.md`, `EVOLUTION.md`, `PENDING.md`). Any pre-existing Markdown memory files in `<project_dir>/.memory/` are auto-imported into `ledger.db` on first open.

## 2. Persistence: per-project SQLite ledger shared across sessions & agents
The memory & ledger live in `<project_dir>/.memory/ledger.db` — persistent across sessions and shared across all agents/subagents working on that project:

- **Every session, every conversation, every agent** working in the same `project_dir` reads and writes the *same* `<project_dir>/.memory/ledger.db` (with `session_id` recorded as a column per row for traceability rather than splitting directories per session).
- **Every new project** automatically gets its own `<new_project>/.memory/ledger.db` without colliding with other projects.
- The only thing that resets per session is the model's *conversation* memory (the chat itself). That's the whole point of the design: chat is disposable, while the SQLite ledger + Markdown mirrors are the durable layer the team rehydrates from and queries (`ledger_query` / `ledger_summary`) at the start of every task.
