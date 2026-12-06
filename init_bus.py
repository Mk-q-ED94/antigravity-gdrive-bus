#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
一次性初始化、诊断与跨机配对脚本（零第三方依赖）：
1. 本地完成 Google OAuth 2.0 授权（仅申请最小非敏感权限 drive.file）
2. 在 Google Drive 自动建好 AntigravityBus 目录树与《Antigravity 跨端项目总控台》Google Sheet
3. 一键导出配对 zip，拷到另一台电脑运行 --import-bundle 即可秒通
4. 支持 --export-only、--doctor 环境诊断、--print-config 生成本机精确路径配置
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import zipfile
from pathlib import Path
from typing import List, Optional

from bus_core import BusConfigError, CloudAgentBus, _atomic_write_bytes, get_bus_home

_BUNDLE_MEMBERS = ("client_secret.json", "token.json", "bus_manifest.json")
_SECRET_MEMBERS = {"client_secret.json", "token.json"}


def _set_private_mode(path: Path) -> None:
    if os.name == "posix" and path.exists():
        os.chmod(path, 0o600)


def _export_pair_bundle(bus_home: Path, bundle_path: Path) -> None:
    missing = [name for name in ("token.json", "bus_manifest.json") if not (bus_home / name).exists()]
    if missing:
        raise BusConfigError(f"缺少必要凭证文件 ({', '.join(missing)})，无法导出配对包，请先完成初始化。")

    bundle_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_zip = bundle_path.with_suffix(bundle_path.suffix + ".tmp")
    try:
        with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED) as zf:
            for fname in _BUNDLE_MEMBERS:
                fpath = bus_home / fname
                if fpath.exists():
                    zf.write(fpath, arcname=fname)
        _set_private_mode(tmp_zip)
        os.replace(tmp_zip, bundle_path)
        _set_private_mode(bundle_path)
    except Exception:
        if tmp_zip.exists():
            tmp_zip.unlink()
        raise


def _validate_zip_member(member_name: str) -> bool:
    if not member_name or member_name.startswith("/") or member_name.startswith("\\"):
        return False
    if ":" in member_name:
        return False
    parts = member_name.replace("\\", "/").split("/")
    if any(p in ("", ".", "..") for p in parts):
        return False
    return member_name in _BUNDLE_MEMBERS


def cmd_init(args: argparse.Namespace) -> int:
    bus_home = get_bus_home()
    if args.client_secret:
        src = Path(args.client_secret).expanduser().resolve()
        if not src.exists():
            print(f"[错误] 找不到指定的 client_secret 文件: {src}", file=sys.stderr)
            return 1
        dst = bus_home / "client_secret.json"
        shutil.copy2(src, dst)
        _set_private_mode(dst)

    bus = CloudAgentBus(bus_home=bus_home)
    try:
        manifest = bus.bootstrap_cloud_bus(interactive_login=True, open_browser=not args.no_browser)
    except BusConfigError as exc:
        print(f"[初始化中止] {exc}", file=sys.stderr)
        return 1

    print("✅ 云端邮局总线初始化成功！")
    print(f"  本地配置目录   : {bus_home}")
    print(f"  云盘根目录 ID  : {manifest['root_folder_id']}")
    print(f"  手机/网页总控台: {manifest['dashboard_url']}")

    if args.export_bundle:
        bundle_path = Path(args.export_bundle).expanduser().resolve()
        try:
            _export_pair_bundle(bus_home, bundle_path)
        except BusConfigError as exc:
            print(f"[导出失败] {exc}", file=sys.stderr)
            return 1
        print(f"📦 已生成跨机配对凭证包: {bundle_path}")
        print("   将该 zip 传到另一台设备运行 `python init_bus.py --import-bundle <路径>` 即可共用同一云端邮局。")
    return 0


def cmd_export_only(args: argparse.Namespace) -> int:
    bus_home = get_bus_home()
    if not args.export_bundle:
        print("[错误] 使用 --export-only 时必须同时传入 --export-bundle <输出路径>。", file=sys.stderr)
        return 1
    bundle_path = Path(args.export_bundle).expanduser().resolve()
    try:
        _export_pair_bundle(bus_home, bundle_path)
    except BusConfigError as exc:
        print(f"[导出失败] {exc}", file=sys.stderr)
        return 1
    print(f"📦 已导出跨机配对凭证包: {bundle_path}")
    return 0


