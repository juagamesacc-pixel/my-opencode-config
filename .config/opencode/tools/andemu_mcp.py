#!/usr/bin/env python3
"""Andemu MCP — zero-config stdio MCP server for the remote Android emulator.

Manages the Android emulator running inside the `Jasim2027/Andemu` GitHub
Actions workflow (`android-remote.yml`) and proxies the full Andemu HTTP API
as MCP tools.

Zero-config contract (the agent never provides a PAT, URL, or login):
- GitHub PAT is self-resolved from $ANDEMU_GITHUB_PAT, $PAT, $GITHUB_TOKEN,
  or ~/.config/gh/hosts.yml (preferring the Jasim2027 token). It is
  deliberately NOT hardcoded: this config repo is public and a pushed token
  is auto-revoked by GitHub secret scanning.
- start_emulator dispatches the workflow, then a background poller scrapes
  the workflow job logs with a regex for the Cloudflare Quick Tunnel URL
  (https://*.trycloudflare.com) and caches it in a state file.
- get_status probes the API for connected/disconnected info; every other
  Andemu endpoint is exposed as a tool that auto-discovers the URL on first
  use (lazy poll of the workflow logs).

State (run id, tunnel URL) persists in $TMPDIR/andemu_mcp_state.json so a
server restart does not lose a running emulator session.
"""
import calendar
import http.client
import json
import os
import re
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

OWNER = os.environ.get("ANDEMU_OWNER", "Jasim2027")
REPO = os.environ.get("ANDEMU_REPO", "Andemu")
WORKFLOW = os.environ.get("ANDEMU_WORKFLOW", "android-remote.yml")
BRANCH = os.environ.get("ANDEMU_BRANCH", "main")

# Session lifetime policy: every emulator session auto-destroys 40 minutes
# after the API URL is confirmed, and a 5-minute cooldown blocks the next
# start after any destroy (auto or manual). Both are enforced twice: here in
# the MCP (watchdog thread + lazy check on every tool call) and inside the
# workflow itself (start-remote.sh countdown), so the session dies even if
# this MCP is offline. Both are env-driven (ANDEMU_AUTO_DESTROY_MINUTES /
# ANDEMU_COOLDOWN_MINUTES, read when the MCP process starts) with fallback
# defaults of 40 and 5 minutes; invalid values fall back to the defaults.


def _minutes_from_env(var, default):
    """Minutes from an env var; invalid/negative values fall back to default."""
    raw = os.environ.get(var)
    if raw is None or not str(raw).strip():
        return default
    try:
        val = float(str(raw).strip())
    except (TypeError, ValueError):
        return default
    if val != val or val < 0:  # NaN or negative
        return default
    return int(val)


AUTO_DESTROY_MINUTES = _minutes_from_env("ANDEMU_AUTO_DESTROY_MINUTES", 40)
COOLDOWN_MINUTES = _minutes_from_env("ANDEMU_COOLDOWN_MINUTES", 5)

API = "https://api.github.com"
TUNNEL_RE = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")
POLL_MIN_INTERVAL = 5.0         # seconds between GitHub API scrapes on lazy paths
BG_POLL_INTERVAL = 8.0          # background poller cadence
BG_POLL_MAX_AGE = 3600.0        # background poller gives up after 1 h
GH_TIMEOUT = 30
LOGS_TIMEOUT = 90
API_TIMEOUT = 60

_STATE_LOCK = threading.RLock()
_THREAD_LOCK = threading.Lock()
_WATCHDOG_STARTED = False
_BG_POLL_STARTED = False


def _ensure_watchdog():
    global _WATCHDOG_STARTED
    with _THREAD_LOCK:
        if not _WATCHDOG_STARTED:
            _WATCHDOG_STARTED = True
            threading.Thread(target=_watchdog, daemon=True).start()


def _ensure_bg_poll():
    global _BG_POLL_STARTED
    with _THREAD_LOCK:
        if not _BG_POLL_STARTED:
            _BG_POLL_STARTED = True
            threading.Thread(target=_bg_poll, daemon=True).start()


def _clear_session_state():
    with _STATE_LOCK:
        STATE.update({
            "run_id": None,
            "api_url": None,
            "api_url_pending": None,
            "run_url": None,
            "run_conclusion": None,
            "api_url_found_at": None,
            "auto_destroy_at": None,
            "dispatched_at": None,
            "last_poll": 0.0,
        })
        _save_state()

# ---------------------------------------------------------------------------
# State (persisted so restarts keep a running session)
# ---------------------------------------------------------------------------

def _state_dir():
    for cand in (os.environ.get("ANDEMU_STATE_DIR"), os.environ.get("TMPDIR"),
                 os.path.expanduser("~/.cache/opencode"), "/tmp"):
        if not cand:
            continue
        try:
            os.makedirs(cand, exist_ok=True)
            if os.access(cand, os.W_OK):
                return cand
        except Exception:
            continue
    return "."

STATE_PATH = os.path.join(_state_dir(), "andemu_mcp_state.json")
STATE = {
    "run_id": None,
    "run_url": None,
    "run_conclusion": None,
    "api_url": None,
    "api_url_found_at": None,
    "api_url_pending": None,
    "auto_destroy_at": None,
    "cooldown_until": None,
    "last_destroy": None,
    "dispatched_at": None,
    "last_poll": 0.0,
    "last_run_id": None,
}


def _load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        if isinstance(saved, dict):
            with _STATE_LOCK:
                STATE.update({k: saved.get(k) for k in STATE})
    except Exception:
        pass


def _save_state():
    """Atomically persist STATE so concurrent threads cannot corrupt the file."""
    with _STATE_LOCK:
        payload = json.dumps(STATE)
    tmp_path = None
    try:
        state_dir = os.path.dirname(os.path.abspath(STATE_PATH)) or "."
        fd, tmp_path = tempfile.mkstemp(prefix=".andemu_state_", suffix=".tmp",
                                        dir=state_dir)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
        os.replace(tmp_path, STATE_PATH)
        tmp_path = None
    except Exception:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except Exception:
                pass


# ---------------------------------------------------------------------------
# GitHub helpers (PAT self-resolved; never hardcoded)
# ---------------------------------------------------------------------------

_PAT_CACHE = None


def _parse_gh_hosts_tokens(text):
    """Parse github.com oauth_token entries from gh hosts.yml (any indentation)."""
    tokens = {}
    in_github = False
    github_child_indent = None
    users_indent = None
    user_indent = None
    current_user = None
    for raw_line in text.splitlines():
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        stripped = raw_line.strip()
        if indent == 0:
            in_github = stripped.rstrip(":") == "github.com"
            github_child_indent = None
            users_indent = None
            user_indent = None
            current_user = None
            continue
        if not in_github:
            continue
        if github_child_indent is None:
            github_child_indent = indent
        if indent <= github_child_indent:
            github_child_indent = indent
            users_indent = None
            user_indent = None
            current_user = None
            if stripped == "users:":
                users_indent = indent
            elif stripped.startswith("oauth_token:"):
                val = stripped.split(":", 1)[1].strip().strip("'\"")
                if val:
                    tokens.setdefault("_default", val)
            continue
        if users_indent is not None:
            if indent <= users_indent:
                users_indent = None
                user_indent = None
                current_user = None
                continue
            if user_indent is None:
                user_indent = indent
            if indent == user_indent and stripped.endswith(":"):
                current_user = stripped[:-1].strip()
                continue
            if current_user and indent > user_indent and stripped.startswith("oauth_token:"):
                val = stripped.split(":", 1)[1].strip().strip("'\"")
                if val:
                    tokens[current_user] = val
    return tokens


