#!/usr/bin/env python3
"""Standalone stdlib-only MCP server (stdio) for per-project team memory and SQLite ledger."""
import argparse
import json
import os
import re
import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime, timezone

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None

VALID_KINDS = ("log", "decision", "handoff", "error", "milestone")
VALID_STATUSES = ("ok", "warn", "fail", "info")

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS goals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_ask TEXT NOT NULL,
    expansion TEXT NOT NULL,
    boundaries_json TEXT NOT NULL,
    approved TEXT NOT NULL DEFAULT 'pending' CHECK(approved IN ('pending', 'yes', 'no')),
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'archived')),
    session_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    archived_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS state_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    goal_id INTEGER REFERENCES goals(id),
    current_step TEXT NOT NULL,
    done_json TEXT NOT NULL DEFAULT '[]',
    next_step TEXT NOT NULL DEFAULT '',
    evidence_json TEXT NOT NULL DEFAULT '[]',
    unverified_json TEXT NOT NULL DEFAULT '[]',
    session_id TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ledger_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK(kind IN ('log', 'decision', 'handoff', 'error', 'milestone')),
    agent TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL,
    why TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'ok' CHECK(status IN ('ok', 'warn', 'fail', 'info')),
    tags_json TEXT NOT NULL DEFAULT '[]',
    goal_id INTEGER REFERENCES goals(id),
    session_id TEXT NOT NULL DEFAULT '',
    parent_entry_id INTEGER REFERENCES ledger_entries(id),
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ledger_kind_created ON ledger_entries(kind, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_ledger_agent_created ON ledger_entries(agent, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_ledger_status ON ledger_entries(status);
CREATE INDEX IF NOT EXISTS idx_ledger_session ON ledger_entries(session_id);

CREATE VIRTUAL TABLE IF NOT EXISTS ledger_fts USING fts5(
    summary,
    why,
    evidence,
    agent,
    kind,
    content='ledger_entries',
    content_rowid='id'
);

CREATE TRIGGER IF NOT EXISTS ledger_entries_ai AFTER INSERT ON ledger_entries BEGIN
    INSERT INTO ledger_fts(rowid, summary, why, evidence, agent, kind)
    VALUES (new.id, new.summary, new.why, new.evidence, new.agent, new.kind);
END;

CREATE TRIGGER IF NOT EXISTS ledger_entries_ad AFTER DELETE ON ledger_entries BEGIN
    INSERT INTO ledger_fts(ledger_fts, rowid, summary, why, evidence, agent, kind)
    VALUES ('delete', old.id, old.summary, old.why, old.evidence, old.agent, old.kind);
END;

CREATE TRIGGER IF NOT EXISTS ledger_entries_au AFTER UPDATE ON ledger_entries BEGIN
    INSERT INTO ledger_fts(ledger_fts, rowid, summary, why, evidence, agent, kind)
    VALUES ('delete', old.id, old.summary, old.why, old.evidence, old.agent, old.kind);
    INSERT INTO ledger_fts(rowid, summary, why, evidence, agent, kind)
    VALUES (new.id, new.summary, new.why, new.evidence, new.agent, new.kind);
END;

CREATE TABLE IF NOT EXISTS evolution_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task TEXT NOT NULL,
    decision TEXT NOT NULL CHECK(decision IN ('allowed', 'denied', 'mixed', 'none')),
    reason TEXT NOT NULL,
    tools_requested_json TEXT NOT NULL DEFAULT '[]',
    outcome TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pending_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    category TEXT NOT NULL CHECK(category IN ('tool-install', 'system', 'other')),
    question TEXT NOT NULL,
    why TEXT NOT NULL DEFAULT '',
    context TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open', 'cleared')),
    confirmed_summary TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    cleared_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS universal_pages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'rules',
    content TEXT NOT NULL DEFAULT '',
    pinned INTEGER NOT NULL DEFAULT 1 CHECK(pinned IN (0, 1)),
    agent TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_universal_category ON universal_pages(category);
CREATE INDEX IF NOT EXISTS idx_universal_pinned ON universal_pages(pinned DESC, updated_at DESC);

CREATE VIRTUAL TABLE IF NOT EXISTS universal_pages_fts USING fts5(
    title,
    category,
    content,
    content='universal_pages',
    content_rowid='id'
);

CREATE TRIGGER IF NOT EXISTS universal_pages_ai AFTER INSERT ON universal_pages BEGIN
    INSERT INTO universal_pages_fts(rowid, title, category, content)
    VALUES (new.id, new.title, new.category, new.content);
END;

CREATE TRIGGER IF NOT EXISTS universal_pages_ad AFTER DELETE ON universal_pages BEGIN
    INSERT INTO universal_pages_fts(universal_pages_fts, rowid, title, category, content)
    VALUES ('delete', old.id, old.title, old.category, old.content);
END;

CREATE TRIGGER IF NOT EXISTS universal_pages_au AFTER UPDATE ON universal_pages BEGIN
    INSERT INTO universal_pages_fts(universal_pages_fts, rowid, title, category, content)
    VALUES ('delete', old.id, old.title, old.category, old.content);
    INSERT INTO universal_pages_fts(rowid, title, category, content)
    VALUES (new.id, new.title, new.category, new.content);
END;
"""


def iso_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def compact_now():
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")


def ensure_dirs(root):
    os.makedirs(root, exist_ok=True)
    os.makedirs(os.path.join(root, "archive"), exist_ok=True)


def atomic_write_text(path, content):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(content)
    os.replace(tmp_path, path)


def read_text(path):
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def resolve_memory_root(args, cli_root=None):
    """Resolve the .memory directory for the target project.

    Priority:
      1. Explicit `project_dir` (or legacy `memory_root`) in tool arguments.
      2. Explicit `--root` CLI flag if passed at server startup.
      3. `<cwd>/.memory` of the current process.
    """
    if isinstance(args, dict):
        mem_root = args.get("memory_root")
        if isinstance(mem_root, str) and mem_root.strip():
            return os.path.realpath(os.path.expanduser(mem_root.strip()))

        proj = args.get("project_dir")
        if proj is not None and not isinstance(proj, str):
            raise ValueError("project_dir must be a string")
        if isinstance(proj, str) and proj.strip():
            norm = os.path.realpath(os.path.expanduser(proj.strip()))
            if os.path.basename(norm) == ".memory":
                return norm
            return os.path.join(norm, ".memory")

    if cli_root:
        return os.path.realpath(os.path.expanduser(cli_root))

    return os.path.join(os.path.realpath(os.getcwd()), ".memory")


@contextmanager
def file_lock(root):
    ensure_dirs(root)
    lock_path = os.path.join(root, ".lock")
    f = open(lock_path, "a+", encoding="utf-8")
    try:
        if fcntl is not None:
            fcntl.flock(f, fcntl.LOCK_EX)
        yield
    finally:
        if fcntl is not None:
            try:
                fcntl.flock(f, fcntl.LOCK_UN)
            except Exception:
                pass
        f.close()


@contextmanager
def open_db(root):
    """Open per-project SQLite ledger DB with WAL mode, schema init, and legacy migration."""
    ensure_dirs(root)
    db_path = os.path.join(root, "ledger.db")
    conn = sqlite3.connect(db_path, timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(SCHEMA_SQL)
        _ensure_initialized(conn, root)
        yield conn
    finally:
        conn.close()


def _ensure_initialized(conn, root):
    row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    if row is not None:
        return
    conn.execute("BEGIN")
    try:
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', '2')"
        )
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('project_root', ?)",
            (os.path.dirname(root),),
        )
        _migrate_legacy_markdown(conn, root)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def _parse_legacy_goal(raw):
    created = iso_now()
    approved = "pending"
    user_ask = ""
    expansion = ""
    boundaries = []
    section = None
    buf = []

    def flush():
        nonlocal user_ask, expansion
        txt = "\n".join(buf).strip()
        if section == "user_ask":
            user_ask = txt
        elif section == "expansion":
            expansion = txt

    for line in raw.splitlines():
        if line.startswith("created:"):
            created = line.split(":", 1)[1].strip() or created
        elif line.startswith("approved:"):
            cand = line.split(":", 1)[1].strip()
            if cand in ("pending", "yes", "no"):
                approved = cand
        elif line.startswith("## User ask"):
            flush()
            buf = []
            section = "user_ask"
        elif line.startswith("## Orchestrator expansion"):
            flush()
            buf = []
            section = "expansion"
        elif line.startswith("## Boundaries"):
            flush()
            buf = []
            section = "boundaries"
        elif section == "boundaries":
            stripped = line.strip()
            if stripped.startswith("- "):
                boundaries.append(stripped[2:])
            elif stripped:
                boundaries.append(stripped)
        elif section in ("user_ask", "expansion"):
            buf.append(line)
    flush()
    return {
        "created_at": created,
        "approved": approved,
        "user_ask": user_ask or raw.strip(),
        "expansion": expansion,
        "boundaries": boundaries,
    }


def _parse_legacy_state(raw):
    updated = iso_now()
    done = []
    current_step = ""
    next_step = ""
    evidence = []
    unverified = []
    section = None
    cur_buf = []
    next_buf = []

    for line in raw.splitlines():
        if line.startswith("updated:"):
            updated = line.split(":", 1)[1].strip() or updated
        elif line.startswith("## Done"):
            section = "done"
        elif line.startswith("## Current step"):
            section = "current"
        elif line.startswith("## Next step"):
            section = "next"
        elif line.startswith("## Evidence"):
            section = "evidence"
        elif line.startswith("## Unverified"):
            section = "unverified"
        elif section == "done" and line.startswith("- ") and line != "- (none)":
            done.append(line[2:])
        elif section == "current":
            cur_buf.append(line)
        elif section == "next" and line != "- (none)":
            next_buf.append(line)
        elif section == "evidence" and line.startswith("- ") and line != "- (none)":
            evidence.append(line[2:])
        elif section == "unverified" and line.startswith("- ") and line != "- (none)":
            unverified.append(line[2:])

    current_step = "\n".join(cur_buf).strip() or "(migrated state)"
    next_step = "\n".join(next_buf).strip()
    return {
        "updated_at": updated,
        "done": done,
        "current_step": current_step,
        "next_step": next_step,
        "evidence": evidence,
        "unverified": unverified,
    }


def _parse_legacy_ledger(raw, kind):
    entries = []
    cur = None
    pat = re.compile(r"^##\s+(\S+)\s*\[\s*([^\]]*)\s*\]\s*(.*)$")
    for line in raw.splitlines():
        m = pat.match(line)
        if m:
            if cur is not None:
                entries.append(cur)
            cur = {
                "created_at": m.group(1),
                "agent": m.group(2).strip(),
                "summary": m.group(3).strip(),
                "evidence": "",
                "kind": kind,
            }
        elif cur is not None:
            if line.startswith("evidence:"):
                cur["evidence"] = line.split(":", 1)[1].strip()
            elif line.strip():
                if cur["evidence"]:
                    cur["evidence"] += "\n" + line.strip()
                else:
                    cur["summary"] = (cur["summary"] + " " + line.strip()).strip()
    if cur is not None:
        entries.append(cur)
    return entries


def _parse_legacy_evolution(raw):
    entries = []
    for line in raw.splitlines():
        if not line.startswith("## "):
            continue
        parts = [p.strip() for p in line[3:].split(" | ")]
        if len(parts) < 5:
            continue
        ts = parts[0]
        kv = {}
        for p in parts[1:]:
            if ":" in p:
                k, v = p.split(":", 1)
                kv[k.strip()] = v.strip()
        decision = kv.get("decision", "none")
        if decision not in ("allowed", "denied", "mixed", "none"):
            decision = "none"
        tools_raw = kv.get("tools", "none")
        tools = [] if tools_raw in ("", "none") else [t.strip() for t in tools_raw.split(",") if t.strip()]
        outcome = kv.get("outcome", "")
        if outcome == "-":
            outcome = ""
        entries.append({
            "created_at": ts,
            "task": kv.get("task", ""),
            "tools": tools,
            "decision": decision,
            "reason": kv.get("reason", ""),
            "outcome": outcome,
        })
    return entries


def _parse_legacy_pending(raw):
    items = []
    cur = None
    pat = re.compile(r"^###\s+(\S+)\s+\[([^\]]+)\]\s+(.*)$")
    for line in raw.splitlines():
        m = pat.match(line)
        if m:
            if cur is not None:
                items.append(cur)
            cat = m.group(2).strip()
            if cat not in ("tool-install", "system", "other"):
                cat = "other"
            cur = {
                "created_at": m.group(1),
                "category": cat,
                "question": m.group(3).strip(),
                "why": "",
                "context": "",
            }
        elif cur is not None:
            if line.startswith("why:"):
                cur["why"] = line.split(":", 1)[1].strip()
            elif line.startswith("context:"):
                cur["context"] = line.split(":", 1)[1].strip()
    if cur is not None:
        items.append(cur)
    return items


def _migrate_legacy_markdown(conn, root):
    goal_id = None
    gpath = os.path.join(root, "GOAL.md")
    if os.path.exists(gpath):
        g = _parse_legacy_goal(read_text(gpath))
        cur = conn.execute(
            """
            INSERT INTO goals (user_ask, expansion, boundaries_json, approved, status, session_id, created_at)
            VALUES (?, ?, ?, ?, 'active', '', ?)
            """,
            (g["user_ask"], g["expansion"], json.dumps(g["boundaries"]), g["approved"], g["created_at"]),
        )
        goal_id = cur.lastrowid

    spath = os.path.join(root, "STATE.md")
    if os.path.exists(spath):
        s = _parse_legacy_state(read_text(spath))
        conn.execute(
            """
            INSERT INTO state_snapshots (goal_id, current_step, done_json, next_step, evidence_json, unverified_json, session_id, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, '', ?)
            """,
            (
                goal_id,
                s["current_step"],
                json.dumps(s["done"]),
                s["next_step"],
                json.dumps(s["evidence"]),
                json.dumps(s["unverified"]),
                s["updated_at"],
            ),
        )

    for fname, kind in (("LOG.md", "log"), ("DECISIONS.md", "decision")):
        fpath = os.path.join(root, fname)
        if os.path.exists(fpath):
            for entry in _parse_legacy_ledger(read_text(fpath), kind):
                conn.execute(
                    """
                    INSERT INTO ledger_entries (kind, agent, summary, why, evidence, status, tags_json, goal_id, session_id, created_at)
                    VALUES (?, ?, ?, '', ?, 'ok', '[]', ?, '', ?)
                    """,
                    (kind, entry["agent"], entry["summary"], entry["evidence"], goal_id, entry["created_at"]),
                )

    epath = os.path.join(root, "EVOLUTION.md")
    if os.path.exists(epath):
        for ev in _parse_legacy_evolution(read_text(epath)):
            conn.execute(
                """
                INSERT INTO evolution_entries (task, decision, reason, tools_requested_json, outcome, session_id, created_at)
                VALUES (?, ?, ?, ?, ?, '', ?)
                """,
                (ev["task"], ev["decision"], ev["reason"], json.dumps(ev["tools"]), ev["outcome"], ev["created_at"]),
            )

    ppath = os.path.join(root, "PENDING.md")
    if os.path.exists(ppath):
        for p in _parse_legacy_pending(read_text(ppath)):
            conn.execute(
                """
                INSERT INTO pending_items (category, question, why, context, status, session_id, created_at)
                VALUES (?, ?, ?, ?, 'open', '', ?)
                """,
                (p["category"], p["question"], p["why"], p["context"], p["created_at"]),
            )


# ---------------- Markdown formatting & mirrors ----------------

def _format_goal_row(row):
    if row is None:
        return "NO_GOAL_SET"
    boundaries = json.loads(row["boundaries_json"])
    lines = [
        "# GOAL (verbatim \u2014 never paraphrase)",
        "created: " + row["created_at"],
        "approved: " + row["approved"],
        "",
        "## User ask (verbatim)",
        row["user_ask"],
        "",
        "## Orchestrator expansion (verbatim)",
        row["expansion"],
        "",
        "## Boundaries",
    ]
    for b in boundaries:
        lines.append("- " + b)
    return "\n".join(lines) + "\n"


def _format_state_row(row):
    if row is None:
        return "(missing)"

    def fmt_list(vals):
        if not vals:
            return "- (none)"
        return "\n".join("- " + v for v in vals)

    done = json.loads(row["done_json"])
    evidence = json.loads(row["evidence_json"])
    unverified = json.loads(row["unverified_json"])
    next_txt = row["next_step"] if row["next_step"] else "- (none)"
    parts = [
        "# STATE",
        "updated: " + row["updated_at"],
        "## Done",
        fmt_list(done),
        "## Current step",
        row["current_step"],
        "## Next step",
        next_txt,
        "## Evidence",
        fmt_list(evidence),
        "## Unverified",
        fmt_list(unverified),
    ]
    return "\n".join(parts) + "\n"


def _format_ledger_entry(row):
    agent = row["agent"] if row["agent"] else "unknown"
    head = "## {ts} [#{id}] [{agent}] [{kind}/{status}] {summary}".format(
        ts=row["created_at"],
        id=row["id"],
        agent=agent,
        kind=row["kind"],
        status=row["status"],
        summary=row["summary"],
    )
    lines = [head]
    if row["why"]:
        lines.append("why: " + row["why"])
    if row["evidence"]:
        lines.append("evidence: " + row["evidence"])
    tags = json.loads(row["tags_json"]) if row["tags_json"] else []
    if tags:
        lines.append("tags: " + ", ".join(tags))
    if row["session_id"]:
        lines.append("session: " + row["session_id"])
    return "\n".join(lines)


_ROOT_SESSION_CACHE = {}


def _find_opencode_db():
    candidates = []
    for env_var in ("OPENCODE_DATA_DIR", "XDG_DATA_HOME"):
        val = os.environ.get(env_var, "").strip()
        if val:
            candidates.append(os.path.join(val, "opencode", "opencode.db"))
            candidates.append(os.path.join(val, "opencode.db"))
    candidates.append(os.path.expanduser("~/.local/share/opencode/opencode.db"))
    for p in candidates:
        if os.path.isfile(p):
            return p
    return None


def resolve_root_session_id(sid):
    """Resolve an OpenCode session_id to its top-level root session_id.

    Subagent sessions inherit their parent/root session's ledger while separate
    top-level sessions remain strictly isolated from each other.
    """
    if not isinstance(sid, str) or not sid.strip():
        return ""
    sid = sid.strip()
    if sid in _ROOT_SESSION_CACHE:
        return _ROOT_SESSION_CACHE[sid]
    db_path = _find_opencode_db()
    if not db_path:
        return sid
    cur = sid
    seen = {cur}
    try:
        conn = sqlite3.connect("file:" + db_path + "?mode=ro", uri=True, timeout=1.0)
        try:
            for _ in range(16):
                row = conn.execute(
                    "SELECT parent_id FROM session WHERE id = ?", (cur,)
                ).fetchone()
                if row is None or not row[0]:
                    break
                parent = row[0]
                if parent in seen:
                    break
                seen.add(parent)
                cur = parent
        finally:
            conn.close()
    except Exception:
        return sid
    _ROOT_SESSION_CACHE[sid] = cur
    return cur


def _session_dir(root, session_id):
    if session_id:
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", session_id)
        sdir = os.path.join(root, "sessions", safe)
        os.makedirs(os.path.join(sdir, "archive"), exist_ok=True)
        return sdir
    return root


def _sync_goal_md(conn, root, session_id=""):
    row = conn.execute(
        "SELECT * FROM goals WHERE status = 'active' AND session_id = ? ORDER BY id DESC LIMIT 1",
        (session_id,),
    ).fetchone()
    if row is not None:
        atomic_write_text(os.path.join(_session_dir(root, session_id), "GOAL.md"), _format_goal_row(row))


def _sync_state_md(conn, root, session_id=""):
    row = conn.execute(
        "SELECT * FROM state_snapshots WHERE session_id = ? ORDER BY id DESC LIMIT 1",
        (session_id,),
    ).fetchone()
    if row is not None:
        atomic_write_text(os.path.join(_session_dir(root, session_id), "STATE.md"), _format_state_row(row))


def _sync_ledger_md(conn, root, kind, session_id=""):
    if kind == "decision":
        rows = conn.execute(
            "SELECT * FROM ledger_entries WHERE kind = 'decision' AND session_id = ? ORDER BY id ASC",
            (session_id,),
        ).fetchall()
        fname = "DECISIONS.md"
    else:
        rows = conn.execute(
            "SELECT * FROM ledger_entries WHERE kind != 'decision' AND session_id = ? ORDER BY id ASC",
            (session_id,),
        ).fetchall()
        fname = "LOG.md"
    body = "\n\n".join(_format_ledger_entry(r) for r in rows)
    if body:
        body += "\n\n"
    atomic_write_text(os.path.join(_session_dir(root, session_id), fname), body)


def _sync_evolution_md(conn, root, session_id=""):
    rows = conn.execute(
        "SELECT * FROM evolution_entries WHERE session_id = ? ORDER BY id ASC",
        (session_id,),
    ).fetchall()
    lines = []
    for r in rows:
        tools = json.loads(r["tools_requested_json"])
        tools_str = ",".join(tools) if tools else "none"
        outcome_str = r["outcome"] if r["outcome"] else "-"
        lines.append(
            "## {ts} | task: {task} | tools: {tools} | decision: {dec} | reason: {reason} | outcome: {out}".format(
                ts=r["created_at"],
                task=r["task"],
                tools=tools_str,
                dec=r["decision"],
                reason=r["reason"],
                out=outcome_str,
            )
        )
    atomic_write_text(
        os.path.join(_session_dir(root, session_id), "EVOLUTION.md"),
        ("\n".join(lines) + "\n") if lines else "",
    )


def _sync_pending_md(conn, root, session_id=""):
    rows = conn.execute(
        "SELECT * FROM pending_items WHERE status = 'open' AND session_id = ? ORDER BY id ASC",
        (session_id,),
    ).fetchall()
    sdir = _session_dir(root, session_id)
    if not rows:
        atomic_write_text(os.path.join(sdir, "PENDING.md"), "# PENDING (empty)\n")
        return
    blocks = ["# PENDING (open)"]
    for r in rows:
        blocks.append(
            "### {ts} [{cat}] {q}\nwhy: {why}\ncontext: {ctx}".format(
                ts=r["created_at"],
                cat=r["category"],
                q=r["question"],
                why=r["why"],
                ctx=r["context"],
            )
        )
    atomic_write_text(os.path.join(sdir, "PENDING.md"), "\n\n".join(blocks) + "\n\n")


def _active_goal_id(conn, session_id=""):
    row = conn.execute(
        "SELECT id FROM goals WHERE status = 'active' AND session_id = ? ORDER BY id DESC LIMIT 1",
        (session_id,),
    ).fetchone()
    return row["id"] if row is not None else None


def _slugify(text):
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug or "page"


def _universal_dir(root):
    udir = os.path.join(root, "universal")
    os.makedirs(os.path.join(udir, "archive"), exist_ok=True)
    return udir


def _format_universal_page(row):
    return (
        "# {title}\n"
        "slug: {slug} | category: {cat} | pinned: {pin} | agent: {ag} | updated: {upd}\n\n"
        "{content}\n"
    ).format(
        title=row["title"],
        slug=row["slug"],
        cat=row["category"],
        pin="true" if row["pinned"] else "false",
        ag=row["agent"] or "-",
        upd=row["updated_at"],
        content=row["content"].rstrip(),
    )


def _sync_universal_md(conn, root, slug=None):
    udir = _universal_dir(root)
    if slug:
        row = conn.execute("SELECT * FROM universal_pages WHERE slug = ?", (slug,)).fetchone()
        if row is not None:
            atomic_write_text(os.path.join(udir, slug + ".md"), _format_universal_page(row))
    rows = conn.execute(
        "SELECT slug, title, category, pinned, agent, updated_at FROM universal_pages ORDER BY pinned DESC, updated_at DESC, id DESC"
    ).fetchall()
    if not rows:
        atomic_write_text(os.path.join(root, "UNIVERSAL_INDEX.md"), "# UNIVERSAL LEDGER (empty)\n")
        return
    lines = ["# UNIVERSAL LEDGER INDEX"]
    for r in rows:
        pin = "[PINNED] " if r["pinned"] else ""
        lines.append(
            "- {pin}**{title}** (`{slug}`) [{cat}] — updated {upd} (by {ag})".format(
                pin=pin,
                title=r["title"],
                slug=r["slug"],
                cat=r["category"],
                upd=r["updated_at"],
                ag=r["agent"] or "-",
            )
        )
    atomic_write_text(os.path.join(root, "UNIVERSAL_INDEX.md"), "\n".join(lines) + "\n")


def _format_universal_context(conn):
    rows = conn.execute(
        "SELECT * FROM universal_pages ORDER BY pinned DESC, updated_at DESC, id DESC"
    ).fetchall()
    if not rows:
        return "(empty — no universal rules/constraint pages yet)"
    pinned_blocks = []
    unpinned_lines = []
    for r in rows:
        if r["pinned"]:
            pinned_blocks.append(_format_universal_page(r).rstrip())
        else:
            unpinned_lines.append(
                "- {title} (slug: {slug}, category: {cat}, updated: {upd})".format(
                    title=r["title"], slug=r["slug"], cat=r["category"], upd=r["updated_at"]
                )
            )
    parts = []
    if pinned_blocks:
        parts.append("\n\n---\n\n".join(pinned_blocks))
    if unpinned_lines:
        parts.append("Other universal pages (use universal_read):\n" + "\n".join(unpinned_lines))
    return "\n\n".join(parts)


# ---------------- tools ----------------

def do_goal_set(root, args, session_id=""):
    if not isinstance(args, dict):
        raise ValueError("arguments must be an object")
    for k in ("user_ask", "expansion", "boundaries"):
        if k not in args:
            raise ValueError("missing required argument: " + k)
    user_ask = args["user_ask"]
    expansion = args["expansion"]
    boundaries = args["boundaries"]
    approved = args.get("approved", "pending")
    if not isinstance(user_ask, str):
        raise ValueError("user_ask must be a string")
    if not isinstance(expansion, str):
        raise ValueError("expansion must be a string")
    if not isinstance(boundaries, list) or any(not isinstance(b, str) for b in boundaries):
        raise ValueError("boundaries must be an array of string")
    if approved not in ("pending", "yes", "no"):
        raise ValueError("approved must be one of pending, yes, no")

    ts = iso_now()
    with file_lock(root):
        sdir = _session_dir(root, session_id)
        goal_path = os.path.join(sdir, "GOAL.md")
        if os.path.exists(goal_path):
            arch = os.path.join(sdir, "archive", "GOAL-" + compact_now() + ".md")
            os.replace(goal_path, arch)
        with open_db(root) as conn:
            conn.execute("BEGIN")
            try:
                conn.execute(
                    "UPDATE goals SET status = 'archived', archived_at = ? WHERE status = 'active' AND session_id = ?",
                    (ts, session_id),
                )
                cur = conn.execute(
                    """
                    INSERT INTO goals (user_ask, expansion, boundaries_json, approved, status, session_id, created_at)
                    VALUES (?, ?, ?, ?, 'active', ?, ?)
                    """,
                    (user_ask, expansion, json.dumps(boundaries), approved, session_id, ts),
                )
                goal_id = cur.lastrowid
                conn.execute(
                    """
                    INSERT INTO ledger_entries (kind, agent, summary, why, evidence, status, tags_json, goal_id, session_id, created_at)
                    VALUES ('milestone', 'orchestrator', ?, '', ?, 'info', '["goal"]', ?, ?, ?)
                    """,
                    (
                        "Goal set: " + user_ask.splitlines()[0][:200],
                        "approved=" + approved,
                        goal_id,
                        session_id,
                        ts,
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            _sync_goal_md(conn, root, session_id)
            _sync_ledger_md(conn, root, "log", session_id)
    return "GOAL_SET root=" + root + " session=" + (session_id or "default")


def do_goal_get(root, args, session_id=""):
    with file_lock(root):
        with open_db(root) as conn:
            row = conn.execute(
                "SELECT * FROM goals WHERE status = 'active' AND session_id = ? ORDER BY id DESC LIMIT 1",
                (session_id,),
            ).fetchone()
            return _format_goal_row(row)


def do_state_update(root, args, session_id=""):
    if not isinstance(args, dict):
        raise ValueError("arguments must be an object")
    if "current_step" not in args:
        raise ValueError("missing required argument: current_step")
    current_step = args["current_step"]
    done = args.get("done", [])
    next_step = args.get("next_step", "")
    evidence = args.get("evidence", [])
    unverified = args.get("unverified", [])
    if not isinstance(current_step, str):
        raise ValueError("current_step must be a string")
    if not isinstance(next_step, str):
        raise ValueError("next_step must be a string")
    for name, arr in (("done", done), ("evidence", evidence), ("unverified", unverified)):
        if not isinstance(arr, list) or any(not isinstance(v, str) for v in arr):
            raise ValueError(name + " must be an array of string")

    ts = iso_now()
    with file_lock(root):
        with open_db(root) as conn:
            goal_id = _active_goal_id(conn, session_id)
            conn.execute("BEGIN")
            try:
                conn.execute(
                    """
                    INSERT INTO state_snapshots (goal_id, current_step, done_json, next_step, evidence_json, unverified_json, session_id, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        goal_id,
                        current_step,
                        json.dumps(done),
                        next_step,
                        json.dumps(evidence),
                        json.dumps(unverified),
                        session_id,
                        ts,
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            _sync_state_md(conn, root, session_id)
    return "STATE_UPDATED root=" + root + " session=" + (session_id or "default")


def _read_ledger_slice(conn, kind_filter, limit, session_id=""):
    sess_clause = " AND session_id = ?" if session_id is not None else ""
    sess_params = (session_id,) if session_id is not None else ()
    if kind_filter == "decision":
        total = conn.execute(
            "SELECT COUNT(*) FROM ledger_entries WHERE kind = 'decision'" + sess_clause,
            sess_params,
        ).fetchone()[0]
        rows = conn.execute(
            "SELECT * FROM (SELECT * FROM ledger_entries WHERE kind = 'decision'" + sess_clause + " ORDER BY id DESC LIMIT ?) ORDER BY id ASC",
            sess_params + (limit,),
        ).fetchall()
    else:
        total = conn.execute(
            "SELECT COUNT(*) FROM ledger_entries WHERE kind != 'decision'" + sess_clause,
            sess_params,
        ).fetchone()[0]
        rows = conn.execute(
            "SELECT * FROM (SELECT * FROM ledger_entries WHERE kind != 'decision'" + sess_clause + " ORDER BY id DESC LIMIT ?) ORDER BY id ASC",
            sess_params + (limit,),
        ).fetchall()
    if not rows:
        return "(missing)"
    body = "\n\n".join(_format_ledger_entry(r) for r in rows)
    if total > len(rows):
        header = "(showing latest {shown} of {total} entries; use ledger_query for older history)\n\n".format(
            shown=len(rows), total=total
        )
        return header + body
    return body


def do_context_read(root, args, session_id=""):
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise ValueError("arguments must be an object")
    files = args.get("files", ["all"])
    limit = args.get("limit", 25)
    scope = args.get("scope", "session")
    if not isinstance(files, list):
        raise ValueError("files must be an array of string")
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ValueError("limit must be a positive integer")
    if scope not in ("session", "project"):
        raise ValueError("scope must be one of session, project")
    limit = min(limit, 200)
    eff_session = session_id if scope == "session" else None

    order_all = ["goal", "state", "decisions", "log", "user", "universal", "evolution", "pending"]
    valid = order_all + ["summary", "all"]
    for name in files:
        if not isinstance(name, str) or name not in valid:
            raise ValueError("unknown file name: %r. valid names: %s" % (name, ", ".join(valid)))
    if "all" in files:
        files = order_all

    with file_lock(root):
        with open_db(root) as conn:
            chunks = [
                "[memory_root: "
                + root
                + " | session: "
                + (session_id or "default")
                + " | scope: "
                + scope
                + "]"
            ]
            for name in files:
                if name == "goal":
                    if eff_session is not None:
                        row = conn.execute(
                            "SELECT * FROM goals WHERE status = 'active' AND session_id = ? ORDER BY id DESC LIMIT 1",
                            (eff_session,),
                        ).fetchone()
                    else:
                        row = conn.execute(
                            "SELECT * FROM goals WHERE status = 'active' ORDER BY id DESC LIMIT 1"
                        ).fetchone()
                    body = _format_goal_row(row) if row is not None else "(missing)"
                elif name == "state":
                    if eff_session is not None:
                        row = conn.execute(
                            "SELECT * FROM state_snapshots WHERE session_id = ? ORDER BY id DESC LIMIT 1",
                            (eff_session,),
                        ).fetchone()
                    else:
                        row = conn.execute(
                            "SELECT * FROM state_snapshots ORDER BY id DESC LIMIT 1"
                        ).fetchone()
                    body = _format_state_row(row)
                elif name == "decisions":
                    body = _read_ledger_slice(conn, "decision", limit, session_id=eff_session)
                elif name == "log":
                    body = _read_ledger_slice(conn, "log", limit, session_id=eff_session)
                elif name == "user":
                    upath = os.path.join(root, "USER.md")
                    body = read_text(upath) if os.path.exists(upath) else "(missing)"
                elif name == "universal":
                    body = _format_universal_context(conn)
                elif name == "evolution":
                    if eff_session is not None:
                        rows = conn.execute(
                            "SELECT * FROM (SELECT * FROM evolution_entries WHERE session_id = ? ORDER BY id DESC LIMIT ?) ORDER BY id ASC",
                            (eff_session, limit),
                        ).fetchall()
                    else:
                        rows = conn.execute(
                            "SELECT * FROM (SELECT * FROM evolution_entries ORDER BY id DESC LIMIT ?) ORDER BY id ASC",
                            (limit,),
                        ).fetchall()
                    if not rows:
                        body = "(missing)"
                    else:
                        lines = []
                        for r in rows:
                            tools = json.loads(r["tools_requested_json"])
                            tools_str = ",".join(tools) if tools else "none"
                            outcome_str = r["outcome"] if r["outcome"] else "-"
                            lines.append(
                                "## {ts} | task: {task} | tools: {tools} | decision: {dec} | reason: {reason} | outcome: {out}".format(
                                    ts=r["created_at"],
                                    task=r["task"],
                                    tools=tools_str,
                                    dec=r["decision"],
                                    reason=r["reason"],
                                    out=outcome_str,
                                )
                            )
                        body = "\n".join(lines)
                elif name == "pending":
                    if eff_session is not None:
                        rows = conn.execute(
                            "SELECT * FROM pending_items WHERE status = 'open' AND session_id = ? ORDER BY id ASC",
                            (eff_session,),
                        ).fetchall()
                    else:
                        rows = conn.execute(
                            "SELECT * FROM pending_items WHERE status = 'open' ORDER BY id ASC"
                        ).fetchall()
                    if not rows:
                        body = "# PENDING (empty)"
                    else:
                        body = "\n\n".join(
                            "### {ts} [{cat}] {q}\nwhy: {why}\ncontext: {ctx}".format(
                                ts=r["created_at"],
                                cat=r["category"],
                                q=r["question"],
                                why=r["why"],
                                ctx=r["context"],
                            )
                            for r in rows
                        )
                elif name == "summary":
                    body = _build_summary(conn, root, recent_limit=min(limit, 10), session_id=eff_session)
                else:
                    body = "(missing)"
                chunks.append("===== " + name + " =====\n" + body.rstrip())
            return "\n\n".join(chunks) + "\n"


def do_ledger_append(root, args, session_id=""):
    if not isinstance(args, dict):
        raise ValueError("arguments must be an object")
    if "kind" not in args:
        raise ValueError("missing required argument: kind")
    if "text" not in args:
        raise ValueError("missing required argument: text")
    kind = args["kind"]
    text = args["text"]
    evidence = args.get("evidence", "")
    agent = args.get("agent", "")
    why = args.get("why", "")
    status = args.get("status", "ok")
    tags = args.get("tags", [])
    parent_id = args.get("parent_id", None)

    if kind not in VALID_KINDS:
        raise ValueError("kind must be one of " + ", ".join(VALID_KINDS))
    if not isinstance(text, str) or not text.strip():
        raise ValueError("text must be a non-empty string")
    if not isinstance(evidence, str):
        raise ValueError("evidence must be a string")
    if not isinstance(agent, str):
        raise ValueError("agent must be a string")
    if not isinstance(why, str):
        raise ValueError("why must be a string")
    if status not in VALID_STATUSES:
        raise ValueError("status must be one of " + ", ".join(VALID_STATUSES))
    if not isinstance(tags, list) or any(not isinstance(t, str) for t in tags):
        raise ValueError("tags must be an array of string")
    if parent_id is not None and (not isinstance(parent_id, int) or isinstance(parent_id, bool)):
        raise ValueError("parent_id must be an integer or null")

    ts = iso_now()
    with file_lock(root):
        with open_db(root) as conn:
            goal_id = _active_goal_id(conn, session_id)
            if parent_id is not None:
                exists = conn.execute(
                    "SELECT 1 FROM ledger_entries WHERE id = ?", (parent_id,)
                ).fetchone()
                if exists is None:
                    raise ValueError("parent_id %d does not exist" % parent_id)
            conn.execute("BEGIN")
            try:
                cur = conn.execute(
                    """
                    INSERT INTO ledger_entries
                        (kind, agent, summary, why, evidence, status, tags_json, goal_id, session_id, parent_entry_id, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        kind,
                        agent.strip(),
                        text.strip(),
                        why.strip(),
                        evidence.strip(),
                        status,
                        json.dumps(tags),
                        goal_id,
                        session_id,
                        parent_id,
                        ts,
                    ),
                )
                entry_id = cur.lastrowid
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            _sync_ledger_md(conn, root, "decision" if kind == "decision" else "log", session_id)
    return "APPENDED id={id} kind={kind} status={status} root={root} session={sess}".format(
        id=entry_id, kind=kind, status=status, root=root, sess=(session_id or "default")
    )


def _fts_query_expr(raw_query):
    tokens = re.findall(r"[A-Za-z0-9_]+", raw_query)
    if not tokens:
        return None
    return " AND ".join('"' + t + '"' for t in tokens)


def do_ledger_query(root, args, session_id=""):
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise ValueError("arguments must be an object")
    query = args.get("query", "")
    kind = args.get("kind", "")
    agent = args.get("agent", "")
    status = args.get("status", "")
    q_session = args.get("session_id", "")
    scope = args.get("scope", "session")
    since = args.get("since", "")
    limit = args.get("limit", 20)

    for k, val in (("query", query), ("kind", kind), ("agent", agent), ("status", status), ("session_id", q_session), ("since", since)):
        if not isinstance(val, str):
            raise ValueError(k + " must be a string")
    if scope not in ("session", "project"):
        raise ValueError("scope must be one of session, project")
    if kind and kind not in VALID_KINDS:
        raise ValueError("kind must be one of " + ", ".join(VALID_KINDS))
    if status and status not in VALID_STATUSES:
        raise ValueError("status must be one of " + ", ".join(VALID_STATUSES))
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ValueError("limit must be a positive integer")
    limit = min(limit, 200)

    where = []
    params = []
    use_fts = False
    fts_expr = _fts_query_expr(query) if query.strip() else None

    if kind:
        where.append("e.kind = ?")
        params.append(kind)
    if agent:
        where.append("e.agent = ?")
        params.append(agent)
    if status:
        where.append("e.status = ?")
        params.append(status)
    if q_session:
        where.append("e.session_id = ?")
        params.append(q_session)
    elif scope == "session":
        where.append("e.session_id = ?")
        params.append(session_id)
    if since:
        where.append("e.created_at >= ?")
        params.append(since)

    with file_lock(root):
        with open_db(root) as conn:
            rows = []
            if fts_expr:
                use_fts = True
                fts_where = ["ledger_fts MATCH ?"] + where
                fts_params = [fts_expr] + params + [limit]
                sql = (
                    "SELECT e.* FROM ledger_entries e "
                    "JOIN ledger_fts ON ledger_fts.rowid = e.id "
                    "WHERE " + " AND ".join(fts_where) + " "
                    "ORDER BY e.id DESC LIMIT ?"
                )
                rows = conn.execute(sql, fts_params).fetchall()
            if not rows and query.strip():
                like_val = "%" + query.strip() + "%"
                like_where = ["(e.summary LIKE ? OR e.why LIKE ? OR e.evidence LIKE ? OR e.agent LIKE ?)"] + where
                like_params = [like_val, like_val, like_val, like_val] + params + [limit]
                sql = (
                    "SELECT e.* FROM ledger_entries e "
                    "WHERE " + " AND ".join(like_where) + " "
                    "ORDER BY e.id DESC LIMIT ?"
                )
                rows = conn.execute(sql, like_params).fetchall()
            elif not use_fts:
                clause = ("WHERE " + " AND ".join(where)) if where else ""
                sql = "SELECT e.* FROM ledger_entries e " + clause + " ORDER BY e.id DESC LIMIT ?"
                rows = conn.execute(sql, params + [limit]).fetchall()

    if not rows:
        return "NO_LEDGER_MATCHES root=" + root
    ordered = list(reversed(rows))
    header = "[memory_root: {root} | matches: {cnt}]".format(root=root, cnt=len(ordered))
    return header + "\n\n" + "\n\n".join(_format_ledger_entry(r) for r in ordered) + "\n"


def _build_summary(conn, root, recent_limit=10, session_id=""):
    if session_id is not None:
        goal = conn.execute(
            "SELECT id, user_ask, approved, created_at FROM goals WHERE status = 'active' AND session_id = ? ORDER BY id DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        state = conn.execute(
            "SELECT current_step, next_step, updated_at FROM state_snapshots WHERE session_id = ? ORDER BY id DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        open_pending = conn.execute(
            "SELECT COUNT(*) FROM pending_items WHERE status = 'open' AND session_id = ?",
            (session_id,),
        ).fetchone()[0]
        total_entries = conn.execute(
            "SELECT COUNT(*) FROM ledger_entries WHERE session_id = ?",
            (session_id,),
        ).fetchone()[0]
        by_kind = conn.execute(
            "SELECT kind, COUNT(*) AS c FROM ledger_entries WHERE session_id = ? GROUP BY kind ORDER BY c DESC",
            (session_id,),
        ).fetchall()
        by_agent = conn.execute(
            "SELECT COALESCE(NULLIF(agent, ''), 'unknown') AS ag, COUNT(*) AS c FROM ledger_entries WHERE session_id = ? GROUP BY ag ORDER BY c DESC",
            (session_id,),
        ).fetchall()
        recent = conn.execute(
            "SELECT * FROM (SELECT * FROM ledger_entries WHERE session_id = ? ORDER BY id DESC LIMIT ?) ORDER BY id ASC",
            (session_id, recent_limit),
        ).fetchall()
    else:
        goal = conn.execute(
            "SELECT id, user_ask, approved, created_at FROM goals WHERE status = 'active' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        state = conn.execute(
            "SELECT current_step, next_step, updated_at FROM state_snapshots ORDER BY id DESC LIMIT 1"
        ).fetchone()
        open_pending = conn.execute(
            "SELECT COUNT(*) FROM pending_items WHERE status = 'open'"
        ).fetchone()[0]
        total_entries = conn.execute("SELECT COUNT(*) FROM ledger_entries").fetchone()[0]
        by_kind = conn.execute(
            "SELECT kind, COUNT(*) AS c FROM ledger_entries GROUP BY kind ORDER BY c DESC"
        ).fetchall()
        by_agent = conn.execute(
            "SELECT COALESCE(NULLIF(agent, ''), 'unknown') AS ag, COUNT(*) AS c FROM ledger_entries GROUP BY ag ORDER BY c DESC"
        ).fetchall()
        recent = conn.execute(
            "SELECT * FROM (SELECT * FROM ledger_entries ORDER BY id DESC LIMIT ?) ORDER BY id ASC",
            (recent_limit,),
        ).fetchall()

    lines = [
        "memory_root: " + root,
        "session: " + (session_id if session_id is not None else "all"),
        "db_path: " + os.path.join(root, "ledger.db"),
        "active_goal: " + (
            "#{id} ({app}) {ask}".format(
                id=goal["id"], app=goal["approved"], ask=goal["user_ask"].splitlines()[0][:160]
            )
            if goal is not None
            else "NO_GOAL_SET"
        ),
        "latest_state: " + (
            "{step} (updated {ts})".format(step=state["current_step"], ts=state["updated_at"])
            if state is not None
            else "NO_STATE"
        ),
        "open_pending: " + str(open_pending),
        "universal_pages: " + str(conn.execute("SELECT COUNT(*) FROM universal_pages").fetchone()[0]),
        "total_ledger_entries: " + str(total_entries),
        "by_kind: " + (", ".join("{0}={1}".format(r["kind"], r["c"]) for r in by_kind) or "none"),
        "by_agent: " + (", ".join("{0}={1}".format(r["ag"], r["c"]) for r in by_agent) or "none"),
    ]
    if recent:
        lines.append("")
        lines.append("recent_entries:")
        for r in recent:
            lines.append(_format_ledger_entry(r))
    return "\n".join(lines) + "\n"


def do_ledger_summary(root, args, session_id=""):
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise ValueError("arguments must be an object")
    recent_limit = args.get("recent_limit", 10)
    scope = args.get("scope", "session")
    if not isinstance(recent_limit, int) or isinstance(recent_limit, bool) or recent_limit < 1:
        raise ValueError("recent_limit must be a positive integer")
    if scope not in ("session", "project"):
        raise ValueError("scope must be one of session, project")
    recent_limit = min(recent_limit, 50)
    eff_session = session_id if scope == "session" else None
    with file_lock(root):
        with open_db(root) as conn:
            return _build_summary(conn, root, recent_limit=recent_limit, session_id=eff_session)


def do_evolution_search(root, args, session_id=""):
    if not isinstance(args, dict):
        raise ValueError("arguments must be an object")
    if "query" not in args:
        raise ValueError("missing required argument: query")
    query = args["query"]
    limit = args.get("limit", 5)
    scope = args.get("scope", "session")
    if not isinstance(query, str):
        raise ValueError("query must be a string")
    if not isinstance(limit, int) or isinstance(limit, bool):
        raise ValueError("limit must be an int")
    if scope not in ("session", "project"):
        raise ValueError("scope must be one of session, project")

    with file_lock(root):
        with open_db(root) as conn:
            if scope == "session":
                rows = conn.execute(
                    "SELECT * FROM evolution_entries WHERE session_id = ? ORDER BY id ASC",
                    (session_id,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM evolution_entries ORDER BY id ASC").fetchall()
    if not rows:
        return "NO_EVOLUTION_ENTRIES"

    qtokens = set(re.findall(r"[a-z0-9]+", query.lower()))
    scored = []
    for idx, r in enumerate(rows):
        tools = json.loads(r["tools_requested_json"])
        tools_str = ",".join(tools) if tools else "none"
        outcome_str = r["outcome"] if r["outcome"] else "-"
        entry = "## {ts} | task: {task} | tools: {tools} | decision: {dec} | reason: {reason} | outcome: {out}".format(
            ts=r["created_at"],
            task=r["task"],
            tools=tools_str,
            dec=r["decision"],
            reason=r["reason"],
            out=outcome_str,
        )
        etokens = set(re.findall(r"[a-z0-9]+", entry.lower()))
        score = len(qtokens & etokens)
        scored.append((score, idx, entry))
    scored.sort(key=lambda t: (-t[0], t[1]))
    top = scored[:limit] if limit >= 0 else []
    if not top:
        return "NO_EVOLUTION_ENTRIES"
    return "\n\n".join(str(score) + " | " + entry for score, _, entry in top)


def do_evolution_record(root, args, session_id=""):
    if not isinstance(args, dict):
        raise ValueError("arguments must be an object")
    for k in ("task", "decision", "reason"):
        if k not in args:
            raise ValueError("missing required argument: " + k)
    task = args["task"]
    decision = args["decision"]
    reason = args["reason"]
    tools_requested = args.get("tools_requested", [])
    outcome = args.get("outcome", "")
    if not isinstance(task, str):
        raise ValueError("task must be a string")
    if decision not in ("allowed", "denied", "mixed", "none"):
        raise ValueError("decision must be one of allowed, denied, mixed, none")
    if not isinstance(reason, str):
        raise ValueError("reason must be a string")
    if not isinstance(tools_requested, list) or any(not isinstance(t, str) for t in tools_requested):
        raise ValueError("tools_requested must be an array of string")
    if not isinstance(outcome, str):
        raise ValueError("outcome must be a string")

    ts = iso_now()
    with file_lock(root):
        with open_db(root) as conn:
            conn.execute("BEGIN")
            try:
                conn.execute(
                    """
                    INSERT INTO evolution_entries (task, decision, reason, tools_requested_json, outcome, session_id, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (task, decision, reason, json.dumps(tools_requested), outcome, session_id, ts),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            _sync_evolution_md(conn, root, session_id)
    return "EVOLUTION_RECORDED root=" + root + " session=" + (session_id or "default")


def do_pending_add(root, args, session_id=""):
    if not isinstance(args, dict):
        raise ValueError("arguments must be an object")
    for k in ("question", "category"):
        if k not in args:
            raise ValueError("missing required argument: " + k)
    question = args["question"]
    category = args["category"]
    why = args.get("why", "")
    context = args.get("context", "")
    if not isinstance(question, str):
        raise ValueError("question must be a string")
    if category not in ("tool-install", "system", "other"):
        raise ValueError("category must be one of tool-install, system, other")
    if not isinstance(why, str):
        raise ValueError("why must be a string")
    if not isinstance(context, str):
        raise ValueError("context must be a string")

    ts = iso_now()
    with file_lock(root):
        with open_db(root) as conn:
            conn.execute("BEGIN")
            try:
                conn.execute(
                    """
                    INSERT INTO pending_items (category, question, why, context, status, session_id, created_at)
                    VALUES (?, ?, ?, ?, 'open', ?, ?)
                    """,
                    (category, question, why, context, session_id, ts),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            count = conn.execute(
                "SELECT COUNT(*) FROM pending_items WHERE status = 'open' AND session_id = ?",
                (session_id,),
            ).fetchone()[0]
            _sync_pending_md(conn, root, session_id)
    entry = "### {ts} [{cat}] {q}\nwhy: {why}\ncontext: {ctx}\n\ncount: {cnt}".format(
        ts=ts, cat=category, q=question, why=why, ctx=context, cnt=count
    )
    return entry


def do_pending_get(root, args, session_id=""):
    with file_lock(root):
        with open_db(root) as conn:
            rows = conn.execute(
                "SELECT * FROM pending_items WHERE status = 'open' AND session_id = ? ORDER BY id ASC",
                (session_id,),
            ).fetchall()
            if not rows:
                return "NO_PENDING"
            blocks = ["# PENDING (open)"]
            for r in rows:
                blocks.append(
                    "### {ts} [{cat}] {q}\nwhy: {why}\ncontext: {ctx}".format(
                        ts=r["created_at"],
                        cat=r["category"],
                        q=r["question"],
                        why=r["why"],
                        ctx=r["context"],
                    )
                )
            return "\n\n".join(blocks) + "\n"


def do_pending_clear(root, args, session_id=""):
    if not isinstance(args, dict):
        raise ValueError("arguments must be an object")
    if "confirmed_summary" not in args:
        raise ValueError("missing required argument: confirmed_summary")
    confirmed_summary = args["confirmed_summary"]
    if not isinstance(confirmed_summary, str):
        raise ValueError("confirmed_summary must be a string")

    ts = iso_now()
    with file_lock(root):
        sdir = _session_dir(root, session_id)
        ppath = os.path.join(sdir, "PENDING.md")
        with open_db(root) as conn:
            rows = conn.execute(
                "SELECT * FROM pending_items WHERE status = 'open' AND session_id = ? ORDER BY id ASC",
                (session_id,),
            ).fetchall()
            if rows:
                prev_blocks = ["# PENDING (open)"]
                for r in rows:
                    prev_blocks.append(
                        "### {ts} [{cat}] {q}\nwhy: {why}\ncontext: {ctx}".format(
                            ts=r["created_at"],
                            cat=r["category"],
                            q=r["question"],
                            why=r["why"],
                            ctx=r["context"],
                        )
                    )
                result = "\n\n".join(prev_blocks) + "\n"
            else:
                result = "NONE"

            if os.path.exists(ppath) and rows:
                arch = os.path.join(sdir, "archive", "PENDING-" + compact_now() + ".md")
                os.replace(ppath, arch)

            goal_id = _active_goal_id(conn, session_id)
            conn.execute("BEGIN")
            try:
                conn.execute(
                    "UPDATE pending_items SET status = 'cleared', confirmed_summary = ?, cleared_at = ? WHERE status = 'open' AND session_id = ?",
                    (confirmed_summary, ts, session_id),
                )
                conn.execute(
                    """
                    INSERT INTO ledger_entries (kind, agent, summary, why, evidence, status, tags_json, goal_id, session_id, created_at)
                    VALUES ('log', 'pending', ?, '', '', 'info', '["pending"]', ?, ?, ?)
                    """,
                    ("cleared after compiled confirmation: " + confirmed_summary, goal_id, session_id, ts),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            _sync_pending_md(conn, root, session_id)
            _sync_ledger_md(conn, root, "log", session_id)
    return result


def do_universal_write(root, args, session_id=""):
    if not isinstance(args, dict):
        raise ValueError("arguments must be an object")
    for k in ("title", "content"):
        if k not in args:
            raise ValueError("missing required argument: " + k)
    title = args["title"]
    content = args["content"]
    category = args.get("category", "rules")
    slug_arg = args.get("slug", "")
    mode = args.get("mode", "replace")
    pinned = args.get("pinned", True)
    agent = args.get("agent", "")

    if not isinstance(title, str) or not title.strip():
        raise ValueError("title must be a non-empty string")
    if not isinstance(content, str) or not content.strip():
        raise ValueError("content must be a non-empty string")
    if not isinstance(category, str) or not category.strip():
        raise ValueError("category must be a non-empty string")
    if not isinstance(slug_arg, str):
        raise ValueError("slug must be a string")
    if mode not in ("replace", "append"):
        raise ValueError("mode must be one of replace, append")
    if not isinstance(pinned, bool):
        raise ValueError("pinned must be a boolean")
    if not isinstance(agent, str):
        raise ValueError("agent must be a string")

    title = title.strip()
    category = category.strip()
    agent = agent.strip()
    slug = _slugify(slug_arg.strip()) if slug_arg.strip() else _slugify(title)
    ts = iso_now()

    with file_lock(root):
        with open_db(root) as conn:
            existing = conn.execute(
                "SELECT * FROM universal_pages WHERE slug = ? OR lower(title) = lower(?)",
                (slug, title),
            ).fetchone()
            conn.execute("BEGIN")
            try:
                if existing is not None:
                    slug = existing["slug"]
                    new_content = (
                        existing["content"].rstrip() + "\n\n" + content.strip()
                        if mode == "append" and existing["content"].strip()
                        else content.strip()
                    )
                    conn.execute(
                        """
                        UPDATE universal_pages
                        SET title = ?, category = ?, content = ?, pinned = ?, agent = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (title, category, new_content, 1 if pinned else 0, agent or existing["agent"], ts, existing["id"]),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO universal_pages (slug, title, category, content, pinned, agent, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (slug, title, category, content.strip(), 1 if pinned else 0, agent, ts, ts),
                    )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            _sync_universal_md(conn, root, slug=slug)
    return "UNIVERSAL_PAGE_SAVED slug={slug} title={title} category={cat} mode={mode} pinned={pin} root={root}".format(
        slug=slug, title=title, cat=category, mode=mode, pin=("true" if pinned else "false"), root=root
    )


def do_universal_read(root, args, session_id=""):
    if not isinstance(args, dict):
        raise ValueError("arguments must be an object")
    key = args.get("title_or_slug", "") or args.get("slug", "") or args.get("title", "")
    if not isinstance(key, str) or not key.strip():
        raise ValueError("missing required argument: title_or_slug")
    key = key.strip()
    slug_guess = _slugify(key)
    with file_lock(root):
        with open_db(root) as conn:
            row = conn.execute(
                "SELECT * FROM universal_pages WHERE slug = ? OR slug = ? OR lower(title) = lower(?)",
                (key, slug_guess, key),
            ).fetchone()
            if row is None:
                return "NO_SUCH_PAGE key=" + key
            return _format_universal_page(row)


def do_universal_list(root, args, session_id=""):
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise ValueError("arguments must be an object")
    category = args.get("category", "")
    pinned_only = args.get("pinned_only", False)
    if not isinstance(category, str):
        raise ValueError("category must be a string")
    if not isinstance(pinned_only, bool):
        raise ValueError("pinned_only must be a boolean")

    where = []
    params = []
    if category.strip():
        where.append("category = ?")
        params.append(category.strip())
    if pinned_only:
        where.append("pinned = 1")
    clause = ("WHERE " + " AND ".join(where)) if where else ""

    with file_lock(root):
        with open_db(root) as conn:
            rows = conn.execute(
                "SELECT slug, title, category, pinned, agent, updated_at, length(content) AS chars "
                "FROM universal_pages " + clause + " ORDER BY pinned DESC, updated_at DESC, id DESC",
                params,
            ).fetchall()
    if not rows:
        return "NO_UNIVERSAL_PAGES root=" + root
    lines = ["[memory_root: {root} | universal_pages: {cnt}]".format(root=root, cnt=len(rows))]
    for r in rows:
        pin = "[PINNED] " if r["pinned"] else ""
        lines.append(
            "- {pin}{title} (slug={slug}, category={cat}, chars={chars}, updated={upd}, agent={ag})".format(
                pin=pin,
                title=r["title"],
                slug=r["slug"],
                cat=r["category"],
                chars=r["chars"],
                upd=r["updated_at"],
                ag=r["agent"] or "-",
            )
        )
    return "\n".join(lines) + "\n"


def do_universal_search(root, args, session_id=""):
    if not isinstance(args, dict):
        raise ValueError("arguments must be an object")
    query = args.get("query", "")
    category = args.get("category", "")
    limit = args.get("limit", 10)
    if not isinstance(query, str) or not query.strip():
        raise ValueError("query must be a non-empty string")
    if not isinstance(category, str):
        raise ValueError("category must be a string")
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ValueError("limit must be a positive integer")
    limit = min(limit, 50)

    where = []
    params = []
    if category.strip():
        where.append("p.category = ?")
        params.append(category.strip())
    fts_expr = _fts_query_expr(query)

    with file_lock(root):
        with open_db(root) as conn:
            rows = []
            if fts_expr:
                fts_where = ["universal_pages_fts MATCH ?"] + where
                rows = conn.execute(
                    "SELECT p.* FROM universal_pages p "
                    "JOIN universal_pages_fts ON universal_pages_fts.rowid = p.id "
                    "WHERE " + " AND ".join(fts_where) + " "
                    "ORDER BY p.pinned DESC, p.updated_at DESC LIMIT ?",
                    [fts_expr] + params + [limit],
                ).fetchall()
            if not rows:
                like_val = "%" + query.strip() + "%"
                like_where = ["(p.title LIKE ? OR p.category LIKE ? OR p.content LIKE ?)"] + where
                rows = conn.execute(
                    "SELECT p.* FROM universal_pages p "
                    "WHERE " + " AND ".join(like_where) + " "
                    "ORDER BY p.pinned DESC, p.updated_at DESC LIMIT ?",
                    [like_val, like_val, like_val] + params + [limit],
                ).fetchall()
    if not rows:
        return "NO_UNIVERSAL_MATCHES root=" + root
    return "\n\n---\n\n".join(_format_universal_page(r).rstrip() for r in rows) + "\n"


def do_universal_delete(root, args, session_id=""):
    if not isinstance(args, dict):
        raise ValueError("arguments must be an object")
    key = args.get("title_or_slug", "") or args.get("slug", "") or args.get("title", "")
    if not isinstance(key, str) or not key.strip():
        raise ValueError("missing required argument: title_or_slug")
    key = key.strip()
    slug_guess = _slugify(key)

    with file_lock(root):
        udir = _universal_dir(root)
        with open_db(root) as conn:
            row = conn.execute(
                "SELECT * FROM universal_pages WHERE slug = ? OR slug = ? OR lower(title) = lower(?)",
                (key, slug_guess, key),
            ).fetchone()
            if row is None:
                return "NO_SUCH_PAGE key=" + key
            slug = row["slug"]
            md_path = os.path.join(udir, slug + ".md")
            if os.path.exists(md_path):
                arch = os.path.join(udir, "archive", slug + "-" + compact_now() + ".md")
                os.replace(md_path, arch)
            conn.execute("BEGIN")
            try:
                conn.execute("DELETE FROM universal_pages WHERE id = ?", (row["id"],))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            _sync_universal_md(conn, root)
    return "UNIVERSAL_PAGE_DELETED slug={slug} root={root}".format(slug=slug, root=root)


SCOPE_PROP = {
    "type": "string",
    "enum": ["session", "project"],
    "default": "session",
    "description": "Defaults to 'session' (isolated to the current session + its subagents). Pass 'project' only when explicitly searching across all sessions.",
}

PROJECT_DIR_PROP = {
    "type": "string",
    "description": "Active project working directory path (stores team memory & SQLite ledger in <project_dir>/.memory/ledger.db). Always pass this so each project has its own isolated ledger.",
}

TOOLS = [
    {
        "name": "goal_set",
        "description": "Set the active project goal in SQLite ledger + GOAL.md, archiving any prior active goal.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_ask": {"type": "string"},
                "expansion": {"type": "string"},
                "boundaries": {"type": "array", "items": {"type": "string"}},
                "approved": {"type": "string", "enum": ["pending", "yes", "no"], "default": "pending"},
                "project_dir": PROJECT_DIR_PROP,
            },
            "required": ["user_ask", "expansion", "boundaries"],
        },
    },
    {
        "name": "goal_get",
        "description": "Get the active project's GOAL or NO_GOAL_SET.",
        "inputSchema": {
            "type": "object",
            "properties": {"project_dir": PROJECT_DIR_PROP},
        },
    },
    {
        "name": "state_update",
        "description": "Record a new state checkpoint in SQLite ledger and sync STATE.md.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "current_step": {"type": "string"},
                "done": {"type": "array", "items": {"type": "string"}, "default": []},
                "next_step": {"type": "string", "default": ""},
                "evidence": {"type": "array", "items": {"type": "string"}, "default": []},
                "unverified": {"type": "array", "items": {"type": "string"}, "default": []},
                "project_dir": PROJECT_DIR_PROP,
            },
            "required": ["current_step"],
        },
    },
    {
        "name": "context_read",
        "description": "Read project memory sections (goal, state, decisions, log, user, universal, evolution, pending, summary, all).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "default": ["all"],
                },
                "limit": {"type": "integer", "default": 25},
                "scope": SCOPE_PROP,
                "project_dir": PROJECT_DIR_PROP,
            },
        },
    },
    {
        "name": "ledger_append",
        "description": "Append a structured entry to the project's SQLite ledger (and sync LOG.md or DECISIONS.md).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": list(VALID_KINDS)},
                "text": {"type": "string", "description": "Concise one-line summary of action/decision and result."},
                "evidence": {"type": "string", "default": "", "description": "Observed command output, file:line, URL, or hash."},
                "agent": {"type": "string", "default": "", "description": "Role name of the calling agent (e.g. orchestrator, coder, researcher)."},
                "why": {"type": "string", "default": "", "description": "Rationale (recommended for kind=decision or handoff)."},
                "status": {"type": "string", "enum": list(VALID_STATUSES), "default": "ok"},
                "tags": {"type": "array", "items": {"type": "string"}, "default": []},
                "parent_id": {"type": ["integer", "null"], "default": None},
                "project_dir": PROJECT_DIR_PROP,
            },
            "required": ["kind", "text"],
        },
    },
    {
        "name": "ledger_query",
        "description": "Search and filter the project's SQLite ledger using FTS5 and structured filters.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "default": ""},
                "kind": {"type": "string", "enum": list(VALID_KINDS)},
                "agent": {"type": "string", "default": ""},
                "status": {"type": "string", "enum": list(VALID_STATUSES)},
                "session_id": {"type": "string", "default": ""},
                "since": {"type": "string", "default": ""},
                "limit": {"type": "integer", "default": 20},
                "scope": SCOPE_PROP,
                "project_dir": PROJECT_DIR_PROP,
            },
        },
    },
    {
        "name": "ledger_summary",
        "description": "Get a compact SQLite summary of the project's goal, state, ledger counts, and recent entries.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "recent_limit": {"type": "integer", "default": 10},
                "scope": SCOPE_PROP,
                "project_dir": PROJECT_DIR_PROP,
            },
        },
    },
    {
        "name": "evolution_search",
        "description": "Search evolution precedents by token overlap.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "default": 5},
                "scope": SCOPE_PROP,
                "project_dir": PROJECT_DIR_PROP,
            },
            "required": ["query"],
        },
    },
    {
        "name": "evolution_record",
        "description": "Record a precedent-worthy outcome in SQLite + EVOLUTION.md.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "string"},
                "decision": {"type": "string", "enum": ["allowed", "denied", "mixed", "none"]},
                "reason": {"type": "string"},
                "tools_requested": {"type": "array", "items": {"type": "string"}, "default": []},
                "outcome": {"type": "string", "default": ""},
                "project_dir": PROJECT_DIR_PROP,
            },
            "required": ["task", "decision", "reason"],
        },
    },
    {
        "name": "pending_add",
        "description": "Add an open authorization/system question to SQLite + PENDING.md.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "question": {"type": "string"},
                "category": {"type": "string", "enum": ["tool-install", "system", "other"]},
                "why": {"type": "string", "default": ""},
                "context": {"type": "string", "default": ""},
                "project_dir": PROJECT_DIR_PROP,
            },
            "required": ["question", "category"],
        },
    },
    {
        "name": "pending_get",
        "description": "Get open pending items or NO_PENDING.",
        "inputSchema": {
            "type": "object",
            "properties": {"project_dir": PROJECT_DIR_PROP},
        },
    },
    {
        "name": "pending_clear",
        "description": "Mark open pending items cleared, archive PENDING.md, and log clearance.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "confirmed_summary": {"type": "string"},
                "project_dir": PROJECT_DIR_PROP,
            },
            "required": ["confirmed_summary"],
        },
    },
    {
        "name": "universal_write",
        "description": "Create or update a titled page in the persistent universal ledger (shared across all sessions for rules, constraints, conventions, and architecture).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Human-readable page title (e.g. 'Coding Rules', 'Build Constraints')."},
                "content": {"type": "string", "description": "Markdown body containing rules, constraints, or guidelines."},
                "category": {"type": "string", "default": "rules", "description": "Page category (e.g. rules, constraints, architecture, workflow, conventions)."},
                "slug": {"type": "string", "default": "", "description": "Optional URL-safe identifier; auto-derived from title if omitted."},
                "mode": {"type": "string", "enum": ["replace", "append"], "default": "replace"},
                "pinned": {"type": "boolean", "default": True, "description": "If true, page is automatically included in context_read(files=['universal'|'all'])."},
                "agent": {"type": "string", "default": "", "description": "Role name of the calling agent."},
                "project_dir": PROJECT_DIR_PROP,
            },
            "required": ["title", "content"],
        },
    },
    {
        "name": "universal_read",
        "description": "Read a specific universal ledger page by title or slug.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title_or_slug": {"type": "string"},
                "project_dir": PROJECT_DIR_PROP,
            },
            "required": ["title_or_slug"],
        },
    },
    {
        "name": "universal_list",
        "description": "List all titled pages in the persistent universal ledger.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "category": {"type": "string", "default": ""},
                "pinned_only": {"type": "boolean", "default": False},
                "project_dir": PROJECT_DIR_PROP,
            },
        },
    },
    {
        "name": "universal_search",
        "description": "Search across all universal ledger pages by keyword (FTS5 + substring fallback).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "category": {"type": "string", "default": ""},
                "limit": {"type": "integer", "default": 10},
                "project_dir": PROJECT_DIR_PROP,
            },
            "required": ["query"],
        },
    },
    {
        "name": "universal_delete",
        "description": "Archive and delete a universal ledger page by title or slug.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title_or_slug": {"type": "string"},
                "project_dir": PROJECT_DIR_PROP,
            },
            "required": ["title_or_slug"],
        },
    },
]

HANDLERS = {
    "goal_set": do_goal_set,
    "goal_get": do_goal_get,
    "state_update": do_state_update,
    "context_read": do_context_read,
    "ledger_append": do_ledger_append,
    "ledger_query": do_ledger_query,
    "ledger_summary": do_ledger_summary,
    "evolution_search": do_evolution_search,
    "evolution_record": do_evolution_record,
    "pending_add": do_pending_add,
    "pending_get": do_pending_get,
    "pending_clear": do_pending_clear,
    "universal_write": do_universal_write,
    "universal_read": do_universal_read,
    "universal_list": do_universal_list,
    "universal_search": do_universal_search,
    "universal_delete": do_universal_delete,
}


def handle_message(msg, cli_root=None):
    method = msg.get("method") if isinstance(msg, dict) else None
    has_id = isinstance(msg, dict) and "id" in msg
    req_id = msg.get("id") if isinstance(msg, dict) else None
    if not isinstance(msg, dict) or not isinstance(method, str):
        if has_id:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32600, "message": "Invalid Request"}}
        return None
    if method.startswith("notifications/"):
        return None
    if method == "initialize":
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        pv = params.get("protocolVersion") if isinstance(params, dict) else None
        if not isinstance(pv, str):
            pv = "2024-11-05"
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": pv,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "memory", "version": "2.0.0"},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if not isinstance(params, dict):
            params = {}
        name = params.get("name")
        arguments = params.get("arguments", {})
        if arguments is None:
            arguments = {}
        try:
            if name not in HANDLERS:
                raise ValueError("unknown tool: %r" % (name,))
            eff_root = resolve_memory_root(arguments, cli_root=cli_root)
            meta = params.get("_meta") if isinstance(params, dict) else None
            raw_sid = meta.get("opencode/session-id") if isinstance(meta, dict) else ""
            if not isinstance(raw_sid, str):
                raw_sid = ""
            sid = resolve_root_session_id(raw_sid)
            text = HANDLERS[name](eff_root, arguments, session_id=sid)
            if not isinstance(text, str):
                text = str(text)
            return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": text}]}}
        except Exception as e:
            emsg = str(e) if str(e) else repr(e)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": "Error: " + emsg}], "isError": True},
            }
    if not has_id:
        return None
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "Method not found"}}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=None, help="Optional fallback .memory root if project_dir is omitted")
    args = parser.parse_args()
    cli_root = args.root
    stdin = sys.stdin
    stdout = sys.stdout
    while True:
        line = stdin.readline()
        if line == "":
            break
        if line.strip() == "":
            continue
        try:
            msg = json.loads(line)
        except Exception:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
            stdout.write(json.dumps(resp) + "\n")
            stdout.flush()
            continue
        try:
            resp = handle_message(msg, cli_root=cli_root)
        except Exception as e:
            rid = msg.get("id") if isinstance(msg, dict) and "id" in msg else None
            if rid is None and not (isinstance(msg, dict) and "id" in msg):
                continue
            resp = {"jsonrpc": "2.0", "id": rid, "error": {"code": -32603, "message": "Internal error: " + str(e)}}
        if resp is None:
            continue
        stdout.write(json.dumps(resp) + "\n")
        stdout.flush()


if __name__ == "__main__":
    main()
