#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
忙时无感捎带检查脚本（挂载于 ~/.gemini/config/hooks.json 的 PreInvocation 事件）：
- 内置 15 秒本地时间戳节流锁：平时连续触发时小于 1ms 直接退出，零卡顿；
- 兼容 Antigravity camelCase hook payload（hookEventName / cwd / workspacePaths / toolCall.name）；
- 刚执行过 bus_check_inbox / bus_standby 时直接跳过；
- 满 15 秒才发一次轻量 Drive 查询，若有未读跨端工单则按当前 hook 协议注入提醒。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from typing import Any, Dict, Optional

from bus_core import CloudAgentBus, _atomic_write_text, _escape_drive_q, get_bus_home

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

THROTTLE_SECONDS = 15.0
_SKIP_TOOLS = ("bus_check_inbox", "bus_standby")
_STEP_INJECTION_EVENTS = ("PreInvocation", "PostInvocation", "SessionStart")


def _read_hook_payload() -> Dict[str, Any]:
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return {}
        raw = sys.stdin.read(65536).strip()
        if not raw:
            return {}
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _should_skip_tool(tool_name: str) -> bool:
    low = tool_name.strip().lower()
    return any(low == t or low.endswith(f"__{t}") or low.endswith(f"/{t}") or t in low for t in _SKIP_TOOLS)


def _emit_hook_result(hook_event: str, message: Optional[str]) -> None:
    if hook_event in _STEP_INJECTION_EVENTS:
        if message:
            print(json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": message}}]}, ensure_ascii=False))
        else:
            print("{}")
        return
    if hook_event == "PostToolUse":
        print("{}")
        return
    if message:
        print(json.dumps({"additionalContext": message}, ensure_ascii=False))


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Antigravity 跨端总线 Hook 节流检查脚本")
    parser.add_argument("--workspace", help="可选：显式指定工作区目录")
    parser.add_argument("--throttle", type=float, default=THROTTLE_SECONDS, help="节流秒数（默认 15 秒）")
    args = parser.parse_args(argv)

    payload = _read_hook_payload()
    hook_event = str(payload.get("hookEventName") or "")

    tool_call = payload.get("toolCall")
    nested_tool_name = tool_call.get("name") if isinstance(tool_call, dict) else ""
    tool_name = str(payload.get("tool_name") or payload.get("toolName") or nested_tool_name or "")
    if tool_name and _should_skip_tool(tool_name):
        _emit_hook_result(hook_event, None)
        return 0

    ws_paths = payload.get("workspacePaths")
    first_ws = ws_paths[0] if isinstance(ws_paths, list) and ws_paths else None
    ws_hint = args.workspace or payload.get("cwd") or first_ws

    try:
        bus = CloudAgentBus()
        group_id, _, _ = bus.resolve_workspace_node(workspace_dir=str(ws_hint) if ws_hint else None)
    except Exception:
        _emit_hook_result(hook_event, None)
        return 0

    state_dir = get_bus_home() / "hook_state"
    state_dir.mkdir(parents=True, exist_ok=True)
    stamp_file = state_dir / f"{group_id}.stamp"

    now = time.time()
    throttle = max(0.0, float(args.throttle))
    if stamp_file.exists() and throttle > 0:
        try:
            if now - float(stamp_file.read_text(encoding="utf-8").strip()) < throttle:
                _emit_hook_result(hook_event, None)
                return 0
        except Exception:
            pass
    _atomic_write_text(stamp_file, f"{now:.3f}")

    try:
        inbox = bus._ensure_group_inbox_ids(group_id)
        files = bus.api.list_files(
            f"'{_escape_drive_q(inbox['new_id'])}' in parents and trashed = false",
            page_size=5,
            fields="files(id,name)",
        )
        if files:
            names = ", ".join(f["name"] for f in files[:3])
            msg = (
                f"[跨端总线提醒] 项目组 '{group_id}' 收到 {len(files)} 条未读跨设备工单 ({names})。"
                "完成当前动作后请调用 `bus_check_inbox` 查收。"
            )
            _emit_hook_result(hook_event, msg)
            return 0
    except Exception:
        pass
    _emit_hook_result(hook_event, None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
