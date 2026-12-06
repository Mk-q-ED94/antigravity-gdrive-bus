#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Antigravity 跨设备多项目组纯云端通信核心引擎 (100% Python 标准库 · 零第三方依赖)
- 无需安装 Google Drive 桌面同步端，无需 pip install 任何包，Mac / Win 系统 Python 3.9+ 直接运行
- 严格限定单一非敏感权限 drive.file（物理级防误删：仅可见本工具自建目录与总控表，云盘原有私人文件完全不可见）
- 全库零 delete / emptyTrash 调用：已读工单通过云端原子移动从 new/ 归档至 done/
- 零 Token 阻塞监听：通过 Drive v3 changes.list 增量游标检测新信，仅命中当前项目组收件箱时才唤醒大模型
"""

from __future__ import annotations

import base64
from collections import deque
import concurrent.futures
import copy
import datetime as dt
import gzip
import hashlib
import http.client
import http.server
import json
import mimetypes
import os
import platform
import re
import secrets
import ssl
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, cast

SCOPES = ["https://www.googleapis.com/auth/drive.file"]

VALID_INTENTS = {
    "ASK_READONLY",    # 只读核查/查接口/跑无副作用验证（可配合后台守护器自动唤醒答复）
    "PROPOSE",         # 方案或接口契约讨论
    "TASK",            # 请求对方修改代码或执行重任务
    "ARTIFACT_READY",  # 代码已推分支或附件已上传云盘
    "BLOCKER",         # 遇到报错阻塞请求协助
    "RESOLVE",         # 议题达成一致，终态锁死（严禁对端继续自动回复，防死循环）
}

VALID_THREAD_STATUSES = {"OPEN", "HOLD", "RESOLVED", "TTL_HOLD"}

DEFAULT_MAX_HOPS = 6
MULTIPART_LIMIT_BYTES = 4 * 1024 * 1024
DEFAULT_RESUMABLE_CHUNK_BYTES = 4 * 1024 * 1024
FOLDER_MIME = "application/vnd.google-apps.folder"
SHEET_MIME = "application/vnd.google-apps.spreadsheet"

_GROUP_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_THREAD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_UNSAFE_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def compact_ts() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d_%H%M%S")


def get_bus_home() -> Path:
    env_home = os.environ.get("AG_BUS_HOME")
    base = Path(env_home).expanduser() if env_home else (Path.home() / ".antigravity-bus")
    base.mkdir(parents=True, exist_ok=True)
    return base


class BusConfigError(RuntimeError):
    """凭证、路径或初始化配置缺失异常。"""


class BusProtocolError(RuntimeError):
    """跨端状态机、跳数熔断或群主 HOLD 拦截异常。"""


def _atomic_write_bytes(path: Path, data: bytes, mode: Optional[int] = None) -> None:
    """使用唯一临时文件 + os.replace 原子写入二进制文件，并按需设置 POSIX 权限。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    tmp_path = path.parent / tmp_name
    try:
        tmp_path.write_bytes(data)
        if mode is not None and os.name == "posix":
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def _atomic_write_text(path: Path, text: str, mode: Optional[int] = None) -> None:
    """原子写入 UTF-8 文本文件。"""
    _atomic_write_bytes(path, text.encode("utf-8"), mode=mode)


def _escape_drive_q(value: str) -> str:
    """转义 Google Drive query 字符串字面量中的反斜杠与单引号。"""
    return value.replace("\\", "\\\\").replace("'", "\\'")


def sanitize_group_id(group_id: str) -> str:
    """校验并规范化项目组 ID，防路径遍历与 Windows 保留文件名冲突。"""
    if not isinstance(group_id, str):
        raise BusProtocolError("group_id 必须为字符串。")
    cleaned = group_id.strip().replace("/", "-").replace(" ", "-")
    if not cleaned or ".." in cleaned or not _GROUP_ID_RE.match(cleaned):
        raise BusProtocolError(
            f"非法 group_id '{group_id}'：仅允许 1~64 位字母、数字、点、下划线和连字符，且不能包含 '..'。"
        )
    stem = cleaned.split(".")[0].upper()
    if cleaned.upper() in _WINDOWS_RESERVED_NAMES or stem in _WINDOWS_RESERVED_NAMES:
        raise BusProtocolError(f"非法 group_id '{group_id}'：命中系统保留名称。")
    return cleaned


def sanitize_thread_id(thread_id: str) -> str:
    """校验跨端话题 ID，防止路径穿越和非法字符。"""
    if not isinstance(thread_id, str):
        raise BusProtocolError("thread_id 必须为字符串。")
    cleaned = thread_id.strip()
    if (
        not cleaned
        or ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or not _THREAD_ID_RE.match(cleaned)
    ):
        raise BusProtocolError(
            f"非法 thread_id '{thread_id}'：仅允许 1~128 位字母、数字、点、下划线和连字符，"
            "且不能包含 '..' 或路径分隔符。"
        )
    return cleaned


def sanitize_filename(filename: str, fallback: str = "artifact") -> str:
    """剥离跨平台路径并清理非法字符，拒绝空名、'.' 和 '..'。"""
    safe_fallback = "artifact"
    if fallback and fallback not in (".", ".."):
        cleaned_fb = _UNSAFE_FILENAME_RE.sub("_", fallback.replace("\\", "/").split("/")[-1]).strip(" .")
        if cleaned_fb and cleaned_fb not in (".", ".."):
            safe_fallback = cleaned_fb

    if not isinstance(filename, str):
        return safe_fallback
    normalized = filename.replace("\\", "/").strip()
    base = normalized.split("/")[-1].strip()
    if not base or base in (".", ".."):
        return safe_fallback
    cleaned = _UNSAFE_FILENAME_RE.sub("_", base).strip()
    if not cleaned or cleaned in (".", ".."):
        return safe_fallback
    return cleaned


_UNSUPPORTED_PROXY_SENTINEL = object()


class _KeepAliveHttpPool:
    """基于 Python 标准库 http.client 的线程安全 HTTP/1.1 Keep-Alive 连接池（支持 HTTP/CONNECT 代理与 gzip 解压）。"""

    def __init__(self, max_per_origin: int = 8, idle_ttl_sec: float = 45.0) -> None:
        self._lock = threading.Lock()
        self._pools: Dict[Tuple[str, str, int, Optional[str]], deque] = {}
        self._max_per_origin = max_per_origin
        self._idle_ttl_sec = idle_ttl_sec
        self._ssl_ctx = ssl.create_default_context()

    def close(self) -> None:
        with self._lock:
            all_conns: List[http.client.HTTPConnection] = []
            for dq in self._pools.values():
                while dq:
                    conn, _ = dq.popleft()
                    all_conns.append(conn)
            self._pools.clear()
        for conn in all_conns:
            try:
                conn.close()
            except Exception:
                pass

    @staticmethod
    def _resolve_proxy(scheme: str, host: str) -> Optional[str]:
        host_low = (host or "").lower()
        if host_low in ("127.0.0.1", "localhost", "::1"):
            return None
        try:
            if urllib.request.proxy_bypass_environment(host):
                return None
        except Exception:
            pass
        try:
            if urllib.request.proxy_bypass(host):
                return None
        except Exception:
            pass
        proxies = urllib.request.getproxies()
        return proxies.get(scheme) or proxies.get("all")

    @staticmethod
    def _parse_proxy(proxy_url: str) -> Optional[Tuple[str, int, Dict[str, str]]]:
        raw = proxy_url.strip()
        if "://" not in raw:
            raw = f"http://{raw}"
        pu = urllib.parse.urlparse(raw)
        if pu.scheme.lower() not in ("http", "https") or not pu.hostname:
            return None
        p_port = pu.port or (443 if pu.scheme.lower() == "https" else 80)
        p_headers: Dict[str, str] = {}
        if pu.username is not None:
            user = urllib.parse.unquote(pu.username)
            pwd = urllib.parse.unquote(pu.password or "")
            creds = base64.b64encode(f"{user}:{pwd}".encode("utf-8")).decode("ascii")
            p_headers["Proxy-Authorization"] = f"Basic {creds}"
        return pu.hostname, p_port, p_headers

    def _open_connection(
        self,
        scheme: str,
        host: str,
        port: int,
        proxy_url: Optional[str],
        timeout: float,
    ) -> Optional[http.client.HTTPConnection]:
        if proxy_url:
            parsed_proxy = self._parse_proxy(proxy_url)
            if parsed_proxy is None:
                return None
            p_host, p_port, p_headers = parsed_proxy
            if scheme == "https":
                conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                    p_host, p_port, timeout=timeout, context=self._ssl_ctx
                )
                conn.set_tunnel(host, port, headers=p_headers or None)
                return conn
            return http.client.HTTPConnection(p_host, p_port, timeout=timeout)

        if scheme == "https":
            return http.client.HTTPSConnection(host, port, timeout=timeout, context=self._ssl_ctx)
        return http.client.HTTPConnection(host, port, timeout=timeout)

    def _pop_conn(
        self,
        key: Tuple[str, str, int, Optional[str]],
        timeout: float,
    ) -> Tuple[Optional[http.client.HTTPConnection], bool]:
        now = time.monotonic()
        expired: List[http.client.HTTPConnection] = []
        chosen: Optional[http.client.HTTPConnection] = None
        with self._lock:
            dq = self._pools.get(key)
            while dq:
                conn, ts = dq.pop()
                if now - ts > self._idle_ttl_sec or conn.sock is None:
                    expired.append(conn)
                    continue
                chosen = conn
                break
        for old in expired:
            try:
                old.close()
            except Exception:
                pass
        if chosen is not None:
            chosen.timeout = timeout
            try:
                if chosen.sock is not None:
                    chosen.sock.settimeout(timeout)
            except OSError:
                try:
                    chosen.close()
                except Exception:
                    pass
                return None, False
            return chosen, True
        return None, False

    def _put_conn(self, key: Tuple[str, str, int, Optional[str]], conn: http.client.HTTPConnection) -> None:
        if conn.sock is None:
            try:
                conn.close()
            except Exception:
                pass
            return
        evicted: Optional[http.client.HTTPConnection] = None
        with self._lock:
            dq = self._pools.setdefault(key, deque())
            if len(dq) >= self._max_per_origin:
                evicted, _ = dq.popleft()
            dq.append((conn, time.monotonic()))
        if evicted is not None:
            try:
                evicted.close()
            except Exception:
                pass

    def request(
        self,
        method: str,
        url: str,
        headers: Dict[str, str],
        body: Optional[bytes] = None,
        timeout: float = 30.0,
    ) -> Any:
        parsed = urllib.parse.urlparse(url)
        scheme = parsed.scheme.lower()
        host = parsed.hostname or ""
        if scheme not in ("http", "https") or not host:
            return _UNSUPPORTED_PROXY_SENTINEL
        port = parsed.port or (443 if scheme == "https" else 80)
        proxy_url = self._resolve_proxy(scheme, host)
        if proxy_url and self._parse_proxy(proxy_url) is None:
            return _UNSUPPORTED_PROXY_SENTINEL

        key = (scheme, host, port, proxy_url)
        if scheme == "http" and proxy_url:
            req_target = url
        else:
            req_target = parsed.path or "/"
            if parsed.query:
                req_target = f"{req_target}?{parsed.query}"

        req_headers = dict(headers)
        req_headers.setdefault("Connection", "keep-alive")
        req_headers.setdefault("Accept-Encoding", "gzip")
        if scheme == "http" and proxy_url:
            parsed_proxy = self._parse_proxy(proxy_url)
            if parsed_proxy and parsed_proxy[2].get("Proxy-Authorization"):
                req_headers.setdefault("Proxy-Authorization", parsed_proxy[2]["Proxy-Authorization"])

        for _ in range(2):
            conn, reused = self._pop_conn(key, timeout)
            if conn is None:
                conn = self._open_connection(scheme, host, port, proxy_url, timeout)
                if conn is None:
                    return _UNSUPPORTED_PROXY_SENTINEL
                reused = False
            try:
                conn.request(method, req_target, body=body, headers=req_headers)
                resp = conn.getresponse()
                raw = resp.read()
                resp_headers = {k.lower(): v for k, v in resp.getheaders()}
                keep_alive = (not resp.will_close) and getattr(resp, "version", 10) == 11
                if keep_alive:
                    self._put_conn(key, conn)
                else:
                    conn.close()
                if raw and "gzip" in resp_headers.get("content-encoding", "").lower():
                    raw = gzip.decompress(raw)
                return resp.status, resp_headers, raw
            except (http.client.HTTPException, ConnectionError, TimeoutError, ssl.SSLError, OSError):
                try:
                    conn.close()
                except Exception:
                    pass
                if reused:
                    continue
                raise

        raise RuntimeError(f"HTTP 连接池请求失败: {method} {url}")


