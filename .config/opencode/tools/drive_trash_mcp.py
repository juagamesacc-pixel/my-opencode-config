#!/usr/bin/env python3
"""Standalone stdlib-only MCP server (stdio): Google Drive trash metrics + permanent empty.

Uses the same Drive API token file the DriveFS mount uses
(/root/.config/colab_drive/.drive_token.json, refreshed by the host), so it works
wherever that mount does. No prompts or agents are involved: two tools only.

- drive_trash_status: trashed item count/size + storage quota metrics.
- drive_trash_empty: permanently deletes every trashed item (irreversible).
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

TOKEN_PATH = os.environ.get("DRIVE_TOKEN_PATH", "/root/.config/colab_drive/.drive_token.json")
API = "https://www.googleapis.com/drive/v3"

TOOLS = [
    {
        "name": "drive_trash_status",
        "description": "Report Google Drive trash metrics: how many items are trashed, their total size, the largest trashed items, and storage quota usage/limit/free.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "drive_trash_empty",
        "description": "Permanently delete every item in the Google Drive trash, freeing its space. This is irreversible (unlike trashing). Returns deleted/failed counts, bytes freed, and quota after.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _token():
    with open(TOKEN_PATH, "r", encoding="utf-8") as f:
        return json.load(f)["access_token"]


def _request(url, method="GET"):
    last_err = None
    for attempt in range(5):
        req = urllib.request.Request(
            url,
            headers={"Authorization": "Bearer " + _token(), "User-Agent": "colab-mcp-drive/1.0"},
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                body = resp.read()
                return resp.status, (json.loads(body) if body else {})
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503) and attempt < 4:
                last_err = e
                time.sleep(0.5 * (2 ** attempt))
                continue
            if e.code == 401 and attempt == 0:
                time.sleep(2)  # host refreshes the token file; retry with the fresh one
                continue
            raise
    raise RuntimeError("request failed after retries: " + url) from last_err


def _quota():
    _, data = _request('%s/about?fields=storageQuota' % API)
    return data.get("storageQuota", {})


def _list_trash():
    items = []
    page = None
    while True:
        params = {
            "q": "trashed = true",
            "fields": "nextPageToken,files(id,name,size,mimeType)",
            "pageSize": 1000,
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        if page:
            params["pageToken"] = page
        _, data = _request("%s/files?%s" % (API, urllib.parse.urlencode(params)))
        items.extend(data.get("files", []))
        page = data.get("nextPageToken")
        if not page:
            return items


def _size_of(item):
    try:
        return int(item.get("size", 0))
    except (TypeError, ValueError):
        return 0


def _num(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def tool_drive_trash_status():
    items = _list_trash()
    total = sum(_size_of(i) for i in items)
    quota = _quota()
    usage = _num(quota.get("usage"))
    limit = _num(quota.get("limit"))
    lines = [
        "Drive trash: %d items, %d bytes (%.1f MiB) recoverable" % (len(items), total, total / 1048576.0),
        "Quota: used %d / limit %d bytes (%s%% used, %d bytes free)"
        % (
            usage,
            limit,
            ("%.1f" % (100.0 * usage / limit)) if limit else "?",
            max(limit - usage, 0),
        ),
    ]
    largest = sorted(items, key=_size_of, reverse=True)[:5]
    if largest:
        lines.append("Largest trashed items:")
        for item in largest:
            lines.append("- %s (%d bytes)" % (item.get("name", "?"), _size_of(item)))
    return "\n".join(lines)


def tool_drive_trash_empty():
    items = _list_trash()
    total = sum(_size_of(i) for i in items)
    deleted = 0
    failed = 0
    freed = 0
    for item in items:
        try:
            _request("%s/files/%s?supportsAllDrives=true" % (API, item["id"]), method="DELETE")
            deleted += 1
            freed += _size_of(item)
        except Exception:
            failed += 1
    quota = _quota()
    usage = _num(quota.get("usage"))
    limit = _num(quota.get("limit"))
    return (
        "Drive trash emptied permanently: deleted %d, failed %d, freed %d bytes (%.1f MiB of trashed size).\n"
        "Quota now: used %d / limit %d bytes (%d bytes free)"
        % (deleted, failed, freed, freed / 1048576.0, usage, limit, max(limit - usage, 0))
    )


HANDLERS = {
    "drive_trash_status": tool_drive_trash_status,
    "drive_trash_empty": tool_drive_trash_empty,
}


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
        pv = params.get("protocolVersion") if isinstance(params, dict) else None
        if not isinstance(pv, str):
            pv = "2024-11-05"
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": pv,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "drive-trash", "version": "1.0.0"},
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
        try:
            if name not in HANDLERS:
                raise ValueError("unknown tool: %r" % (name,))
            text = HANDLERS[name]()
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
