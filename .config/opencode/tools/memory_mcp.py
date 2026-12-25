#!/usr/bin/env python3
"""Global Anchor Memory v4 — standalone stdlib-only stdio MCP server.

Single global SQLite + FTS5 database. Zero per-project .memory/ folders,
zero markdown mirror files, zero vectors, zero embeddings, zero external deps.

Architecture:
- One global DB: <OPENCODE_DATA_DIR|XDG_DATA_HOME|~/.local/share/opencode>/anchor-memory/memory.db
  (override with --db <path> or ANCHOR_MEMORY_DB).
- Project Registry (`projects`) -> Session Registry (`sessions` under `project_id`).
- Strict Two-Space Separation:
  1. Project Space (when `project` is passed): task anchor, drift guard,
     evidence-linked verification, append-with-supersedes ledger, and
     automatic time+capacity decay into `archived` (recallable on demand).
  2. Universal Space (when `project` is omitted): concise, slot-limited
     (default 12 active slots) user likes, dislikes, behavior notes, and
     universal facts. Slots expand only with explicit `user_approved=true`.

Research foundations:
- Immutable Spec Anchor & Drift Guard (Progress Drift, ACL 2026; Goal Drift, 2025)
- Evidence-Linked Progress Ledger (no unverified completion claims)
- Append-with-Supersedes Delta Ledger (ACE, arXiv:2510.04618, 2025)
- Reflexion Anti-Repeat Lessons (Reflexion, Shinn et al., 2023)
- Recency + Importance Decay & Spaced Repetition (Generative Agents, 2023; ACT-R)
- Paged Core / Recall / Archive Memory (CoALA, 2023; MemGPT/Letta, 2023)
"""
import argparse
import json
import os
import re
import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime, timezone

PROJECT_KINDS = ("decision", "lesson", "fact", "blocker", "progress")
UNIVERSAL_KINDS = ("like", "dislike", "behavior", "fact", "lesson", "decision")
ALL_KINDS = tuple(dict.fromkeys(PROJECT_KINDS + UNIVERSAL_KINDS))
VALID_OPS = ("lock", "check", "checkpoint", "revise", "close")
VALID_STEP_STATUSES = ("pending", "active", "verified", "unverified", "blocked")

DEFAULT_UNIVERSAL_SLOTS = 12
MAX_UNIVERSAL_SLOTS = 100
DEFAULT_BOOT_CHARS = 2400

MAX_TEXT_LEN = 320
MAX_WHY_LEN = 240
MAX_EVIDENCE_LEN = 240

DECAY_HALF_LIFE_DAYS = {
    "progress": 7.0,
    "blocker": 7.0,
    "fact": 30.0,
    "decision": 45.0,
    "lesson": 60.0,
}

DEFAULT_IMPORTANCE = {
    "progress": 1,
    "blocker": 1,
    "fact": 2,
    "decision": 3,
    "lesson": 3,
    "like": 2,
    "dislike": 2,
    "behavior": 3,
}

ACTIVE_CAPS_PER_KIND = {
    "progress": 8,
    "blocker": 8,
    "fact": 20,
    "decision": 12,
    "lesson": 12,
}

DECAY_ARCHIVE_THRESHOLD = 0.35

STOPWORDS = {
    "a", "an", "the", "and", "or", "but", "if", "then", "else", "for", "of",
    "to", "in", "on", "at", "by", "with", "from", "as", "is", "are", "was",
    "were", "be", "been", "being", "it", "its", "this", "that", "these",
    "those", "do", "does", "did", "not", "no", "never", "dont", "don't",
    "avoid", "without", "keep", "only", "must", "should", "can", "will",
    "make", "use", "using", "into", "over", "under", "about", "any", "all",
    "my", "our", "your", "user", "task", "file", "files", "code", "change",
    "changes", "edit", "edits", "touch", "modify", "update", "run",
}

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    path TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    last_active_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    project_id INTEGER REFERENCES projects(id),
    created_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sessions_sid ON sessions(session_id);
CREATE INDEX IF NOT EXISTS idx_sessions_proj ON sessions(project_id, last_seen_at DESC);

CREATE TABLE IF NOT EXISTS anchors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id),
    goal TEXT NOT NULL,
    done_when_json TEXT NOT NULL DEFAULT '[]',
    boundaries_json TEXT NOT NULL DEFAULT '[]',
    steps_json TEXT NOT NULL DEFAULT '[]',
    next_action TEXT NOT NULL DEFAULT '',
    blockers_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'closed')),
    close_note TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    closed_at TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_anchors_proj_status ON anchors(project_id, status, id DESC);

CREATE TABLE IF NOT EXISTS anchor_revisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id),
    anchor_id INTEGER NOT NULL REFERENCES anchors(id),
    op TEXT NOT NULL,
    reason TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    session_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER REFERENCES projects(id),
    anchor_id INTEGER REFERENCES anchors(id),
    kind TEXT NOT NULL CHECK(kind IN ('decision','lesson','fact','blocker','progress','like','dislike','behavior')),
    slug TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL,
    why TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '',
    verified INTEGER NOT NULL DEFAULT 0,
    importance INTEGER NOT NULL DEFAULT 2 CHECK(importance IN (1, 2, 3)),
    pinned INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'archived', 'superseded')),
    supersedes_id INTEGER,
    session_id TEXT NOT NULL DEFAULT '',
    access_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    last_accessed_at TEXT NOT NULL,
    archived_at TEXT NOT NULL DEFAULT '',
    archive_reason TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_entries_scope_status ON entries(project_id, status, kind, id DESC);
CREATE INDEX IF NOT EXISTS idx_entries_slug ON entries(project_id, slug, status, id DESC);
CREATE INDEX IF NOT EXISTS idx_entries_anchor ON entries(anchor_id, status, id DESC);

CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts USING fts5(
    slug,
    text,
    why,
    evidence,
    kind,
    content='entries',
    content_rowid='id'
);

CREATE TRIGGER IF NOT EXISTS entries_ai AFTER INSERT ON entries BEGIN
    INSERT INTO entries_fts(rowid, slug, text, why, evidence, kind)
    VALUES (new.id, new.slug, new.text, new.why, new.evidence, new.kind);
END;

CREATE TRIGGER IF NOT EXISTS entries_ad AFTER DELETE ON entries BEGIN
    INSERT INTO entries_fts(entries_fts, rowid, slug, text, why, evidence, kind)
    VALUES ('delete', old.id, old.slug, old.text, old.why, old.evidence, old.kind);
END;

