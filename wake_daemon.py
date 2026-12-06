#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
本机多项目组后台离线唤醒守护器（可选运行于常驻开机的 Windows / Mac / Linux）：
- 先获取 Drive startPageToken 再做首次全量收件箱扫描，保证离线期堆积工单与增量流衔接零遗漏；
- 对开启了 auto_wake_readonly 且意图为 ASK_READONLY、且未被群主 HOLD/TTL_HOLD 的只读询问，
  在线程池中按 group_id 加锁拉起无头 CLI 答复，不阻塞其他项目组通知；
- 对涉及改代码的 TASK / PROPOSE 或已被 HOLD 的话题仅弹系统通知并保留在云端 new/ 信箱。
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import json
import platform
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Dict, Optional, Set

from bus_core import CloudAgentBus, _escape_drive_q, sanitize_thread_id


def send_os_notification(title: str, body: str, disable_os_popup: bool = False) -> None:
    if not disable_os_popup:
        system = platform.system()
        if system == "Darwin":
            try:
                subprocess.run(
                    [
                        "osascript",
                        "-e",
                        "on run argv",
                        "-e",
                        "display notification (item 1 of argv) with title (item 2 of argv)",
                        "-e",
                        "end run",
                        "--",
                        body,
                        title,
                    ],
                    timeout=4,
                    check=False,
                )
            except Exception:
                pass
        elif system == "Windows":
            try:
                t_b64 = base64.b64encode(title.encode("utf-8")).decode("ascii")
                b_b64 = base64.b64encode(body.encode("utf-8")).decode("ascii")
                ps_script = (
                    "Add-Type -AssemblyName System.Windows.Forms; "
                    "$n = New-Object System.Windows.Forms.NotifyIcon; "
                    "$n.Icon = [System.Drawing.SystemIcons]::Information; "
                    "$n.Visible = $true; "
                    f"$t = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{t_b64}')); "
                    f"$b = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{b_b64}')); "
                    "$n.ShowBalloonTip(5000, $t, $b, [System.Windows.Forms.ToolTipIcon]::Info)"
                )
                encoded = base64.b64encode(ps_script.encode("utf-16le")).decode("ascii")
                subprocess.run(
                    ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                    timeout=5,
                    check=False,
                )
            except Exception:
                pass
        elif system == "Linux":
            if shutil.which("notify-send"):
                try:
                    subprocess.run(["notify-send", title, body], timeout=4, check=False)
                except Exception:
                    pass

    print(f"\n🔔 [{title}] {body}", flush=True)


def trigger_headless_readonly(cli_bin: str, workspace_dir: Path, group_id: str, thread_id: str) -> None:
    prompt = (
        f"你是项目组 {group_id}。请立即调用 bus_check_inbox 读取话题 {thread_id} 的跨端只读询问，"
        "仅允许阅读当前仓库代码或运行无副作用的只读检查（严禁修改任何源码文件），"
        "核实后调用 bus_send 如实回复请求方。"
    )
    print(f"🚀 按需唤醒 {group_id} ({workspace_dir}) 答复只读询问 {thread_id} ...", flush=True)
    try:
        subprocess.run([cli_bin, "-p", prompt], cwd=str(workspace_dir), encoding="utf-8", timeout=300, check=False)
    except FileNotFoundError:
        print(f"[唤醒失败] 未找到 CLI 可执行文件 '{cli_bin}'，请检查 PATH 或通过 --cli-bin 指定。", file=sys.stderr)
    except Exception as exc:
        print(f"[唤醒异常] {group_id} ({thread_id}): {exc}", file=sys.stderr)