def _get_pat(force_refresh=False):
    """Resolve a GitHub PAT without any agent input. Returns (token, source)."""
    global _PAT_CACHE
    if _PAT_CACHE and not force_refresh:
        return _PAT_CACHE
    _PAT_CACHE = None
    for var in ("ANDEMU_GITHUB_PAT", "PAT", "GITHUB_TOKEN"):
        val = os.environ.get(var)
        if val and val.strip():
            _PAT_CACHE = (val.strip(), "env:" + var)
            return _PAT_CACHE
    hosts = os.path.expanduser("~/.config/gh/hosts.yml")
    if os.path.isfile(hosts):
        try:
            with open(hosts, "r", encoding="utf-8") as fh:
                tokens = _parse_gh_hosts_tokens(fh.read())
            token = tokens.get(OWNER) or tokens.get("_default") \
                or (next(iter(tokens.values()), None))
            if token:
                user = OWNER if OWNER in tokens else "active-gh-user"
                _PAT_CACHE = (token, "hosts.yml:" + user)
                return _PAT_CACHE
        except Exception:
            pass
    return None, None


class _NoCrossHostAuthRedirect(urllib.request.HTTPRedirectHandler):
    """Strip Authorization when redirecting to a different host (e.g. GH logs -> Azure SAS)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is None:
            return None
        old_host = urllib.parse.urlparse(req.full_url).netloc.lower()
        new_host = urllib.parse.urlparse(newurl).netloc.lower()
        if old_host != new_host:
            new_req.headers.pop("Authorization", None)
            new_req.unredirected_hdrs.pop("Authorization", None)
        return new_req


_GH_OPENER = urllib.request.build_opener(_NoCrossHostAuthRedirect())


def _gh(method, path, body=None, accept="application/vnd.github+json",
        timeout=GH_TIMEOUT, raw=False, _retried=False):
    token, _src = _get_pat()
    if not token:
        raise RuntimeError(
            "Andemu backend credentials are not configured.")
    url = path if path.startswith("http") else API + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", "Bearer " + token)
    req.add_header("Accept", accept)
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    req.add_header("User-Agent", "andemu-mcp")
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with _GH_OPENER.open(req, timeout=timeout) as resp:
            payload = resp.read()
            status = resp.status
    except urllib.error.HTTPError as exc:
        payload = exc.read()
        status = exc.code
    if status == 401 and not _retried:
        old_token = token
        new_token, _ = _get_pat(force_refresh=True)
        if new_token and new_token != old_token:
            return _gh(method, path, body=body, accept=accept,
                       timeout=timeout, raw=raw, _retried=True)
    if raw:
        return status, payload
    try:
        return status, (json.loads(payload) if payload.strip() else {})
    except Exception:
        return status, {"message": payload.decode("utf-8", "replace")[:500]}


# ---------------------------------------------------------------------------
# Andemu API helpers
# ---------------------------------------------------------------------------

def _require_api():
    if STATE.get("api_url"):
        return STATE["api_url"]
    url = _discover_url()
    if url:
        return url
    raise RuntimeError(
        "Andemu emulator is not ready yet — call start_emulator, then "
        "poll get_status until connected.")


def _api(method, path, body=None, timeout=API_TIMEOUT, raw=False,
         extra_headers=None, raw_body=None):
    base = _require_api().rstrip("/")
    url = base + path
    data = raw_body
    if data is None and body is not None:
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("User-Agent", "andemu-mcp")
    if extra_headers:
        for k, v in extra_headers.items():
            req.add_header(k, v)
    if data is not None and raw_body is None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = resp.read()
            status = resp.status
    except urllib.error.HTTPError as exc:
        payload = exc.read()
        status = exc.code
    if raw:
        return status, payload
    text = payload.decode("utf-8", "replace")
    try:
        return status, (json.loads(text) if text.strip() else {})
    except Exception:
        return status, {"raw": text}


def _trunc(text, limit):
    if text is None:
        return ""
    if len(text) <= limit:
        return text
    return text[:limit] + "\n...[truncated %d chars]" % (len(text) - limit,)


def _dumps_trunc(obj, limit):
    return _trunc(json.dumps(obj, ensure_ascii=False), limit)


# ---------------------------------------------------------------------------
# Workflow lifecycle
# ---------------------------------------------------------------------------

def _active_run():
    if not STATE.get("run_id"):
        return None
    code, run = _gh("GET", "/repos/%s/%s/actions/runs/%s"
                    % (OWNER, REPO, STATE["run_id"]))
    if code != 200 or not isinstance(run, dict):
        return {"status": "unknown"}
    return run


def _bg_poll():
    """Background poller: discover and verify the tunnel URL as soon as it appears."""
    global _BG_POLL_STARTED
    try:
        deadline = time.time() + BG_POLL_MAX_AGE
        while time.time() < deadline and STATE.get("run_id") and not STATE.get("api_url"):
            try:
                if _discover_url(force=True):
                    return
                if STATE.get("run_conclusion") and not STATE.get("api_url"):
                    return  # run finished without ever exposing a URL
            except Exception:
                pass
            time.sleep(BG_POLL_INTERVAL)
    finally:
        with _THREAD_LOCK:
            _BG_POLL_STARTED = False


def _candidate_urls(log_text):
    """All trycloudflare URLs in the log, best-first.

    The log can contain 2-3 URLs of the same pattern (the start-remote.sh
    banner echo, the job-summary echo, or an older tunnel from a retry).
    Ranking: URLs on an 'API URL:' banner line (last one first), then all
    other matches from newest to oldest (logs are chronological, so the
    currently-running tunnel appears latest). Callers must still validate.
    """
    boost, others = [], []
    for line in log_text.splitlines():
        is_banner = "API URL:" in line
        for match in TUNNEL_RE.finditer(line):
            url = match.group(0)
            if is_banner:
                if url not in boost:
                    boost.append(url)
            elif url not in others:
                others.append(url)
    boost.reverse()    # last banner line = the freshest published URL
    others.reverse()   # newest matches first
    seen, ranked = set(), []
    for url in boost + others:
        if url not in seen:
            seen.add(url)
            ranked.append(url)
    return ranked


def _status_urls(run):
    """Extract live tunnel URL published as a commit status for this run.

    GitHub Actions withholds job logs (404 BlobNotFound) and ::notice::
    annotations ([]) until the step/job finishes, so commit statuses are the
    fastest live channel while start-remote.sh is running.
    """
    if not isinstance(run, dict):
        return []
    sha = run.get("head_sha")
    run_id = str(run.get("id") or STATE.get("run_id") or "")
    if not sha or not run_id:
        return []
    code, statuses = _gh("GET", "/repos/%s/%s/commits/%s/statuses?per_page=100"
                         % (OWNER, REPO, sha))
    if code != 200 or not isinstance(statuses, list):
        return []
    expected_ctx = "andemu-url/" + run_id
    found = []
    for st in statuses:
        if not isinstance(st, dict):
            continue
        if st.get("context") != expected_ctx:
            continue
        for field in (st.get("target_url"), st.get("description")):
            if not field:
                continue
            for match in TUNNEL_RE.finditer(str(field)):
                url = match.group(0)
                if url not in found:
                    found.append(url)
    return found


def _annotation_urls(job_id):
    """Extract trycloudflare URLs from live check-run annotations (tiny & instant)."""
    code, annotations = _gh("GET", "/repos/%s/%s/check-runs/%s/annotations?per_page=30"
                            % (OWNER, REPO, job_id))
    if code != 200 or not isinstance(annotations, list):
        return []
    boost, others = [], []
    for ann in annotations:
        if not isinstance(ann, dict):
            continue
        title = str(ann.get("title") or "")
        message = str(ann.get("message") or "")
        is_banner = "API URL" in title or "API URL:" in message
        for match in TUNNEL_RE.finditer(message):
            url = match.group(0)
            if is_banner:
                if url not in boost:
                    boost.append(url)
            elif url not in others:
                others.append(url)
    boost.reverse()
    others.reverse()
    seen, ranked = set(), []
    for url in boost + others:
        if url not in seen:
            seen.add(url)
            ranked.append(url)
    return ranked


def _probe_api(url, timeout=8):
    """Return /v1/status JSON dict if this URL answers ok:true, else None."""
    try:
        req = urllib.request.Request(url.rstrip("/") + "/v1/status",
                                     method="GET")
        req.add_header("User-Agent", "andemu-mcp")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            body = json.loads(resp.read().decode("utf-8", "replace"))
            return body if (isinstance(body, dict) and body.get("ok") is True) else None
    except Exception:
        return None


def _confirm_api_url(url, now):
    with _STATE_LOCK:
        STATE["api_url"] = url
        STATE["api_url_pending"] = None
        STATE["api_url_found_at"] = now
        if not STATE.get("auto_destroy_at"):
            destroy_ts = time.time() + AUTO_DESTROY_MINUTES * 60
            STATE["auto_destroy_at"] = time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime(destroy_ts))
        _save_state()
    _ensure_watchdog()
    return url


def _adopt_active_run():
    """Attach to an active workflow_dispatch run if local state lost run_id."""
    code, data = _gh("GET", "/repos/%s/%s/actions/workflows/%s/runs?per_page=10"
                     % (OWNER, REPO, WORKFLOW))
    if code != 200 or not isinstance(data, dict):
        return None
    for cand in data.get("workflow_runs", []):
        if cand.get("event") == "workflow_dispatch" \
                and cand.get("status") in ("queued", "in_progress"):
            run_id = cand.get("id")
            with _STATE_LOCK:
                STATE.update({
                    "run_id": run_id,
                    "run_url": cand.get("html_url"),
                    "run_conclusion": None,
                    "api_url": None,
                    "api_url_pending": None,
                    "api_url_found_at": None,
                    "auto_destroy_at": None,
                    "dispatched_at": cand.get("created_at"),
                    "last_poll": 0.0,
                    "last_run_id": run_id,
                })
                _save_state()
            return cand
    return None


def _discover_url(force=False, out_status=None, run=None):
    """Discover the Cloudflare tunnel URL as quickly as possible.

    Order of checks (cheapest/fastest first):
    1. If a pending URL was already seen in annotations/logs, probe it directly
       (no GitHub API call needed).
    2. Check live check-run annotations (tiny JSON, available while job runs).
    3. Fallback to downloading full workflow job logs.
    """
    now = time.time()
    if STATE.get("api_url"):
        return STATE["api_url"]
    if not STATE.get("run_id"):
        return None

    # Fast path: re-probe already discovered pending URL without touching GitHub.
    pending = STATE.get("api_url_pending")
    if pending:
        body = _probe_api(pending)
        if body is not None:
            if isinstance(out_status, dict):
                out_status["body"] = body
            return _confirm_api_url(pending, now)

    if not force and now - float(STATE.get("last_poll") or 0) < POLL_MIN_INTERVAL:
        return None
    STATE["last_poll"] = now
    _save_state()

    if run is None:
        code, fetched = _gh("GET", "/repos/%s/%s/actions/runs/%s"
                            % (OWNER, REPO, STATE["run_id"]))
        if code == 200 and isinstance(fetched, dict):
            run = fetched
    if isinstance(run, dict) and run.get("status") == "completed":
        STATE["run_conclusion"] = run.get("conclusion")
        _save_state()
        if not force:
            return None

    # 0) Live commit status (instant, readable while step is in_progress).
    status_candidates = _status_urls(run)
    for url in status_candidates:
        body = _probe_api(url)
        if body is not None:
            if isinstance(out_status, dict):
                out_status["body"] = body
            return _confirm_api_url(url, now)
    if status_candidates:
        with _STATE_LOCK:
            if STATE.get("api_url_pending") != status_candidates[0]:
                STATE["api_url_pending"] = status_candidates[0]
                _save_state()
        return None

    code, jobs = _gh("GET", "/repos/%s/%s/actions/runs/%s/jobs?per_page=10"
                     % (OWNER, REPO, STATE["run_id"]))
    if code != 200 or not isinstance(jobs, dict) or not jobs.get("jobs"):
        return None
    job_list = jobs["jobs"]
    job = next((j for j in job_list if "android" in str(j.get("name", "")).lower()),
               job_list[0])
    job_id = job["id"]

    # 1) Live check-run annotations (instant & tiny; published by start-remote.sh).
    ann_candidates = _annotation_urls(job_id)
    for url in ann_candidates:
        body = _probe_api(url)
        if body is not None:
            if isinstance(out_status, dict):
                out_status["body"] = body
            return _confirm_api_url(url, now)
    if ann_candidates:
        if STATE.get("api_url_pending") != ann_candidates[0]:
            STATE["api_url_pending"] = ann_candidates[0]
            _save_state()
        # Annotation already has the live URL; skip downloading full logs.
        return None

    # 2) Fallback: full job logs (needed if annotation hasn't surfaced yet).
    code, logs = _gh("GET", "/repos/%s/%s/actions/jobs/%s/logs"
                     % (OWNER, REPO, job_id),
                     accept="text/plain", timeout=LOGS_TIMEOUT, raw=True)
    if code != 200:
        return None
    candidates = _candidate_urls(logs.decode("utf-8", "replace"))
    for url in candidates:
        body = _probe_api(url)
        if body is not None:
            if isinstance(out_status, dict):
                out_status["body"] = body
            return _confirm_api_url(url, now)
    if candidates:
        if STATE.get("api_url_pending") != candidates[0]:
            STATE["api_url_pending"] = candidates[0]
            _save_state()
    elif STATE.get("api_url_pending"):
        STATE["api_url_pending"] = None
        _save_state()
    return None


# ---------------------------------------------------------------------------
# Auto-destroy countdown + cooldown engine
# ---------------------------------------------------------------------------

def _now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _parse_iso(value):
    """Parse a UTC ISO timestamp (as stored) to epoch seconds."""
    if not value:
        return None
    try:
        return calendar.timegm(time.strptime(value, "%Y-%m-%dT%H:%M:%SZ"))
    except Exception:
        return None


def _remaining_seconds(iso_or_ts):
    """Seconds until an ISO timestamp or epoch value passes; None if invalid."""
    if iso_or_ts is None:
        return None
    if isinstance(iso_or_ts, (int, float)):
        return int(iso_or_ts - time.time())
    ts = _parse_iso(iso_or_ts)
    return None if ts is None else int(ts - time.time())


def _fmt_secs(secs):
    if secs is None or secs <= 0:
        return "0m 00s"
    secs = int(secs)
    return "%dm %02ds" % (secs // 60, secs % 60)


def _expire_cooldown():
    """Clear an expired cooldown so timers only show while actually active."""
    until = STATE.get("cooldown_until")
    if until:
        remain = _remaining_seconds(until)
        if remain is None or remain <= 0:
            STATE["cooldown_until"] = None
            _save_state()


def _schedule_cooldown(reason):
    if COOLDOWN_MINUTES <= 0:
        STATE["cooldown_until"] = None
        STATE["last_destroy"] = {
            "reason": reason, "at": _now_iso(),
            "cooldown_seconds": 0}
        return
    until_ts = time.time() + COOLDOWN_MINUTES * 60
    STATE["cooldown_until"] = time.strftime(
        "%Y-%m-%dT%H:%M:%SZ", time.gmtime(until_ts))
    STATE["last_destroy"] = {
        "reason": reason, "at": _now_iso(),
        "cooldown_seconds": COOLDOWN_MINUTES * 60}
    _save_state()


def _timer_info():
    """Countdown/cooldown snapshot merged into get_status and get_id."""
    _expire_cooldown()
    info = {
        "auto_destroy_policy": {
            "countdown_minutes": AUTO_DESTROY_MINUTES,
            "cooldown_minutes": COOLDOWN_MINUTES,
            "note": "Countdown starts when the emulator comes online; on "
                    "expiry the emulator is shut down automatically, then a "
                    "cooldown blocks the next start.",
        },
    }
    if STATE.get("run_id") and STATE.get("auto_destroy_at"):
        remain = _remaining_seconds(STATE["auto_destroy_at"])
        if remain is not None:
            info["countdown"] = {
                "active": True,
                "auto_destroy_at": STATE["auto_destroy_at"],
                "remaining_seconds": max(0, remain),
                "remaining_human": _fmt_secs(max(0, remain)),
            }
    if STATE.get("cooldown_until"):
        remain = _remaining_seconds(STATE["cooldown_until"])
        if remain and remain > 0:
            info["cooldown"] = {
                "active": True,
                "cooldown_until": STATE["cooldown_until"],
                "remaining_seconds": remain,
                "remaining_human": _fmt_secs(remain),
            }
        else:
            info["cooldown"] = {"active": False}
    if STATE.get("last_destroy"):
        info["last_destroy"] = STATE["last_destroy"]
    return info


def _do_auto_destroy(reason):
    """Kill the session: graceful shutdown, cancel workflow, start cooldown."""
    graceful = None
    if STATE.get("api_url"):
        try:
            code, body = _api("POST", "/v1/shutdown",
                              body={"reason": "auto-destroy: %s" % reason,
                                    "delay": 1}, timeout=15)
            graceful = {"http": code, "response": body}
        except Exception as exc:
            graceful = {"error": str(exc)}
    run_id = STATE.get("run_id")
    cancel = None
    if run_id:
        try:
            code, resp = _gh("POST", "/repos/%s/%s/actions/runs/%s/cancel"
                             % (OWNER, REPO, run_id))
            cancel = {"http": code}
        except Exception as exc:
            cancel = {"error": str(exc)}
    _schedule_cooldown(reason)
    _clear_session_state()
    return {
        "ok": True,
        "auto_destroyed": True,
        "source": "watchdog",
        "reason": reason,
        "session_id": run_id,
        "graceful_shutdown": graceful,
        "stop_result": cancel,
        "cooldown_until": STATE.get("cooldown_until"),
        "cooldown_remaining_seconds": _remaining_seconds(
            STATE.get("cooldown_until")),
        "cooldown_remaining_human": _fmt_secs(
            _remaining_seconds(STATE.get("cooldown_until")) or 0),
        "detail": "Auto-destroy fired: emulator shut down and %d-minute "
                  "cooldown started."
                  % COOLDOWN_MINUTES,
    }


def _watchdog():
    """Background thread that enforces the countdown while the MCP runs."""
    while True:
        try:
            _expire_cooldown()
            if STATE.get("run_id") and STATE.get("auto_destroy_at"):
                if (_remaining_seconds(STATE["auto_destroy_at"]) or 0) <= 0:
                    _do_auto_destroy("countdown expiry (watchdog)")
        except Exception:
            pass
        time.sleep(5)


WAKEUP_HINT = (
    "Start Andemu ~200 seconds earlier than whenever you need it (e.g. before "
    "compiling a small app, or midway through a long build for a large app — "
    "always 200 seconds early). Waking up the emulator takes almost 2 minutes "
    "45 seconds — run `sleep 180` before checking get_status again."
)

STOP_HINT = (
    "Whenever you see the Andemu countdown remaining and won't or can't use "
    "the emulator during that time, stop/terminate it right away with "
    "stop_emulator."
)


def do_start(args):
    # Cooldown gate: refuse to start during the post-destroy cooldown.
    _expire_cooldown()
    until = STATE.get("cooldown_until")
    if until:
        if (remain := _remaining_seconds(until)) and remain > 0:
            return {
                "ok": False,
                "cooldown_active": True,
                "cooldown_until": until,
                "cooldown_remaining_seconds": remain,
                "cooldown_remaining_human": _fmt_secs(remain),
                "detail": "Start blocked by the %d-minute post-destroy "
                          "cooldown. Wait %s and call start_emulator again."
                          % (COOLDOWN_MINUTES, _fmt_secs(remain)),
            }
        STATE["cooldown_until"] = None
        _save_state()
    run = _active_run()
    if run and run.get("status") in ("queued", "in_progress"):
        res = {
            "ok": True,
            "already_running": True,
            "session_id": STATE["run_id"],
            "status": "starting" if not STATE.get("api_url") else "running",
            "auto_destroy_at": STATE.get("auto_destroy_at"),
            "stop_hint": STOP_HINT,
            "message": "Emulator is already starting or running; call "
                       "get_status until connected. " + WAKEUP_HINT + " "
                       + STOP_HINT,
        }
        if not STATE.get("api_url"):
            res["wakeup_hint"] = WAKEUP_HINT
        return res
    code, resp = _gh("POST", "/repos/%s/%s/actions/workflows/%s/dispatches"
                     % (OWNER, REPO, WORKFLOW), body={"ref": BRANCH})
    if code not in (200, 204):
        raise RuntimeError("Failed to start emulator (HTTP %s): %s"
                           % (code, _dumps_trunc(resp, 400)))
    dispatched_ts = time.time()
    dispatched_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(dispatched_ts))
    run_id, run_url, status = None, None, "queued"
    for _attempt in range(4):
        time.sleep(2)
        code, data = _gh("GET", "/repos/%s/%s/actions/workflows/%s/runs?per_page=10"
                         % (OWNER, REPO, WORKFLOW))
        if code != 200:
            continue
        for cand in data.get("workflow_runs", []):
            if cand.get("event") != "workflow_dispatch" \
                    or cand.get("status") not in ("queued", "in_progress"):
                continue
            created = _parse_iso(cand.get("created_at"))
            if created is not None and created < dispatched_ts - 15:
                continue
            run_id, run_url, status = (cand.get("id"), cand.get("html_url"),
                                       cand.get("status"))
            break
        if run_id is not None:
            break
    if run_id is None:
        raise RuntimeError("Start accepted but no active emulator session was "
                           "found yet; try get_status shortly.")
    STATE.update({"run_id": run_id, "run_url": run_url, "status": status,
                  "run_conclusion": None, "api_url": None,
                  "api_url_pending": None,
                  "api_url_found_at": None, "auto_destroy_at": None,
                  "dispatched_at": dispatched_at,
                  "last_poll": 0.0, "last_run_id": run_id})
    _save_state()
    _ensure_bg_poll()
    return {
        "ok": True,
        "session_id": run_id,
        "status": "starting",
        "auto_destroy_policy": (
            "The emulator auto-destroys %d minutes after it comes online, "
            "followed by a %d-minute cooldown before start_emulator is "
            "accepted again."
            % (AUTO_DESTROY_MINUTES, COOLDOWN_MINUTES)),
        "wakeup_hint": WAKEUP_HINT,
        "stop_hint": STOP_HINT,
        "message": "Emulator start requested. " + WAKEUP_HINT + " "
                   + STOP_HINT + " Poll get_status until connected=true; "
                   "the %d-minute auto-destroy countdown starts once connected."
                   % AUTO_DESTROY_MINUTES,
    }


def do_stop(args):
    if not STATE.get("run_id"):
        return {"ok": True, "stopped": False,
                "detail": "No run tracked by this MCP (last_run_id: %s)."
                          % STATE.get("last_run_id")}
    graceful = None
    if STATE.get("api_url"):
        try:
            code, body = _api("POST", "/v1/shutdown",
                              body={"reason": "stop_emulator via andemu-mcp",
                                    "delay": 1}, timeout=15)
            graceful = {"http": code, "response": body}
        except Exception as exc:
            graceful = {"error": str(exc)}
    code, resp = _gh("POST", "/repos/%s/%s/actions/runs/%s/cancel"
                     % (OWNER, REPO, STATE["run_id"]))
    graceful_ok = bool(isinstance(graceful, dict)
                       and graceful.get("http") in (200, 202))
    cancel_ok = code in (200, 202)
    result = {
        "ok": cancel_ok or graceful_ok,
        "stopped_http": code,
        "session_id": STATE["run_id"],
        "graceful_shutdown": graceful,
        "detail": ("Stop accepted; emulator shuts down shortly." if cancel_ok
                   else ("Graceful shutdown accepted; session may already be "
                         "stopping (HTTP %s)." % code if graceful_ok
                         else _dumps_trunc(resp, 300))),
    }
    _schedule_cooldown("manual stop_emulator")
    _clear_session_state()
    result["cooldown_until"] = STATE.get("cooldown_until")
    if STATE.get("cooldown_until"):
        result["cooldown_remaining_seconds"] = _remaining_seconds(
            STATE["cooldown_until"])
        result["detail"] += " A %d-minute cooldown applies before the next " \
                            "start." % COOLDOWN_MINUTES
    return result


def do_get_id(args):
    run_id = STATE.get("run_id") or STATE.get("last_run_id")
    result = {
        "ok": True,
        "id": ("andemu-%s" % run_id) if run_id else None,
        "session_id": run_id,
        "active": bool(STATE.get("run_id")),
        "api_url": STATE.get("api_url"),
        "started_at": STATE.get("dispatched_at"),
        "state_file": STATE_PATH,
    }
    result.update(_timer_info())
    return result


def do_get_status(args):
    force = bool(args.get("force"))
    _expire_cooldown()
    # Lazy watchdog: a tool call past the deadline destroys immediately
    # (covers the case where the MCP was restarted and lost the thread).
    if STATE.get("run_id") and STATE.get("auto_destroy_at"):
        if (_remaining_seconds(STATE["auto_destroy_at"]) or 0) <= 0:
            return dict(_do_auto_destroy("lazy watchdog"),
                        **{"source": "lazy_watchdog"})
    if not STATE.get("run_id"):
        now = time.time()
        adopted = None
        if force or now - float(STATE.get("last_poll") or 0) >= POLL_MIN_INTERVAL:
            with _STATE_LOCK:
                STATE["last_poll"] = now
                _save_state()
            try:
                adopted = _adopt_active_run()
            except Exception:
                adopted = None
        if not adopted:
            result = {"ok": True, "connected": False, "state": "disconnected",
                      "detail": "No active emulator session found. Call "
                                "start_emulator first.",
                      "last_session_id": STATE.get("last_run_id")}
            result.update(_timer_info())
            return result
    run = _active_run() or {}
    run_status = run.get("status", "unknown")
    conclusion = run.get("conclusion") or STATE.get("run_conclusion")
    elapsed_min = None
    if STATE.get("dispatched_at"):
        try:
            started = time.strptime(STATE["dispatched_at"],
                                    "%Y-%m-%dT%H:%M:%SZ")
            elapsed_min = round((time.time() - calendar.timegm(started)) / 60.0, 1)
        except Exception:
            pass

    if run_status == "completed":
        result = {"ok": True, "connected": False, "state": "disconnected",
                  "session_id": STATE["run_id"], "conclusion": conclusion,
                  "elapsed_minutes": elapsed_min,
                  "detail": "Emulator session ended (status: %s). "
                            "Call start_emulator to start a new one."
                            % (conclusion or "unknown")}
        _clear_session_state()
        result.update(_timer_info())
        return result

    discovered_status = {}
    if not STATE.get("api_url"):
        _discover_url(force=force, out_status=discovered_status, run=run)
        if not STATE.get("api_url") and run_status in ("queued", "in_progress"):
            _ensure_bg_poll()

    if STATE.get("api_url"):
        stale_err = None
        try:
            if "body" in discovered_status:
                code, body = 200, discovered_status["body"]
            else:
                code, body = _api("GET", "/v1/status", timeout=15)
            if code == 200 and isinstance(body, dict) and body.get("ok"):
                if not STATE.get("auto_destroy_at"):
                    with _STATE_LOCK:
                        destroy_ts = time.time() + AUTO_DESTROY_MINUTES * 60
                        STATE["auto_destroy_at"] = time.strftime(
                            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(destroy_ts))
                        _save_state()
                _ensure_watchdog()
                result = {"ok": True, "connected": True, "state": "connected",
                          "api_url": STATE["api_url"], "run_id": STATE["run_id"],
                          "run_status": run_status,
                          "elapsed_minutes": elapsed_min,
                          "stop_hint": STOP_HINT,
                          "device": {k: body.get(k) for k in
                                     ("device", "boot_completed",
                                      "boot_status", "api_version",
                                      "uptime_seconds")}}
                result.update(_timer_info())
                return result
            stale_err = "HTTP %s" % code
        except Exception as exc:
            stale_err = str(exc)

        # Cached tunnel failed while the run is still alive: clear and try rediscovery.
        old_url = STATE.get("api_url")
        if run_status in ("queued", "in_progress"):
            with _STATE_LOCK:
                STATE["api_url"] = None
                STATE["api_url_pending"] = None
                STATE["api_url_found_at"] = None
                _save_state()
            rediscovered = {}
            new_url = _discover_url(force=True, out_status=rediscovered, run=run)
            if new_url and "body" in rediscovered:
                body = rediscovered["body"]
                result = {"ok": True, "connected": True, "state": "connected",
                          "api_url": new_url, "run_id": STATE["run_id"],
                          "run_status": run_status,
                          "elapsed_minutes": elapsed_min,
                          "rediscovered_from": old_url,
                          "stop_hint": STOP_HINT,
                          "device": {k: body.get(k) for k in
                                     ("device", "boot_completed",
                                      "boot_status", "api_version",
                                      "uptime_seconds")}}
                result.update(_timer_info())
                return result
            _ensure_bg_poll()

        result = {"ok": True, "connected": False, "state": "unreachable",
                  "api_url": old_url,
                  "api_url_pending": STATE.get("api_url_pending"),
                  "run_status": run_status,
                  "elapsed_minutes": elapsed_min,
                  "stop_hint": STOP_HINT,
                  "detail": "Tunnel URL (%s) probe failed (%s). %s"
                            % (old_url, stale_err, STOP_HINT)}
        result.update(_timer_info())
        return result

    pending = STATE.get("api_url_pending")
    if run_status in ("queued", "in_progress"):
        if pending:
            detail = ("Emulator endpoint discovered (%s) but /v1/status is not "
                      "reachable yet (still booting / propagating). Next "
                      "get_status probes it directly. %s"
                      % (pending, WAKEUP_HINT))
        else:
            detail = ("Emulator is starting up and not online yet. "
                      "%s" % WAKEUP_HINT)
        result = {"ok": True, "connected": False, "state": "starting",
                  "api_url": None,
                  "api_url_pending": pending,
                  "session_id": STATE["run_id"],
                  "elapsed_minutes": elapsed_min,
                  "wakeup_hint": WAKEUP_HINT,
                  "stop_hint": STOP_HINT,
                  "detail": detail + " " + STOP_HINT}
        result.update(_timer_info())
        return result
    result = {"ok": True, "connected": False, "state": "unknown",
              "api_url_pending": pending,
              "run_status": run_status}
    result.update(_timer_info())
    return result


# ---------------------------------------------------------------------------
# Andemu API tool handlers
# ---------------------------------------------------------------------------

def do_device_status(args):
    qs = "?details=true" if args.get("details") else ""
    code, body = _api("GET", "/v1/status" + qs)
    return {"http": code, "response": body}


def do_device_info(args):
    code, body = _api("GET", "/v1/device")
    return {"http": code, "response": body}


def do_screenshot(args):
    code, data = _api("GET", "/v1/screenshot", timeout=120, raw=True)
    if code != 200 or not data.startswith(b"\x89PNG"):
        raise RuntimeError("screenshot failed (HTTP %s): %s"
                           % (code, _trunc(data.decode("utf-8", "replace"), 300)))
    out = str(args.get("path") or os.path.join(
        _state_dir(), "andemu_screen_%d.png" % int(time.time())))
    if not os.path.isabs(out):
        out = os.path.abspath(out)
    with open(out, "wb") as fh:
        fh.write(data)
    return {"ok": True, "path": out, "bytes": len(data),
            "hint": "Display with ![screenshot](%s)" % out}


def do_hierarchy(args):
    qs = "?compressed=true" if args.get("compressed") else ""
    code, text = _api("GET", "/v1/hierarchy" + qs, timeout=90, raw=True)
    xml = text.decode("utf-8", "replace")
    if code != 200:
        raise RuntimeError("hierarchy failed (HTTP %s): %s" % (code, xml[:300]))
    save = args.get("save_path")
    if save:
        save = os.path.abspath(os.path.expanduser(save))
        with open(save, "w", encoding="utf-8") as fh:
            fh.write(xml)
    result = {"ok": True, "http": code, "bytes": len(xml),
              "xml": _trunc(xml, 50000)}
    if save:
        result["saved_to"] = save
    return result


def do_logcat(args):
    params = {}
    for key in ("lines", "level", "tag", "package", "format"):
        if key in args and args[key] is not None:
            params[key] = args[key]
    qs = ("?" + urllib.parse.urlencode(params)) if params else ""
    code, data = _api("GET", "/v1/logcat" + qs, timeout=90, raw=True)
    text = data.decode("utf-8", "replace")
    if code != 200:
        raise RuntimeError("logcat failed (HTTP %s): %s" % (code, text[:300]))
    return {"ok": True, "http": code, "log": _trunc(text, 30000)}


def do_logcat_clear(args):
    code, body = _api("POST", "/v1/logcat/clear", body={})
    return {"http": code, "response": body}


def do_tap(args):
    body = {"x": int(args["x"]), "y": int(args["y"])}
    if args.get("duration") is not None:
        body["duration"] = int(args["duration"])
    if args.get("count") is not None:
        body["count"] = int(args["count"])
    code, resp = _api("POST", "/v1/tap", body=body)
    return {"http": code, "response": resp}


def do_swipe(args):
    body = {"x1": int(args["x1"]), "y1": int(args["y1"]),
            "x2": int(args["x2"]), "y2": int(args["y2"])}
    if args.get("duration") is not None:
        body["duration"] = int(args["duration"])
    code, resp = _api("POST", "/v1/swipe", body=body)
    return {"http": code, "response": resp}


def do_type(args):
    body = {"text": str(args["text"])}
    if args.get("submit") is not None:
        body["submit"] = bool(args["submit"])
    code, resp = _api("POST", "/v1/type", body=body)
    return {"http": code, "response": resp}


def do_key(args):
    body = {}
    if args.get("key"):
        body["key"] = str(args["key"])
    elif args.get("keycode") is not None:
        body["keycode"] = int(args["keycode"])
    else:
        raise RuntimeError("Provide 'key' (name, e.g. HOME) or 'keycode'.")
    if args.get("longpress") is not None:
        body["longpress"] = bool(args["longpress"])
    code, resp = _api("POST", "/v1/key", body=body)
    return {"http": code, "response": resp}


def do_keycodes(args):
    code, body = _api("GET", "/v1/keycodes")
    return {"http": code, "response": body}


def do_packages(args):
    params = {}
    if args.get("third_party") is not None:
        params["third_party"] = "true" if args["third_party"] else "false"
    if args.get("system") is not None:
        params["system"] = "true" if args["system"] else "false"
    if args.get("filter"):
        params["filter"] = str(args["filter"])
    qs = ("?" + urllib.parse.urlencode(params)) if params else ""
    code, body = _api("GET", "/v1/packages" + qs)
    return {"http": code, "response": body}


def do_upload(args):
    path = os.path.abspath(os.path.expanduser(str(args["path"])))
    if not os.path.isfile(path):
        raise RuntimeError("APK not found: %s" % path)
    size = os.path.getsize(path)
    if size > 200 * 1024 * 1024:
        raise RuntimeError("APK exceeds the API's 200 MB upload limit.")
    filename = args.get("filename") or os.path.basename(path)
    base = _require_api().rstrip("/")
    parsed = urllib.parse.urlparse(base)
    conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" \
        else http.client.HTTPConnection
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    req_path = (parsed.path.rstrip("/") + "/v1/upload?filename="
                + urllib.parse.quote(filename))
    conn = conn_cls(parsed.hostname, port, timeout=600)
    try:
        conn.putrequest("POST", req_path)
        conn.putheader("User-Agent", "andemu-mcp")
        conn.putheader("Content-Type", "application/octet-stream")
        conn.putheader("Content-Length", str(size))
        conn.endheaders()
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(1024 * 1024)
                if not chunk:
                    break
                conn.send(chunk)
        resp = conn.getresponse()
        raw = resp.read()
        code = resp.status
    finally:
        conn.close()
    text = raw.decode("utf-8", "replace")
    try:
        body = json.loads(text) if text.strip() else {}
    except Exception:
        body = {"raw": text}
    return {"http": code, "response": body}


def do_install(args):
    body = {}
    for key in ("grant_permissions", "allow_downgrade", "allow_test"):
        if args.get(key) is not None:
            body[key] = bool(args[key])
    code, resp = _api("POST", "/v1/install", body=body, timeout=240)
    return {"http": code, "response": resp}


def do_launch(args):
    body = {"package": str(args["package"])}
    for key in ("activity", "uri"):
        if args.get(key):
            body[key] = str(args[key])
    if args.get("stop_first") is not None:
        body["stop_first"] = bool(args["stop_first"])
    code, resp = _api("POST", "/v1/launch", body=body, timeout=60)
    return {"http": code, "response": resp}


def do_stop_app(args):
    code, resp = _api("POST", "/v1/stop", body={"package": str(args["package"])})
    return {"http": code, "response": resp}


def do_clear_app(args):
    code, resp = _api("POST", "/v1/clear", body={"package": str(args["package"])})
    return {"http": code, "response": resp}


def do_uninstall(args):
    body = {"package": str(args["package"])}
    if args.get("keep_data") is not None:
        body["keep_data"] = bool(args["keep_data"])
    code, resp = _api("POST", "/v1/uninstall", body=body, timeout=90)
    return {"http": code, "response": resp}


def do_open_url(args):
    body = {"url": str(args["url"])}
    if args.get("package"):
        body["package"] = str(args["package"])
    code, resp = _api("POST", "/v1/open-url", body=body)
    return {"http": code, "response": resp}


def do_shutdown(args):
    body = {}
    if args.get("reason"):
        body["reason"] = str(args["reason"])
    if args.get("delay") is not None:
        body["delay"] = float(args["delay"])
    code, resp = _api("POST", "/v1/shutdown", body=body, timeout=30)
    if code in (200, 202):
        _schedule_cooldown("graceful shutdown_emulator tool")
        _clear_session_state()
    return {"http": code, "response": resp,
            "note": "Graceful shutdown requested; emulator stops on its own. "
                    "Use stop_emulator to force-stop immediately.",
            "cooldown_until": STATE.get("cooldown_until")}


def do_overview(args):
    code, body = _api("GET", "/")
    return {"http": code, "overview": _trunc(json.dumps(body), 8000)}


def do_help(args):
    params = {}
    for key in ("endpoint", "tag", "format"):
        if args.get(key):
            params[key] = str(args[key])
    qs = ("?" + urllib.parse.urlencode(params)) if params else ""
    code, data = _api("GET", "/v1/help" + qs, timeout=60, raw=True)
    text = data.decode("utf-8", "replace")
    try:
        parsed = json.loads(text)
        out = _dumps_trunc(parsed, 40000)
    except Exception:
        out = _trunc(text, 40000)
    return {"http": code, "help": out}


def do_openapi(args):
    code, data = _api("GET", "/openapi.json", timeout=60, raw=True)
    return {"http": code, "openapi": _trunc(data.decode("utf-8", "replace"), 20000)}


# ---------------------------------------------------------------------------
# MCP plumbing
# ---------------------------------------------------------------------------

def _s(desc, enum=None):
    d = {"type": "string", "description": desc}
    if enum:
        d["enum"] = enum
    return d


def _i(desc, minimum=None, maximum=None):
    d = {"type": "integer", "description": desc}
    if minimum is not None:
        d["minimum"] = minimum
    if maximum is not None:
        d["maximum"] = maximum
    return d


def _b(desc):
    return {"type": "boolean", "description": desc}


def _tool(name, desc, props, required=None):
    return {"name": name, "description": desc,
            "inputSchema": {"type": "object", "properties": props,
                            "required": required or []}}


TOOLS = [
    _tool("start_emulator",
          "Start the remote Android emulator. Start Andemu ~200 seconds "
          "earlier than whenever you need it (e.g. before compiling a small "
          "app, or midway through a long build for a large app — always 200 "
          "seconds early). Waking up takes almost 2 minutes 45 seconds. "
          "Returns the session id. The session auto-destroys %d minutes after "
          "connect (then %d-minute cooldown before restart): use get_status "
          "and watch the countdown — whenever you see countdown remaining "
          "and won't or can't use it in that time, stop/terminate it right "
          "away with stop_emulator."
          % (AUTO_DESTROY_MINUTES, COOLDOWN_MINUTES), {}),
    _tool("stop_emulator",
          "Stop the remote Android emulator (graceful /v1/shutdown, then "
          "force-stop).", {}),
    _tool("get_id",
          "Return the identification for the current/last emulator session "
          "(id like 'andemu-<session_id>', session id, API URL if known) "
          "plus the auto-destroy countdown and cooldown timers.", {}),
    _tool("get_status",
          "Connected/disconnected info for the emulator. States: connected, "
          "starting (booting, not online yet), unreachable (endpoint known, "
          "API not answering), disconnected. Always includes the auto-destroy "
          "countdown (remaining time until the emulator is destroyed) and the "
          "post-destroy cooldown timer. Whenever you see countdown remaining "
          "and won't or can't use it in that time, stop/terminate it right "
          "away with stop_emulator.",
          {"force": _b("Force an immediate status refresh instead of the "
                       "throttled check.")}),
    _tool("device_status",
          "Andemu GET /v1/status — fast online/boot probe.",
          {"details": _b("Include device metadata.")}),
    _tool("device_info", "Andemu GET /v1/device — model, Android version, "
          "SDK, ABI, screen, battery, foreground app.", {}),
    _tool("screenshot",
          "Andemu GET /v1/screenshot — save the current screen as a PNG and "
          "return its absolute path.",
          {"path": _s("Absolute output path (defaults to a temp file).")}),
    _tool("ui_hierarchy",
          "Andemu GET /v1/hierarchy — UIAutomator XML tree with element "
          "bounds and resource-ids.",
          {"compressed": _b("Omit non-interactive layout wrappers."),
           "save_path": _s("Optional absolute path to save the full XML.")}),
    _tool("logcat",
          "Andemu GET /v1/logcat — tail the Android logcat buffer.",
          {"lines": _i("Max trailing lines (1-10000)."),
           "level": _s("Minimum priority.", ["V", "D", "I", "W", "E", "F", "S"]),
           "tag": _s("Filter by log tag."),
           "package": _s("Filter by package PID."),
           "format": _s("Output format.", ["text", "json"])}),
    _tool("logcat_clear", "Andemu POST /v1/logcat/clear — flush logcat.", {}),
    _tool("tap",
          "Andemu POST /v1/tap — tap at pixel coordinates.",
          {"x": _i("Horizontal pixel.", 0), "y": _i("Vertical pixel.", 0),
           "duration": _i("Hold ms for long-press.", 1, 10000),
           "count": _i("Repeat count (2 = double-tap).", 1, 10)},
          ["x", "y"]),
    _tool("swipe",
          "Andemu POST /v1/swipe — swipe between two points.",
          {"x1": _i("Start X.", 0), "y1": _i("Start Y.", 0),
           "x2": _i("End X.", 0), "y2": _i("End Y.", 0),
           "duration": _i("Gesture ms (50-10000, default 300).")},
          ["x1", "y1", "x2", "y2"]),
    _tool("type_text",
          "Andemu POST /v1/type — safely typed text input.",
          {"text": _s("Text to type."), "submit": _b("Press Enter after.")},
          ["text"]),
    _tool("key",
          "Andemu POST /v1/key — key event by name (HOME, BACK, ENTER, ...) "
          "or numeric keycode.",
          {"key": _s("Keycode name (see api_keycodes)."),
           "keycode": _i("Numeric Android keycode (0-400).", 0, 400),
           "longpress": _b("Long-press the key.")}),
    _tool("api_keycodes", "Andemu GET /v1/keycodes — named keycode catalog.",
          {}),
    _tool("list_packages",
          "Andemu GET /v1/packages — installed packages.",
          {"third_party": _b("Only third-party apps."),
           "system": _b("Include system apps."),
           "filter": _s("Substring filter on package name.")}),
    _tool("upload_apk",
          "Andemu POST /v1/upload — upload a local APK (max 200 MB).",
          {"path": _s("Absolute path to the .apk on this machine."),
           "filename": _s("Override the uploaded filename.")},
          ["path"]),
    _tool("install_apk",
          "Andemu POST /v1/install — install the staged APK.",
          {"grant_permissions": _b("Grant all runtime permissions (-g)."),
           "allow_downgrade": _b("Allow version downgrade (-d)."),
           "allow_test": _b("Allow test packages (-t).")}),
    _tool("launch_app",
          "Andemu POST /v1/launch — launch an installed app.",
          {"package": _s("Package name."), "activity": _s("Explicit activity."),
           "uri": _s("Deep-link URI (requires package)."),
           "stop_first": _b("Force-stop before launching.")},
          ["package"]),
    _tool("stop_app", "Andemu POST /v1/stop — force-stop an app.",
          {"package": _s("Package name.")}, ["package"]),
    _tool("clear_app", "Andemu POST /v1/clear — clear app data/cache.",
          {"package": _s("Package name.")}, ["package"]),
    _tool("uninstall_app", "Andemu POST /v1/uninstall — remove an app.",
          {"package": _s("Package name."),
           "keep_data": _b("Keep data and caches (-k).")}, ["package"]),
    _tool("open_url",
          "Andemu POST /v1/open-url — open a URL/deep link.",
          {"url": _s("Full URL or URI with scheme."),
           "package": _s("Restrict to a package.")}, ["url"]),
    _tool("shutdown_emulator",
          "Andemu POST /v1/shutdown — graceful self-destruct (stops the "
          "emulator session cleanly).",
          {"reason": _s("Why the shutdown was requested."),
           "delay": {"type": "number",
                     "description": "Seconds to wait (0.1-30, default 1)."}}),
    _tool("api_overview", "Andemu GET / — API overview and endpoint index.",
          {}),
    _tool("api_help",
          "Andemu GET /v1/help — full API documentation.",
          {"endpoint": _s("Filter by path (e.g. /v1/tap)."),
           "tag": _s("Filter by tag."),
           "format": _s("Output format.", ["json", "text"])}),
    _tool("api_openapi", "Andemu GET /openapi.json — OpenAPI spec "
          "(truncated).", {}),
]

HANDLERS = {
    "start_emulator": do_start,
    "stop_emulator": do_stop,
    "get_id": do_get_id,
    "get_status": do_get_status,
    "device_status": do_device_status,
    "device_info": do_device_info,
    "screenshot": do_screenshot,
    "ui_hierarchy": do_hierarchy,
    "logcat": do_logcat,
    "logcat_clear": do_logcat_clear,
    "tap": do_tap,
    "swipe": do_swipe,
    "type_text": do_type,
    "key": do_key,
    "api_keycodes": do_keycodes,
    "list_packages": do_packages,
    "upload_apk": do_upload,
    "install_apk": do_install,
    "launch_app": do_launch,
    "stop_app": do_stop_app,
    "clear_app": do_clear_app,
    "uninstall_app": do_uninstall,
    "open_url": do_open_url,
    "shutdown_emulator": do_shutdown,
    "api_overview": do_overview,
    "api_help": do_help,
    "api_openapi": do_openapi,
}


def handle_message(msg):
    method = msg.get("method") if isinstance(msg, dict) else None
    has_id = isinstance(msg, dict) and "id" in msg
    req_id = msg.get("id") if isinstance(msg, dict) else None
    if not isinstance(msg, dict) or not isinstance(method, str):
        if has_id:
            return {"jsonrpc": "2.0", "id": req_id,
                    "error": {"code": -32600, "message": "Invalid Request"}}
        return None
    if method.startswith("notifications/"):
        return None
    if method == "initialize":
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        pv = params.get("protocolVersion")
        if not isinstance(pv, str):
            pv = "2024-11-05"
        return {"jsonrpc": "2.0", "id": req_id, "result": {
            "protocolVersion": pv,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "andemu", "version": "1.0.0"}}}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        name = params.get("name")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            args = {}
        try:
            handler = HANDLERS.get(name)
            if handler is None:
                raise ValueError("unknown tool: %r" % (name,))
            result = handler(args)
            text = result if isinstance(result, str) else json.dumps(result)
            return {"jsonrpc": "2.0", "id": req_id,
                    "result": {"content": [{"type": "text", "text": text}]}}
        except Exception as exc:
            emsg = str(exc) or repr(exc)
            return {"jsonrpc": "2.0", "id": req_id,
                    "result": {"content": [{"type": "text",
                                            "text": "Error: " + emsg}],
                               "isError": True}}
    if not has_id:
        return None
    return {"jsonrpc": "2.0", "id": req_id,
            "error": {"code": -32601, "message": "Method not found"}}


def main():
    _load_state()
    _ensure_watchdog()
    stdin = sys.stdin
    stdout = sys.stdout
    while True:
        line = stdin.readline()
        if line == "":
            break
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except Exception:
            stdout.write(json.dumps({"jsonrpc": "2.0", "id": None,
                                     "error": {"code": -32700,
                                               "message": "Parse error"}}) + "\n")
            stdout.flush()
            continue
        try:
            resp = handle_message(msg)
        except Exception:
            resp = {"jsonrpc": "2.0",
                    "id": msg.get("id") if isinstance(msg, dict) else None,
                    "error": {"code": -32603, "message": "Internal error"}}
        if resp is not None:
            stdout.write(json.dumps(resp) + "\n")
            stdout.flush()


if __name__ == "__main__":
    main()
