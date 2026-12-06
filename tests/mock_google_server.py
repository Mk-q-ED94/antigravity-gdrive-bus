#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
纯 Python 标准库实现的本地 Google OAuth2 + Drive v3 + Sheets v4 模拟服务器。
用于在离线环境下完整端到端测试 antigravity-gdrive-bus，并严格校验零删除不变量。
"""

from __future__ import annotations

import http.server
import json
import re
import secrets
import threading
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple


def _col_to_idx(col: str) -> int:
    idx = 0
    for ch in col.upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _parse_cell_ref(ref: str) -> Tuple[Optional[int], Optional[int]]:
    m = re.match(r"^([A-Za-z]+)(\d*)$", ref.strip())
    if not m:
        return None, None
    col = _col_to_idx(m.group(1))
    row = int(m.group(2)) - 1 if m.group(2) else None
    return row, col


def _parse_a1_range(a1: str) -> Tuple[str, Optional[int], int, Optional[int], int]:
    if "!" in a1:
        tab, span = a1.split("!", 1)
    else:
        tab, span = "Sheet1", a1
    tab = tab.strip("'\"")
    if ":" in span:
        left, right = span.split(":", 1)
        r1, c1 = _parse_cell_ref(left)
        r2, c2 = _parse_cell_ref(right)
        return tab, r1, c1 if c1 is not None else 0, r2, c2 if c2 is not None else 25
    r1, c1 = _parse_cell_ref(span)
    return tab, r1, c1 if c1 is not None else 0, r1, c1 if c1 is not None else 0


class MockGoogleState:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.files: Dict[str, Dict[str, Any]] = {}
        self.file_contents: Dict[str, bytes] = {}
        self.changes: List[Dict[str, Any]] = []
        self.spreadsheets: Dict[str, Dict[str, List[List[Any]]]] = {}
        self.resumable_sessions: Dict[str, Dict[str, Any]] = {}
        self.delete_violations: List[str] = []
        self.injected_errors: List[Tuple[str, int, str]] = []  # (path_prefix, status_code, body)
        self.fail_refresh_as_invalid_grant: bool = False
        self.token_counter: int = 0
        self.created_seq: int = 0

    def next_id(self, prefix: str) -> str:
        self.created_seq += 1
        return f"{prefix}_{self.created_seq}_{secrets.token_hex(3)}"

    def record_file(
        self,
        fid: str,
        name: str,
        mime_type: str,
        parents: Optional[List[str]],
        content: bytes = b"",
    ) -> Dict[str, Any]:
        self.created_seq += 1
        meta = {
            "id": fid,
            "name": name,
            "mimeType": mime_type,
            "parents": list(parents or []),
            "trashed": False,
            "size": str(len(content)),
            "webViewLink": f"https://drive.example.test/file/{fid}",
            "createdTime": f"2026-12-06T12:00:{self.created_seq:02d}Z",
            "_seq": self.created_seq,
        }
        self.files[fid] = meta
        self.file_contents[fid] = content
        self.changes.append({
            "fileId": fid,
            "removed": False,
            "file": {
                "id": fid,
                "name": name,
                "parents": list(meta["parents"]),
                "trashed": False,
            },
        })
        return meta

    def set_sheet_cell(self, spreadsheet_id: str, a1_range: str, values: List[List[Any]]) -> None:
        with self.lock:
            tabs = self.spreadsheets[spreadsheet_id]
            tab, r1, c1, _, _ = _parse_a1_range(a1_range)
            grid = tabs.setdefault(tab, [])
            start_r = r1 if r1 is not None else 0
            for r_off, row_vals in enumerate(values):
                rr = start_r + r_off
                while len(grid) <= rr:
                    grid.append([])
                row = grid[rr]
                for c_off, val in enumerate(row_vals):
                    cc = c1 + c_off
                    while len(row) <= cc:
                        row.append("")
                    row[cc] = val

    def append_sheet_rows(self, spreadsheet_id: str, a1_range: str, values: List[List[Any]]) -> None:
        with self.lock:
            tabs = self.spreadsheets[spreadsheet_id]
            tab, _, c1, _, _ = _parse_a1_range(a1_range)
            grid = tabs.setdefault(tab, [])
            for row_vals in values:
                new_row = [""] * c1 + list(row_vals)
                grid.append(new_row)

    def get_sheet_values(self, spreadsheet_id: str, a1_range: str) -> List[List[str]]:
        with self.lock:
            tabs = self.spreadsheets[spreadsheet_id]
            tab, r1, c1, r2, c2 = _parse_a1_range(a1_range)
            grid = tabs.get(tab, [])
            start_r = r1 if r1 is not None else 0
            end_r = (r2 + 1) if r2 is not None else len(grid)
            out: List[List[str]] = []
            for rr in range(start_r, min(end_r, len(grid))):
                row = grid[rr]
                sliced = [
                    str(row[cc]) if cc < len(row) and row[cc] is not None else ""
                    for cc in range(c1, min(c2 + 1, len(row)))
                ]
                out.append(sliced)
            return out


def _unquote_drive_literal(raw: str) -> str:
    return raw.replace("\\'", "'").replace("\\\\", "\\")


def _match_drive_query(meta: Dict[str, Any], q: str) -> bool:
    if not q:
        return True
    # 拆解简单的 AND 条件
    clauses: List[str] = []
    cur: List[str] = []
    in_sq = False
    i = 0
    while i < len(q):
        ch = q[i]
        if ch == "\\" and in_sq and i + 1 < len(q):
            cur.append(ch)
            cur.append(q[i + 1])
            i += 2
            continue
        if ch == "'":
            in_sq = not in_sq
            cur.append(ch)
            i += 1
            continue
        if not in_sq and q[i:i + 5].lower() == " and ":
            clauses.append("".join(cur).strip())
            cur = []
            i += 5
            continue
        cur.append(ch)
        i += 1
    if cur:
        clauses.append("".join(cur).strip())

    for cl in clauses:
        if cl == "trashed = false":
            if meta.get("trashed"):
                return False
        elif cl.startswith("name = '") and cl.endswith("'"):
            want = _unquote_drive_literal(cl[len("name = '"):-1])
            if meta.get("name") != want:
                return False
        elif cl.startswith("mimeType = '") and cl.endswith("'"):
            want = _unquote_drive_literal(cl[len("mimeType = '"):-1])
            if meta.get("mimeType") != want:
                return False
        elif "' in parents" in cl and cl.startswith("'"):
            pid = _unquote_drive_literal(cl[1:cl.index("' in parents")])
            if pid not in (meta.get("parents") or []):
                return False
    return True


def _parse_multipart_related(content_type: str, body: bytes) -> Tuple[Dict[str, Any], bytes]:
    m = re.search(r"boundary=([^\s;]+)", content_type)
    if not m:
        raise ValueError("Missing boundary")
    boundary = m.group(1).strip('"').encode("utf-8")
    sections = body.split(b"--" + boundary)
    parsed_parts: List[bytes] = []
    for sec in sections:
        if not sec or sec.startswith(b"--"):
            continue
        sec = sec.lstrip(b"\r\n")
        if b"\r\n\r\n" not in sec:
            continue
        _, payload = sec.split(b"\r\n\r\n", 1)
        if payload.endswith(b"\r\n"):
            payload = payload[:-2]
        parsed_parts.append(payload)
    meta = json.loads(parsed_parts[0].decode("utf-8"))
    media = parsed_parts[1] if len(parsed_parts) > 1 else b""
    return meta, media


class MockGoogleServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self, state: Optional[MockGoogleState] = None) -> None:
        self.state = state or MockGoogleState()
        super().__init__(("127.0.0.1", 0), _MockGoogleHandler)

    @property
    def base_url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host}:{port}"


class _MockGoogleHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    @property
    def state(self) -> MockGoogleState:
        return self.server.state  # type: ignore[attr-defined]

    def _send_json(self, code: int, obj: Any, extra_headers: Optional[Dict[str, str]] = None) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _send_bytes(self, code: int, raw: bytes, extra_headers: Optional[Dict[str, str]] = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(raw)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length", "0") or "0")
        return self.rfile.read(length) if length > 0 else b""

    def _check_injected_error(self, path: str) -> bool:
        with self.state.lock:
            for idx, (prefix, code, msg) in enumerate(self.state.injected_errors):
                if path.startswith(prefix):
                    self.state.injected_errors.pop(idx)
                    self._send_json(code, {"error": {"code": code, "message": msg}})
                    return True
        return False

    def do_DELETE(self) -> None:  # noqa: N802
        with self.state.lock:
            self.state.delete_violations.append(f"DELETE {self.path}")
        self._send_json(405, {"error": "DELETE is forbidden by zero-delete invariant"})

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(parsed.path)
        qs = urllib.parse.parse_qs(parsed.query)

        if "emptyTrash" in path:
            with self.state.lock:
                self.state.delete_violations.append(f"GET {self.path}")
            self._send_json(405, {"error": "emptyTrash is forbidden"})
            return

        if self._check_injected_error(path):
            return

        if path == "/drive/v3/changes/startPageToken":
            with self.state.lock:
                token = str(len(self.state.changes) + 1)
            self._send_json(200, {"startPageToken": token})
            return

        if path == "/drive/v3/changes":
            page_token = int((qs.get("pageToken") or ["1"])[0])
            with self.state.lock:
                start_idx = max(0, page_token - 1)
                slice_changes = list(self.state.changes[start_idx:])
                new_token = str(len(self.state.changes) + 1)
            self._send_json(200, {"changes": slice_changes, "newStartPageToken": new_token})
            return

        if path == "/drive/v3/files":
            q = (qs.get("q") or [""])[0]
            order_by = (qs.get("orderBy") or [""])[0]
            page_size = int((qs.get("pageSize") or ["50"])[0])
            with self.state.lock:
                matched = [
                    {k: v for k, v in m.items() if k != "_seq"}
                    for m in self.state.files.values()
                    if _match_drive_query(m, q)
                ]
                if order_by == "createdTime asc":
                    matched.sort(key=lambda x: x.get("createdTime", ""))
            self._send_json(200, {"files": matched[:page_size]})
            return

        if path.startswith("/drive/v3/files/"):
            fid = path[len("/drive/v3/files/"):]
            with self.state.lock:
                meta = self.state.files.get(fid)
                content = self.state.file_contents.get(fid, b"")
            if not meta:
                self._send_json(404, {"error": "not found"})
                return
            if (qs.get("alt") or [""])[0] == "media":
                self._send_bytes(200, content)
            else:
                self._send_json(200, {k: v for k, v in meta.items() if k != "_seq"})
            return

        m_get = re.match(r"^/sheets/v4/spreadsheets/([^/]+)/values/(.+)$", path)
        if m_get:
            sid, a1_range = m_get.group(1), m_get.group(2)
            with self.state.lock:
                if sid not in self.state.spreadsheets:
                    self._send_json(404, {"error": "spreadsheet not found"})
                    return
                vals = self.state.get_sheet_values(sid, a1_range)
            self._send_json(200, {"range": a1_range, "values": vals})
            return

        self._send_json(404, {"error": f"unhandled GET {path}"})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(parsed.path)
        qs = urllib.parse.parse_qs(parsed.query)
        body = self._read_body()

        if "emptyTrash" in path:
            with self.state.lock:
                self.state.delete_violations.append(f"POST {self.path}")
            self._send_json(405, {"error": "emptyTrash is forbidden"})
            return

        if self._check_injected_error(path):
            return

        if path == "/oauth2/token":
            form = urllib.parse.parse_qs(body.decode("utf-8"))
            grant = (form.get("grant_type") or [""])[0]
            with self.state.lock:
                if grant == "refresh_token" and self.state.fail_refresh_as_invalid_grant:
                    self._send_json(400, {"error": "invalid_grant", "error_description": "Token has been revoked"})
                    return
                self.state.token_counter += 1
                tok = f"mock_access_{self.state.token_counter}"
            self._send_json(200, {
                "access_token": tok,
                "refresh_token": "mock_refresh_token",
                "expires_in": 3600,
                "token_type": "Bearer",
            })
            return

        if path == "/drive/v3/files":
            payload = json.loads(body.decode("utf-8"))
            with self.state.lock:
                fid = self.state.next_id("fld")
                meta = self.state.record_file(
                    fid,
                    name=payload["name"],
                    mime_type=payload.get("mimeType", "application/octet-stream"),
                    parents=payload.get("parents", []),
                )
            self._send_json(200, {"id": meta["id"]})
            return

        if path == "/upload/drive/v3/files":
            upload_type = (qs.get("uploadType") or [""])[0]
            if upload_type == "multipart":
                ctype = self.headers.get("Content-Type", "")
                meta_in, media = _parse_multipart_related(ctype, body)
                with self.state.lock:
                    fid = self.state.next_id("file")
                    meta = self.state.record_file(
                        fid,
                        name=meta_in["name"],
                        mime_type="application/octet-stream",
                        parents=meta_in.get("parents", []),
                        content=media,
                    )
                self._send_json(200, {k: v for k, v in meta.items() if k != "_seq"})
                return
            if upload_type == "resumable":
                meta_in = json.loads(body.decode("utf-8"))
                total = int(self.headers.get("X-Upload-Content-Length", "0") or "0")
                with self.state.lock:
                    sid = self.state.next_id("resumable")
                    self.state.resumable_sessions[sid] = {
                        "meta": meta_in,
                        "total": total,
                        "buffer": bytearray(),
                    }
                self._send_json(200, {}, extra_headers={"Location": f"/upload/drive/v3/resumable/{sid}"})
                return

        if path == "/sheets/v4/spreadsheets":
            payload = json.loads(body.decode("utf-8"))
            title = payload.get("properties", {}).get("title", "Untitled")
            sheets = payload.get("sheets", [])
            with self.state.lock:
                sid = self.state.next_id("sheet")
                self.state.spreadsheets[sid] = {
                    s["properties"]["title"]: [] for s in sheets
                }
                self.state.record_file(
                    sid,
                    name=title,
                    mime_type="application/vnd.google-apps.spreadsheet",
                    parents=["root"],
                )
            self._send_json(200, {
                "spreadsheetId": sid,
                "spreadsheetUrl": f"https://docs.google.com/spreadsheets/d/{sid}",
            })
            return

        m_batch = re.match(r"^/sheets/v4/spreadsheets/([^/]+)/values:batchUpdate$", path)
        if m_batch:
            sid = m_batch.group(1)
            payload = json.loads(body.decode("utf-8"))
            for item in payload.get("data", []):
                self.state.set_sheet_cell(sid, item["range"], item["values"])
            self._send_json(200, {"spreadsheetId": sid})
            return

        m_app = re.match(r"^/sheets/v4/spreadsheets/([^/]+)/values/(.+):append$", path)
        if m_app:
            sid, a1_range = m_app.group(1), m_app.group(2)
            payload = json.loads(body.decode("utf-8"))
            self.state.append_sheet_rows(sid, a1_range, payload.get("values", []))
            self._send_json(200, {"spreadsheetId": sid})
            return

        self._send_json(404, {"error": f"unhandled POST {path}"})

    def do_PUT(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(parsed.path)
        body = self._read_body()

        if self._check_injected_error(path):
            return

        if path.startswith("/upload/drive/v3/resumable/"):
            sid = path[len("/upload/drive/v3/resumable/"):]
            cr = self.headers.get("Content-Range", "")
            m = re.match(r"^bytes (\d+)-(\d+)/(\d+)$", cr)
            if not m:
                self._send_json(400, {"error": f"invalid Content-Range: {cr}"})
                return
            start, end, total = int(m.group(1)), int(m.group(2)), int(m.group(3))
            with self.state.lock:
                sess = self.state.resumable_sessions.get(sid)
                if not sess:
                    self._send_json(404, {"error": "resumable session not found"})
                    return
                buf: bytearray = sess["buffer"]
                if start != len(buf):
                    self._send_json(400, {"error": f"unexpected offset {start} != {len(buf)}"})
                    return
                buf.extend(body)
                if end + 1 < total:
                    self._send_bytes(308, b"", extra_headers={"Range": f"bytes=0-{end}"})
                    return
                meta_in = sess["meta"]
                fid = self.state.next_id("file")
                meta = self.state.record_file(
                    fid,
                    name=meta_in["name"],
                    mime_type="application/octet-stream",
                    parents=meta_in.get("parents", []),
                    content=bytes(buf),
                )
                del self.state.resumable_sessions[sid]
            self._send_json(200, {k: v for k, v in meta.items() if k != "_seq"})
            return

        m_upd = re.match(r"^/sheets/v4/spreadsheets/([^/]+)/values/(.+)$", path)
        if m_upd:
            sid, a1_range = m_upd.group(1), m_upd.group(2)
            payload = json.loads(body.decode("utf-8"))
            self.state.set_sheet_cell(sid, a1_range, payload.get("values", []))
            self._send_json(200, {"spreadsheetId": sid})
            return

        self._send_json(404, {"error": f"unhandled PUT {path}"})

    def do_PATCH(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(parsed.path)
        qs = urllib.parse.parse_qs(parsed.query)
        body = self._read_body()

        if self._check_injected_error(path):
            return

        if path.startswith("/upload/drive/v3/files/"):
            fid = path[len("/upload/drive/v3/files/"):]
            with self.state.lock:
                if fid not in self.state.files:
                    self._send_json(404, {"error": "file not found"})
                    return
                self.state.file_contents[fid] = body
                self.state.files[fid]["size"] = str(len(body))
                meta = self.state.files[fid]
            self._send_json(200, {"id": meta["id"], "name": meta["name"]})
            return

        if path.startswith("/drive/v3/files/"):
            fid = path[len("/drive/v3/files/"):]
            add_p = [p for p in (qs.get("addParents") or [""])[0].split(",") if p]
            rem_p = set(p for p in (qs.get("removeParents") or [""])[0].split(",") if p)
            with self.state.lock:
                meta = self.state.files.get(fid)
                if not meta:
                    self._send_json(404, {"error": "file not found"})
                    return
                parents = [p for p in meta.get("parents", []) if p not in rem_p]
                for ap in add_p:
                    if ap not in parents:
                        parents.append(ap)
                meta["parents"] = parents
                self.state.changes.append({
                    "fileId": fid,
                    "removed": False,
                    "file": {
                        "id": fid,
                        "name": meta["name"],
                        "parents": list(parents),
                        "trashed": False,
                    },
                })
            self._send_json(200, {"id": fid, "parents": parents})
            return

        self._send_json(404, {"error": f"unhandled PATCH {path}"})
