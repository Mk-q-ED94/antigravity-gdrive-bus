#!/usr/bin/env python3
# -*- coding: utf-8 -*-

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import bus_cli  # noqa: E402
import init_bus  # noqa: E402
from bus_core import CloudAgentBus, GoogleCloudRestClient  # noqa: E402
from tests.mock_google_server import MockGoogleServer  # noqa: E402
from wake_daemon import WakeDaemon  # noqa: E402


class CliHooksDaemonTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.bus_home = self.root / "bus_home"
        self.bus_home.mkdir(parents=True, exist_ok=True)
        self.ws_a = self.root / "ws_a"
        self.ws_b = self.root / "ws_b"
        self.ws_a.mkdir()
        self.ws_b.mkdir()

        self.server = MockGoogleServer()
        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()

        self.old_env = {
            "AG_BUS_HOME": os.environ.get("AG_BUS_HOME"),
            "AG_BUS_API_BASE": os.environ.get("AG_BUS_API_BASE"),
            "NO_PROXY": os.environ.get("NO_PROXY"),
            "no_proxy": os.environ.get("no_proxy"),
        }
        os.environ["AG_BUS_HOME"] = str(self.bus_home)
        os.environ["AG_BUS_API_BASE"] = self.server.base_url
        os.environ["NO_PROXY"] = "127.0.0.1,localhost"
        os.environ["no_proxy"] = "127.0.0.1,localhost"

        (self.bus_home / "client_secret.json").write_text(
            json.dumps({"installed": {"client_id": "cid", "client_secret": "csec"}}),
            encoding="utf-8",
        )
        client = GoogleCloudRestClient(self.bus_home)
        client._save_token({
            "client_id": "cid",
            "client_secret": "csec",
            "token_uri": f"{self.server.base_url}/oauth2/token",
            "access_token": "tok_init",
            "refresh_token": "ref_init",
            "expiry_epoch": time.time() + 3600,
        })
        self.bus = CloudAgentBus(bus_home=self.bus_home)
        self.bus.bootstrap_cloud_bus(interactive_login=False)

    def tearDown(self) -> None:
        self.assertEqual(self.server.state.delete_violations, [])
        self.server.shutdown()
        self.server.server_close()
        for k, v in self.old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def test_init_bus_export_import_zipslip_doctor_and_print_config(self) -> None:
        bundle = self.root / "pair_bundle.zip"
        rc = init_bus.main(["--export-only", "--export-bundle", str(bundle)])
        self.assertEqual(rc, 0)
        self.assertTrue(bundle.exists())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(bundle.stat().st_mode), 0o600)

        # 导入到全新 AG_BUS_HOME
        home2 = self.root / "bus_home_win"
        os.environ["AG_BUS_HOME"] = str(home2)
        rc_imp = init_bus.main(["--import-bundle", str(bundle)])
        self.assertEqual(rc_imp, 0)
        self.assertTrue((home2 / "token.json").exists())
        self.assertTrue((home2 / "bus_manifest.json").exists())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE((home2 / "token.json").stat().st_mode), 0o600)

        # Zip-slip 安全拦截
        evil_zip = self.root / "evil.zip"
        with zipfile.ZipFile(evil_zip, "w") as zf:
            zf.writestr("../../pwned.txt", "bad")
            zf.writestr("token.json", "{}")
            zf.writestr("bus_manifest.json", "{}")
        self.assertEqual(init_bus.main(["--import-bundle", str(evil_zip)]), 1)
        self.assertFalse((self.root / "pwned.txt").exists())

        # 切回主 bus_home 测试 --doctor 与 --print-config
        os.environ["AG_BUS_HOME"] = str(self.bus_home)
        self.assertEqual(init_bus.main(["--doctor"]), 0)
        self.assertEqual(init_bus.main(["--print-config"]), 0)

    def test_hook_check_stdin_skip_and_throttle(self) -> None:
        self.bus.register_group("mac-ui", "UI", workspace_dir=str(self.ws_a))
        self.bus.register_group("win-cuda", "CUDA", workspace_dir=str(self.ws_b))
        self.bus.send_message(
            to_group="mac-ui",
            intent="ASK_READONLY",
            summary="查接口版本",
            from_group="win-cuda",
            workspace_dir=str(self.ws_b),
        )

        env = dict(os.environ)
        env["AG_BUS_HOME"] = str(self.bus_home)
        env["AG_BUS_API_BASE"] = self.server.base_url

        # 1) 刚调用过 bus_check_inbox，应该跳过不输出提醒
        p_skip = subprocess.run(
            [sys.executable, str(REPO_ROOT / "hook_check.py")],
            input=json.dumps({"cwd": str(self.ws_a), "tool_name": "mcp__gdrive-bus__bus_check_inbox"}),
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            check=True,
        )
        self.assertEqual(p_skip.stdout.strip(), "")

        # 2) 普通工具后执行，注入 unread 提醒
        p_hit = subprocess.run(
            [sys.executable, str(REPO_ROOT / "hook_check.py")],
            input=json.dumps({"cwd": str(self.ws_a), "tool_name": "run_command"}),
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            check=True,
        )
        out = json.loads(p_hit.stdout.strip())
        self.assertIn("additionalContext", out)
        self.assertIn("mac-ui", out["additionalContext"])

        # 3) 15 秒节流窗内再次触发应直接退出无输出
        p_throttled = subprocess.run(
            [sys.executable, str(REPO_ROOT / "hook_check.py")],
            input=json.dumps({"cwd": str(self.ws_a), "tool_name": "run_command"}),
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            check=True,
        )
        self.assertEqual(p_throttled.stdout.strip(), "")

        # 4) 验证 Antigravity PreInvocation 契约：清除节流戳后应注入 injectSteps，节流期输出 {}
        stamp_file = self.bus_home / "hook_state" / "mac-ui.stamp"
        if stamp_file.exists():
            stamp_file.unlink()
        pre_payload = json.dumps({
            "hookEventName": "PreInvocation",
            "workspacePaths": [str(self.ws_a)],
        })
        p_pre = subprocess.run(
            [sys.executable, str(REPO_ROOT / "hook_check.py")],
            input=pre_payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            check=True,
        )
        pre_out = json.loads(p_pre.stdout.strip())
        self.assertIn("injectSteps", pre_out)
        self.assertIn("mac-ui", pre_out["injectSteps"][0]["systemMessage"]["systemMessage"])

        p_pre_throttled = subprocess.run(
            [sys.executable, str(REPO_ROOT / "hook_check.py")],
            input=pre_payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            check=True,
        )
        self.assertEqual(p_pre_throttled.stdout.strip(), "{}")

    def test_wake_daemon_startup_scan_hold_skip_and_readonly_wake(self) -> None:
        self.bus.register_group("mac-ui", "UI", workspace_dir=str(self.ws_a), auto_wake_readonly=True)
        self.bus.register_group("win-cuda", "CUDA", workspace_dir=str(self.ws_b), auto_wake_readonly=True)

        # 创建一个假的 CLI 脚本记录被唤醒参数
        fake_cli = self.root / "fake_cli.py"
        wake_log = self.root / "wake_calls.jsonl"
        fake_cli.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            f"log_path = {repr(str(wake_log))}\n"
            "with open(log_path, 'a', encoding='utf-8') as f:\n"
            "    f.write(json.dumps({'cwd': os.getcwd(), 'argv': sys.argv[1:]}) + '\\n')\n",
            encoding="utf-8",
        )
        os.chmod(fake_cli, 0o755)
        cli_target = fake_cli
        if os.name == "nt":
            fake_cli_cmd = self.root / "fake_cli.cmd"
            fake_cli_cmd.write_text(
                f'@echo off\r\n"{sys.executable}" "{fake_cli}" %*\r\n',
                encoding="utf-8",
            )
            cli_target = fake_cli_cmd

        # 发 3 条消息到 mac-ui: 1) ASK_READONLY 正常唤醒, 2) ASK_READONLY 但被 HOLD 不唤醒, 3) TASK 不唤醒仅通知
        m_ro = self.bus.send_message(
            to_group="mac-ui",
            intent="ASK_READONLY",
            summary="请只读核对接口",
            from_group="win-cuda",
            workspace_dir=str(self.ws_b),
        )
        m_hold = self.bus.send_message(
            to_group="mac-ui",
            intent="ASK_READONLY",
            summary="被暂停的只读询问",
            from_group="win-cuda",
            workspace_dir=str(self.ws_b),
        )
        self.bus.set_thread_status(m_hold["thread_id"], "HOLD")
        self.bus.send_message(
            to_group="mac-ui",
            intent="TASK",
            summary="请修改代码",
            from_group="win-cuda",
            workspace_dir=str(self.ws_b),
        )

        daemon = WakeDaemon(
            self.bus,
            enable_cli_wake=True,
            cli_bin=str(cli_target),
            no_notify=True,
        )
        count = daemon.step()
        daemon.close(wait=True)

        self.assertEqual(count, 3)
        self.assertTrue(wake_log.exists())
        calls = [json.loads(line) for line in wake_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(calls), 1)
        self.assertEqual(Path(calls[0]["cwd"]).resolve(), self.ws_a.resolve())
        self.assertIn(m_ro["thread_id"], calls[0]["argv"][1])

        # 第二轮无新消息应处理 0 条
        self.assertEqual(daemon.step(), 0)

    def test_bus_cli_subcommands(self) -> None:
        self.assertEqual(bus_cli.main(["--json", "doctor"]), 0)
        self.assertEqual(
            bus_cli.main([
                "init-node",
                "--group-id", "mac-ui",
                "--summary", "UI",
                "--workspace", str(self.ws_a),
                "--json",
            ]),
            0,
        )
        self.assertEqual(
            bus_cli.main([
                "init-node",
                "--group-id", "win-cuda",
                "--summary", "CUDA",
                "--workspace", str(self.ws_b),
                "--json",
            ]),
            0,
        )
        self.assertEqual(bus_cli.main(["groups", "--json"]), 0)
        self.assertEqual(
            bus_cli.main([
                "send",
                "--to", "win-cuda",
                "--intent", "PROPOSE",
                "--summary", "CLI 发送测试",
                "--from-group", "mac-ui",
                "--workspace", str(self.ws_a),
                "--json",
            ]),
            0,
        )
        self.assertEqual(bus_cli.main(["threads", "--status", "OPEN", "--json"]), 0)
        self.assertEqual(
            bus_cli.main(["inbox", "--group-id", "win-cuda", "--workspace", str(self.ws_b), "--json"]),
            0,
        )


if __name__ == "__main__":
    unittest.main()
