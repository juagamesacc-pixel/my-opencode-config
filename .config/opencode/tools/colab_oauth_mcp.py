#!/usr/bin/env python3
"""Standalone stdlib-only MCP server (stdio) for Google Colab with Desktop OAuth JSON auth.

Supports authenticating with a Google OAuth Desktop client_secret.json file
(installed/web OAuth client with PKCE + loopback or manual code completion) OR
a pre-authorized token.json containing a refresh_token/access_token.

Zero external pip dependencies: uses only Python stdlib (including a minimal
RFC 6455 WebSocket client over ssl/socket for Jupyter kernel execution).

Environment variables:
  COLAB_OAUTH_TOKEN_PATH  Path to store/load authorized token.json
                          (default: ~/.config/colab_oauth_mcp/token.json)
  COLAB_OAUTH_CLIENT_JSON Optional default path to desktop client_secret.json
  COLAB_GCP_QUOTA_PROJECT Optional X-Goog-User-Project header for Colab API
"""

import base64
import hashlib
import http.server
import json
import os
import secrets
import socket
import ssl
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from pathlib import Path

COLAB_API = "https://colaboratory.googleapis.com"
DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"
DEFAULT_AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
USERINFO_URI = "https://openidconnect.googleapis.com/v1/userinfo"

SCOPES = [
    "https://www.googleapis.com/auth/colaboratory",
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/drive.file",
    "openid",
    "email",
    "profile",
]

TOKEN_PATH = Path(
    os.environ.get(
        "COLAB_OAUTH_TOKEN_PATH",
        str(Path.home() / ".config" / "colab_oauth_mcp" / "token.json"),
    )
)
PENDING_AUTH_PATH = TOKEN_PATH.with_name("pending_auth.json")
STATE_PATH = TOKEN_PATH.with_name("active_runtime.json")
DEFAULT_CLIENT_JSON = os.environ.get("COLAB_OAUTH_CLIENT_JSON", "")
GCP_QUOTA_PROJECT = os.environ.get("COLAB_GCP_QUOTA_PROJECT", "")
TOKEN_REFRESH_BUFFER_SEC = 300
USER_AGENT = "colab-oauth-mcp/1.0"


# ============================================================
# FILE HELPERS
# ============================================================

def _write_secret_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def _read_json(path: Path):
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _http_json(url: str, method: str = "GET", headers=None, body=None, timeout: int = 60):
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    data = None
    if body is not None:
        if isinstance(body, (dict, list)):
            data = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json; charset=utf-8")
        elif isinstance(body, str):
            data = body.encode("utf-8")
        else:
            data = body
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw.decode("utf-8")) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace") if e.fp else ""
        try:
            err_obj = json.loads(raw)
            msg = (
                err_obj.get("error", {}).get("message")
                if isinstance(err_obj.get("error"), dict)
                else err_obj.get("error_description") or err_obj.get("error") or err_obj.get("message")
            )
        except Exception:
            msg = raw[:400]
        raise RuntimeError(f"HTTP {e.code} from {url}: {msg or raw[:300]}") from e


# ============================================================
# OAUTH / TOKEN MANAGEMENT
# ============================================================

def _parse_oauth_json(raw: dict) -> dict:
    """Support Google Desktop client_secret.json (installed/web) and saved token.json."""
    block = raw.get("installed") or raw.get("web") or raw
    client_id = str(block.get("client_id") or "").strip()
    client_secret = str(block.get("client_secret") or "").strip()
    auth_uri = str(block.get("auth_uri") or DEFAULT_AUTH_URI).strip()
    token_uri = str(block.get("token_uri") or DEFAULT_TOKEN_URI).strip()
    refresh_token = str(block.get("refresh_token") or raw.get("refresh_token") or "").strip()
    access_token = str(block.get("access_token") or raw.get("access_token") or "").strip()
    expires_at = block.get("expires_at") or raw.get("expires_at") or 0
    quota_project = str(block.get("quota_project_id") or raw.get("quota_project_id") or "").strip()
    return {
        "client_id": client_id,
        "client_secret": client_secret,
        "auth_uri": auth_uri,
        "token_uri": token_uri,
        "refresh_token": refresh_token,
        "access_token": access_token,
        "expires_at": float(expires_at) if expires_at else 0.0,
        "quota_project": quota_project,
    }


def _post_token(token_uri: str, form_fields: dict) -> dict:
    encoded = urllib.parse.urlencode(form_fields).encode("utf-8")
    _, data = _http_json(
        token_uri,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        body=encoded,
        timeout=30,
    )
    return data


def _fetch_userinfo(access_token: str) -> dict:
    try:
        _, info = _http_json(
            USERINFO_URI,
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=15,
        )
        return info
    except Exception:
        return {}


