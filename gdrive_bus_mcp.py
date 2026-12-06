#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Antigravity 跨设备项目组通信 MCP Server (原生零依赖 JSON-RPC 2.0 over stdio)
- 严格遵循 MCP stdio 规范：按行分隔 UTF-8 JSON-RPC，绝不向 stdout 写入非协议杂音，Windows 强制 UTF-8 防乱码
- 暴露 8 个工具：
  bus_init_node, bus_list_groups, bus_send, bus_standby,
  bus_check_inbox, bus_pull_artifact, bus_list_threads, bus_thread_history
"""

from __future__ import annotations

import json
import sys
import traceback
from pathlib import Path
from typing import Any, Dict, List, Optional

from bus_core import DEFAULT_MAX_HOPS, CloudAgentBus, sanitize_thread_id

if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

TOOLS_SCHEMA: List[Dict[str, Any]] = [
    {
        "name": "bus_init_node",
        "description": (
            "在当前项目工作区初始化或更新跨设备项目组名片 (.agents/node.json)，"
            "并在 Google Drive 创建专属 new/done 收件箱。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "group_id": {
                    "type": "string",
                    "description": "项目组唯一标识，如 mac-ui 或 win-cuda（仅限字母数字与连字符）",
                },
                "summary": {"type": "string", "description": "该项目组的模块职责边界简介"},
                "role": {"type": "string", "enum": ["coordinator", "worker", "peer"], "default": "peer"},
                "workspace_dir": {"type": "string", "description": "可选：显式指定项目工作区路径，默认自动取当前目录"},
                "auto_wake_readonly": {
                    "type": "boolean",
                    "default": True,
                    "description": "是否允许后台守护器对 ASK_READONLY 请求自动唤醒 CLI 只读答复",
                },
            },
            "required": ["group_id", "summary"],
        },
    },
    {
        "name": "bus_list_groups",
        "description": (
            "查看 Mac 与 Windows 上所有已登记项目组的名录、职责边界、所在机器、"
            "Git 分支、未读工单数及总控表链接。"
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "bus_send",
        "description": (
            "向另一台设备（或另一工作区）的目标项目组发送结构化工单或回复。"
            "支持随信流式上传本地报错日志/草稿文件到云盘、自动附带 Git commit_sha 锚点、"
            "以及开启 wait_reply=true 进入零 Token 云端增量阻塞等待对端实时回包。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "to_group": {"type": "string", "description": "目标项目组 ID，如 win-cuda"},
                "intent": {
                    "type": "string",
                    "enum": ["ASK_READONLY", "PROPOSE", "TASK", "ARTIFACT_READY", "BLOCKER", "RESOLVE"],
                    "description": "必填意图枚举；若问题已彻底解决请传 RESOLVE 关闭话题，防乒乓死循环",
                },
                "summary": {"type": "string", "description": "高信噪比一句话核心摘要"},
                "details": {"type": "string", "description": "具体上下文、接口字段约定或期望动作"},
                "thread_id": {
                    "type": "string",
                    "description": "延续已有对话时传入原 thread_id；新发起话题留空自动生成",
                },
                "topic": {"type": "string", "description": "新话题简短标题（显示在手机 Google Sheets 总控台）"},
                "attach_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选：随信附带的本地文件路径列表（小于 512KB 对端收信自动落盘）",
                },
                "untrusted_log": {
                    "type": "string",
                    "description": "可选：原始报错栈或外部网页抓取文本放入此隔离字段，勿混入指令",
                },
                "wait_reply": {
                    "type": "boolean",
                    "default": False,
                    "description": "对端正处于联调待命时设为 true，可直接零 Token 阻塞等回信",
                },
                "wait_timeout_sec": {
                    "type": "integer",
                    "default": 180,
                    "minimum": 1,
                    "description": "wait_reply 超时秒数",
                },
                "max_hops": {
                    "type": "integer",
                    "default": DEFAULT_MAX_HOPS,
                    "minimum": 1,
                    "description": "单话题最大允许跳数，超限自动熔断",
                },
                "from_group": {"type": "string", "description": "可选：显式指定发送组 ID"},
                "workspace_dir": {"type": "string", "description": "可选：显式指定本地项目目录"},
            },
            "required": ["to_group", "intent", "summary"],
        },
    },
    {
        "name": "bus_standby",
        "description": (
            "进入跨设备实时联调待命态（底层每 1 秒轮询 Google Drive changes.list 增量游标，0 大模型 Token 挂起）。"
            "新工单到达后 1~2 秒内自动返回消息、Git SHA 校验结果与已下载附件路径。"
            "注意：收到 reply_prohibited=true (RESOLVE) 时严禁再次调用 bus_send 回复！"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "timeout_sec": {"type": "integer", "default": 240, "minimum": 1, "description": "单次挂起监听最长秒数"},
                "only_thread_id": {"type": "string", "description": "可选：仅监听指定 thread_id"},
                "group_id": {"type": "string", "description": "可选：显式指定当前项目组 ID"},
                "workspace_dir": {"type": "string", "description": "可选：显式指定本地项目目录"},
            },
        },
    },
    {
        "name": "bus_check_inbox",
        "description": "非阻塞快速查收当前项目组所有未读跨端工单，并将其从云端 new/ 原子归档至 done/。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "group_id": {"type": "string"},
                "workspace_dir": {"type": "string"},
                "limit": {"type": "integer", "default": 10, "minimum": 1},
            },
        },
    },
    {
        "name": "bus_pull_artifact",
        "description": "按需下载大于 512KB 的随信云盘大附件到当前工作区 .agents/peer_drops/<thread_id>/。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "file_id": {"type": "string", "description": "信封 attachments 列表中的云盘 file_id"},
                "thread_id": {"type": "string", "description": "所属话题 thread_id"},
                "filename": {"type": "string", "description": "可选保存文件名"},
                "expected_sha256": {"type": "string", "description": "可选：期望的 SHA-256 校验值"},
                "group_id": {"type": "string", "description": "可选：显式指定当前项目组 ID 以解析工作区目录"},
                "workspace_dir": {"type": "string"},
            },
            "required": ["file_id", "thread_id"],
        },
    },
    {
        "name": "bus_list_threads",
        "description": "查询 Google Sheets 总控台上的跨端话题列表，支持按状态或参与项目组过滤。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": ["OPEN", "HOLD", "RESOLVED", "TTL_HOLD"],
                    "description": "可选：按状态过滤",
                },
                "group_id": {"type": "string", "description": "可选：按发起组或接收组过滤"},
                "limit": {"type": "integer", "default": 50, "minimum": 1, "description": "最多返回话题数量"},
            },
        },
    },
    {
        "name": "bus_thread_history",
        "description": "查看指定话题在总控台中的治理状态、群主批示以及 Messages 消息流转历史。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "thread_id": {"type": "string", "description": "要查询的话题 thread_id"},
                "limit": {"type": "integer", "default": 50, "minimum": 1, "description": "最多返回最近消息条数"},
            },
            "required": ["thread_id"],
        },
    },
]


def _require_nonempty_str(args: Dict[str, Any], key: str) -> str:
    val = args.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"参数 '{key}' 必须为非空字符串。")
    return val.strip()


def _positive_int(args: Dict[str, Any], key: str, default: int) -> int:
    raw = args.get(key, default)
    if isinstance(raw, bool):
        raise ValueError(f"参数 '{key}' 必须为正整数。")
    try:
        val = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"参数 '{key}' 必须为正整数。") from exc
    if val < 1:
        raise ValueError(f"参数 '{key}' 必须大于等于 1。")
    return val


def _positive_float(args: Dict[str, Any], key: str, default: float) -> float:
    raw = args.get(key, default)
    if isinstance(raw, bool):
        raise ValueError(f"参数 '{key}' 必须为正数。")
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"参数 '{key}' 必须为正数。") from exc
    if val < 1.0:
        raise ValueError(f"参数 '{key}' 必须大于等于 1。")
    return val


def _dispatch_tool(bus: CloudAgentBus, name: str, args: Dict[str, Any]) -> Any:
    if name == "bus_init_node":
        group_id = _require_nonempty_str(args, "group_id")
        summary = _require_nonempty_str(args, "summary")
        card = bus.register_group(
            group_id=group_id,
            summary=summary,
            role=str(args.get("role", "peer")),
            workspace_dir=args.get("workspace_dir") or None,
            auto_wake_readonly=bool(args.get("auto_wake_readonly", True)),
        )
        return {"status": "registered", "node": card}

    if name == "bus_list_groups":
        manifest = bus.load_manifest()
        return {"dashboard_url": manifest.get("dashboard_url", ""), "groups": bus.list_groups()}

    if name == "bus_send":
        to_group = _require_nonempty_str(args, "to_group")
        intent = _require_nonempty_str(args, "intent")
        summary = _require_nonempty_str(args, "summary")
        max_hops = _positive_int(args, "max_hops", DEFAULT_MAX_HOPS)
        wait_timeout = _positive_float(args, "wait_timeout_sec", 180.0)
        attach_paths = args.get("attach_paths") or []
        if not isinstance(attach_paths, list):
            raise ValueError("参数 'attach_paths' 必须为字符串数组。")

        sent = bus.send_message(
            to_group=to_group,
            intent=intent,
            summary=summary,
            details=str(args.get("details", "")),
            thread_id=args.get("thread_id") or None,
            topic=str(args.get("topic", "")),
            attach_paths=[str(p) for p in attach_paths],
            untrusted_log=str(args.get("untrusted_log", "")),
            max_hops=max_hops,
            from_group=args.get("from_group") or None,
            workspace_dir=args.get("workspace_dir") or None,
        )
        out: Dict[str, Any] = {"status": "sent", "sent_envelope": sent}
        if args.get("wait_reply") and sent["intent"] != "RESOLVE":
            replies = bus.wait_for_inbox(
                group_id=sent["from_group"],
                workspace_dir=args.get("workspace_dir") or None,
                only_thread_id=sent["thread_id"],
                timeout_sec=wait_timeout,
            )
            out["wait_status"] = "reply_received" if replies else "timeout_async_queued"
            out["replies"] = replies
        return out

    if name == "bus_standby":
        timeout_sec = _positive_float(args, "timeout_sec", 240.0)
        msgs = bus.wait_for_inbox(
            group_id=args.get("group_id") or None,
            workspace_dir=args.get("workspace_dir") or None,
            only_thread_id=args.get("only_thread_id") or None,
            timeout_sec=timeout_sec,
        )
        return {"status": "messages_arrived" if msgs else "standby_timeout", "count": len(msgs), "messages": msgs}

    if name == "bus_check_inbox":
        limit = _positive_int(args, "limit", 10)
        msgs = bus.fetch_unread_messages(
            group_id=args.get("group_id") or None,
            workspace_dir=args.get("workspace_dir") or None,
            limit=limit,
        )
        return {"count": len(msgs), "messages": msgs}

    if name == "bus_pull_artifact":
        file_id = _require_nonempty_str(args, "file_id")
        safe_tid = sanitize_thread_id(_require_nonempty_str(args, "thread_id"))
        explicit_ws = args.get("workspace_dir") or None
        explicit_gid = args.get("group_id") or None
        if explicit_gid:
            _, ws, _ = bus.resolve_workspace_node(workspace_dir=explicit_ws, explicit_group_id=explicit_gid)
        elif explicit_ws:
            ws = Path(explicit_ws).expanduser().resolve()
        else:
            try:
                _, ws, _ = bus.resolve_workspace_node()
            except Exception:
                ws = Path.cwd().resolve()

        saved = bus.download_attachment(
            file_id=file_id,
            dest_dir=ws / ".agents" / "peer_drops" / safe_tid,
            filename=args.get("filename") or None,
            expected_sha256=args.get("expected_sha256") or None,
        )
        return {"status": "downloaded", "local_path": str(saved)}

    if name == "bus_list_threads":
        limit = _positive_int(args, "limit", 50)
        threads = bus.list_threads(
            status_filter=args.get("status") or None,
            group_id=args.get("group_id") or None,
            limit=limit,
        )
        return {"count": len(threads), "threads": threads}

    if name == "bus_thread_history":
        thread_id = _require_nonempty_str(args, "thread_id")
        limit = _positive_int(args, "limit", 50)
        return bus.get_thread_history(thread_id=thread_id, limit=limit)

    raise ValueError(f"未知工具名称: {name}")


def handle_rpc_request(bus: CloudAgentBus, req: Any) -> Optional[Dict[str, Any]]:
    """处理单条 JSON-RPC 2.0 请求；notification 返回 None。"""
    if not isinstance(req, dict):
        return {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "Invalid Request"},
        }

    # Notification 无需返回 response
    if "id" not in req:
        return None

    msg_id = req.get("id")
    method = req.get("method", "")
    if not isinstance(method, str) or not method:
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32600, "message": "Invalid Request"},
        }

    params = req.get("params")
    if params is None:
        params = {}
    elif not isinstance(params, dict):
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32602, "message": "Invalid params: params must be an object"},
        }

    if method == "initialize":
        client_ver = params.get("protocolVersion", "2025-11-25")
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": client_ver,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "antigravity-gdrive-bus", "version": "1.1.0"},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS_SCHEMA}}
    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"resources": []}}
    if method == "prompts/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"prompts": []}}
    if method == "tools/call":
        tname = params.get("name", "")
        targs = params.get("arguments")
        if targs is None:
            targs = {}
        if not isinstance(tname, str) or not isinstance(targs, dict):
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32602, "message": "Invalid params: expected string name and object arguments"},
            }
        try:
            res_obj = _dispatch_tool(bus, tname, targs)
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(res_obj, ensure_ascii=False, indent=2)}],
                    "isError": False,
                },
            }
        except Exception as exc:
            print(traceback.format_exc(), file=sys.stderr)
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": f"[跨端总线执行拦截] {exc}"}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def _write_rpc(msg: Dict[str, Any]) -> None:
    line = json.dumps(msg, ensure_ascii=False, separators=(",", ":"))
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def main() -> int:
    bus = CloudAgentBus()
    try:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except Exception as exc:
                print(f"[MCP JSON 解析错误] {exc}", file=sys.stderr)
                _write_rpc({
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                })
                continue

            resp = handle_rpc_request(bus, req)
            if resp is not None:
                _write_rpc(resp)
        return 0
    finally:
        bus.close()


if __name__ == "__main__":
    raise SystemExit(main())