class WakeDaemon:
    """跨端收件箱后台监控核心，便于单元测试与长期守护复用。"""

    def __init__(
        self,
        bus: CloudAgentBus,
        enable_cli_wake: bool = False,
        cli_bin: str = "antigravity",
        no_notify: bool = False,
        max_workers: int = 2,
    ) -> None:
        self.bus = bus
        self.enable_cli_wake = enable_cli_wake
        self.cli_bin = cli_bin
        self.no_notify = no_notify
        self.seen_by_group: Dict[str, Set[str]] = {}
        self._group_locks: Dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._executor = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers)
        self._page_token: Optional[str] = None
        self._initialized_scan = False

    def close(self, wait: bool = True) -> None:
        self._executor.shutdown(wait=wait)

    def _get_group_lock(self, group_id: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._group_locks.get(group_id)
            if lock is None:
                lock = threading.Lock()
                self._group_locks[group_id] = lock
            return lock

    def _run_wake_locked(self, workspace_dir: Path, group_id: str, thread_id: str) -> None:
        lock = self._get_group_lock(group_id)
        with lock:
            trigger_headless_readonly(self.cli_bin, workspace_dir, group_id, thread_id)

    def _process_group_inbox(self, gid: str, ws_dir: Path, new_id: str) -> int:
        files = self.bus.api.list_files(
            f"'{_escape_drive_q(new_id)}' in parents and trashed = false",
            order_by="createdTime asc",
            page_size=50,
            fields="files(id,name)",
        )
        live_ids = {f["id"] for f in files}
        prev_seen = self.seen_by_group.get(gid, set())
        # 按在线 new/ 列表修剪历史 seen_ids，防止长期运行内存膨胀
        seen = prev_seen & live_ids
        self.seen_by_group[gid] = seen

        handled = 0
        for f in files:
            fid = f["id"]
            if fid in seen:
                continue
            env = self.bus._download_json(fid)
            seen.add(fid)
            handled += 1

            intent = str(env.get("intent", "")).upper()
            sender = str(env.get("from_group", "unknown"))
            summary = str(env.get("summary", ""))
            raw_tid = str(env.get("thread_id", ""))

            allow_auto = False
            card_path = ws_dir / ".agents" / "node.json"
            if card_path.exists():
                try:
                    card_obj = json.loads(card_path.read_text(encoding="utf-8"))
                    allow_auto = bool(card_obj.get("auto_wake_readonly", False))
                except Exception:
                    allow_auto = False

            held_status = ""
            if raw_tid:
                try:
                    safe_tid = sanitize_thread_id(raw_tid)
                    gov = self.bus.get_thread_governance(safe_tid)
                    if gov.get("status") in ("HOLD", "TTL_HOLD"):
                        held_status = str(gov["status"])
                except Exception:
                    held_status = ""

            if self.enable_cli_wake and allow_auto and intent == "ASK_READONLY" and not held_status and raw_tid:
                self._executor.submit(self._run_wake_locked, ws_dir, gid, raw_tid)
            else:
                suffix = f" [已暂停:{held_status}]" if held_status else ""
                send_os_notification(
                    f"跨端工单 -> {gid}",
                    f"来自 {sender} [{intent}]{suffix}: {summary[:80]}",
                    disable_os_popup=self.no_notify,
                )
        return handled

    def step(self) -> int:
        """执行一轮检查（首次自动先取 startPageToken 再全量扫 new/，后续走增量 changes.list）。"""
        local_nodes = self.bus.load_local_nodes()
        new_id_to_gid: Dict[str, str] = {}
        gid_to_ws: Dict[str, Path] = {}
        for gid, meta in local_nodes.items():
            ids = self.bus._ensure_group_inbox_ids(gid)
            new_id_to_gid[ids["new_id"]] = gid
            gid_to_ws[gid] = Path(meta["workspace_dir"])

        if not self._initialized_scan:
            if self._page_token is None:
                self._page_token = self.bus.api.get_start_page_token()
            self._initialized_scan = True
            total = 0
            for gid, meta in local_nodes.items():
                ids = self.bus._ensure_group_inbox_ids(gid)
                total += self._process_group_inbox(gid, Path(meta["workspace_dir"]), ids["new_id"])
            return total

        curr = self._page_token
        touched_gids: Set[str] = set()
        while curr:
            resp = self.bus.api.list_changes(curr)
            for ch in resp.get("changes", []):
                fmeta = ch.get("file") or {}
                if fmeta.get("trashed"):
                    continue
                for pid in fmeta.get("parents") or []:
                    if pid in new_id_to_gid:
                        touched_gids.add(new_id_to_gid[pid])
            if "newStartPageToken" in resp:
                self._page_token = resp["newStartPageToken"]
                curr = None
            else:
                curr = resp.get("nextPageToken")

        total = 0
        for gid in touched_gids:
            ids = self.bus._ensure_group_inbox_ids(gid)
            total += self._process_group_inbox(gid, gid_to_ws[gid], ids["new_id"])
        return total


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="本机多项目组云端收件箱守护器")
    parser.add_argument("--interval", type=float, default=3.0, help="增量检查间隔秒数（默认 3 秒）")
    parser.add_argument("--enable-cli-wake", action="store_true", help="对 ASK_READONLY 自动拉起 CLI 只读答复")
    parser.add_argument("--cli-bin", default="antigravity", help="Antigravity CLI 命令名")
    parser.add_argument("--once", action="store_true", help="执行一次检查并等待已触发唤醒完成后退出")
    parser.add_argument("--no-notify", action="store_true", help="禁用系统桌面弹窗，仅打印终端日志")
    args = parser.parse_args(argv)

    bus = CloudAgentBus()
    daemon = WakeDaemon(
        bus=bus,
        enable_cli_wake=args.enable_cli_wake,
        cli_bin=args.cli_bin,
        no_notify=args.no_notify,
    )

    print(
        f"🛰️ 跨端云盘守护器已启动 | 轮询间隔: {args.interval}s | 自动只读唤醒: {args.enable_cli_wake}",
        flush=True,
    )

    try:
        while True:
            try:
                daemon.step()
            except KeyboardInterrupt:
                return 0
            except Exception as exc:
                print(f"[守护器异常重试] {exc}", file=sys.stderr)
            if args.once:
                return 0
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0
    finally:
        daemon.close(wait=True)


if __name__ == "__main__":
    raise SystemExit(main())