def _save_token_data(parsed: dict, token_resp: dict) -> dict:
    now = time.time()
    access_token = token_resp.get("access_token") or parsed.get("access_token") or ""
    refresh_token = token_resp.get("refresh_token") or parsed.get("refresh_token") or ""
    expires_in = float(token_resp.get("expires_in", 3600))
    info = _fetch_userinfo(access_token) if access_token else {}
    saved = {
        "client_id": parsed["client_id"],
        "client_secret": parsed["client_secret"],
        "token_uri": parsed.get("token_uri") or DEFAULT_TOKEN_URI,
        "refresh_token": refresh_token,
        "access_token": access_token,
        "expires_at": now + expires_in,
        "scope": token_resp.get("scope", " ".join(SCOPES)),
        "email": info.get("email") or parsed.get("email") or "",
        "name": info.get("name") or parsed.get("name") or "",
        "quota_project": parsed.get("quota_project") or GCP_QUOTA_PROJECT,
    }
    _write_secret_json(TOKEN_PATH, saved)
    return saved


def _load_token() -> dict:
    data = _read_json(TOKEN_PATH)
    if not data:
        raise RuntimeError(
            f"Not authenticated. Call colab_auth_with_json with your desktop client_secret.json "
            f"(no token found at {TOKEN_PATH})."
        )
    return data


def _refresh_access_token(tok: dict) -> dict:
    refresh_token = tok.get("refresh_token")
    client_id = tok.get("client_id")
    if not refresh_token or not client_id:
        raise RuntimeError(
            "Saved token cannot be refreshed (missing refresh_token or client_id). "
            "Re-authenticate with colab_auth_with_json."
        )
    form = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
    }
    if tok.get("client_secret"):
        form["client_secret"] = tok["client_secret"]
    resp = _post_token(tok.get("token_uri") or DEFAULT_TOKEN_URI, form)
    return _save_token_data(tok, resp)


def _get_valid_token(force_refresh: bool = False) -> dict:
    tok = _load_token()
    now = time.time()
    access = tok.get("access_token") or ""
    expires_at = float(tok.get("expires_at") or 0)
    if force_refresh or not access or (expires_at and now >= expires_at - TOKEN_REFRESH_BUFFER_SEC):
        if tok.get("refresh_token") and tok.get("client_id"):
            return _refresh_access_token(tok)
        if force_refresh or not access:
            raise RuntimeError("Access token expired and no refresh_token is saved. Re-authenticate.")
    return tok


def _pkce_pair():
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode("ascii")
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _build_auth_url(parsed: dict, redirect_uri: str, state: str, challenge: str) -> str:
    params = {
        "client_id": parsed["client_id"],
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return f"{parsed['auth_uri']}?{urllib.parse.urlencode(params)}"


def _exchange_code(pending: dict, code: str) -> dict:
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": pending["client_id"],
        "redirect_uri": pending["redirect_uri"],
        "code_verifier": pending["code_verifier"],
    }
    if pending.get("client_secret"):
        form["client_secret"] = pending["client_secret"]
    resp = _post_token(pending.get("token_uri") or DEFAULT_TOKEN_URI, form)
    saved = _save_token_data(pending, resp)
    if PENDING_AUTH_PATH.exists():
        try:
            PENDING_AUTH_PATH.unlink()
        except OSError:
            pass
    return saved


def _colab_request(path: str, method: str = "GET", body=None, timeout: int = 60):
    url = path if path.startswith("http") else f"{COLAB_API}{path}"
    for attempt in range(2):
        tok = _get_valid_token(force_refresh=(attempt == 1))
        headers = {"Authorization": f"Bearer {tok['access_token']}"}
        quota = tok.get("quota_project") or GCP_QUOTA_PROJECT
        if quota:
            headers["X-Goog-User-Project"] = quota
        try:
            _, data = _http_json(url, method=method, headers=headers, body=body, timeout=timeout)
            return data
        except RuntimeError as e:
            if attempt == 0 and "HTTP 401" in str(e):
                continue
            raise


# ============================================================
# RUNTIME HELPERS
# ============================================================

def _norm_accel(raw: str) -> str:
    up = (raw or "NONE").strip().upper()
    mapping = {
        "": "NONE",
        "CPU": "NONE",
        "NVIDIA_TESLA_T4": "T4",
        "NVIDIA_L4": "L4",
        "NVIDIA_A100": "A100",
        "NVIDIA_H100": "H100",
        "TPU_V5E": "V5E1",
        "TPU_V2": "V5E1",
        "TPU_V6E": "V6E1",
    }
    return mapping.get(up, up)


def _norm_variant(raw: str, accel: str) -> str:
    up = (raw or "").strip().upper()
    if up in ("VARIANT_CPU", "CPU"):
        return "VARIANT_CPU"
    if up in ("VARIANT_GPU", "GPU"):
        return "VARIANT_GPU"
    if up in ("VARIANT_TPU", "TPU"):
        return "VARIANT_TPU"
    if accel == "NONE":
        return "VARIANT_CPU"
    if "TPU" in accel or accel.startswith(("V5", "V6")):
        return "VARIANT_TPU"
    return "VARIANT_GPU"