def cmd_import(args: argparse.Namespace) -> int:
    bus_home = get_bus_home()
    bundle_path = Path(args.import_bundle).expanduser().resolve()
    if not bundle_path.exists():
        print(f"[错误] 找不到凭证包: {bundle_path}", file=sys.stderr)
        return 1

    try:
        with zipfile.ZipFile(bundle_path, "r") as zf:
            names = zf.namelist()
            for member in names:
                if member.endswith("/"):
                    continue
                if not _validate_zip_member(member):
                    print(f"[安全拦截] 凭证包包含非法路径或未授权文件: {member}", file=sys.stderr)
                    return 1
            if "bus_manifest.json" not in names or "token.json" not in names:
                print("[错误] 凭证包不完整：缺少 bus_manifest.json 或 token.json。", file=sys.stderr)
                return 1
            for member in _BUNDLE_MEMBERS:
                if member in names:
                    raw = zf.read(member)
                    mode = 0o600 if member in _SECRET_MEMBERS else None
                    _atomic_write_bytes(bus_home / member, raw, mode=mode)
    except zipfile.BadZipFile:
        print(f"[错误] 凭证包不是有效的 zip 文件: {bundle_path}", file=sys.stderr)
        return 1

    manifest = json.loads((bus_home / "bus_manifest.json").read_text(encoding="utf-8"))
    print("✅ 跨机配对凭证导入成功！双机已连接至同一个 Google Drive 云盘总线。")
    print(f"  本地配置目录   : {bus_home}")
    print(f"  手机/网页总控台: {manifest.get('dashboard_url', '')}")
    return 0


def cmd_doctor() -> int:
    bus = CloudAgentBus()
    report = bus.doctor()
    icon = "✅" if report["ok"] else "❌"
    print(f"{icon} Antigravity GDrive Bus 环境诊断 ({report['bus_home']})")
    if report.get("dashboard_url"):
        print(f"  总控台链接: {report['dashboard_url']}")
    for chk in report["checks"]:
        mark = "PASS" if chk["ok"] else "FAIL"
        print(f"  [{mark}] {chk['name']}: {chk['detail']}")
    for w in report["warnings"]:
        print(f"  ⚠️ 警告: {w}")
    for e in report["errors"]:
        print(f"  ❌ 错误: {e}", file=sys.stderr)
    return 0 if report["ok"] else 1


def cmd_print_config() -> int:
    repo_dir = Path(__file__).resolve().parent
    py_bin = sys.executable
    mcp_path = str(repo_dir / "gdrive_bus_mcp.py")
    hook_path = str(repo_dir / "hook_check.py")

    mcp_cfg = {
        "mcpServers": {
            "gdrive-bus": {
                "command": py_bin,
                "args": [mcp_path],
            }
        }
    }
    hooks_cfg = {
        "gdrive-bus-inbox-hint": {
            "PreInvocation": [
                {
                    "type": "command",
                    "command": f'"{py_bin}" "{hook_path}"',
                    "timeout": 5,
                }
            ]
        }
    }
    print("# 1) 合并到 ~/.gemini/config/mcp_config.json (或 %USERPROFILE%\\.gemini\\config\\mcp_config.json):")
    print(json.dumps(mcp_cfg, ensure_ascii=False, indent=2))
    print("\n# 2) 可选：合并到 ~/.gemini/config/hooks.json:")
    print(json.dumps(hooks_cfg, ensure_ascii=False, indent=2))
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Antigravity 跨端云盘总线初始化与诊断工具")
    parser.add_argument("--client-secret", help="Google Cloud Desktop OAuth JSON 路径")
    parser.add_argument("--export-bundle", help="导出配对 zip 路径（如 ./pair_bundle.zip）")
    parser.add_argument("--export-only", action="store_true", help="仅从已有配置导出配对包，不重新初始化云端")
    parser.add_argument("--import-bundle", help="在第二台设备上导入配对 zip 路径")
    parser.add_argument("--no-browser", action="store_true", help="不自动调用浏览器，仅在终端打印授权链接")
    parser.add_argument("--doctor", action="store_true", help="运行本地凭证、权限与云端连通性诊断")
    parser.add_argument("--print-config", action="store_true", help="打印适配当前机器真实路径的 MCP 与 Hook 配置")
    args = parser.parse_args(argv)

    if args.print_config:
        return cmd_print_config()
    if args.doctor:
        return cmd_doctor()
    if args.import_bundle:
        return cmd_import(args)
    if args.export_only:
        return cmd_export_only(args)
    return cmd_init(args)


if __name__ == "__main__":
    raise SystemExit(main())