class GoogleCloudRestClient:
    """基于 Python 标准库 urllib 的轻量 Google Drive v3 + Sheets v4 REST 客户端（内置 PKCE OAuth 与自动续期）。"""

    def __init__(
        self,
        bus_home: Path,
        drive_base: Optional[str] = None,
        upload_base: Optional[str] = None,
        sheets_base: Optional[str] = None,
        token_url: Optional[str] = None,
    ) -> None:
        self.bus_home = bus_home
        self.secret_path = bus_home / "client_secret.json"
        self.token_path = bus_home / "token.json"
        api_override = os.environ.get("AG_BUS_API_BASE")
        self.drive_base = drive_base or (f"{api_override}/drive/v3" if api_override else "https://www.googleapis.com/drive/v3")
        self.upload_base = upload_base or (f"{api_override}/upload/drive/v3" if api_override else "https://www.googleapis.com/upload/drive/v3")
        self.sheets_base = sheets_base or (f"{api_override}/sheets/v4" if api_override else "https://sheets.googleapis.com/v4")
        self.token_url = (
            token_url
            or (f"{api_override}/oauth2/token" if api_override else "https://oauth2.googleapis.com/token")
        )
        self._token_data: Optional[Dict[str, Any]] = None
        self._token_mtime_ns: Optional[int] = None
        self._token_lock = threading.Lock()
        self._http_pool = _KeepAliveHttpPool()

    def close(self) -> None:
        self._http_pool.close()

    # -------------------- OAuth 2.0 Desktop Loopback (PKCE) & 自动刷新 --------------------

    def _save_token(self, data: Dict[str, Any]) -> None:
        _atomic_write_text(
            self.token_path,
            json.dumps(data, ensure_ascii=False, indent=2),
            mode=0o600,
        )
        self._token_data = data
        try:
            self._token_mtime_ns = self.token_path.stat().st_mtime_ns
        except OSError:
            self._token_mtime_ns = None

    def interactive_login(self, open_browser: bool = True, timeout_sec: float = 180.0) -> Dict[str, Any]:
        if not self.secret_path.exists():
            raise BusConfigError(
                f"未找到 OAuth 客户端密钥文件: {self.secret_path}\n"
                "请从 Google Cloud Console 下载 Desktop OAuth JSON 并通过 --client-secret 传入。"
            )
        raw_secret = json.loads(self.secret_path.read_text(encoding="utf-8"))
        cfg = raw_secret.get("installed") or raw_secret.get("web")
        if not cfg or "client_id" not in cfg:
            raise BusConfigError("client_secret.json 格式无效，请确认下载的是 Desktop app 类型的 OAuth 客户端密钥。")

        client_id = cfg["client_id"]
        client_secret = cfg.get("client_secret", "")
        auth_uri = cfg.get("auth_uri", "https://accounts.google.com/o/oauth2/v2/auth")
        token_uri = cfg.get("token_uri", self.token_url)

        verifier = secrets.token_urlsafe(48)
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
        state = secrets.token_urlsafe(16)
        captured: Dict[str, str] = {}

        class _LoopbackHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path == "/favicon.ico":
                    self.send_response(204)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                if "code" in qs:
                    captured["code"] = qs["code"][0]
                    captured["state"] = qs.get("state", [""])[0]
                    body = "<h3>Antigravity 云盘总线授权成功，可关闭此页面返回终端。</h3>".encode("utf-8")
                    self.send_response(200)
                elif "error" in qs:
                    captured["error"] = qs.get("error", ["unknown"])[0]
                    body = f"<h3>授权未完成: {captured['error']}</h3>".encode("utf-8")
                    self.send_response(400)
                else:
                    body = b"Not Found"
                    self.send_response(404)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:
                return

        httpd = http.server.HTTPServer(("127.0.0.1", 0), _LoopbackHandler)
        httpd.timeout = 1.0
        port = httpd.server_address[1]
        redirect_uri = f"http://127.0.0.1:{port}"

        params = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(SCOPES),
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        login_url = f"{auth_uri}?{urllib.parse.urlencode(params)}"
        print(f"请在浏览器完成 Google 授权（若未自动弹出请手动复制打开）：\n{login_url}", file=sys.stderr, flush=True)
        if open_browser:
            try:
                webbrowser.open(login_url)
            except Exception:
                pass

        deadline = time.monotonic() + max(5.0, float(timeout_sec))
        try:
            while "code" not in captured and "error" not in captured and time.monotonic() < deadline:
                httpd.handle_request()
        finally:
            httpd.server_close()

        if "error" in captured or "code" not in captured:
            reason = captured.get("error") or "等待浏览器授权超时，未收到授权码"
            raise BusConfigError(f"OAuth 授权失败: {reason}")
        if captured.get("state") != state:
            raise BusConfigError("OAuth state 校验不匹配，已中止。")

        form = urllib.parse.urlencode({
            "client_id": client_id,
            "client_secret": client_secret,
            "code": captured["code"],
            "code_verifier": verifier,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
        }).encode("utf-8")

        req = urllib.request.Request(token_uri, data=form, method="POST")
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                tok = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            err_body = err.read().decode("utf-8", errors="replace")
            raise BusConfigError(f"OAuth 换取访问令牌失败 (HTTP {err.code}): {err_body[:300]}") from err
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as err:
            raise BusConfigError(f"OAuth 换取访问令牌网络或解析异常: {err}") from err

        if "access_token" not in tok:
            raise BusConfigError("OAuth 令牌响应缺少 access_token。")

        saved = {
            "client_id": client_id,
            "client_secret": client_secret,
            "token_uri": token_uri,
            "access_token": tok["access_token"],
            "refresh_token": tok.get("refresh_token", ""),
            "expiry_epoch": time.time() + int(tok.get("expires_in", 3500)),
        }
        self._save_token(saved)
        return saved

    def _refresh_access_token(self, data: Dict[str, Any]) -> Dict[str, Any]:
        if not data.get("refresh_token"):
            raise BusConfigError("OAuth access_token 已过期且缺少 refresh_token，请重新运行 python init_bus.py 授权。")
        token_uri = data.get("token_uri") or self.token_url
        form = urllib.parse.urlencode({
            "client_id": data["client_id"],
            "client_secret": data.get("client_secret", ""),
            "refresh_token": data["refresh_token"],
            "grant_type": "refresh_token",
        }).encode("utf-8")
        req = urllib.request.Request(token_uri, data=form, method="POST")
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                refreshed = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            err_body = err.read().decode("utf-8", errors="replace")
            if err.code in (400, 401):
                raise BusConfigError(
                    f"OAuth refresh_token 已失效或被吊销 (HTTP {err.code})，"
                    f"请重新运行 python init_bus.py 重新授权: {err_body[:200]}"
                ) from err
            raise RuntimeError(f"刷新 OAuth 令牌失败 (HTTP {err.code}): {err_body[:300]}") from err
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as err:
            raise RuntimeError(f"刷新 OAuth 令牌网络异常: {err}") from err

        if "access_token" not in refreshed:
            raise BusConfigError("OAuth 刷新响应缺少 access_token，请重新运行 python init_bus.py 授权。")

        data["access_token"] = refreshed["access_token"]
        data["expiry_epoch"] = time.time() + int(refreshed.get("expires_in", 3500))
        if refreshed.get("refresh_token"):
            data["refresh_token"] = refreshed["refresh_token"]
        self._save_token(data)
        return data

    def get_access_token(self, force_refresh: bool = False) -> str:
        with self._token_lock:
            if not self.token_path.exists():
                raise BusConfigError(f"未找到登录凭证 {self.token_path}，请先运行 python init_bus.py 完成初始化。")

            disk_mtime_ns: Optional[int] = None
            try:
                disk_mtime_ns = self.token_path.stat().st_mtime_ns
            except OSError:
                disk_mtime_ns = None

            if self._token_data is None or (disk_mtime_ns is not None and disk_mtime_ns != self._token_mtime_ns):
                self._token_data = cast(Dict[str, Any], json.loads(self.token_path.read_text(encoding="utf-8")))
                self._token_mtime_ns = disk_mtime_ns

            now = time.time()
            needs_refresh = force_refresh or now >= float(self._token_data.get("expiry_epoch", 0)) - 60
            if needs_refresh:
                prev_token = self._token_data.get("access_token")
                if self.token_path.exists():
                    disk_data = cast(Dict[str, Any], json.loads(self.token_path.read_text(encoding="utf-8")))
                    disk_fresh = now < float(disk_data.get("expiry_epoch", 0)) - 60
                    if disk_fresh and (not force_refresh or disk_data.get("access_token") != prev_token):
                        self._token_data = disk_data
                        self._token_mtime_ns = disk_mtime_ns
                        return str(self._token_data["access_token"])
                    self._token_data = disk_data
                self._token_data = self._refresh_access_token(self._token_data)
            return str(self._token_data["access_token"])

    # -------------------- 通用带重试与自动续期的 HTTP 请求封装 --------------------

    @staticmethod
    def _retry_delay(attempt: int, retry_after_header: Optional[str] = None) -> float:
        if retry_after_header:
            raw = retry_after_header.strip()
            if raw.isdigit():
                sec = float(raw)
                if 0 < sec <= 15.0:
                    return sec
        return float(0.6 * (2 ** attempt))

    def _request_raw_urllib(
        self,
        method: str,
        url: str,
        token: str,
        body: Optional[bytes] = None,
        content_type: Optional[str] = None,
        timeout: float = 30.0,
    ) -> Tuple[int, Dict[str, str], bytes]:
        req = urllib.request.Request(url, data=body, method=method)
        req.add_header("Authorization", f"Bearer {token}")
        if content_type:
            req.add_header("Content-Type", content_type)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                return resp.status, hdrs, bytes(resp.read())
        except urllib.error.HTTPError as err:
            err_body = err.read()
            hdrs = {k.lower(): v for k, v in err.headers.items()} if err.headers else {}
            return err.code, hdrs, err_body

    def _request_raw(
        self,
        method: str,
        url: str,
        body: Optional[bytes] = None,
        content_type: Optional[str] = None,
        timeout: float = 30.0,
    ) -> bytes:
        refreshed_once = False
        for attempt in range(4):
            token = self.get_access_token(force_refresh=False)
            headers: Dict[str, str] = {"Authorization": f"Bearer {token}"}
            if content_type:
                headers["Content-Type"] = content_type
            try:
                pooled = self._http_pool.request(method, url, headers=headers, body=body, timeout=timeout)
                if pooled is _UNSUPPORTED_PROXY_SENTINEL:
                    status, resp_headers, raw = self._request_raw_urllib(
                        method, url, token, body=body, content_type=content_type, timeout=timeout
                    )
                else:
                    status, resp_headers, raw = pooled
                    if status in (301, 302, 303, 307, 308) and "location" in resp_headers:
                        status, resp_headers, raw = self._request_raw_urllib(
                            method, url, token, body=body, content_type=content_type, timeout=timeout
                        )
            except (urllib.error.URLError, http.client.HTTPException, ssl.SSLError, TimeoutError, ConnectionError, OSError) as err:
                if attempt < 3:
                    time.sleep(self._retry_delay(attempt))
                    continue
                raise RuntimeError(f"Google API 网络异常 ({method} {url}): {err}") from err

            if 200 <= status < 300:
                return raw
            err_body = raw.decode("utf-8", errors="replace")
            if status == 401 and not refreshed_once:
                refreshed_once = True
                self.get_access_token(force_refresh=True)
                continue
            if status in (429, 500, 502, 503, 504) and attempt < 3:
                retry_after = resp_headers.get("retry-after")
                time.sleep(self._retry_delay(attempt, retry_after))
                continue
            raise RuntimeError(f"Google API HTTP {status} ({method} {url}): {err_body[:400]}")
        raise RuntimeError(f"Google API 重试耗尽: {method} {url}")

    def _request_json(
        self,
        method: str,
        url: str,
        payload: Optional[Dict[str, Any]] = None,
        timeout: float = 30.0,
    ) -> Dict[str, Any]:
        raw_body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        ctype = "application/json; charset=utf-8" if raw_body is not None else None
        resp_bytes = self._request_raw(method, url, body=raw_body, content_type=ctype, timeout=timeout)
        return cast(Dict[str, Any], json.loads(resp_bytes.decode("utf-8"))) if resp_bytes else {}

    # -------------------- Drive v3 原子操作 --------------------

    def list_files(
        self,
        q: str,
        order_by: Optional[str] = None,
        page_size: int = 50,
        fields: str = "files(id,name,parents,size,webViewLink,createdTime)",
    ) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {
            "q": q,
            "spaces": "drive",
            "pageSize": page_size,
            "fields": fields,
        }
        if order_by:
            params["orderBy"] = order_by
        url = f"{self.drive_base}/files?{urllib.parse.urlencode(params)}"
        return cast(List[Dict[str, Any]], self._request_json("GET", url).get("files", []))

    def create_folder(self, name: str, parent_id: Optional[str] = None) -> str:
        meta: Dict[str, Any] = {"name": name, "mimeType": FOLDER_MIME}
        if parent_id:
            meta["parents"] = [parent_id]
        url = f"{self.drive_base}/files?fields=id"
        return str(self._request_json("POST", url, payload=meta)["id"])

    def upload_multipart(
        self,
        name: str,
        parent_id: str,
        content_bytes: bytes,
        mime_type: str = "application/octet-stream",
    ) -> Dict[str, Any]:
        boundary = f"agbus_{secrets.token_hex(12)}"
        meta_json = json.dumps({"name": name, "parents": [parent_id]}, ensure_ascii=False).encode("utf-8")
        parts = (
            f"--{boundary}\r\n"
            "Content-Type: application/json; charset=UTF-8\r\n\r\n"
        ).encode("utf-8") + meta_json + (
            f"\r\n--{boundary}\r\n"
            f"Content-Type: {mime_type}\r\n\r\n"
        ).encode("utf-8") + content_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")

        url = f"{self.upload_base}/files?uploadType=multipart&fields=id,name,size,webViewLink"
        raw = self._request_raw(
            "POST",
            url,
            body=parts,
            content_type=f"multipart/related; boundary={boundary}",
            timeout=60.0,
        )
        return cast(Dict[str, Any], json.loads(raw.decode("utf-8")))

    def upload_resumable(
        self,
        name: str,
        parent_id: str,
        content_bytes: bytes,
        mime_type: str = "application/octet-stream",
        chunk_size: int = DEFAULT_RESUMABLE_CHUNK_BYTES,
    ) -> Dict[str, Any]:
        """分块可恢复上传（适用于大于 4MB 的大附件），显式处理 HTTP 308 Resume Incomplete。"""
        total = len(content_bytes)
        if total == 0:
            return self.upload_multipart(name, parent_id, content_bytes, mime_type=mime_type)

        init_url = f"{self.upload_base}/files?uploadType=resumable&fields=id,name,size,webViewLink"
        meta_bytes = json.dumps({"name": name, "parents": [parent_id]}, ensure_ascii=False).encode("utf-8")
        session_uri = ""

        refreshed_once = False
        for attempt in range(4):
            token = self.get_access_token(force_refresh=False)
            req = urllib.request.Request(init_url, data=meta_bytes, method="POST")
            req.add_header("Authorization", f"Bearer {token}")
            req.add_header("Content-Type", "application/json; charset=UTF-8")
            req.add_header("X-Upload-Content-Type", mime_type)
            req.add_header("X-Upload-Content-Length", str(total))
            try:
                with urllib.request.urlopen(req, timeout=30.0) as resp:
                    loc = resp.headers.get("Location")
                    if loc:
                        session_uri = urllib.parse.urljoin(init_url, loc)
                        break
                    raise RuntimeError("Drive resumable 上传初始化响应缺少 Location 头。")
            except urllib.error.HTTPError as err:
                err_body = err.read().decode("utf-8", errors="replace")
                if err.code == 401 and not refreshed_once:
                    refreshed_once = True
                    self.get_access_token(force_refresh=True)
                    continue
                if err.code in (429, 500, 502, 503, 504) and attempt < 3:
                    retry_after = err.headers.get("Retry-After") if err.headers else None
                    time.sleep(self._retry_delay(attempt, retry_after))
                    continue
                raise RuntimeError(f"Drive resumable 初始化失败 HTTP {err.code}: {err_body[:300]}") from err
            except (urllib.error.URLError, TimeoutError, ConnectionError) as err:
                if attempt < 3:
                    time.sleep(self._retry_delay(attempt))
                    continue
                raise RuntimeError(f"Drive resumable 初始化网络异常: {err}") from err

        if not session_uri:
            raise RuntimeError("Drive resumable 上传会话创建失败。")

        step = max(256 * 1024, int(chunk_size))
        offset = 0
        while offset < total:
            end = min(offset + step, total)
            chunk = content_bytes[offset:end]
            content_range = f"bytes {offset}-{end - 1}/{total}"

            for attempt in range(4):
                token = self.get_access_token(force_refresh=False)
                req = urllib.request.Request(session_uri, data=chunk, method="PUT")
                req.add_header("Authorization", f"Bearer {token}")
                req.add_header("Content-Type", mime_type)
                req.add_header("Content-Range", content_range)
                try:
                    with urllib.request.urlopen(req, timeout=60.0) as resp:
                        raw = resp.read()
                        return cast(Dict[str, Any], json.loads(raw.decode("utf-8")))
                except urllib.error.HTTPError as err:
                    if err.code == 308:
                        range_hdr = err.headers.get("Range") if err.headers else None
                        if range_hdr and "-" in range_hdr:
                            try:
                                ack_end = int(range_hdr.split("-")[-1].strip())
                                offset = ack_end + 1
                            except ValueError:
                                offset = end
                        else:
                            offset = end
                        break
                    err_body = err.read().decode("utf-8", errors="replace")
                    if err.code in (429, 500, 502, 503, 504) and attempt < 3:
                        retry_after = err.headers.get("Retry-After") if err.headers else None
                        time.sleep(self._retry_delay(attempt, retry_after))
                        continue
                    raise RuntimeError(f"Drive resumable 分块上传失败 HTTP {err.code}: {err_body[:300]}") from err
                except (urllib.error.URLError, TimeoutError, ConnectionError) as err:
                    if attempt < 3:
                        time.sleep(self._retry_delay(attempt))
                        continue
                    raise RuntimeError(f"Drive resumable 分块网络异常: {err}") from err
            else:
                raise RuntimeError("Drive resumable 分块上传重试耗尽。")

        raise RuntimeError("Drive resumable 上传未返回最终文件元数据。")

    def upload_file(
        self,
        name: str,
        parent_id: str,
        content_bytes: bytes,
        mime_type: str = "application/octet-stream",
    ) -> Dict[str, Any]:
        """根据体积自动选择 multipart (<=4MB) 或 resumable (>4MB) 上传。"""
        if len(content_bytes) <= MULTIPART_LIMIT_BYTES:
            return self.upload_multipart(name, parent_id, content_bytes, mime_type=mime_type)
        return self.upload_resumable(name, parent_id, content_bytes, mime_type=mime_type)

    def update_media(self, file_id: str, content_bytes: bytes, mime_type: str = "application/json") -> Dict[str, Any]:
        url = f"{self.upload_base}/files/{urllib.parse.quote(file_id)}?uploadType=media&fields=id,name"
        raw = self._request_raw("PATCH", url, body=content_bytes, content_type=mime_type, timeout=60.0)
        return cast(Dict[str, Any], json.loads(raw.decode("utf-8")))

    def move_file(self, file_id: str, add_parent_id: str, remove_parent_id: str) -> Dict[str, Any]:
        params = urllib.parse.urlencode({
            "addParents": add_parent_id,
            "removeParents": remove_parent_id,
            "fields": "id,parents",
        })
        url = f"{self.drive_base}/files/{urllib.parse.quote(file_id)}?{params}"
        return self._request_json("PATCH", url, payload={})

    def get_file_meta(self, file_id: str, fields: str = "id,name,parents,size,webViewLink") -> Dict[str, Any]:
        url = f"{self.drive_base}/files/{urllib.parse.quote(file_id)}?fields={urllib.parse.quote(fields)}"
        return self._request_json("GET", url)

    def download_media(self, file_id: str) -> bytes:
        url = f"{self.drive_base}/files/{urllib.parse.quote(file_id)}?alt=media"
        return self._request_raw("GET", url, timeout=60.0)

    def get_start_page_token(self) -> str:
        url = f"{self.drive_base}/changes/startPageToken"
        return str(self._request_json("GET", url)["startPageToken"])

    def list_changes(self, page_token: str) -> Dict[str, Any]:
        params = urllib.parse.urlencode({
            "pageToken": page_token,
            "spaces": "drive",
            "includeRemoved": "false",
            "fields": "changes(fileId,removed,file(id,name,parents,trashed)),nextPageToken,newStartPageToken",
        })
        url = f"{self.drive_base}/changes?{params}"
        return self._request_json("GET", url)

    # -------------------- Sheets v4 操作 --------------------

    def create_spreadsheet(self, title: str, tab_names: List[str]) -> Dict[str, str]:
        body = {
            "properties": {"title": title},
            "sheets": [{"properties": {"title": t, "gridProperties": {"frozenRowCount": 1}}} for t in tab_names],
        }
        url = f"{self.sheets_base}/spreadsheets?fields=spreadsheetId,spreadsheetUrl"
        return cast(Dict[str, str], self._request_json("POST", url, payload=body))

    def batch_update_values(self, spreadsheet_id: str, data_ranges: List[Dict[str, Any]]) -> None:
        url = f"{self.sheets_base}/spreadsheets/{urllib.parse.quote(spreadsheet_id)}/values:batchUpdate"
        self._request_json("POST", url, payload={"valueInputOption": "RAW", "data": data_ranges})

    def get_values(self, spreadsheet_id: str, cell_range: str) -> List[List[str]]:
        quoted = urllib.parse.quote(cell_range, safe="")
        url = f"{self.sheets_base}/spreadsheets/{urllib.parse.quote(spreadsheet_id)}/values/{quoted}"
        return cast(List[List[str]], self._request_json("GET", url).get("values", []))

    def append_values(self, spreadsheet_id: str, cell_range: str, rows: List[List[Any]]) -> None:
        quoted = urllib.parse.quote(cell_range, safe="")
        sid = urllib.parse.quote(spreadsheet_id)
        url = f"{self.sheets_base}/spreadsheets/{sid}/values/{quoted}:append?valueInputOption=RAW"
        self._request_json("POST", url, payload={"values": rows})

    def update_values(self, spreadsheet_id: str, cell_range: str, rows: List[List[Any]]) -> None:
        quoted = urllib.parse.quote(cell_range, safe="")
        sid = urllib.parse.quote(spreadsheet_id)
        url = f"{self.sheets_base}/spreadsheets/{sid}/values/{quoted}?valueInputOption=RAW"
        self._request_json("PUT", url, payload={"values": rows})