def _norm_shape(raw: str) -> str:
    up = (raw or "").strip().upper()
    if up in ("SHAPE_HIGHMEM", "HIGHMEM", "HIGH_RAM"):
        return "SHAPE_HIGHMEM"
    return "SHAPE_STANDARD"


def _parse_runtime(obj: dict) -> dict:
    name = obj.get("name") or ""
    runtime_id = obj.get("runtimeId") or (name.rsplit("/", 1)[-1] if name else "")
    spec = obj.get("runtimeSpec") or obj
    conn = obj.get("connectionInfo") or obj.get("runtimeProxyInfo") or {}
    return {
        "runtime_id": runtime_id,
        "name": name,
        "state": obj.get("state") or "",
        "accelerator": spec.get("accelerator") or "NONE",
        "variant": spec.get("variant") or "VARIANT_CPU",
        "shape": spec.get("shape") or "SHAPE_STANDARD",
        "proxy_url": (conn.get("url") or conn.get("endpoint") or "").rstrip("/"),
        "proxy_token": conn.get("token") or "",
        "expire_time": conn.get("expireTime") or "",
    }


def _poll_operation(op_name: str, timeout_sec: int = 180) -> dict:
    clean = op_name.lstrip("/")
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        try:
            op = _colab_request(f"/v1beta/{clean}")
        except RuntimeError as e:
            if "HTTP 404" in str(e):
                op = _colab_request(f"/v1/{clean}")
            else:
                raise
        if op.get("done"):
            if "error" in op:
                raise RuntimeError(op["error"].get("message") or str(op["error"]))
            return op.get("response") or op
        time.sleep(2)
    raise RuntimeError(f"Timed out waiting for runtime operation {op_name}")


def _save_active_runtime(rt: dict) -> None:
    _write_secret_json(STATE_PATH, rt)


def _get_active_runtime(refresh: bool = False) -> dict:
    state = _read_json(STATE_PATH)
    if not state or not state.get("runtime_id"):
        raise RuntimeError(
            "No active Colab runtime selected. Call colab_create_runtime or colab_use_runtime first."
        )
    if refresh or not state.get("proxy_url") or not state.get("proxy_token"):
        data = _colab_request(f"/v1beta/runtimes/{state['runtime_id']}")
        rt = _parse_runtime(data)
        rt["session_id"] = state.get("session_id") or ""
        rt["kernel_id"] = state.get("kernel_id") or ""
        _save_active_runtime(rt)
        return rt
    return state


def _jupyter_http(rt: dict, path: str, method: str = "GET", body=None, timeout: int = 60):
    base = rt["proxy_url"].rstrip("/")
    url = f"{base}{path}"
    headers = {}
    if rt.get("proxy_token"):
        headers["X-Colab-Runtime-Proxy-Token"] = rt["proxy_token"]
    try:
        _, data = _http_json(url, method=method, headers=headers, body=body, timeout=timeout)
        return data
    except RuntimeError as e:
        if "HTTP 401" in str(e) or "HTTP 403" in str(e):
            rt_fresh = _get_active_runtime(refresh=True)
            headers = {}
            if rt_fresh.get("proxy_token"):
                headers["X-Colab-Runtime-Proxy-Token"] = rt_fresh["proxy_token"]
            _, data = _http_json(
                f"{rt_fresh['proxy_url'].rstrip('/')}{path}",
                method=method,
                headers=headers,
                body=body,
                timeout=timeout,
            )
            return data
        raise


def _ensure_kernel(rt: dict) -> dict:
    if rt.get("kernel_id"):
        try:
            _jupyter_http(rt, f"/api/kernels/{rt['kernel_id']}", timeout=10)
            return rt
        except Exception:
            pass
    payload = {
        "path": "colab_oauth_mcp.ipynb",
        "name": "colab_oauth_mcp.ipynb",
        "type": "notebook",
        "kernel": {"name": "python3"},
    }
    sess = _jupyter_http(rt, "/api/sessions", method="POST", body=payload, timeout=30)
    rt["session_id"] = sess.get("id", "")
    rt["kernel_id"] = (sess.get("kernel") or {}).get("id", "")
    if not rt["kernel_id"]:
        raise RuntimeError("Failed to create Jupyter kernel session on Colab runtime.")
    _save_active_runtime(rt)
    return rt


# ============================================================
# MINIMAL STDLIB RFC 6455 WEBSOCKET CLIENT
# ============================================================

