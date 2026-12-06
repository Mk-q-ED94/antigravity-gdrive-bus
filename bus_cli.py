#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Antigravity 跨设备云盘总线独立 CLI (零第三方依赖)
支持子命令：doctor, groups, init-node, send, inbox, standby, threads, history, set-status, pull
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from bus_core import DEFAULT_MAX_HOPS, VALID_INTENTS, VALID_THREAD_STATUSES, CloudAgentBus, sanitize_thread_id


def _emit(data: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return

    if isinstance(data, dict):
        if "checks" in data and "ok" in data:
            icon = "✅" if data["ok"] else "❌"
            print(f"{icon} doctor ok={data['ok']} bus_home={data['bus_home']}")
            for chk in data["checks"]:
                mark = "PASS" if chk["ok"] else "FAIL"
                print(f"  [{mark}] {chk['name']}: {chk['detail']}")
            return
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(data, ensure_ascii=False, indent=2))


def main(argv: Optional[List[str]] = None) -> int:
    json_parent = argparse.ArgumentParser(add_help=False)
    json_parent.add_argument("--json", action="store_true", help="以 JSON 格式输出结果")

    parser = argparse.ArgumentParser(
        description="Antigravity 跨设备云盘总线命令行工具",
        parents=[json_parent],
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("doctor", help="检查本地凭证、权限与云端目录/总控台连通性", parents=[json_parent])
    sub.add_parser("groups", help="列出所有已登记项目组及未读计数", parents=[json_parent])

    p_init = sub.add_parser("init-node", help="在工作区登记或更新项目组名片", parents=[json_parent])
    p_init.add_argument("--group-id", required=True, help="项目组唯一标识")
    p_init.add_argument("--summary", required=True, help="模块职责边界简介")
    p_init.add_argument("--role", default="peer", choices=["coordinator", "worker", "peer"], help="节点角色")
    p_init.add_argument("--workspace", help="可选：工作区路径")
    p_init.add_argument("--no-auto-wake", action="store_true", help="关闭 ASK_READONLY 自动唤醒")

    p_send = sub.add_parser("send", help="发送跨端工单或回复", parents=[json_parent])
    p_send.add_argument("--to", required=True, help="目标项目组 ID")
    p_send.add_argument("--intent", required=True, choices=sorted(VALID_INTENTS), help="消息意图")
    p_send.add_argument("--summary", required=True, help="核心摘要")
    p_send.add_argument("--details", default="", help="详细上下文")
    p_send.add_argument("--thread-id", help="已有话题 ID")
    p_send.add_argument("--topic", default="", help="新话题标题")
    p_send.add_argument("--attach", action="append", default=[], help="随信附件路径，可多次指定")
    p_send.add_argument("--untrusted-log", default="", help="原始日志隔离字段")
    p_send.add_argument("--max-hops", type=int, default=DEFAULT_MAX_HOPS, help="最大允许跳数")
    p_send.add_argument("--from-group", help="显式指定发送组 ID")
    p_send.add_argument("--workspace", help="显式指定本地工作区")
    p_send.add_argument("--no-git", action="store_true", help="不附带 Git 锚点")
    p_send.add_argument("--wait-reply", action="store_true", help="发送后阻塞等待同话题回复")
    p_send.add_argument("--wait-timeout", type=float, default=180.0, help="等待回复超时秒数")

    p_inbox = sub.add_parser("inbox", help="非阻塞查收未读跨端工单", parents=[json_parent])
    p_inbox.add_argument("--group-id", help="显式指定当前项目组 ID")
    p_inbox.add_argument("--workspace", help="显式指定本地工作区")
    p_inbox.add_argument("--thread-id", help="仅收取指定话题")
    p_inbox.add_argument("--limit", type=int, default=10, help="最多收取条数")

    p_standby = sub.add_parser("standby", help="进入增量游标待命等待新工单", parents=[json_parent])
    p_standby.add_argument("--group-id", help="显式指定当前项目组 ID")
    p_standby.add_argument("--workspace", help="显式指定本地工作区")
    p_standby.add_argument("--thread-id", help="仅监听指定话题")
    p_standby.add_argument("--timeout", type=float, default=240.0, help="监听超时秒数")

    p_threads = sub.add_parser("threads", help="查看总控台话题列表", parents=[json_parent])
    p_threads.add_argument("--status", choices=sorted(VALID_THREAD_STATUSES), help="按状态过滤")
    p_threads.add_argument("--group-id", help="按参与项目组过滤")
    p_threads.add_argument("--limit", type=int, default=50, help="最多返回条数")

    p_history = sub.add_parser("history", help="查看指定话题历史消息与治理状态", parents=[json_parent])
    p_history.add_argument("--thread-id", required=True, help="话题 ID")
    p_history.add_argument("--limit", type=int, default=50, help="最多返回最近消息条数")

    p_status = sub.add_parser("set-status", help="更新总控台话题状态或群主批示", parents=[json_parent])
    p_status.add_argument("--thread-id", required=True, help="话题 ID")
    p_status.add_argument("--status", required=True, choices=sorted(VALID_THREAD_STATUSES), help="目标状态")
    p_status.add_argument("--note", help="可选：更新群主批示")

    p_pull = sub.add_parser(
        "pull",
        help="按需下载大附件到工作区 .agents/peer_drops/<thread_id>/",
        parents=[json_parent],
    )
    p_pull.add_argument("--file-id", required=True, help="云盘附件 file_id")
    p_pull.add_argument("--thread-id", required=True, help="所属话题 thread_id")
    p_pull.add_argument("--filename", help="可选保存文件名")
    p_pull.add_argument("--sha256", help="可选期望 SHA-256")
    p_pull.add_argument("--group-id", help="可选项目组 ID")
    p_pull.add_argument("--workspace", help="可选工作区路径")

    args = parser.parse_args(argv)
    as_json = bool(args.json)
    bus = CloudAgentBus()

    try:
        if args.command == "doctor":
            report = bus.doctor()
            _emit(report, as_json)
            return 0 if report["ok"] else 1

        if args.command == "groups":
            manifest = bus.load_manifest()
            _emit({"dashboard_url": manifest.get("dashboard_url", ""), "groups": bus.list_groups()}, as_json)
            return 0

        if args.command == "init-node":
            node = bus.register_group(
                group_id=args.group_id,
                summary=args.summary,
                role=args.role,
                workspace_dir=args.workspace or None,
                auto_wake_readonly=not args.no_auto_wake,
            )
            _emit({"status": "registered", "node": node}, as_json)
            return 0

        if args.command == "send":
            sent = bus.send_message(
                to_group=args.to,
                intent=args.intent,
                summary=args.summary,
                details=args.details,
                thread_id=args.thread_id or None,
                topic=args.topic,
                attach_paths=args.attach,
                include_git_anchor=not args.no_git,
                untrusted_log=args.untrusted_log,
                max_hops=args.max_hops,
                from_group=args.from_group or None,
                workspace_dir=args.workspace or None,
            )
            out: Dict[str, Any] = {"status": "sent", "sent_envelope": sent}
            if args.wait_reply and sent["intent"] != "RESOLVE":
                replies = bus.wait_for_inbox(
                    group_id=sent["from_group"],
                    workspace_dir=args.workspace or None,
                    only_thread_id=sent["thread_id"],
                    timeout_sec=args.wait_timeout,
                )
                out["wait_status"] = "reply_received" if replies else "timeout_async_queued"
                out["replies"] = replies
            _emit(out, as_json)
            return 0

        if args.command == "inbox":
            msgs = bus.fetch_unread_messages(
                group_id=args.group_id or None,
                workspace_dir=args.workspace or None,
                only_thread_id=args.thread_id or None,
                limit=args.limit,
            )
            _emit({"count": len(msgs), "messages": msgs}, as_json)
            return 0

        if args.command == "standby":
            msgs = bus.wait_for_inbox(
                group_id=args.group_id or None,
                workspace_dir=args.workspace or None,
                only_thread_id=args.thread_id or None,
                timeout_sec=args.timeout,
            )
            _emit(
                {
                    "status": "messages_arrived" if msgs else "standby_timeout",
                    "count": len(msgs),
                    "messages": msgs,
                },
                as_json,
            )
            return 0

        if args.command == "threads":
            threads = bus.list_threads(
                status_filter=args.status or None,
                group_id=args.group_id or None,
                limit=args.limit,
            )
            _emit({"count": len(threads), "threads": threads}, as_json)
            return 0

        if args.command == "history":
            hist = bus.get_thread_history(thread_id=args.thread_id, limit=args.limit)
            _emit(hist, as_json)
            return 0

        if args.command == "set-status":
            gov = bus.set_thread_status(
                thread_id=args.thread_id,
                status=args.status,
                human_note=args.note,
            )
            _emit({"status": "updated", "governance": gov}, as_json)
            return 0

        if args.command == "pull":
            safe_tid = sanitize_thread_id(args.thread_id)
            if args.group_id:
                _, ws, _ = bus.resolve_workspace_node(
                    workspace_dir=args.workspace or None,
                    explicit_group_id=args.group_id,
                )
            elif args.workspace:
                ws = Path(args.workspace).expanduser().resolve()
            else:
                try:
                    _, ws, _ = bus.resolve_workspace_node()
                except Exception:
                    ws = Path.cwd().resolve()
            saved = bus.download_attachment(
                file_id=args.file_id,
                dest_dir=ws / ".agents" / "peer_drops" / safe_tid,
                filename=args.filename or None,
                expected_sha256=args.sha256 or None,
            )
            _emit({"status": "downloaded", "local_path": str(saved)}, as_json)
            return 0
    except Exception as exc:
        if as_json:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        else:
            print(f"[错误] {exc}", file=sys.stderr)
        return 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