CREATE TRIGGER IF NOT EXISTS entries_au AFTER UPDATE ON entries BEGIN
    INSERT INTO entries_fts(entries_fts, rowid, slug, text, why, evidence, kind)
    VALUES ('delete', old.id, old.slug, old.text, old.why, old.evidence, old.kind);
    INSERT INTO entries_fts(rowid, slug, text, why, evidence, kind)
    VALUES (new.id, new.slug, new.text, new.why, new.evidence, new.kind);
END;
"""


def _now_dt():
    return datetime.now(timezone.utc)


def _fmt_dt(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _now():
    return _fmt_dt(_now_dt())


def _parse_dt(iso):
    if not iso:
        return _now_dt()
    try:
        return datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return _now_dt()


def _age_label(iso):
    delta_s = max(0.0, (_now_dt() - _parse_dt(iso)).total_seconds())
    if delta_s < 3600:
        return f"{int(delta_s // 60)}m ago"
    if delta_s < 86400:
        return f"{int(delta_s // 3600)}h ago"
    return f"{int(delta_s // 86400)}d ago"


def _clean(val, max_len, field_name):
    if val is None:
        return ""
    if not isinstance(val, str):
        raise ValueError(f"{field_name} must be a string")
    s = " ".join(val.strip().split())
    return (s[: max_len - 1] + "…") if len(s) > max_len else s


def _clean_list(val, field_name, max_items=12, max_item_len=160):
    if val is None:
        return []
    if not isinstance(val, list):
        raise ValueError(f"{field_name} must be a list of strings")
    out = []
    for item in val[:max_items]:
        s = _clean(str(item), max_item_len, field_name)
        if s:
            out.append(s)
    return out


def _slugify(text):
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:64]


def _keywords(text):
    toks = re.findall(r"[a-zA-Z0-9_./:-]{2,}", (text or "").lower())
    return {
        t.strip(".,;:!?()[]{}\"'`")
        for t in toks
        if len(t.strip(".,;:!?()[]{}\"'`")) >= 2 and t.strip(".,;:!?()[]{}\"'`") not in STOPWORDS
    }


def resolve_db_path(cli_db=None):
    if cli_db:
        return os.path.realpath(os.path.expanduser(cli_db))
    env_db = os.environ.get("ANCHOR_MEMORY_DB", "").strip()
    if env_db:
        return os.path.realpath(os.path.expanduser(env_db))
    for env_var in ("OPENCODE_DATA_DIR", "XDG_DATA_HOME"):
        v = os.environ.get(env_var, "").strip()
        if v:
            return os.path.join(os.path.realpath(os.path.expanduser(v)), "anchor-memory", "memory.db")
    return os.path.join(os.path.expanduser("~"), ".local", "share", "opencode", "anchor-memory", "memory.db")


@contextmanager
def _connect(db_path):
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        conn.executescript(SCHEMA_SQL)
        conn.execute(
            "INSERT OR IGNORE INTO meta (key, value) VALUES ('universal_slot_limit', ?)",
            (str(DEFAULT_UNIVERSAL_SLOTS),),
        )
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _get_slot_limit(conn):
    row = conn.execute("SELECT value FROM meta WHERE key='universal_slot_limit'").fetchone()
    try:
        return max(1, min(MAX_UNIVERSAL_SLOTS, int(row["value"]))) if row else DEFAULT_UNIVERSAL_SLOTS
    except Exception:
        return DEFAULT_UNIVERSAL_SLOTS


def _set_slot_limit(conn, new_limit):
    clamped = max(1, min(MAX_UNIVERSAL_SLOTS, int(new_limit)))
    conn.execute(
        "INSERT INTO meta (key, value) VALUES ('universal_slot_limit', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(clamped),),
    )
    return clamped


def _register_session(conn, session_id, project_id):
    sid = (session_id or "").strip()[:120]
    if not sid:
        return
    now = _now()
    if project_id is None:
        row = conn.execute(
            "SELECT id FROM sessions WHERE session_id=? AND project_id IS NULL LIMIT 1", (sid,)
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT id FROM sessions WHERE session_id=? AND project_id=? LIMIT 1", (sid, project_id)
        ).fetchone()
    if row:
        conn.execute("UPDATE sessions SET last_seen_at=? WHERE id=?", (now, row["id"]))
    else:
        conn.execute(
            "INSERT INTO sessions (session_id, project_id, created_at, last_seen_at) VALUES (?, ?, ?, ?)",
            (sid, project_id, now, now),
        )


def _get_or_create_project(conn, project_name, project_path="", create=True, session_id=""):
    raw = (project_name or "").strip()
    if not raw:
        return None
    slug = _slugify(raw)
    if not slug:
        raise ValueError("project name must contain alphanumeric characters")
    now = _now()
    row = conn.execute("SELECT * FROM projects WHERE slug=? LIMIT 1", (slug,)).fetchone()
    if row:
        if project_path and project_path != row["path"]:
            conn.execute(
                "UPDATE projects SET path=?, last_active_at=? WHERE id=?",
                (_clean(project_path, 240, "project_path"), now, row["id"]),
            )
        else:
            conn.execute("UPDATE projects SET last_active_at=? WHERE id=?", (now, row["id"]))
        row = conn.execute("SELECT * FROM projects WHERE id=?", (row["id"],)).fetchone()
    elif create:
        cur = conn.execute(
            "INSERT INTO projects (slug, display_name, path, created_at, last_active_at) VALUES (?, ?, ?, ?, ?)",
            (slug, _clean(raw, 80, "project"), _clean(project_path, 240, "project_path"), now, now),
        )
        row = conn.execute("SELECT * FROM projects WHERE id=?", (cur.lastrowid,)).fetchone()
    else:
        return None
    _register_session(conn, session_id, row["id"])
    return row


def _retention_score(row, now_dt=None):
    if now_dt is None:
        now_dt = _now_dt()
    half_life = DECAY_HALF_LIFE_DAYS.get(row["kind"], 30.0)
    last_dt = _parse_dt(row["last_accessed_at"] or row["created_at"])
    age_days = max(0.0, (now_dt - last_dt).total_seconds() / 86400.0)
    # Mild spaced-repetition boost from recalls (capped at +0.6)
    recall_boost = min(0.6, 0.1 * max(0, int(row["access_count"] or 0)))
    eff_importance = float(row["importance"] or 2) + recall_boost
    return eff_importance * (0.5 ** (age_days / half_life))


def _decay_project(conn, project_id):
    """Deterministic time + capacity decay sweep; moves stale entries to 'archived'."""
    now_dt = _now_dt()
    now_s = _fmt_dt(now_dt)
    archived = 0
    rows = conn.execute(
        "SELECT id, kind, importance, pinned, access_count, created_at, last_accessed_at "
        "FROM entries WHERE project_id=? AND status='active' AND pinned=0",
        (project_id,),
    ).fetchall()

    # 1. Time decay sweep
    survivors_by_kind = {}
    for r in rows:
        score = _retention_score(r, now_dt)
        if score < DECAY_ARCHIVE_THRESHOLD:
            conn.execute(
                "UPDATE entries SET status='archived', archived_at=?, archive_reason='time_decay' WHERE id=?",
                (now_s, r["id"]),
            )
            archived += 1
        else:
            survivors_by_kind.setdefault(r["kind"], []).append((score, r["id"]))

    # 2. Capacity pressure sweep (keep highest-retention entries per kind)
    for kind, items in survivors_by_kind.items():
        cap = ACTIVE_CAPS_PER_KIND.get(kind, 16)
        if len(items) <= cap:
            continue
        items.sort(key=lambda x: (x[0], x[1]))  # lowest score / oldest id first
        overflow = len(items) - cap
        for _, eid in items[:overflow]:
            conn.execute(
                "UPDATE entries SET status='archived', archived_at=?, archive_reason='capacity' WHERE id=?",
                (now_s, eid),
            )
            archived += 1
    return archived


def _normalize_items(items, key="text"):
    out = []
    for i, it in enumerate(items or [], 1):
        if isinstance(it, dict):
            text = _clean(str(it.get(key) or it.get("label") or it.get("title") or ""), 160, key)
            if not text:
                continue
            status = str(it.get("status") or "pending").lower()
            if status not in VALID_STEP_STATUSES:
                status = "pending"
            ev = _clean(str(it.get("evidence") or ""), MAX_EVIDENCE_LEN, "evidence")
            if status == "verified" and not ev:
                status = "unverified"
            out.append({"id": int(it.get("id") or i), key: text, "status": status, "evidence": ev})
        else:
            text = _clean(str(it), 160, key)
            if text:
                out.append({"id": i, key: text, "status": "pending", "evidence": ""})
    return out


_STATUS_ALIASES = {
    "done": "verified",
    "complete": "verified",
    "completed": "verified",
    "passed": "verified",
}


def _update_item_list(raw_json, updates, key="text"):
    items = json.loads(raw_json)
    warnings = []
    allowed_keys = {"id", "status", "evidence", key}
    by_id = {int(it["id"]): it for it in items}
    for upd in updates or []:
        if not isinstance(upd, dict):
            continue
        unknown = sorted(set(upd.keys()) - allowed_keys)
        if unknown:
            raise ValueError(f"unknown update field(s) {unknown}; allowed: {sorted(allowed_keys)}")
        uid = upd.get("id")
        if uid is None or int(uid) not in by_id:
            warnings.append(f"unknown item id: {uid}")
            continue
        item = by_id[int(uid)]
        if "status" in upd and upd["status"] is not None:
            st = str(upd["status"]).strip().lower()
            st = _STATUS_ALIASES.get(st, st)
            if st not in VALID_STEP_STATUSES:
                raise ValueError(f"invalid status {st!r}; expected one of {VALID_STEP_STATUSES}")
            ev = _clean(upd.get("evidence"), MAX_EVIDENCE_LEN, "evidence") if "evidence" in upd else item.get("evidence", "")
            if st == "verified" and not ev:
                item["status"] = "unverified"
                warnings.append(f"item #{uid} downgraded to unverified (no evidence provided)")
            else:
                item["status"] = st
                if "evidence" in upd:
                    item["evidence"] = ev
        elif "evidence" in upd and upd["evidence"] is not None:
            item["evidence"] = _clean(upd["evidence"], MAX_EVIDENCE_LEN, "evidence")
        if key in upd and upd[key]:
            item[key] = _clean(upd[key], 160, key)
    return items, warnings


def _active_anchor(conn, project_id):
    return conn.execute(
        "SELECT * FROM anchors WHERE project_id=? AND status='active' ORDER BY id DESC LIMIT 1",
        (project_id,),
    ).fetchone()


def _record_revision(conn, project_id, anchor_id, op, reason, snapshot, session_id):
    conn.execute(
        "INSERT INTO anchor_revisions (project_id, anchor_id, op, reason, snapshot_json, session_id, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (project_id, anchor_id, op, reason, json.dumps(snapshot), session_id, _now()),
    )


def _pin_strip(conn, project_row):
    if project_row is None:
        used = conn.execute(
            "SELECT COUNT(*) AS c FROM entries WHERE project_id IS NULL AND status='active'"
        ).fetchone()["c"]
        limit = _get_slot_limit(conn)
        return f"[PIN UNIVERSAL] slots={used}/{limit}"
    pid = project_row["id"]
    row = _active_anchor(conn, pid)
    if not row:
        return f"[PIN {project_row['slug']}] No active anchor."
    dw = json.loads(row["done_when_json"])
    v_n = sum(1 for d in dw if d.get("status") == "verified")
    goal_s = row["goal"][:85] + ("…" if len(row["goal"]) > 85 else "")
    parts = [f"ANCHOR #{row['id']} ({project_row['slug']}): {goal_s}"]
    if dw:
        parts.append(f"done={v_n}/{len(dw)}")
    b_n = len(json.loads(row["boundaries_json"]))
    if b_n:
        parts.append(f"rules={b_n}")
    if row["next_action"]:
        parts.append(f"next={row['next_action'][:55]}")
    parts.append(f"upd={_age_label(row['updated_at'])}")
    return "[PIN] " + " | ".join(parts)


def _format_anchor_block(proj_slug, row):
    dw = json.loads(row["done_when_json"])
    bounds = json.loads(row["boundaries_json"])
    steps = json.loads(row["steps_json"])
    blockers = json.loads(row["blockers_json"])
    out = [f"[ANCHOR #{row['id']} | project={proj_slug} | updated {_age_label(row['updated_at'])}] {row['goal']}"]
    if bounds:
        out.append("BOUNDARIES: " + " | ".join(bounds))
    if dw:
        out.append("DONE_WHEN: " + " ; ".join(
            f"{'✓' if d['status']=='verified' else ('?' if d['status']=='unverified' else '·')}#{d['id']} {d['text']}"
            + (f" ({d['evidence']})" if d.get("evidence") else "")
            for d in dw
        ))
    if steps:
        marks = {"verified": "✓", "active": "▶", "blocked": "!", "unverified": "?"}
        out.append("STEPS: " + " ; ".join(f"{marks.get(s['status'], '·')}#{s['id']} {s['text']}" for s in steps))
    if row["next_action"]:
        out.append(f"NEXT: {row['next_action']}")
    if blockers:
        out.append("BLOCKERS: " + " | ".join(blockers))
    return "\n".join(out)


def _format_universal_block(conn):
    limit = _get_slot_limit(conn)
    rows = conn.execute(
        "SELECT id, kind, slug, text, pinned FROM entries "
        "WHERE project_id IS NULL AND status='active' ORDER BY kind, id DESC"
    ).fetchall()
    used = len(rows)
    header = f"[UNIVERSAL USER MEMORY | slots={used}/{limit}]"
    if not rows:
        return header + "\n_Empty. Save concise user likes, dislikes, behavior notes, or universal prefs via mem_record (no project)._"
    lines = [header]
    for r in rows:
        slug = f"`{r['slug']}`: " if r["slug"] else ""
        pin = " *" if r["pinned"] else ""
        lines.append(f"- u#{r['id']} [{r['kind']}]{pin} {slug}{r['text']}")
    return "\n".join(lines)


def _fts_safe_query(raw):
    toks = [t for t in re.findall(r"[a-zA-Z0-9_]+", (raw or "").strip()) if len(t) >= 2]
    return " AND ".join(f'"{t}"*' for t in toks[:8]) if toks else ""


def do_mem_boot(db_path, args, session_id=""):
    project_arg = (args.get("project") or "").strip() if isinstance(args.get("project"), str) else ""
    project_path = (args.get("project_path") or "").strip() if isinstance(args.get("project_path"), str) else ""
    focus = str(args.get("focus") or "all").lower()
    if focus not in ("all", "decisions", "lessons", "facts", "history", "projects"):
        raise ValueError("focus must be one of: all, decisions, lessons, facts, history, projects")
    include_universal = bool(args.get("include_universal", False))
    max_chars = max(600, min(8000, int(args.get("max_chars") or DEFAULT_BOOT_CHARS)))

    with _connect(db_path) as conn:
        if focus == "projects":
            prows = conn.execute(
                "SELECT p.id, p.slug, p.display_name, p.path, p.last_active_at, "
                "(SELECT COUNT(*) FROM sessions s WHERE s.project_id=p.id) AS sess_n, "
                "(SELECT COUNT(*) FROM entries e WHERE e.project_id=p.id AND e.status='active') AS act_n, "
                "(SELECT COUNT(*) FROM entries e WHERE e.project_id=p.id AND e.status='archived') AS arc_n, "
                "(SELECT goal FROM anchors a WHERE a.project_id=p.id AND a.status='active' ORDER BY a.id DESC LIMIT 1) AS goal "
                "FROM projects p ORDER BY p.last_active_at DESC LIMIT 20"
            ).fetchall()
            if not prows:
                return "[PROJECTS] None registered yet."
            lines = ["[PROJECTS]"]
            for p in prows:
                g = f" | anchor: {p['goal'][:60]}" if p["goal"] else ""
                lines.append(
                    f"- `{p['slug']}` (sessions={p['sess_n']}, active={p['act_n']}, archived={p['arc_n']}, {_age_label(p['last_active_at'])}){g}"
                )
            return "\n".join(lines)[:max_chars]

        # No project passed -> STRICTLY UNIVERSAL SPACE (zero cross-project leakage)
        if not project_arg:
            _register_session(conn, session_id, None)
            text = _format_universal_block(conn)
            return text[:max_chars]

        # Project space (registers project & session under it)
        proj = _get_or_create_project(conn, project_arg, project_path=project_path, create=False, session_id=session_id)
        if not proj:
            base = f"[PROJECT `{_slugify(project_arg)}`] Not registered yet. Call mem_anchor(op='lock', project=...) or mem_record(project=...) to register it."
            if include_universal:
                base += "\n\n" + _format_universal_block(conn)
            return base[:max_chars]

        pid = proj["id"]
        decayed_now = _decay_project(conn, pid)
        sections = []

        if focus == "history":
            closed = conn.execute(
                "SELECT id, goal, close_note, closed_at FROM anchors WHERE project_id=? AND status='closed' ORDER BY id DESC LIMIT 6",
                (pid,),
            ).fetchall()
            revs = conn.execute(
                "SELECT anchor_id, op, reason, created_at FROM anchor_revisions WHERE project_id=? ORDER BY id DESC LIMIT 12",
                (pid,),
            ).fetchall()
            sessions = conn.execute(
                "SELECT session_id, last_seen_at FROM sessions WHERE project_id=? ORDER BY last_seen_at DESC LIMIT 8",
                (pid,),
            ).fetchall()
            if closed:
                sections.append("[CLOSED ANCHORS]\n" + "\n".join(
                    f"- #{r['id']} {r['goal']} ({r['closed_at']}) {r['close_note']}".strip() for r in closed
                ))
            if revs:
                sections.append("[ANCHOR REVISIONS]\n" + "\n".join(
                    f"- anchor#{r['anchor_id']} {r['op']} ({_age_label(r['created_at'])}): {r['reason']}" for r in revs
                ))
            if sessions:
                sections.append("[SESSIONS]\n" + "\n".join(
                    f"- {r['session_id']} ({_age_label(r['last_seen_at'])})" for r in sessions
                ))
            if not sections:
                sections.append(f"[HISTORY `{proj['slug']}`] Empty.")
        else:
            anc = _active_anchor(conn, pid)
            if anc:
                sections.append(_format_anchor_block(proj["slug"], anc))
            else:
                sections.append(f"[ANCHOR | project={proj['slug']}] None active. Lock one with mem_anchor(op='lock', project='{proj['slug']}', goal=...).")

            if focus in ("all", "decisions"):
                rows = conn.execute(
                    "SELECT id, text, why, pinned FROM entries WHERE project_id=? AND status='active' AND kind='decision' ORDER BY pinned DESC, id DESC LIMIT 6",
                    (pid,),
                ).fetchall()
                if rows:
                    sections.append("[DECISIONS]\n" + "\n".join(
                        f"- #{r['id']}{' *' if r['pinned'] else ''} {r['text']}" + (f" (why: {r['why']})" if r["why"] else "")
                        for r in rows
                    ))
            if focus in ("all", "lessons"):
                rows = conn.execute(
                    "SELECT id, text, why, pinned FROM entries WHERE project_id=? AND status='active' AND kind='lesson' ORDER BY pinned DESC, id DESC LIMIT 6",
                    (pid,),
                ).fetchall()
                if rows:
                    sections.append("[LESSONS - DO NOT REPEAT]\n" + "\n".join(
                        f"- #{r['id']}{' *' if r['pinned'] else ''} {r['text']}" + (f" (fix: {r['why']})" if r["why"] else "")
                        for r in rows
                    ))
            if focus == "all":
                rows = conn.execute(
                    "SELECT id, text FROM entries WHERE project_id=? AND status='active' AND kind='blocker' ORDER BY id DESC LIMIT 4",
                    (pid,),
                ).fetchall()
                if rows:
                    sections.append("[OPEN BLOCKERS]\n" + "\n".join(f"- #{r['id']} {r['text']}" for r in rows))
                rows = conn.execute(
                    "SELECT id, text, evidence, verified FROM entries WHERE project_id=? AND status='active' AND kind='progress' ORDER BY id DESC LIMIT 4",
                    (pid,),
                ).fetchall()
                if rows:
                    sections.append("[RECENT PROGRESS]\n" + "\n".join(
                        f"- #{r['id']} [{'verified' if r['verified'] else 'unverified'}] {r['text']}"
                        + (f" ({r['evidence']})" if r["evidence"] else "")
                        for r in rows
                    ))
            if focus in ("all", "facts"):
                rows = conn.execute(
                    "SELECT id, slug, text, verified, pinned FROM entries WHERE project_id=? AND status='active' AND kind='fact' ORDER BY pinned DESC, id DESC LIMIT 10",
                    (pid,),
                ).fetchall()
                if rows:
                    sections.append("[FACTS INDEX]\n" + "\n".join(
                        f"- #{r['id']}{' *' if r['pinned'] else ''} "
                        + (f"`{r['slug']}`: " if r["slug"] else "")
                        + r["text"][:80]
                        + ("" if r["verified"] else " [unverified]")
                        for r in rows
                    ))

            arc_n = conn.execute(
                "SELECT COUNT(*) AS c FROM entries WHERE project_id=? AND status='archived'", (pid,)
            ).fetchone()["c"]
            sess_n = conn.execute(
                "SELECT COUNT(*) AS c FROM sessions WHERE project_id=?", (pid,)
            ).fetchone()["c"]
            meta_line = f"[META] project={proj['slug']} | sessions={sess_n} | archived={arc_n}"
            if decayed_now:
                meta_line += f" (just archived {decayed_now} stale)"
            if arc_n:
                meta_line += " — use mem_recall(include_archived=true) if needed"
            sections.append(meta_line)

        if include_universal:
            sections.append(_format_universal_block(conn))

    text = "\n\n".join(sections)
    if len(text) > max_chars:
        text = text[: max_chars - 44].rstrip() + "\n…[truncated; use mem_recall for details]"
    return text


def do_mem_anchor(db_path, args, session_id=""):
    project_arg = (args.get("project") or "").strip() if isinstance(args.get("project"), str) else ""
    if not project_arg:
        raise ValueError("project is required for mem_anchor (task anchors are strictly per-project, never universal)")
    project_path = (args.get("project_path") or "").strip() if isinstance(args.get("project_path"), str) else ""
    op = str(args.get("op") or "").lower()
    if op not in VALID_OPS:
        raise ValueError(f"op must be one of {VALID_OPS}")

    with _connect(db_path) as conn:
        proj = _get_or_create_project(conn, project_arg, project_path=project_path, create=(op == "lock"), session_id=session_id)
        if not proj:
            raise ValueError(f"Project `{_slugify(project_arg)}` is not registered. Call op='lock' first.")
        pid = proj["id"]
        active = _active_anchor(conn, pid)
        now = _now()

        if op == "lock":
            goal = _clean(args.get("goal"), MAX_TEXT_LEN, "goal")
            if not goal:
                raise ValueError("goal is required for op='lock'")
            reason = _clean(args.get("reason"), MAX_WHY_LEN, "reason")
            if active and not reason:
                raise ValueError(
                    f"Active anchor #{active['id']} already exists on `{proj['slug']}` ({active['goal'][:80]}). "
                    "Do not silently overwrite goals! Use op='revise' with reason, op='close' first, or pass explicit reason."
                )
            dw = _normalize_items(args.get("done_when"))
            bounds = _clean_list(args.get("boundaries"), "boundaries")
            steps = _normalize_items(args.get("steps"))
            nxt = _clean(args.get("next_action"), 200, "next_action")
            blockers = _clean_list(args.get("blockers"), "blockers", max_items=8)

            if active:
                conn.execute(
                    "UPDATE anchors SET status='closed', close_note=?, closed_at=?, updated_at=? WHERE id=?",
                    (f"replaced: {reason}", now, now, active["id"]),
                )
                _record_revision(conn, pid, active["id"], "replaced", reason, dict(active), session_id)

            cur = conn.execute(
                "INSERT INTO anchors (project_id, goal, done_when_json, boundaries_json, steps_json, next_action, blockers_json, "
                "status, session_id, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)",
                (pid, goal, json.dumps(dw), json.dumps(bounds), json.dumps(steps), nxt, json.dumps(blockers), session_id, now, now),
            )
            aid = cur.lastrowid
            _record_revision(conn, pid, aid, "lock", reason or "initial lock", {"goal": goal, "boundaries": bounds, "done_when": dw}, session_id)
            row = conn.execute("SELECT * FROM anchors WHERE id=?", (aid,)).fetchone()
            return f"LOCKED #{aid}\n{_format_anchor_block(proj['slug'], row)}\n{_pin_strip(conn, proj)}"

        if not active:
            raise ValueError(f"No active anchor on `{proj['slug']}`. Call mem_anchor(op='lock', project='{proj['slug']}', goal=...) first.")

        if op == "check":
            action = _clean(args.get("action"), MAX_TEXT_LEN, "action")
            if not action:
                raise ValueError("action is required for op='check'")
            bounds = json.loads(active["boundaries_json"])
            dw = json.loads(active["done_when_json"])
            steps = json.loads(active["steps_json"])
            act_kw = _keywords(action)
            hits = []
            for b in bounds:
                overlap = sorted(act_kw & _keywords(b))
                if overlap:
                    hits.append(f"boundary '{b}' (matched: {', '.join(overlap[:4])})")
            scope_kw = _keywords(active["goal"] + " " + " ".join(d["text"] for d in dw) + " " + " ".join(s["text"] for s in steps))
            scope_overlap = sorted(act_kw & scope_kw)
            remaining = [f"#{d['id']} {d['text']}" for d in dw if d["status"] != "verified"]

            if hits:
                verdict = "DRIFT_RISK"
                detail = "Matches boundary rules — STOP and re-check user ask:\n- " + "\n- ".join(hits)
            elif not scope_overlap:
                verdict = "OFF_SCOPE_CHECK"
                detail = "Zero keyword overlap with active goal/steps. Confirm this serves the locked goal."
            else:
                verdict = "ON_TRACK"
                detail = f"Aligned with anchor terms: {', '.join(scope_overlap[:6])}."
            rem = f"\nRemaining done_when: {'; '.join(remaining)}" if remaining else "\nAll done_when verified."
            return f"DRIFT_CHECK: {verdict}\n{detail}{rem}\n{_pin_strip(conn, proj)}"

        if op == "checkpoint":
            warnings = []
            dw = json.loads(active["done_when_json"])
            steps = json.loads(active["steps_json"])
            if args.get("done_when_updates"):
                dw, w1 = _update_item_list(active["done_when_json"], args["done_when_updates"])
                warnings.extend(w1)
            if args.get("step_updates"):
                steps, w2 = _update_item_list(active["steps_json"], args["step_updates"])
                warnings.extend(w2)
            nxt = _clean(args.get("next_action"), 200, "next_action") if "next_action" in args and args["next_action"] is not None else active["next_action"]
            blockers = _clean_list(args.get("blockers"), "blockers", max_items=8) if "blockers" in args and args["blockers"] is not None else json.loads(active["blockers_json"])
            conn.execute(
                "UPDATE anchors SET done_when_json=?, steps_json=?, next_action=?, blockers_json=?, updated_at=? WHERE id=?",
                (json.dumps(dw), json.dumps(steps), nxt, json.dumps(blockers), now, active["id"]),
            )
            msg = f"CHECKPOINT #{active['id']} updated."
            if warnings:
                msg += "\nWARNINGS: " + " | ".join(warnings)
            return msg + "\n" + _pin_strip(conn, proj)

        if op == "revise":
            reason = _clean(args.get("reason"), MAX_WHY_LEN, "reason")
            if not reason:
                raise ValueError("reason is required for op='revise'")
            goal = _clean(args.get("goal"), MAX_TEXT_LEN, "goal") if args.get("goal") else active["goal"]
            bounds = _clean_list(args.get("boundaries"), "boundaries") if args.get("boundaries") is not None else json.loads(active["boundaries_json"])
            dw = _normalize_items(args.get("done_when")) if args.get("done_when") is not None else json.loads(active["done_when_json"])
            steps = _normalize_items(args.get("steps")) if args.get("steps") is not None else json.loads(active["steps_json"])
            conn.execute(
                "UPDATE anchors SET goal=?, boundaries_json=?, done_when_json=?, steps_json=?, updated_at=? WHERE id=?",
                (goal, json.dumps(bounds), json.dumps(dw), json.dumps(steps), now, active["id"]),
            )
            _record_revision(conn, pid, active["id"], "revise", reason, {"goal": goal, "boundaries": bounds, "done_when": dw}, session_id)
            row = conn.execute("SELECT * FROM anchors WHERE id=?", (active["id"],)).fetchone()
            return f"REVISED #{active['id']} (reason: {reason})\n{_format_anchor_block(proj['slug'], row)}\n{_pin_strip(conn, proj)}"

        if op == "close":
            dw = json.loads(active["done_when_json"])
            unmet = [f"#{d['id']} {d['text']} [{d['status']}]" for d in dw if d["status"] != "verified"]
            force = bool(args.get("force", False))
            note = _clean(args.get("reason"), MAX_WHY_LEN, "reason")
            if unmet and not force:
                return (
                    f"CLOSE_BLOCKED #{active['id']}: {len(unmet)} done_when item(s) lack verified evidence:\n- "
                    + "\n- ".join(unmet)
                    + "\nVerify with evidence via op='checkpoint', or pass force=true with reason.\n"
                    + _pin_strip(conn, proj)
                )
            if unmet and force and not note:
                raise ValueError("reason is required when closing with force=true and unverified items")
            conn.execute(
                "UPDATE anchors SET status='closed', close_note=?, closed_at=?, updated_at=? WHERE id=?",
                (note, now, now, active["id"]),
            )
            _record_revision(conn, pid, active["id"], "close", note or "completed with verified evidence", {"unmet": unmet}, session_id)
            return f"CLOSED #{active['id']} on `{proj['slug']}`." + (f" Note: {note}" if note else " All criteria verified.")


def do_mem_record(db_path, args, session_id=""):
    project_arg = (args.get("project") or "").strip() if isinstance(args.get("project"), str) else ""
    project_path = (args.get("project_path") or "").strip() if isinstance(args.get("project_path"), str) else ""
    is_universal = not project_arg

    with _connect(db_path) as conn:
        # Explicit universal slot extension (requires user approval!)
        if args.get("extend_slots") is not None:
            if not is_universal:
                raise ValueError("extend_slots applies only to universal memory (omit project)")
            add = int(args["extend_slots"])
            if add <= 0:
                raise ValueError("extend_slots must be a positive integer")
            if not bool(args.get("user_approved", False)):
                raise ValueError("Extending universal memory slots requires explicit user_approved=true after asking the user.")
            cur_lim = _get_slot_limit(conn)
            new_lim = _set_slot_limit(conn, cur_lim + add)
            if not args.get("text"):
                return f"UNIVERSAL_SLOTS_EXTENDED: {cur_lim} -> {new_lim}"

        kind = str(args.get("kind") or "").lower()
        allowed = UNIVERSAL_KINDS if is_universal else PROJECT_KINDS
        if kind not in allowed:
            space = "universal" if is_universal else f"project `{_slugify(project_arg)}`"
            raise ValueError(f"kind {kind!r} invalid for {space}; allowed: {allowed}")

        text = _clean(args.get("text"), MAX_TEXT_LEN, "text")
        if not text:
            raise ValueError("text is required")
        why = _clean(args.get("why"), MAX_WHY_LEN, "why")
        evidence = _clean(args.get("evidence"), MAX_EVIDENCE_LEN, "evidence")
        slug = _slugify(args.get("key") or "")
        supersedes_id = int(args["supersedes"]) if args.get("supersedes") is not None else None
        pinned = 1 if bool(args.get("pinned", False)) else 0
        importance = int(args.get("importance") or DEFAULT_IMPORTANCE.get(kind, 2))
        if importance not in (1, 2, 3):
            raise ValueError("importance must be 1, 2, or 3")

        verified = 1 if evidence else 0
        warn = " [WARNING: marked unverified — attach evidence to verify]" if (kind == "progress" and not verified) else ""
        now = _now()

        if is_universal:
            _register_session(conn, session_id, None)
            proj = None
            pid = None
            aid = None
            dup = conn.execute(
                "SELECT id FROM entries WHERE project_id IS NULL AND status='active' AND kind=? AND lower(text)=lower(?) LIMIT 1",
                (kind, text),
            ).fetchone()
            if dup and not supersedes_id:
                return f"EXISTS u#{dup['id']} (universal/{kind}): {text}\n{_pin_strip(conn, None)}"

            sup_ids = []
            if supersedes_id:
                r = conn.execute("SELECT id FROM entries WHERE id=? AND project_id IS NULL AND status='active'", (supersedes_id,)).fetchone()
                if not r:
                    raise ValueError(f"universal entry u#{supersedes_id} not found or not active")
                sup_ids.append(supersedes_id)
            if slug:
                for r in conn.execute("SELECT id FROM entries WHERE project_id IS NULL AND slug=? AND status='active'", (slug,)).fetchall():
                    if r["id"] not in sup_ids:
                        sup_ids.append(r["id"])

            # Hard slot limit guard (replacing/superseding does NOT increase slot usage)
            used = conn.execute("SELECT COUNT(*) AS c FROM entries WHERE project_id IS NULL AND status='active'").fetchone()["c"]
            limit = _get_slot_limit(conn)
            if used - len(sup_ids) >= limit:
                raise ValueError(
                    f"Universal memory is FULL ({used}/{limit} slots). "
                    "Replace an old note using supersedes=<id> or reuse its key, OR ask the user for permission and pass extend_slots=N, user_approved=true."
                )
        else:
            proj = _get_or_create_project(conn, project_arg, project_path=project_path, create=True, session_id=session_id)
            pid = proj["id"]
            anc = _active_anchor(conn, pid)
            aid = anc["id"] if anc else None
            dup = conn.execute(
                "SELECT id FROM entries WHERE project_id=? AND status='active' AND kind=? AND lower(text)=lower(?) LIMIT 1",
                (pid, kind, text),
            ).fetchone()
            if dup and not supersedes_id:
                return f"EXISTS #{dup['id']} ({proj['slug']}/{kind}): {text}\n{_pin_strip(conn, proj)}"

            sup_ids = []
            if supersedes_id:
                r = conn.execute("SELECT id FROM entries WHERE id=? AND project_id=? AND status='active'", (supersedes_id, pid)).fetchone()
                if not r:
                    raise ValueError(f"project entry #{supersedes_id} not found or not active on `{proj['slug']}`")
                sup_ids.append(supersedes_id)
            if slug and kind == "fact":
                for r in conn.execute(
                    "SELECT id FROM entries WHERE project_id=? AND slug=? AND kind='fact' AND status='active'", (pid, slug)
                ).fetchall():
                    if r["id"] not in sup_ids:
                        sup_ids.append(r["id"])

        for oid in sup_ids:
            conn.execute("UPDATE entries SET status='superseded' WHERE id=?", (oid,))

        cur = conn.execute(
            "INSERT INTO entries (project_id, anchor_id, kind, slug, text, why, evidence, verified, importance, pinned, "
            "status, supersedes_id, session_id, access_count, created_at, last_accessed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, 0, ?, ?)",
            (pid, aid, kind, slug, text, why, evidence, verified, importance, pinned,
             sup_ids[0] if sup_ids else None, session_id, now, now),
        )
        eid = cur.lastrowid

        decayed_n = _decay_project(conn, pid) if pid is not None else 0
        tag = f"u#{eid}" if is_universal else f"#{eid}"
        scope_label = "universal" if is_universal else proj["slug"]
        sup_note = f" (superseded: {', '.join(('u#' if is_universal else '#')+str(i) for i in sup_ids)})" if sup_ids else ""
        dec_note = f" [archived {decayed_n} stale]" if decayed_n else ""
        return f"SAVED {tag} ({scope_label}/{kind}{' `' + slug + '`' if slug else ''}){sup_note}{dec_note}{warn}\n{_pin_strip(conn, proj)}"


def do_mem_recall(db_path, args, session_id=""):
    project_arg = (args.get("project") or "").strip() if isinstance(args.get("project"), str) else ""
    query = _clean(args.get("query"), 160, "query")
    key = _clean(args.get("key"), 64, "key")
    kind = str(args.get("kind") or "").lower()
    if kind and kind not in ALL_KINDS:
        raise ValueError(f"kind must be one of {ALL_KINDS}")
    include_archived = bool(args.get("include_archived", False))
    include_superseded = bool(args.get("include_superseded", False))
    limit = max(1, min(20, int(args.get("limit") or 8)))

    statuses = ["active"]
    if include_archived:
        statuses.append("archived")
    if include_superseded:
        statuses.append("superseded")

    with _connect(db_path) as conn:
        if project_arg:
            proj = _get_or_create_project(conn, project_arg, create=False, session_id=session_id)
            if not proj:
                return f"RECALL: project `{_slugify(project_arg)}` not registered."
            pid = proj["id"]
            scope_clause = "e.project_id = ?"
            scope_params = [pid]
            tag_prefix = "#"
        else:
            _register_session(conn, session_id, None)
            pid = None
            scope_clause = "e.project_id IS NULL"
            scope_params = []
            tag_prefix = "u#"

        clauses = [scope_clause, f"e.status IN ({','.join('?' for _ in statuses)})"]
        params = list(scope_params) + statuses
        if kind:
            clauses.append("e.kind = ?")
            params.append(kind)
        if key:
            clauses.append("e.slug = ?")
            params.append(_slugify(key))

        rows = []
        if query:
            fts_q = _fts_safe_query(query)
            if fts_q:
                sql = (
                    f"SELECT e.* FROM entries_fts f JOIN entries e ON e.id = f.rowid "
                    f"WHERE entries_fts MATCH ? AND {' AND '.join(clauses)} "
                    f"ORDER BY bm25(entries_fts), e.id DESC LIMIT ?"
                )
                try:
                    rows = conn.execute(sql, [fts_q] + params + [limit]).fetchall()
                except sqlite3.OperationalError:
                    rows = []
            if not rows:
                like = f"%{query.strip()}%"
                where_s = " AND ".join(clauses + ["(e.text LIKE ? OR e.why LIKE ? OR e.evidence LIKE ? OR e.slug LIKE ?)"])
                sql = f"SELECT e.* FROM entries e WHERE {where_s} ORDER BY e.id DESC LIMIT ?"
                rows = conn.execute(sql, params + [like, like, like, like, limit]).fetchall()
        else:
            sql = f"SELECT e.* FROM entries e WHERE {' AND '.join(clauses)} ORDER BY e.id DESC LIMIT ?"
            rows = conn.execute(sql, params + [limit]).fetchall()

        if not rows:
            return "RECALL: no matching entries."

        # Spaced-repetition reinforcement: boost recalled active entries
        now = _now()
        out = []
        for r in rows:
            if r["status"] == "active":
                conn.execute(
                    "UPDATE entries SET access_count=access_count+1, last_accessed_at=? WHERE id=?",
                    (now, r["id"]),
                )
            st = "" if r["status"] == "active" else f" [{r['status'].upper()}]"
            uv = "" if r["verified"] or r["kind"] not in ("fact", "progress") else " [unverified]"
            slug = f"`{r['slug']}`: " if r["slug"] else ""
            why = f" | why: {r['why']}" if r["why"] else ""
            ev = f" | ev: {r['evidence']}" if r["evidence"] else ""
            pin = " *" if r["pinned"] else ""
            out.append(f"- {tag_prefix}{r['id']} [{r['kind']}]{st}{uv}{pin} {slug}{r['text']}{why}{ev}")
        return "RECALL:\n" + "\n".join(out)


TOOLS = [
    {
        "name": "mem_boot",
        "description": "Load compact memory snapshot in 1 call. Pass `project` for that project's anchor/ledger (runs decay sweep); omit `project` for slot-limited universal user memory (likes/dislikes/behavior). focus='projects' lists registered projects.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "Project name/slug. Omit for universal user memory."},
                "project_path": {"type": "string"},
                "focus": {"type": "string", "enum": ["all", "decisions", "lessons", "facts", "history", "projects"]},
                "include_universal": {"type": "boolean", "description": "Also append universal user notes when booting a project."},
                "max_chars": {"type": "integer", "description": "Hard cap (600-8000, default 2400)."},
            },
        },
    },
    {
        "name": "mem_anchor",
        "description": "Project-only goal anchor & drift guard. Registers project+session. ops: lock, check (drift vs boundaries/goal), checkpoint (requires evidence to verify), revise (needs reason), close (blocks unverified).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "project_path": {"type": "string"},
                "op": {"type": "string", "enum": list(VALID_OPS)},
                "goal": {"type": "string"},
                "boundaries": {"type": "array", "items": {"type": "string"}},
                "done_when": {"type": "array", "items": {"type": "string"}},
                "steps": {"type": "array", "items": {"type": "string"}},
                "action": {"type": "string"},
                "next_action": {"type": "string"},
                "blockers": {"type": "array", "items": {"type": "string"}},
                "done_when_updates": {"type": "array", "items": {"type": "object", "properties": {"id": {"type": "integer"}, "status": {"type": "string"}, "evidence": {"type": "string"}}}},
                "step_updates": {"type": "array", "items": {"type": "object", "properties": {"id": {"type": "integer"}, "status": {"type": "string"}, "evidence": {"type": "string"}}}},
                "reason": {"type": "string"},
                "force": {"type": "boolean"},
            },
            "required": ["project", "op"],
        },
    },
    {
        "name": "mem_record",
        "description": "Append one concise memory entry. With `project`: saves to project ledger & runs decay->archive (kinds: decision/lesson/fact/blocker/progress). Without `project`: saves to slot-limited universal user memory (kinds: like/dislike/behavior/fact/lesson/decision); extend slots only with extend_slots + user_approved=true.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "project_path": {"type": "string"},
                "kind": {"type": "string", "enum": list(ALL_KINDS)},
                "text": {"type": "string"},
                "why": {"type": "string"},
                "evidence": {"type": "string"},
                "key": {"type": "string"},
                "supersedes": {"type": "integer"},
                "importance": {"type": "integer", "enum": [1, 2, 3]},
                "pinned": {"type": "boolean"},
                "extend_slots": {"type": "integer"},
                "user_approved": {"type": "boolean"},
            },
        },
    },
    {
        "name": "mem_recall",
        "description": "Deterministic keyword (FTS5) or key lookup with spaced-repetition boost on active hits. Pass `project` for project space (set include_archived=true to search decayed archive); omit `project` for universal space.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "query": {"type": "string"},
                "key": {"type": "string"},
                "kind": {"type": "string", "enum": list(ALL_KINDS)},
                "include_archived": {"type": "boolean"},
                "include_superseded": {"type": "boolean"},
                "limit": {"type": "integer"},
            },
        },
    },
]

HANDLERS = {
    "mem_boot": do_mem_boot,
    "mem_anchor": do_mem_anchor,
    "mem_record": do_mem_record,
    "mem_recall": do_mem_recall,
}


def handle_message(msg, cli_db=None):
    if not isinstance(msg, dict) or not isinstance(msg.get("method"), str):
        if isinstance(msg, dict) and "id" in msg:
            return {"jsonrpc": "2.0", "id": msg.get("id"), "error": {"code": -32600, "message": "Invalid Request"}}
        return None
    method = msg["method"]
    req_id = msg.get("id")
    has_id = "id" in msg
    if method.startswith("notifications/"):
        return None
    if method == "initialize":
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        pv = params.get("protocolVersion") if isinstance(params.get("protocolVersion"), str) else "2024-11-05"
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": pv,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "memory", "version": "4.0.0"},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        name = params.get("name")
        arguments = params.get("arguments") or {}
        try:
            if name not in HANDLERS:
                raise ValueError(f"unknown tool: {name!r}")
            db_path = resolve_db_path(cli_db=cli_db)
            meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
            sid = str(meta.get("opencode/session-id") or "")
            text = HANDLERS[name](db_path, arguments, session_id=sid)
            return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": text}]}}
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": f"Error: {exc}"}], "isError": True},
            }
    if not has_id:
        return None
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "Method not found"}}


def main():
    parser = argparse.ArgumentParser(description="Global Anchor Memory v4 stdio MCP server")
    parser.add_argument("--db", default=None, help="Optional path to global memory.db")
    args = parser.parse_args()
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except Exception:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}) + "\n")
            sys.stdout.flush()
            continue
        resp = handle_message(msg, cli_db=args.db)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