class _SimpleWS:
    def __init__(self, url: str, extra_headers=None, timeout: int = 30):
        parsed = urllib.parse.urlparse(url)
        use_tls = parsed.scheme == "wss"
        host = parsed.hostname
        port = parsed.port or (443 if use_tls else 80)
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query

        raw_sock = socket.create_connection((host, port), timeout=timeout)
        if use_tls:
            ctx = ssl.create_default_context()
            self.sock = ctx.wrap_socket(raw_sock, server_hostname=host)
        else:
            self.sock = raw_sock
        self.sock.settimeout(timeout)

        key = base64.b64encode(os.urandom(16)).decode("ascii")
        lines = [
            f"GET {path} HTTP/1.1",
            f"Host: {host}" + (f":{parsed.port}" if parsed.port else ""),
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {key}",
            "Sec-WebSocket-Version: 13",
        ]
        for k, v in (extra_headers or {}).items():
            lines.append(f"{k}: {v}")
        req = "\r\n".join(lines) + "\r\n\r\n"
        self.sock.sendall(req.encode("utf-8"))

        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("WebSocket handshake failed: connection closed")
            buf += chunk
        header_bytes, self._leftover = buf.split(b"\r\n\r\n", 1)
        status_line = header_bytes.split(b"\r\n", 1)[0].decode("latin1")
        if " 101 " not in status_line:
            raise RuntimeError(f"WebSocket handshake rejected: {status_line}")

    def _recv_exact(self, n: int) -> bytes:
        out = bytearray()
        if self._leftover:
            take = min(n, len(self._leftover))
            out.extend(self._leftover[:take])
            self._leftover = self._leftover[take:]
        while len(out) < n:
            chunk = self.sock.recv(max(4096, n - len(out)))
            if not chunk:
                raise EOFError("WebSocket closed")
            out.extend(chunk)
        return bytes(out[:n]) if len(out) == n else (
            bytes(out[:n])
        )

    def send_text(self, text: str) -> None:
        payload = text.encode("utf-8")
        mask = os.urandom(4)
        header = bytearray([0x81])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def recv_message(self):
        chunks = []
        msg_opcode = None
        while True:
            b1, b2 = self._recv_exact(2)
            fin = (b1 & 0x80) != 0
            opcode = b1 & 0x0F
            masked = (b2 & 0x80) != 0
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else None
            payload = self._recv_exact(length) if length else b""
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x8:  # close
                return None
            if opcode == 0x9:  # ping -> pong
                self._send_pong(payload)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode != 0x0:
                msg_opcode = opcode
            chunks.append(payload)
            if fin:
                data = b"".join(chunks)
                if msg_opcode == 0x2:
                    return _decode_binary_jupyter(data)
                return data.decode("utf-8", errors="replace")

    def _send_pong(self, payload: bytes) -> None:
        mask = os.urandom(4)
        hdr = bytearray([0x8A, 0x80 | len(payload)]) + mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        try:
            self.sock.sendall(bytes(hdr) + masked)
        except OSError:
            pass

    def close(self) -> None:
        try:
            self.sock.sendall(b"\x88\x80" + os.urandom(4))
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def _decode_binary_jupyter(raw: bytes):
    if not raw:
        return None
    if raw[0] == ord("{"):
        return raw.decode("utf-8", errors="replace")
    if len(raw) < 8:
        return None
    n_parts = struct.unpack("!I", raw[:4])[0]
    if not (1 <= n_parts <= 64) or len(raw) < 4 * (n_parts + 1):
        return None
    json_start = struct.unpack("!I", raw[4:8])[0]
    json_end = struct.unpack("!I", raw[8:12])[0] if n_parts >= 2 else len(raw)
    if json_start < 4 * (n_parts + 1) or json_start >= json_end or json_end > len(raw):
        return None
    return raw[json_start:json_end].decode("utf-8", errors="replace")