class CloudAgentBus:
    """纯云端 Google Drive Maildir + Sheets 总控台业务协调器。"""

    def __init__(
        self,
        bus_home: Optional[Path] = None,
        rest_client: Optional[GoogleCloudRestClient] = None,
    ) -> None:
        self.bus_home = Path(bus_home) if bus_home else get_bus_home()
        self.bus_home.mkdir(parents=True, exist_ok=True)
        self.manifest_path = self.bus_home / "bus_manifest.json"
        self.local_nodes_path = self.bus_home / "local_nodes.json"
        self.api = rest_client or GoogleCloudRestClient(self.bus_home)
        self._manifest_lock = threading.RLock()
        self._manifest_cache: Optional[Dict[str, Any]] = None
        self._manifest_mtime_ns: Optional[int] = None

    def close(self) -> None:
        self.api.close()

    def load_manifest(self) -> Dict[str, Any]:
        with self._manifest_lock:
            if not self.manifest_path.exists():
                raise BusConfigError(
                    f"未找到云端邮局清单 {self.manifest_path}。请先运行 init_bus.py 初始化，或导入配对包。"
                )
            try:
                mtime_ns = self.manifest_path.stat().st_mtime_ns
            except OSError:
                mtime_ns = None
            if self._manifest_cache is None or mtime_ns is None or mtime_ns != self._manifest_mtime_ns:
                self._manifest_cache = cast(Dict[str, Any], json.loads(self.manifest_path.read_text(encoding="utf-8")))
                self._manifest_mtime_ns = mtime_ns
            return copy.deepcopy(self._manifest_cache)

    def save_manifest(self, data: Dict[str, Any]) -> None:
        with self._manifest_lock:
            _atomic_write_text(
                self.manifest_path,
                json.dumps(data, ensure_ascii=False, indent=2),
            )
            self._manifest_cache = copy.deepcopy(data)
            try:
                self._manifest_mtime_ns = self.manifest_path.stat().st_mtime_ns
            except OSError:
                self._manifest_mtime_ns = None

    def load_local_nodes(self) -> Dict[str, Dict[str, str]]:
        if not self.local_nodes_path.exists():
            return {}
        try:
            return cast(Dict[str, Dict[str, str]], json.loads(self.local_nodes_path.read_text(encoding="utf-8")))
        except Exception:
            return {}

    def record_local_node(self, group_id: str, workspace_dir: Path, role: str, summary: str) -> None:
        nodes = self.load_local_nodes()
        nodes[group_id] = {
            "workspace_dir": str(workspace_dir.resolve()),
            "machine": platform.node() or platform.system(),
            "os": platform.system(),
            "role": role,
            "summary": summary,
            "updated_at": utc_now_iso(),
        }
        _atomic_write_text(
            self.local_nodes_path,
            json.dumps(nodes, ensure_ascii=False, indent=2),
        )

    def _ensure_folder(self, name: str, parent_id: Optional[str] = None) -> str:
        safe_name = _escape_drive_q(name)
        q_parts = [f"name = '{safe_name}'", f"mimeType = '{FOLDER_MIME}'", "trashed = false"]
        if parent_id:
            q_parts.append(f"'{_escape_drive_q(parent_id)}' in parents")
        found = self.api.list_files(" and ".join(q_parts), page_size=5, fields="files(id,name)")
        if found:
            return str(found[0]["id"])
        return self.api.create_folder(name, parent_id=parent_id)

    def _ensure_dashboard_sheet(self, parent_id: str) -> Tuple[str, str]:
        q = (
            f"name = '{_escape_drive_q('Antigravity 跨端项目总控台')}' and mimeType = '{SHEET_MIME}' "
            f"and '{_escape_drive_q(parent_id)}' in parents and trashed = false"
        )
        found = self.api.list_files(q, page_size=3, fields="files(id,webViewLink)")
        if found:
            f = found[0]
            return f["id"], f.get("webViewLink", f"https://docs.google.com/spreadsheets/d/{f['id']}")

        created = self.api.create_spreadsheet("Antigravity 跨端项目总控台", ["Threads", "Messages"])
        sheet_id = created["spreadsheetId"]
        sheet_url = created.get("spreadsheetUrl", f"https://docs.google.com/spreadsheets/d/{sheet_id}")

        meta = self.api.get_file_meta(sheet_id, fields="id,parents")
        old_parents = ",".join(meta.get("parents", []))
        if old_parents:
            self.api.move_file(sheet_id, add_parent_id=parent_id, remove_parent_id=old_parents)

        self.api.batch_update_values(
            sheet_id,
            [
                {
                    "range": "Threads!A1:I1",
                    "values": [[
                        "ThreadID",
                        "议题标题",
                        "发起组",
                        "当前接收组",
                        "状态(OPEN/HOLD/RESOLVED/TTL_HOLD)",
                        "当前跳数",
                        "最新摘要",
                        "更新时间(UTC)",
                        "群主批示(手机/网页随时填写)",
                    ]],
                },
                {
                    "range": "Messages!A1:I1",
                    "values": [[
                        "时间(UTC)",
                        "ThreadID",
                        "MsgID",
                        "跳数",
                        "发送组",
                        "接收组",
                        "意图(Intent)",
                        "Git锚点",
                        "内容摘要",
                    ]],
                },
            ],
        )
        return sheet_id, sheet_url

    def bootstrap_cloud_bus(self, interactive_login: bool = True, open_browser: bool = True) -> Dict[str, Any]:
        if interactive_login and not self.api.token_path.exists():
            self.api.interactive_login(open_browser=open_browser)
        else:
            self.api.get_access_token()

        root_id = self._ensure_folder("AntigravityBus")
        registry_id = self._ensure_folder("registry", root_id)
        inboxes_id = self._ensure_folder("inboxes", root_id)
        artifacts_id = self._ensure_folder("artifacts", root_id)
        sheet_id, sheet_url = self._ensure_dashboard_sheet(root_id)

        manifest = {
            "version": 1,
            "created_at": utc_now_iso(),
            "root_folder_id": root_id,
            "registry_folder_id": registry_id,
            "inboxes_folder_id": inboxes_id,
            "artifacts_folder_id": artifacts_id,
            "dashboard_sheet_id": sheet_id,
            "dashboard_url": sheet_url,
            "group_cache": {},
        }
        self.save_manifest(manifest)
        return manifest

    def _ensure_group_inbox_ids(self, group_id: str) -> Dict[str, str]:
        safe_gid = sanitize_group_id(group_id)
        with self._manifest_lock:
            manifest = self.load_manifest()
            cache = manifest.setdefault("group_cache", {})
            if safe_gid in cache and cache[safe_gid].get("new_id") and cache[safe_gid].get("done_id"):
                return cast(Dict[str, str], cache[safe_gid])

            grp_folder = self._ensure_folder(safe_gid, manifest["inboxes_folder_id"])
            new_id = self._ensure_folder("new", grp_folder)
            done_id = self._ensure_folder("done", grp_folder)
            cache[safe_gid] = {"folder_id": grp_folder, "new_id": new_id, "done_id": done_id}
            self.save_manifest(manifest)
            return cast(Dict[str, str], cache[safe_gid])

    def _upload_json(
        self,
        name: str,
        parent_id: str,
        payload: Dict[str, Any],
        existing_id: Optional[str] = None,
    ) -> str:
        raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        if existing_id:
            return str(self.api.update_media(existing_id, raw, mime_type="application/json")["id"])
        return str(self.api.upload_multipart(name, parent_id, raw, mime_type="application/json")["id"])

    def _download_json(self, file_id: str) -> Dict[str, Any]:
        return cast(Dict[str, Any], json.loads(self.api.download_media(file_id).decode("utf-8")))

    def resolve_workspace_node(
        self,
        workspace_dir: Optional[str] = None,
        explicit_group_id: Optional[str] = None,
    ) -> Tuple[str, Path, Dict[str, Any]]:
        cwd = Path(workspace_dir).expanduser().resolve() if workspace_dir else Path.cwd().resolve()
        curr = cwd
        node_file = None
        for _ in range(6):
            candidate = curr / ".agents" / "node.json"
            if candidate.exists():
                node_file = candidate
                cwd = curr
                break
            if curr.parent == curr:
                break
            curr = curr.parent

        safe_explicit = sanitize_group_id(explicit_group_id) if explicit_group_id else None

        if node_file and node_file.exists():
            card = json.loads(node_file.read_text(encoding="utf-8"))
            card_gid = card.get("group_id")
            if safe_explicit is None:
                if card_gid:
                    return sanitize_group_id(str(card_gid)), cwd, card
            elif workspace_dir or (card_gid and sanitize_group_id(str(card_gid)) == safe_explicit):
                return safe_explicit, cwd, card

        if safe_explicit:
            if not workspace_dir:
                local_nodes = self.load_local_nodes()
                node_entry = local_nodes.get(safe_explicit)
                if node_entry and node_entry.get("workspace_dir"):
                    reg_ws = Path(node_entry["workspace_dir"]).expanduser().resolve()
                    if reg_ws.exists():
                        reg_card_path = reg_ws / ".agents" / "node.json"
                        if reg_card_path.exists():
                            reg_card = json.loads(reg_card_path.read_text(encoding="utf-8"))
                            return safe_explicit, reg_ws, reg_card
                        return safe_explicit, reg_ws, {"group_id": safe_explicit}
            return safe_explicit, cwd, {"group_id": safe_explicit}

        raise BusConfigError(
            f"当前工作区 ({cwd}) 未找到 .agents/node.json，且未传入 group_id。"
            "请先调用 bus_init_node 登记当前项目组身份。"
        )

    @staticmethod
    def _run_git(cwd: Path, args: List[str]) -> Optional[str]:
        try:
            proc = subprocess.run(
                ["git"] + args,
                cwd=str(cwd),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=8,
            )
            if proc.returncode == 0:
                return proc.stdout.strip()
        except Exception:
            pass
        return None

    def register_group(
        self,
        group_id: str,
        summary: str,
        role: str = "peer",
        workspace_dir: Optional[str] = None,
        auto_wake_readonly: bool = True,
    ) -> Dict[str, Any]:
        clean_id = sanitize_group_id(group_id)
        ws_path = Path(workspace_dir).expanduser().resolve() if workspace_dir else Path.cwd().resolve()
        inbox_ids = self._ensure_group_inbox_ids(clean_id)
        manifest = self.load_manifest()

        card = {
            "group_id": clean_id,
            "machine": platform.node() or platform.system(),
            "os": platform.system(),
            "role": role,
            "summary": summary,
            "git_remote": self._run_git(ws_path, ["config", "--get", "remote.origin.url"]) or "",
            "git_branch": self._run_git(ws_path, ["rev-parse", "--abbrev-ref", "HEAD"]) or "",
            "auto_wake_readonly": bool(auto_wake_readonly),
            "inbox_new_id": inbox_ids["new_id"],
            "inbox_done_id": inbox_ids["done_id"],
            "updated_at": utc_now_iso(),
        }

        agents_dir = ws_path / ".agents"
        agents_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(
            agents_dir / "node.json",
            json.dumps(card, ensure_ascii=False, indent=2),
        )
        self.record_local_node(clean_id, ws_path, role, summary)

        reg_name = f"{clean_id}.json"
        q = (
            f"name = '{_escape_drive_q(reg_name)}' "
            f"and '{_escape_drive_q(manifest['registry_folder_id'])}' in parents and trashed = false"
        )
        existing = self.api.list_files(q, page_size=2, fields="files(id)")
        existing_id = existing[0]["id"] if existing else None
        self._upload_json(reg_name, manifest["registry_folder_id"], card, existing_id=existing_id)
        return card

    def list_groups(self) -> List[Dict[str, Any]]:
        manifest = self.load_manifest()
        q = f"'{_escape_drive_q(manifest['registry_folder_id'])}' in parents and trashed = false"
        files = self.api.list_files(q, page_size=100, fields="files(id,name)")
        sorted_files = sorted(files, key=lambda x: x["name"])
        if not sorted_files:
            return []

        def _load_one(f: Dict[str, Any]) -> Dict[str, Any]:
            try:
                card = self._download_json(f["id"])
                new_id = card.get("inbox_new_id")
                unread = (
                    len(
                        self.api.list_files(
                            f"'{_escape_drive_q(new_id)}' in parents and trashed = false",
                            page_size=50,
                            fields="files(id)",
                        )
                    )
                    if new_id
                    else 0
                )
                card["unread_count"] = unread
                return card
            except Exception as exc:
                return {"name": f["name"], "error": str(exc)}

        if len(sorted_files) == 1:
            return [_load_one(sorted_files[0])]
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(sorted_files))) as pool:
            return list(pool.map(_load_one, sorted_files))

    def capture_git_anchor(self, ws_path: Path) -> Optional[Dict[str, str]]:
        sha = self._run_git(ws_path, ["rev-parse", "HEAD"])
        if not sha:
            return None
        return {
            "commit_sha": sha,
            "branch": self._run_git(ws_path, ["rev-parse", "--abbrev-ref", "HEAD"]) or "HEAD",
            "remote": self._run_git(ws_path, ["config", "--get", "remote.origin.url"]) or "",
            "dirty_local": str(bool(self._run_git(ws_path, ["status", "--porcelain"]))),
        }

    def verify_git_anchor(self, ws_path: Path, anchor: Optional[Dict[str, Any]]) -> Optional[str]:
        if not anchor or not anchor.get("commit_sha"):
            return None
        sha = str(anchor["commit_sha"])
        if not (ws_path / ".git").exists():
            return f"对端附带了 Git 提交 {sha[:8]} ({anchor.get('branch', '')})，当前目录非 Git 仓库。"

        exists = self._run_git(ws_path, ["cat-file", "-t", sha])
        if not exists:
            self._run_git(ws_path, ["fetch", "--quiet", "--all"])
            exists = self._run_git(ws_path, ["cat-file", "-t", sha])

        local_head = self._run_git(ws_path, ["rev-parse", "HEAD"]) or ""
        if not exists:
            return (
                f"⚠️ 版本警告：对端提交 {sha[:8]} ({anchor.get('branch', '')}) "
                "本地与远端均未找到，对方可能未 git push！"
            )
        if local_head and local_head != sha:
            return (
                f"ℹ️ Git 锚点提示：对端基于 {sha[:8]} ({anchor.get('branch', '')})，"
                f"你当前工作区 HEAD 为 {local_head[:8]}。"
            )
        return f"✅ Git 锚点一致：双端同处提交 {sha[:8]}。"

    def get_thread_governance(self, thread_id: str) -> Dict[str, Any]:
        tid = sanitize_thread_id(thread_id)
        manifest = self.load_manifest()
        sheet_id = manifest.get("dashboard_sheet_id")
        if not sheet_id:
            return {"exists": False, "status": "OPEN", "hop": 0, "human_note": "", "row_index": None}

        rows = self.api.get_values(sheet_id, "Threads!A2:I")
        for idx, row in enumerate(rows, start=2):
            if row and row[0] == tid:
                status = row[4].strip().upper() if len(row) > 4 and row[4] else "OPEN"
                try:
                    hop = int(row[5]) if len(row) > 5 and str(row[5]).strip() else 0
                except ValueError:
                    hop = 0
                return {
                    "exists": True,
                    "row_index": idx,
                    "thread_id": tid,
                    "topic": row[1] if len(row) > 1 else "",
                    "initiator": row[2] if len(row) > 2 else "",
                    "current_target": row[3] if len(row) > 3 else "",
                    "status": status,
                    "hop": hop,
                    "latest_summary": row[6] if len(row) > 6 else "",
                    "updated_at": row[7] if len(row) > 7 else "",
                    "human_note": row[8].strip() if len(row) > 8 and row[8] else "",
                }
        return {"exists": False, "status": "OPEN", "hop": 0, "human_note": "", "row_index": None}

    def list_threads(
        self,
        status_filter: Optional[str] = None,
        group_id: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        if limit < 1:
            raise BusProtocolError("limit 必须为正整数。")
        manifest = self.load_manifest()
        sheet_id = manifest.get("dashboard_sheet_id")
        if not sheet_id:
            return []

        want_status = status_filter.strip().upper() if status_filter else None
        want_group = sanitize_group_id(group_id) if group_id else None

        rows = self.api.get_values(sheet_id, "Threads!A2:I")
        items: List[Dict[str, Any]] = []
        for idx, row in enumerate(rows, start=2):
            if not row or not row[0]:
                continue
            status = row[4].strip().upper() if len(row) > 4 and row[4] else "OPEN"
            initiator = row[2] if len(row) > 2 else ""
            target = row[3] if len(row) > 3 else ""
            if want_status and status != want_status:
                continue
            if want_group and want_group not in (initiator, target):
                continue
            try:
                hop = int(row[5]) if len(row) > 5 and str(row[5]).strip() else 0
            except ValueError:
                hop = 0
            items.append({
                "row_index": idx,
                "thread_id": row[0],
                "topic": row[1] if len(row) > 1 else "",
                "initiator": initiator,
                "current_target": target,
                "status": status,
                "hop": hop,
                "latest_summary": row[6] if len(row) > 6 else "",
                "updated_at": row[7] if len(row) > 7 else "",
                "human_note": row[8].strip() if len(row) > 8 and row[8] else "",
            })
        items.sort(key=lambda x: x.get("updated_at") or "", reverse=True)
        return items[:limit]

    def get_thread_history(self, thread_id: str, limit: int = 50) -> Dict[str, Any]:
        if limit < 1:
            raise BusProtocolError("limit 必须为正整数。")
        tid = sanitize_thread_id(thread_id)
        gov = self.get_thread_governance(tid)
        manifest = self.load_manifest()
        sheet_id = manifest.get("dashboard_sheet_id")
        messages: List[Dict[str, Any]] = []
        if sheet_id:
            rows = self.api.get_values(sheet_id, "Messages!A2:I")
            for row in rows:
                if len(row) > 1 and row[1] == tid:
                    try:
                        hop = int(row[3]) if len(row) > 3 and str(row[3]).strip() else 0
                    except ValueError:
                        hop = 0
                    messages.append({
                        "created_at": row[0] if len(row) > 0 else "",
                        "thread_id": row[1],
                        "msg_id": row[2] if len(row) > 2 else "",
                        "hop": hop,
                        "from_group": row[4] if len(row) > 4 else "",
                        "to_group": row[5] if len(row) > 5 else "",
                        "intent": row[6] if len(row) > 6 else "",
                        "git_anchor": row[7] if len(row) > 7 else "",
                        "summary": row[8] if len(row) > 8 else "",
                    })
        return {
            "thread_id": tid,
            "governance": gov,
            "count": len(messages[-limit:]),
            "messages": messages[-limit:],
        }

    def set_thread_status(
        self,
        thread_id: str,
        status: str,
        human_note: Optional[str] = None,
    ) -> Dict[str, Any]:
        tid = sanitize_thread_id(thread_id)
        new_status = status.strip().upper()
        if new_status not in VALID_THREAD_STATUSES:
            raise BusProtocolError(f"非法话题状态 '{status}'，可选值: {sorted(VALID_THREAD_STATUSES)}")

        manifest = self.load_manifest()
        sheet_id = manifest.get("dashboard_sheet_id")
        if not sheet_id:
            raise BusConfigError("总控表未配置，无法更新话题状态。")

        gov = self.get_thread_governance(tid)
        if not gov.get("exists") or not gov.get("row_index"):
            raise BusProtocolError(f"总控表中未找到话题 {tid}。")

        row_idx = int(gov["row_index"])
        now_iso = utc_now_iso()
        updates: List[Dict[str, Any]] = [
            {"range": f"Threads!E{row_idx}", "values": [[new_status]]},
            {"range": f"Threads!H{row_idx}", "values": [[now_iso]]},
        ]
        if human_note is not None:
            updates.append({"range": f"Threads!I{row_idx}", "values": [[human_note]]})
        self.api.batch_update_values(sheet_id, updates)
        return self.get_thread_governance(tid)

    def sync_dashboard(self, envelope: Dict[str, Any], thread_status: str, existing_gov: Dict[str, Any]) -> None:
        manifest = self.load_manifest()
        sheet_id = manifest.get("dashboard_sheet_id")
        if not sheet_id:
            return

        git_short = ""
        if envelope.get("git_anchor") and envelope["git_anchor"].get("commit_sha"):
            git_short = f"{envelope['git_anchor'].get('branch', '')}@{envelope['git_anchor']['commit_sha'][:8]}"

        msg_row = [[
            envelope["created_at"],
            envelope["thread_id"],
            envelope["msg_id"],
            envelope["hop"],
            envelope["from_group"],
            envelope["to_group"],
            envelope["intent"],
            git_short,
            envelope["summary"][:300],
        ]]

        row_idx = existing_gov.get("row_index")
        core_row = [
            envelope["thread_id"],
            existing_gov.get("topic") or envelope.get("topic") or envelope["summary"][:60],
            existing_gov.get("initiator") or envelope["from_group"],
            envelope["to_group"],
            thread_status,
            envelope["hop"],
            envelope["summary"][:200],
            envelope["created_at"],
        ]

        def _write_thread_row() -> None:
            if row_idx:
                # 仅更新 A:H，严禁覆盖群主在手机端填写的 I 列批示
                self.api.update_values(sheet_id, f"Threads!A{row_idx}:H{row_idx}", [core_row])
            else:
                full_row = core_row + [existing_gov.get("human_note", "")]
                self.api.append_values(sheet_id, "Threads!A:I", [full_row])

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f_msg = pool.submit(self.api.append_values, sheet_id, "Messages!A:I", msg_row)
            f_thr = pool.submit(_write_thread_row)
            f_msg.result()
            f_thr.result()

    def upload_attachments(self, thread_id: str, ws_path: Path, attach_paths: List[str]) -> List[Dict[str, Any]]:
        if not attach_paths:
            return []
        tid = sanitize_thread_id(thread_id)
        manifest = self.load_manifest()
        thread_art_folder = self._ensure_folder(tid, manifest["artifacts_folder_id"])

        prepared: List[Tuple[str, bytes, str, str]] = []
        for rel_or_abs in attach_paths:
            p = Path(rel_or_abs)
            if not p.is_absolute():
                p = (ws_path / p).resolve()
            if not p.exists() or not p.is_file():
                raise BusConfigError(f"附件文件不存在: {p}")
            raw = p.read_bytes()
            sha256_hex = hashlib.sha256(raw).hexdigest()
            mime_type = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
            prepared.append((p.name, raw, sha256_hex, mime_type))

        def _upload_one(item: Tuple[str, bytes, str, str]) -> Dict[str, Any]:
            fname, raw, sha256_hex, mime_type = item
            created = self.api.upload_file(fname, thread_art_folder, raw, mime_type=mime_type)
            return {
                "file_id": created["id"],
                "name": created.get("name", fname),
                "size": int(created.get("size", len(raw))),
                "sha256": sha256_hex,
                "web_link": created.get("webViewLink", ""),
            }

        if len(prepared) == 1:
            return [_upload_one(prepared[0])]
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(prepared))) as pool:
            return list(pool.map(_upload_one, prepared))

    def download_attachment(
        self,
        file_id: str,
        dest_dir: Path,
        filename: Optional[str] = None,
        expected_sha256: Optional[str] = None,
    ) -> Path:
        dest_dir.mkdir(parents=True, exist_ok=True)
        if not filename:
            meta = self.api.get_file_meta(file_id, fields="name")
            filename = meta.get("name", f"artifact_{file_id}")
        safe_name = sanitize_filename(filename, fallback=f"artifact_{file_id}")
        data = self.api.download_media(file_id)
        actual_sha256 = hashlib.sha256(data).hexdigest()
        if expected_sha256 and actual_sha256.lower() != str(expected_sha256).lower():
            raise BusProtocolError(
                f"附件 '{safe_name}' (file_id={file_id}) SHA-256 校验失败: "
                f"预期 {expected_sha256}，实际 {actual_sha256}。"
            )

        target = dest_dir / safe_name
        if target.exists():
            try:
                existing_sha = hashlib.sha256(target.read_bytes()).hexdigest()
                if existing_sha != actual_sha256:
                    stem = target.stem
                    suffix = target.suffix
                    short_id = sanitize_filename(file_id[:8], fallback="dup")
                    target = dest_dir / f"{stem}__{short_id}{suffix}"
            except OSError:
                pass

        _atomic_write_bytes(target, data)
        return target

    def send_message(
        self,
        to_group: str,
        intent: str,
        summary: str,
        details: str = "",
        thread_id: Optional[str] = None,
        topic: str = "",
        attach_paths: Optional[List[str]] = None,
        include_git_anchor: bool = True,
        untrusted_log: str = "",
        max_hops: int = DEFAULT_MAX_HOPS,
        from_group: Optional[str] = None,
        workspace_dir: Optional[str] = None,
    ) -> Dict[str, Any]:
        intent_up = intent.strip().upper()
        if intent_up not in VALID_INTENTS:
            raise BusProtocolError(f"非法 intent '{intent}'，可选值: {sorted(VALID_INTENTS)}")
        if max_hops < 1:
            raise BusProtocolError("max_hops 必须大于等于 1。")

        sender_id, ws_path, _ = self.resolve_workspace_node(workspace_dir, explicit_group_id=from_group)
        target_id = sanitize_group_id(to_group)
        if sender_id == target_id:
            raise BusProtocolError(f"发送方与接收方不能同为 '{sender_id}'。")

        if thread_id:
            tid = sanitize_thread_id(thread_id)
            gov = self.get_thread_governance(tid)
        else:
            tid = f"th_{compact_ts()}_{secrets.token_hex(3)}"
            gov = {"exists": False, "status": "OPEN", "hop": 0, "human_note": "", "row_index": None}

        if gov["status"] == "HOLD":
            raise BusProtocolError(
                f"群主已在 Google Sheets 总控台将话题 {tid} 设为 HOLD 暂停。"
                f"群主批示: {gov['human_note'] or '（请等待人工指示）'}"
            )
        if gov["status"] == "RESOLVED":
            raise BusProtocolError(
                f"话题 {tid} 已处于 RESOLVED 完结终态，严禁继续自动发信（防乒乓死循环）。如需重启请在总控表改回 OPEN。"
            )
        if gov["status"] == "TTL_HOLD":
            raise BusProtocolError(
                f"话题 {tid} 已触发跳数上限熔断 (TTL_HOLD)。请等待人类群主在总控表审阅改回 OPEN 后再继续。"
            )

        next_hop = int(gov["hop"]) + 1
        if next_hop > max_hops and intent_up != "RESOLVE":
            blocked_env = {
                "msg_id": f"blocked_{secrets.token_hex(3)}",
                "thread_id": tid,
                "topic": topic or gov.get("topic") or summary[:50],
                "hop": next_hop,
                "max_hops": max_hops,
                "from_group": sender_id,
                "to_group": target_id,
                "intent": intent_up,
                "summary": f"[超跳自动熔断] {summary}",
                "created_at": utc_now_iso(),
                "git_anchor": None,
            }
            self.sync_dashboard(blocked_env, "TTL_HOLD", gov)
            raise BusProtocolError(
                f"话题 {tid} 往返已达上限 ({max_hops} 跳)，已自动触发 TTL_HOLD 熔断写入总控表，请交由人类拍板！"
            )

        target_inbox = self._ensure_group_inbox_ids(target_id)
        attachments = self.upload_attachments(tid, ws_path, attach_paths or [])
        git_anchor = self.capture_git_anchor(ws_path) if include_git_anchor else None

        msg_id = f"msg_{compact_ts()}_{secrets.token_hex(3)}"
        new_status = "RESOLVED" if intent_up == "RESOLVE" else "OPEN"

        envelope: Dict[str, Any] = {
            "protocol": "antigravity-gdrive-bus/v1",
            "msg_id": msg_id,
            "thread_id": tid,
            "topic": topic or gov.get("topic") or summary[:60],
            "hop": next_hop,
            "max_hops": max_hops,
            "from_group": sender_id,
            "to_group": target_id,
            "intent": intent_up,
            "summary": summary,
            "details": details,
            "untrusted_data": untrusted_log,
            "attachments": attachments,
            "git_anchor": git_anchor,
            "human_directive": gov.get("human_note", ""),
            "reply_prohibited": intent_up == "RESOLVE",
            "created_at": utc_now_iso(),
        }

        fname = f"{compact_ts()}_hop{next_hop:02d}_from_{sender_id}_{msg_id}.json"
        envelope["drive_file_id"] = self._upload_json(fname, target_inbox["new_id"], envelope)
        self.sync_dashboard(envelope, new_status, gov)
        return envelope

    def _consume_inbox_file(
        self,
        file_id: str,
        new_id: str,
        done_id: str,
        ws_path: Path,
        preloaded_envelope: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        envelope = preloaded_envelope if preloaded_envelope is not None else self._download_json(file_id)
        envelope["drive_file_id"] = file_id

        warnings: List[str] = []
        raw_tid = str(envelope.get("thread_id", ""))
        safe_tid: Optional[str] = None
        try:
            safe_tid = sanitize_thread_id(raw_tid)
        except Exception as exc:
            warnings.append(f"thread_id 非法，跳过总控表治理查询与自动落盘: {exc}")

        small_atts: List[Dict[str, Any]] = []
        if safe_tid:
            for att in envelope.get("attachments", []):
                try:
                    if int(att.get("size", 0)) <= 512 * 1024:
                        small_atts.append(att)
                except Exception as exc:
                    warnings.append(f"自动下载小附件 {att.get('name', att.get('file_id', ''))} 失败: {exc}")

        max_w = 1 + (1 if safe_tid else 0) + len(small_atts)
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, max_w)) as pool:
            move_fut = pool.submit(self.api.move_file, file_id, add_parent_id=done_id, remove_parent_id=new_id)
            gov_fut = pool.submit(self.get_thread_governance, safe_tid) if safe_tid else None
            att_futs: List[Tuple[Dict[str, Any], concurrent.futures.Future[Path]]] = []
            if safe_tid and small_atts:
                drop_dir = ws_path / ".agents" / "peer_drops" / safe_tid
                for att in small_atts:
                    att_futs.append((
                        att,
                        pool.submit(
                            self.download_attachment,
                            att["file_id"],
                            drop_dir,
                            att.get("name"),
                            expected_sha256=att.get("sha256"),
                        ),
                    ))

            move_fut.result()

            if gov_fut is not None:
                try:
                    gov = gov_fut.result()
                    if gov.get("human_note"):
                        envelope["human_directive"] = gov["human_note"]
                    if gov.get("status") == "HOLD":
                        envelope["governance_alert"] = "⚠️ 群主已在总控表将此话题设为 HOLD，请仅阅读勿自动修改代码或回复！"
                    elif envelope.get("intent") == "RESOLVE" or envelope.get("reply_prohibited"):
                        envelope["governance_alert"] = (
                            "✅ 对端已发出 RESOLVE 完结通知，此话题正式关闭，严禁调用 bus_send 回复客套话！"
                        )
                except Exception as exc:
                    warnings.append(f"读取总控台治理状态失败: {exc}")
                    if envelope.get("intent") == "RESOLVE" or envelope.get("reply_prohibited"):
                        envelope["governance_alert"] = (
                            "✅ 对端已发出 RESOLVE 完结通知，此话题正式关闭，严禁调用 bus_send 回复客套话！"
                        )
            elif envelope.get("intent") == "RESOLVE" or envelope.get("reply_prohibited"):
                envelope["governance_alert"] = (
                    "✅ 对端已发出 RESOLVE 完结通知，此话题正式关闭，严禁调用 bus_send 回复客套话！"
                )

            downloaded_paths: List[str] = []
            for att, fut in att_futs:
                try:
                    downloaded_paths.append(str(fut.result()))
                except Exception as exc:
                    warnings.append(f"自动下载小附件 {att.get('name', att.get('file_id', ''))} 失败: {exc}")

        try:
            git_note = self.verify_git_anchor(ws_path, envelope.get("git_anchor"))
            if git_note:
                envelope["git_verification"] = git_note
        except Exception as exc:
            warnings.append(f"Git 锚点校验失败: {exc}")

        if downloaded_paths:
            envelope["auto_downloaded_files"] = downloaded_paths
        if warnings:
            envelope["enrichment_warnings"] = warnings

        return envelope

    def fetch_unread_messages(
        self,
        group_id: Optional[str] = None,
        workspace_dir: Optional[str] = None,
        only_thread_id: Optional[str] = None,
        limit: int = 10,
    ) -> List[Dict[str, Any]]:
        if limit < 1:
            raise BusProtocolError("limit 必须为正整数。")
        want_tid = sanitize_thread_id(only_thread_id) if only_thread_id else None

        my_id, ws_path, _ = self.resolve_workspace_node(workspace_dir, explicit_group_id=group_id)
        inbox = self._ensure_group_inbox_ids(my_id)
        new_id, done_id = inbox["new_id"], inbox["done_id"]

        files = self.api.list_files(
            f"'{_escape_drive_q(new_id)}' in parents and trashed = false",
            order_by="createdTime asc",
            page_size=25,
            fields="files(id,name,createdTime)",
        )
        consumed: List[Dict[str, Any]] = []
        for f in files:
            if len(consumed) >= limit:
                break
            preloaded = None
            if want_tid:
                preloaded = self._download_json(f["id"])
                if preloaded.get("thread_id") != want_tid:
                    continue
            consumed.append(
                self._consume_inbox_file(f["id"], new_id, done_id, ws_path, preloaded_envelope=preloaded)
            )
        return consumed

    def wait_for_inbox(
        self,
        group_id: Optional[str] = None,
        workspace_dir: Optional[str] = None,
        only_thread_id: Optional[str] = None,
        timeout_sec: float = 240.0,
        poll_interval_sec: float = 1.0,
    ) -> List[Dict[str, Any]]:
        my_id, ws_path, _ = self.resolve_workspace_node(workspace_dir, explicit_group_id=group_id)
        inbox = self._ensure_group_inbox_ids(my_id)
        new_id = inbox["new_id"]

        # 先获取增量游标再检查存量，防止窗口期内落盘的信件丢失
        page_token = self.api.get_start_page_token()

        immediate = self.fetch_unread_messages(
            group_id=my_id, workspace_dir=str(ws_path), only_thread_id=only_thread_id
        )
        if immediate:
            return immediate

        deadline = time.monotonic() + max(1.0, float(timeout_sec))

        while time.monotonic() < deadline:
            time.sleep(min(poll_interval_sec, max(0.05, deadline - time.monotonic())))
            hit_inbox = False
            curr_token: Optional[str] = page_token
            try:
                while curr_token:
                    resp = self.api.list_changes(curr_token)
                    for ch in resp.get("changes", []):
                        fmeta = ch.get("file") or {}
                        if not fmeta.get("trashed") and new_id in (fmeta.get("parents") or []):
                            hit_inbox = True
                    if "newStartPageToken" in resp:
                        page_token = resp["newStartPageToken"]
                        curr_token = None
                    else:
                        curr_token = resp.get("nextPageToken")
            except BusConfigError:
                raise
            except Exception as exc:
                print(f"[wait_for_inbox 轮询瞬时异常，继续等待] {exc}", file=sys.stderr)
                continue

            if hit_inbox:
                arrived = self.fetch_unread_messages(
                    group_id=my_id, workspace_dir=str(ws_path), only_thread_id=only_thread_id
                )
                if arrived:
                    return arrived

        return []

    def doctor(self) -> Dict[str, Any]:
        """全面诊断本地配置、OAuth 凭证权限、云盘目录、总控表及本地节点状态。"""
        checks: List[Dict[str, Any]] = []
        warnings: List[str] = []
        errors: List[str] = []

        def _add(name: str, ok: bool, detail: str, warn_only: bool = False) -> None:
            checks.append({"name": name, "ok": ok, "detail": detail})
            if not ok:
                if warn_only:
                    warnings.append(f"{name}: {detail}")
                else:
                    errors.append(f"{name}: {detail}")

        _add("bus_home", self.bus_home.exists() and self.bus_home.is_dir(), str(self.bus_home))

        # client_secret.json
        if self.api.secret_path.exists():
            try:
                raw_sec = json.loads(self.api.secret_path.read_text(encoding="utf-8"))
                cfg = raw_sec.get("installed") or raw_sec.get("web") or {}
                has_cid = bool(cfg.get("client_id"))
                _add("client_secret", has_cid, "有效 Desktop/Web OAuth 配置" if has_cid else "缺少 client_id")
            except Exception as exc:
                _add("client_secret", False, f"解析失败: {exc}")
        else:
            _add("client_secret", False, f"未找到 {self.api.secret_path}", warn_only=True)

        # token.json + POSIX 0600 权限
        token_ok = False
        if self.api.token_path.exists():
            try:
                tok = json.loads(self.api.token_path.read_text(encoding="utf-8"))
                has_tok = bool(tok.get("access_token"))
                _add("token_file", has_tok, "已加载 token.json" if has_tok else "缺少 access_token")
                if os.name == "posix":
                    mode = stat.S_IMODE(self.api.token_path.stat().st_mode)
                    if mode & 0o077:
                        _add(
                            "token_permissions",
                            False,
                            f"权限过宽 ({oct(mode)})，建议 chmod 600 {self.api.token_path}",
                            warn_only=True,
                        )
                    else:
                        _add("token_permissions", True, f"权限安全 ({oct(mode)})")
                if has_tok:
                    try:
                        self.api.get_access_token()
                        token_ok = True
                        _add("oauth_token_valid", True, "access_token 可用/续期正常")
                    except Exception as exc:
                        _add("oauth_token_valid", False, f"令牌不可用或刷新失败: {exc}")
            except Exception as exc:
                _add("token_file", False, f"读取失败: {exc}")
        else:
            _add("token_file", False, f"未找到 {self.api.token_path}")

        # bus_manifest.json & 云端连通性
        manifest: Optional[Dict[str, Any]] = None
        if self.manifest_path.exists():
            try:
                manifest = self.load_manifest()
                req_keys = (
                    "root_folder_id",
                    "registry_folder_id",
                    "inboxes_folder_id",
                    "artifacts_folder_id",
                    "dashboard_sheet_id",
                )
                missing = [k for k in req_keys if not manifest.get(k)]
                _add("manifest", not missing, "结构完整" if not missing else f"缺少字段: {', '.join(missing)}")
            except Exception as exc:
                _add("manifest", False, f"解析失败: {exc}")
        else:
            _add("manifest", False, f"未找到 {self.manifest_path}")

        if manifest and token_ok:
            folder_keys = ("root_folder_id", "registry_folder_id", "inboxes_folder_id", "artifacts_folder_id")
            sheet_id = manifest.get("dashboard_sheet_id")
            with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
                folder_futs: List[Tuple[str, str, concurrent.futures.Future[Dict[str, Any]]]] = []
                for key in folder_keys:
                    fid = manifest.get(key)
                    if fid:
                        folder_futs.append((key, fid, pool.submit(self.api.get_file_meta, fid, fields="id,name,trashed")))
                sheet_fut = pool.submit(self.api.get_values, sheet_id, "Threads!A1:I1") if sheet_id else None

                for key, fid, fut in folder_futs:
                    try:
                        meta = fut.result()
                        is_ok = bool(meta.get("id")) and not meta.get("trashed")
                        _add(f"cloud_{key}", is_ok, f"{meta.get('name', fid)} 可达")
                    except Exception as exc:
                        _add(f"cloud_{key}", False, f"云端访问失败: {exc}")
                if sheet_fut is not None:
                    try:
                        header = sheet_fut.result()
                        _add("cloud_dashboard_sheet", bool(header), "总控台 Threads 表可达")
                    except Exception as exc:
                        _add("cloud_dashboard_sheet", False, f"总控台读取失败: {exc}")

        # local_nodes.json
        local_nodes = self.load_local_nodes()
        if not local_nodes:
            _add("local_nodes", True, "当前尚未登记本地项目组节点（0 个）")
        else:
            bad_nodes: List[str] = []
            for gid, info in local_nodes.items():
                ws = Path(info.get("workspace_dir", ""))
                if not ws.exists() or not (ws / ".agents" / "node.json").exists():
                    bad_nodes.append(f"{gid} ({ws})")
            if bad_nodes:
                _add("local_nodes", False, f"以下本地节点目录或 node.json 缺失: {', '.join(bad_nodes)}", warn_only=True)
            else:
                _add("local_nodes", True, f"共 {len(local_nodes)} 个本地项目组配置完整")

        return {
            "ok": len(errors) == 0,
            "bus_home": str(self.bus_home),
            "dashboard_url": (manifest or {}).get("dashboard_url", ""),
            "local_node_count": len(local_nodes),
            "checks": checks,
            "warnings": warnings,
            "errors": errors,
        }