def _execute_code(rt: dict, code: str, timeout_sec: int = 120) -> dict:
    rt = _ensure_kernel(rt)
    base = rt["proxy_url"].rstrip("/")
    ws_base = base.replace("https://", "wss://", 1).replace("http://", "ws://", 1)
    client_session = str(uuid.uuid4())
    params = {"session_id": client_session}
    if rt.get("proxy_token"):
        params["colab-runtime-proxy-token"] = rt["proxy_token"]
    ws_url = f"{ws_base}/api/kernels/{rt['kernel_id']}/channels?{urllib.parse.urlencode(params)}"

    ws = None
    try:
        try:
            ws = _SimpleWS(ws_url, timeout=max(30, timeout_sec))
        except Exception:
            ws = _SimpleWS(
                ws_url,
                extra_headers={"Origin": "https://colab.research.google.com"},
                timeout=max(30, timeout_sec),
            )

        msg_id = str(uuid.uuid4())
        req = {
            "header": {
                "msg_id": msg_id,
                "username": "colab_oauth_mcp",
                "session": client_session,
                "date": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()),
                "msg_type": "execute_request",
                "version": "5.3",
            },
            "parent_header": {},
            "metadata": {},
            "channel": "shell",
            "buffers": [],
            "content": {
                "code": code,
                "silent": False,
                "store_history": True,
                "user_expressions": {},
                "allow_stdin": False,
                "stop_on_error": True,
            },
        }
        ws.send_text(json.dumps(req))

        stdout_parts = []
        stderr_parts = []
        results = []
        errors = []
        status = "ok"
        exec_count = None
        got_reply = False
        got_idle = False
        deadline = time.time() + timeout_sec

        while time.time() < deadline and not (got_reply and got_idle):
            raw = ws.recv_message()
            if raw is None:
                break
            msg = json.loads(raw)
            parent = (msg.get("parent_header") or {}).get("msg_id")
            if parent != msg_id:
                continue
            mtype = msg.get("msg_type") or (msg.get("header") or {}).get("msg_type")
            content = msg.get("content") or {}
            if mtype == "stream":
                if content.get("name") == "stderr":
                    stderr_parts.append(content.get("text", ""))
                else:
                    stdout_parts.append(content.get("text", ""))
            elif mtype in ("execute_result", "display_data"):
                txt = (content.get("data") or {}).get("text/plain")
                if txt is not None:
                    results.append(txt)
            elif mtype == "error":
                tb = "\n".join(content.get("traceback") or [])
                errors.append(f"{content.get('ename', 'Error')}: {content.get('evalue', '')}\n{tb}".strip())
            elif mtype == "execute_reply":
                got_reply = True
                status = content.get("status", "ok")
                exec_count = content.get("execution_count")
            elif mtype == "status" and content.get("execution_state") == "idle":
                got_idle = True

        return {
            "status": status,
            "execution_count": exec_count,
            "stdout": "".join(stdout_parts),
            "stderr": "".join(stderr_parts),
            "results": results,
            "errors": errors,
        }
    finally:
        if ws is not None:
            ws.close()


# ============================================================
# NOTEBOOK HELPERS
# ============================================================

def _load_notebook(path_str: str) -> tuple:
    p = Path(path_str).expanduser()
    if p.is_file():
        return "local", p, json.loads(p.read_text(encoding="utf-8"))
    rt = _get_active_runtime()
    enc = urllib.parse.quote(path_str.lstrip("/"), safe="/")
    res = _jupyter_http(rt, f"/api/contents/{enc}?content=1")
    return "remote", path_str.lstrip("/"), res["content"]


def _save_notebook(kind: str, target, nb: dict) -> None:
    if kind == "local":
        target.write_text(json.dumps(nb, indent=2) + "\n", encoding="utf-8")
    else:
        rt = _get_active_runtime()
        enc = urllib.parse.quote(str(target).lstrip("/"), safe="/")
        _jupyter_http(
            rt,
            f"/api/contents/{enc}",
            method="PUT",
            body={"type": "notebook", "format": "json", "content": nb},
        )


def _cell_source(cell: dict) -> str:
    src = cell.get("source", "")
    return "".join(src) if isinstance(src, list) else str(src)


# ============================================================
# MCP TOOL DEFINITIONS
# ============================================================

TOOLS = [
    {
        "name": "colab_auth_status",
        "description": "Check current Google OAuth authentication status, saved account email, token path, and active Colab runtime.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "colab_auth_with_json",
        "description": (
            "Authenticate with Google Colab using a desktop OAuth client_secret.json file (or a pre-authorized token.json). "
            "If the JSON contains refresh_token/access_token, saves it immediately. "
            "If it is a client_secret.json ('installed'/'web'), starts PKCE OAuth: mode='url' returns an authorization URL "
            "for colab_auth_complete; mode='loopback' listens on localhost and completes automatically."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "json_path": {"type": "string", "description": "Path to desktop client_secret.json or token.json"},
                "mode": {"type": "string", "enum": ["url", "loopback"], "default": "url"},
                "open_browser": {"type": "boolean", "default": False},
                "timeout_sec": {"type": "integer", "default": 180},
            },
        },
    },
    {
        "name": "colab_auth_complete",
        "description": "Finish a pending PKCE OAuth flow started by colab_auth_with_json(mode='url') using the auth code or full redirect URL.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "code_or_redirect_url": {"type": "string"},
            },
            "required": ["code_or_redirect_url"],
        },
    },
    {
        "name": "colab_list_runtimes",
        "description": "List active Colab runtimes (and optionally eligible hardware specs).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_specs": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "colab_create_runtime",
        "description": "Provision a new Colab runtime and set it as active.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "accelerator": {"type": "string", "default": "NONE", "description": "NONE, T4, L4, A100, H100, V5E1, V6E1"},
                "variant": {"type": "string", "default": "", "description": "VARIANT_CPU, VARIANT_GPU, VARIANT_TPU (auto-detected if omitted)"},
                "shape": {"type": "string", "default": "SHAPE_STANDARD", "description": "SHAPE_STANDARD or SHAPE_HIGHMEM"},
            },
        },
    },
    {
        "name": "colab_use_runtime",
        "description": "Select an existing active Colab runtime by runtime_id as the active target for execution tools.",
        "inputSchema": {
            "type": "object",
            "properties": {"runtime_id": {"type": "string"}},
            "required": ["runtime_id"],
        },
    },
    {
        "name": "colab_delete_runtime",
        "description": "Terminate a Colab runtime by runtime_id (or the currently active runtime if omitted).",
        "inputSchema": {
            "type": "object",
            "properties": {"runtime_id": {"type": "string"}},
        },
    },
    {
        "name": "colab_get_notebook",
        "description": "Read a .ipynb notebook (local path or path on the active Colab runtime) and return its cells.",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
    {
        "name": "colab_update_cell",
        "description": "Update a cell's source (and optionally cell_type) in a .ipynb notebook (local or remote on active runtime).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "cell_index": {"type": "integer"},
                "source": {"type": "string"},
                "cell_type": {"type": "string", "enum": ["code", "markdown"]},
            },
            "required": ["path", "cell_index", "source"],
        },
    },
    {
        "name": "colab_run_cell",
        "description": "Execute Python code directly on the active Colab runtime kernel, or run a cell from a notebook (path + cell_index).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "code": {"type": "string"},
                "path": {"type": "string"},
                "cell_index": {"type": "integer"},
                "timeout_sec": {"type": "integer", "default": 120},
            },
        },
    },
    {
        "name": "colab_run_shell_command",
        "description": "Run a bash shell command inside the active Colab VM via the Jupyter kernel.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cmd": {"type": "string"},
                "timeout_sec": {"type": "integer", "default": 120},
            },
            "required": ["cmd"],
        },
    },
]


# ============================================================
# TOOL HANDLERS
# ============================================================

def tool_auth_status(args):
    tok = _read_json(TOKEN_PATH)
    rt = _read_json(STATE_PATH)
    if not tok:
        return json.dumps(
            {
                "authenticated": False,
                "token_path": str(TOKEN_PATH),
                "pending_auth": PENDING_AUTH_PATH.is_file(),
                "active_runtime": rt,
            },
            indent=2,
        )
    exp = float(tok.get("expires_at") or 0)
    return json.dumps(
        {
            "authenticated": True,
            "email": tok.get("email") or "",
            "name": tok.get("name") or "",
            "has_refresh_token": bool(tok.get("refresh_token")),
            "expires_in_sec": int(exp - time.time()) if exp else None,
            "client_id_prefix": (tok.get("client_id") or "")[:24],
            "token_path": str(TOKEN_PATH),
            "active_runtime": {
                "runtime_id": rt.get("runtime_id"),
                "accelerator": rt.get("accelerator"),
                "kernel_id": rt.get("kernel_id"),
            }
            if rt
            else None,
        },
        indent=2,
    )


def tool_auth_with_json(args):
    raw_path = (args.get("json_path") or DEFAULT_CLIENT_JSON or "").strip()
    if not raw_path:
        raise ValueError("Provide json_path to your desktop client_secret.json (or set COLAB_OAUTH_CLIENT_JSON).")
    p = Path(raw_path).expanduser()
    if not p.is_file():
        raise FileNotFoundError(f"JSON file not found: {p}")
    parsed = _parse_oauth_json(json.loads(p.read_text(encoding="utf-8")))

    # Pre-authorized token.json shortcut
    if parsed.get("refresh_token") or parsed.get("access_token"):
        saved = _save_token_data(parsed, {})
        if parsed.get("refresh_token") and parsed.get("client_id") and not parsed.get("access_token"):
            saved = _refresh_access_token(saved)
        return json.dumps(
            {
                "status": "authenticated",
                "source": "pre_authorized_json",
                "email": saved.get("email") or "",
                "has_refresh_token": bool(saved.get("refresh_token")),
                "token_path": str(TOKEN_PATH),
            },
            indent=2,
        )

    if not parsed.get("client_id"):
        raise ValueError("JSON file does not contain client_id or refresh_token/access_token.")

    mode = args.get("mode") or "url"
    verifier, challenge = _pkce_pair()
    state = secrets.token_urlsafe(24)

    if mode == "url":
        redirect_uri = "http://127.0.0.1:8765/callback"
        auth_url = _build_auth_url(parsed, redirect_uri, state, challenge)
        pending = dict(parsed)
        pending.update({"redirect_uri": redirect_uri, "state": state, "code_verifier": verifier})
        _write_secret_json(PENDING_AUTH_PATH, pending)
        if args.get("open_browser"):
            try:
                webbrowser.open(auth_url)
            except Exception:
                pass
        return json.dumps(
            {
                "status": "pending_user_auth",
                "auth_url": auth_url,
                "redirect_uri": redirect_uri,
                "next_step": "Open auth_url, approve access, then call colab_auth_complete with the redirected URL or code.",
            },
            indent=2,
        )

    # Loopback mode
    result = {"code": None, "state": None, "error": None}
    done = threading.Event()

    class CallbackHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            result["code"] = (qs.get("code") or [None])[0]
            result["state"] = (qs.get("state") or [None])[0]
            result["error"] = (qs.get("error") or [None])[0]
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            msg = "Colab OAuth complete. You can close this tab." if result["code"] else f"OAuth error: {result['error']}"
            self.wfile.write(f"<html><body><h3>{msg}</h3></body></html>".encode("utf-8"))
            done.set()

        def log_message(self, format, *a):
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), CallbackHandler)
    port = server.server_address[1]
    redirect_uri = f"http://127.0.0.1:{port}/"
    auth_url = _build_auth_url(parsed, redirect_uri, state, challenge)
    pending = dict(parsed)
    pending.update({"redirect_uri": redirect_uri, "state": state, "code_verifier": verifier})
    _write_secret_json(PENDING_AUTH_PATH, pending)

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    if args.get("open_browser", True):
        try:
            webbrowser.open(auth_url)
        except Exception:
            pass
    timeout_sec = int(args.get("timeout_sec") or 180)
    try:
        finished = done.wait(timeout=timeout_sec)
    finally:
        server.shutdown()
        server.server_close()

    if not finished:
        return json.dumps(
            {
                "status": "timeout",
                "auth_url": auth_url,
                "message": f"No callback received within {timeout_sec}s. You can still finish with colab_auth_complete.",
            },
            indent=2,
        )
    if result["error"]:
        raise RuntimeError(f"OAuth denied/failed: {result['error']}")
    if result["state"] != state:
        raise RuntimeError("OAuth state mismatch; aborting.")
    saved = _exchange_code(pending, result["code"])
    return json.dumps(
        {
            "status": "authenticated",
            "source": "loopback_oauth",
            "email": saved.get("email") or "",
            "has_refresh_token": bool(saved.get("refresh_token")),
            "token_path": str(TOKEN_PATH),
        },
        indent=2,
    )


def tool_auth_complete(args):
    pending = _read_json(PENDING_AUTH_PATH)
    if not pending:
        raise RuntimeError("No pending OAuth flow found. Call colab_auth_with_json first.")
    raw = str(args["code_or_redirect_url"]).strip()
    if raw.startswith("http://") or raw.startswith("https://"):
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(raw).query)
        code = (qs.get("code") or [None])[0]
        got_state = (qs.get("state") or [None])[0]
        if got_state and pending.get("state") and got_state != pending["state"]:
            raise RuntimeError("OAuth state mismatch.")
        if not code:
            raise ValueError("Redirect URL does not contain a 'code' query parameter.")
    else:
        code = raw
    saved = _exchange_code(pending, code)
    return json.dumps(
        {
            "status": "authenticated",
            "email": saved.get("email") or "",
            "has_refresh_token": bool(saved.get("refresh_token")),
            "token_path": str(TOKEN_PATH),
        },
        indent=2,
    )


def tool_list_runtimes(args):
    data = _colab_request("/v1beta/runtimes")
    runtimes = [_parse_runtime(r) for r in (data.get("runtimes") or [])]
    for r in runtimes:
        r.pop("proxy_token", None)
    out = {"runtimes": runtimes}
    if args.get("include_specs"):
        specs = _colab_request("/v1beta/runtimespecs")
        out["specs"] = (
            specs.get("eligibleRuntimespecs")
            or specs.get("eligibleRuntimeSpecs")
            or specs.get("runtimeSpecs")
            or specs.get("runtimespecs")
            or []
        )
    return json.dumps(out, indent=2)


def tool_create_runtime(args):
    accel = _norm_accel(args.get("accelerator", "NONE"))
    variant = _norm_variant(args.get("variant", ""), accel)
    shape = _norm_shape(args.get("shape", "SHAPE_STANDARD"))
    payload = {"runtimeSpec": {"variant": variant, "accelerator": accel, "shape": shape}}
    req_id = str(uuid.uuid4())
    resp = _colab_request(f"/v1beta/runtimes?requestId={req_id}", method="POST", body=payload)
    if "operations/" in str(resp.get("name", "")):
        resp = _poll_operation(resp["name"])
    rt = _parse_runtime(resp)
    rt["session_id"] = ""
    rt["kernel_id"] = ""
    _save_active_runtime(rt)
    safe = {k: v for k, v in rt.items() if k != "proxy_token"}
    return json.dumps({"status": "connected", "runtime": safe}, indent=2)


def tool_use_runtime(args):
    rid = str(args["runtime_id"]).strip()
    resp = _colab_request(f"/v1beta/runtimes/{rid}")
    rt = _parse_runtime(resp)
    rt["session_id"] = ""
    rt["kernel_id"] = ""
    _save_active_runtime(rt)
    safe = {k: v for k, v in rt.items() if k != "proxy_token"}
    return json.dumps({"status": "selected", "runtime": safe}, indent=2)


def tool_delete_runtime(args):
    rid = (args.get("runtime_id") or "").strip()
    active = _read_json(STATE_PATH)
    if not rid:
        if not active or not active.get("runtime_id"):
            raise RuntimeError("No runtime_id provided and no active runtime saved.")
        rid = active["runtime_id"]
    try:
        _colab_request(f"/v1beta/runtimes/{rid}", method="DELETE")
    except RuntimeError as e:
        if "HTTP 404" not in str(e):
            raise
    if active and active.get("runtime_id") == rid and STATE_PATH.exists():
        STATE_PATH.unlink()
    return json.dumps({"status": "deleted", "runtime_id": rid}, indent=2)


def tool_get_notebook(args):
    kind, target, nb = _load_notebook(args["path"])
    cells = []
    for idx, c in enumerate(nb.get("cells") or []):
        cells.append(
            {
                "index": idx,
                "cell_type": c.get("cell_type"),
                "execution_count": c.get("execution_count"),
                "source": _cell_source(c),
                "outputs_count": len(c.get("outputs") or []),
            }
        )
    return json.dumps({"location": kind, "path": str(target), "cells": cells}, indent=2)


def tool_update_cell(args):
    kind, target, nb = _load_notebook(args["path"])
    cells = nb.get("cells") or []
    idx = int(args["cell_index"])
    if idx < 0 or idx >= len(cells):
        raise IndexError(f"cell_index {idx} out of range (0..{len(cells) - 1})")
    src = str(args["source"])
    cells[idx]["source"] = src.splitlines(keepends=True) if "\n" in src else ([src] if src else [])
    if args.get("cell_type"):
        cells[idx]["cell_type"] = args["cell_type"]
    _save_notebook(kind, target, nb)
    return json.dumps({"status": "updated", "location": kind, "path": str(target), "cell_index": idx}, indent=2)


def tool_run_cell(args):
    code = args.get("code")
    if code is None:
        if not args.get("path") or args.get("cell_index") is None:
            raise ValueError("Provide either 'code' or both 'path' and 'cell_index'.")
        _, _, nb = _load_notebook(args["path"])
        idx = int(args["cell_index"])
        code = _cell_source(nb["cells"][idx])
    rt = _get_active_runtime()
    res = _execute_code(rt, code, timeout_sec=int(args.get("timeout_sec") or 120))
    return json.dumps(res, indent=2)


def tool_run_shell_command(args):
    cmd = str(args["cmd"])
    py = (
        "import json, subprocess\n"
        f"p = subprocess.run(['bash', '-lc', {cmd!r}], text=True, capture_output=True)\n"
        "print(p.stdout, end='')\n"
        "import sys\n"
        "if p.stderr: sys.stderr.write(p.stderr)\n"
        "if p.returncode != 0: raise SystemExit(p.returncode)\n"
    )
    rt = _get_active_runtime()
    res = _execute_code(rt, py, timeout_sec=int(args.get("timeout_sec") or 120))
    return json.dumps(res, indent=2)


HANDLERS = {
    "colab_auth_status": tool_auth_status,
    "colab_auth_with_json": tool_auth_with_json,
    "colab_auth_complete": tool_auth_complete,
    "colab_list_runtimes": tool_list_runtimes,
    "colab_create_runtime": tool_create_runtime,
    "colab_use_runtime": tool_use_runtime,
    "colab_delete_runtime": tool_delete_runtime,
    "colab_get_notebook": tool_get_notebook,
    "colab_update_cell": tool_update_cell,
    "colab_run_cell": tool_run_cell,
    "colab_run_shell_command": tool_run_shell_command,
}


# ============================================================
# STDIO JSON-RPC 2.0 MCP LOOP
# ============================================================

def handle_message(msg):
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
        pv = params.get("protocolVersion") if isinstance(params.get("protocolVersion"), str) else "2024-11-05"
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": pv,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "colab-oauth-mcp", "version": "1.0.0"},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        name = params.get("name")
        args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        try:
            if name not in HANDLERS:
                raise ValueError(f"unknown tool: {name!r}")
            text = HANDLERS[name](args)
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
            resp = handle_message(msg)
        except Exception as e:
            if not (isinstance(msg, dict) and "id" in msg):
                continue
            resp = {"jsonrpc": "2.0", "id": msg.get("id"), "error": {"code": -32603, "message": f"Internal error: {e}"}}
        if resp is None:
            continue
        stdout.write(json.dumps(resp) + "\n")
        stdout.flush()


if __name__ == "__main__":
    main()
