#!/usr/bin/env python3
# -*- coding: utf-8 -*-

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from bus_core import (  # noqa: E402
    BusConfigError,
    BusProtocolError,
    CloudAgentBus,
    GoogleCloudRestClient,
    _escape_drive_q,
    sanitize_filename,
    sanitize_group_id,
    sanitize_thread_id,
)
from tests.mock_google_server import MockGoogleServer  # noqa: E402


class BusCoreTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.bus_home = self.root / "bus_home"
        self.bus_home.mkdir(parents=True, exist_ok=True)
        self.ws_a = self.root / "ws_mac_ui"
        self.ws_b = self.root / "ws_win_cuda"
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

        self._write_valid_token()
        self.bus = CloudAgentBus(bus_home=self.bus_home)
        self.manifest = self.bus.bootstrap_cloud_bus(interactive_login=False)

    def tearDown(self) -> None:
        self.bus.close()
        self.assertEqual(self.server.state.delete_violations, [], "Zero-delete invariant violated!")
        self.server.shutdown()
        self.server.server_close()
        for k, v in self.old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def _write_valid_token(self, expiry_offset: float = 3600.0, access_token: str = "init_tok") -> None:
        tok = {
            "client_id": "test-client-id",
            "client_secret": "test-client-secret",
            "token_uri": f"{self.server.base_url}/oauth2/token",
            "access_token": access_token,
            "refresh_token": "test_refresh",
            "expiry_epoch": time.time() + expiry_offset,
        }
        client = GoogleCloudRestClient(self.bus_home)
        client._save_token(tok)

    def test_bootstrap_idempotent_and_token_permissions(self) -> None:
        token_path = self.bus_home / "token.json"
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(token_path.stat().st_mode), 0o600)

        m2 = self.bus.bootstrap_cloud_bus(interactive_login=False)
        self.assertEqual(m2["root_folder_id"], self.manifest["root_folder_id"])
        self.assertEqual(m2["dashboard_sheet_id"], self.manifest["dashboard_sheet_id"])

    def test_register_list_and_resolve_local_nodes_fallback(self) -> None:
        card_a = self.bus.register_group("mac-ui", "Mac UI workspace", role="coordinator", workspace_dir=str(self.ws_a))
        self.bus.register_group("win-cuda", "Win CUDA worker", role="worker", workspace_dir=str(self.ws_b))
        self.assertEqual(card_a["group_id"], "mac-ui")
        self.assertTrue((self.ws_a / ".agents" / "node.json").exists())
        self.assertTrue((self.ws_b / ".agents" / "node.json").exists())

        groups = self.bus.list_groups()
        gids = [g["group_id"] for g in groups]
        self.assertEqual(gids, ["mac-ui", "win-cuda"])

        # 从完全无关的目录传入 explicit_group_id 应能通过 local_nodes.json 找回已注册工作区
        unrelated = self.root / "elsewhere"
        unrelated.mkdir()
        old_cwd = Path.cwd()
        try:
            os.chdir(unrelated)
            gid, resolved_ws, resolved_card = self.bus.resolve_workspace_node(explicit_group_id="win-cuda")
        finally:
            os.chdir(old_cwd)
        self.assertEqual(gid, "win-cuda")
        self.assertEqual(resolved_ws, self.ws_b.resolve())
        self.assertEqual(resolved_card["role"], "worker")

    def test_send_receive_archive_and_attachments(self) -> None:
        self.bus.register_group("mac-ui", "UI", workspace_dir=str(self.ws_a))
        self.bus.register_group("win-cuda", "CUDA", workspace_dir=str(self.ws_b))

        small_file = self.ws_a / "error.log"
        small_bytes = b"Traceback: CUDA out of memory\n" * 10
        small_file.write_bytes(small_bytes)

        large_file = self.ws_a / "trace.bin"
        large_bytes = b"X" * (600 * 1024)  # > 512KB
        large_file.write_bytes(large_bytes)

        sent = self.bus.send_message(
            to_group="win-cuda",
            intent="TASK",
            summary="请核查 CUDA OOM",
            details="附上日志与 trace",
            topic="CUDA OOM 联调",
            attach_paths=["error.log", str(large_file)],
            from_group="mac-ui",
            workspace_dir=str(self.ws_a),
        )
        tid = sent["thread_id"]
        self.assertEqual(sent["hop"], 1)
        self.assertEqual(len(sent["attachments"]), 2)
        self.assertEqual(sent["attachments"][0]["sha256"], hashlib.sha256(small_bytes).hexdigest())

        inbox_msgs = self.bus.fetch_unread_messages(group_id="win-cuda", workspace_dir=str(self.ws_b))
        self.assertEqual(len(inbox_msgs), 1)
        msg = inbox_msgs[0]
        self.assertEqual(msg["drive_file_id"], sent["drive_file_id"])
        # 小附件自动下载，大附件不自动下载
        self.assertEqual(len(msg["auto_downloaded_files"]), 1)
        downloaded_small = Path(msg["auto_downloaded_files"][0])
        self.assertTrue(downloaded_small.exists())
        self.assertEqual(downloaded_small.read_bytes(), small_bytes)

        # 再次查收应为空，文件已原子移动至 done/
        self.assertEqual(self.bus.fetch_unread_messages(group_id="win-cuda", workspace_dir=str(self.ws_b)), [])

        # 按需拉取大附件 + 哈希校验 + 冲突文件名保护
        large_att = msg["attachments"][1]
        drop_dir = self.ws_b / ".agents" / "peer_drops" / tid
        pulled = self.bus.download_attachment(
            large_att["file_id"],
            drop_dir,
            filename=large_att["name"],
            expected_sha256=large_att["sha256"],
        )
        self.assertEqual(pulled.read_bytes(), large_bytes)

        with self.assertRaises(BusProtocolError):
            self.bus.download_attachment(
                large_att["file_id"],
                drop_dir,
                filename="bad.bin",
                expected_sha256="0" * 64,
            )

        # 同名但不同内容应分叉为带 file_id 前缀的新文件，不覆盖原文件
        conflict_target = drop_dir / "error.log"
        conflict_target.write_bytes(b"different content")
        pulled_dup = self.bus.download_attachment(
            msg["attachments"][0]["file_id"],
            drop_dir,
            filename="error.log",
        )
        self.assertNotEqual(pulled_dup, conflict_target)
        self.assertEqual(conflict_target.read_bytes(), b"different content")
        self.assertEqual(pulled_dup.read_bytes(), small_bytes)

    def test_resumable_upload_over_4mb(self) -> None:
        self.bus.register_group("mac-ui", "UI", workspace_dir=str(self.ws_a))
        self.bus.register_group("win-cuda", "CUDA", workspace_dir=str(self.ws_b))

        huge_payload = os.urandom(5 * 1024 * 1024 + 12345)  # > 4MB multipart threshold
        huge_path = self.ws_a / "huge_dump.bin"
        huge_path.write_bytes(huge_payload)

        sent = self.bus.send_message(
            to_group="win-cuda",
            intent="ARTIFACT_READY",
            summary="上传 5MB dump",
            attach_paths=[str(huge_path)],
            from_group="mac-ui",
            workspace_dir=str(self.ws_a),
        )
        att = sent["attachments"][0]
        self.assertEqual(att["size"], len(huge_payload))
        self.assertEqual(att["sha256"], hashlib.sha256(huge_payload).hexdigest())
        downloaded = self.bus.download_attachment(
            att["file_id"],
            self.ws_b / ".agents" / "peer_drops" / sent["thread_id"],
            filename=att["name"],
            expected_sha256=att["sha256"],
        )
        self.assertEqual(downloaded.read_bytes(), huge_payload)

    def test_governance_hold_resolve_ttl_and_human_note_preserved(self) -> None:
        self.bus.register_group("mac-ui", "UI", workspace_dir=str(self.ws_a))
        self.bus.register_group("win-cuda", "CUDA", workspace_dir=str(self.ws_b))

        m1 = self.bus.send_message(
            to_group="win-cuda",
            intent="PROPOSE",
            summary="第 1 跳提议",
            topic="协议联调",
            max_hops=2,
            from_group="mac-ui",
            workspace_dir=str(self.ws_a),
        )
        tid = m1["thread_id"]

        # 模拟手机端在 Sheets 总控台第 2 行 I 列写入群主批示
        sheet_id = self.manifest["dashboard_sheet_id"]
        self.server.state.set_sheet_cell(sheet_id, "Threads!I2", [["先按方案 B 推进"]])

        # 第 2 跳回复不得覆盖 I 列群主批示
        m2 = self.bus.send_message(
            to_group="mac-ui",
            intent="TASK",
            summary="第 2 跳确认",
            thread_id=tid,
            max_hops=2,
            from_group="win-cuda",
            workspace_dir=str(self.ws_b),
        )
        self.assertEqual(m2["hop"], 2)
        gov = self.bus.get_thread_governance(tid)
        self.assertEqual(gov["human_note"], "先按方案 B 推进")

        # 第 3 跳超出 max_hops=2 触发 TTL_HOLD 熔断
        with self.assertRaises(BusProtocolError):
            self.bus.send_message(
                to_group="win-cuda",
                intent="PROPOSE",
                summary="第 3 跳越界",
                thread_id=tid,
                max_hops=2,
                from_group="mac-ui",
                workspace_dir=str(self.ws_a),
            )
        self.assertEqual(self.bus.get_thread_governance(tid)["status"], "TTL_HOLD")

        # 群主通过 set_thread_status 改回 OPEN，再发 HOLD 拦截，再发 RESOLVE 锁死
        self.bus.set_thread_status(tid, "HOLD", human_note="人工暂停检查")
        with self.assertRaises(BusProtocolError):
            self.bus.send_message(
                to_group="win-cuda",
                intent="PROPOSE",
                summary="HOLD 期间发信",
                thread_id=tid,
                from_group="mac-ui",
                workspace_dir=str(self.ws_a),
            )

        self.bus.set_thread_status(tid, "OPEN")
        m_res = self.bus.send_message(
            to_group="win-cuda",
            intent="RESOLVE",
            summary="联调完成关闭话题",
            thread_id=tid,
            max_hops=2,
            from_group="mac-ui",
            workspace_dir=str(self.ws_a),
        )
        self.assertTrue(m_res["reply_prohibited"])
        self.assertEqual(self.bus.get_thread_governance(tid)["status"], "RESOLVED")

        with self.assertRaises(BusProtocolError):
            self.bus.send_message(
                to_group="mac-ui",
                intent="PROPOSE",
                summary="已关闭后禁回",
                thread_id=tid,
                from_group="win-cuda",
                workspace_dir=str(self.ws_b),
            )

        threads = self.bus.list_threads(status_filter="RESOLVED", group_id="mac-ui")
        self.assertEqual(len(threads), 1)
        self.assertEqual(threads[0]["thread_id"], tid)

        hist = self.bus.get_thread_history(tid)
        self.assertEqual(hist["count"], 4)  # 2 normal + 1 blocked TTL_HOLD + 1 RESOLVE

    def test_wait_for_inbox_realtime_wakeup(self) -> None:
        self.bus.register_group("mac-ui", "UI", workspace_dir=str(self.ws_a))
        self.bus.register_group("win-cuda", "CUDA", workspace_dir=str(self.ws_b))

        def _delayed_send() -> None:
            time.sleep(0.35)
            sender_bus = CloudAgentBus(bus_home=self.bus_home)
            sender_bus.send_message(
                to_group="mac-ui",
                intent="ASK_READONLY",
                summary="实时异步回信",
                from_group="win-cuda",
                workspace_dir=str(self.ws_b),
            )

        t = threading.Thread(target=_delayed_send, daemon=True)
        t.start()
        arrived = self.bus.wait_for_inbox(
            group_id="mac-ui",
            workspace_dir=str(self.ws_a),
            timeout_sec=5.0,
            poll_interval_sec=0.1,
        )
        t.join(timeout=2.0)
        self.assertEqual(len(arrived), 1)
        self.assertEqual(arrived[0]["summary"], "实时异步回信")

    def test_sanitization_and_query_escaping(self) -> None:
        self.assertEqual(sanitize_group_id(" mac/ui "), "mac-ui")
        for bad_gid in ("", "..", "../etc", "CON", "aux.txt", "bad$name"):
            with self.assertRaises(BusProtocolError):
                sanitize_group_id(bad_gid)

        self.assertEqual(sanitize_thread_id("th_123-abc"), "th_123-abc")
        for bad_tid in ("", "../secret", "a/b", "a\\b", ".."):
            with self.assertRaises(BusProtocolError):
                sanitize_thread_id(bad_tid)

        self.assertEqual(sanitize_filename("../../evil<name>.txt"), "evil_name_.txt")
        self.assertEqual(sanitize_filename("..\\..\\"), "artifact")
        self.assertEqual(sanitize_filename(".."), "artifact")
        self.assertEqual(_escape_drive_q("a'b\\c"), "a\\'b\\\\c")

    def test_oauth_refresh_401_429_and_invalid_grant(self) -> None:
        # 1) 429 重试 + 401 刷新重试
        self.server.state.injected_errors.append(("/drive/v3/files", 429, "rate limited"))
        self.server.state.injected_errors.append(("/drive/v3/files", 401, "expired"))
        self.bus.register_group("mac-ui", "UI", workspace_dir=str(self.ws_a))

        # 2) 令牌临近过期自动刷新
        self._write_valid_token(expiry_offset=-10.0, access_token="old_tok")
        tok = self.bus.api.get_access_token()
        self.assertTrue(tok.startswith("mock_access_"))

        # 3) refresh_token 被吊销 (invalid_grant) -> BusConfigError
        self._write_valid_token(expiry_offset=-10.0, access_token="old_tok")
        self.server.state.fail_refresh_as_invalid_grant = True
        with self.assertRaises(BusConfigError):
            self.bus.api.get_access_token()

    def test_doctor_reports_healthy_and_missing_secret_warning(self) -> None:
        report = self.bus.doctor()
        self.assertTrue(report["ok"])
        self.assertTrue(any("client_secret" in w for w in report["warnings"]))

        # 写入合法 client_secret 后 warnings 消失
        (self.bus_home / "client_secret.json").write_text(
            json.dumps({"installed": {"client_id": "cid", "client_secret": "csec"}}),
            encoding="utf-8",
        )
        report2 = self.bus.doctor()
        self.assertTrue(report2["ok"])
        self.assertEqual(report2["warnings"], [])

    def test_new_thread_send_skips_redundant_governance_read_and_syncs_dashboard(self) -> None:
        self.bus.register_group("mac-ui", "UI", workspace_dir=str(self.ws_a))
        self.bus.register_group("win-cuda", "CUDA", workspace_dir=str(self.ws_b))

        sent = self.bus.send_message(
            to_group="win-cuda",
            intent="PROPOSE",
            summary="新线程直接并发写双表",
            topic="并发写表测试",
            from_group="mac-ui",
            workspace_dir=str(self.ws_a),
        )
        tid = sent["thread_id"]
        self.assertEqual(sent["hop"], 1)

        # 模拟人类在手机端总控表写入批示，然后第二跳应读取并继承该批示
        self.bus.set_thread_status(tid, "OPEN", human_note="优先核对接口")
        recv1 = self.bus.fetch_unread_messages(group_id="win-cuda", workspace_dir=str(self.ws_b))
        self.assertEqual(len(recv1), 1)
        self.assertEqual(recv1[0]["human_directive"], "优先核对接口")

        reply = self.bus.send_message(
            to_group="mac-ui",
            intent="RESOLVE",
            summary="已核对并关闭",
            thread_id=tid,
            from_group="win-cuda",
            workspace_dir=str(self.ws_b),
        )
        self.assertEqual(reply["hop"], 2)
        self.assertEqual(reply["human_directive"], "优先核对接口")

        hist = self.bus.get_thread_history(tid)
        self.assertEqual(hist["governance"]["status"], "RESOLVED")
        self.assertEqual(hist["count"], 2)

    def test_parallel_list_groups_preserves_order_and_keepalive_pool_recovery(self) -> None:
        import http.client
        import urllib.parse

        for gid in ("grp-d", "grp-b", "grp-a", "grp-c"):
            ws = self.root / f"ws_{gid}"
            ws.mkdir()
            self.bus.register_group(gid, f"desc {gid}", workspace_dir=str(ws))

        groups = self.bus.list_groups()
        self.assertEqual([g["group_id"] for g in groups], ["grp-a", "grp-b", "grp-c", "grp-d"])

        # 向连接池注入一个底层 socket 已失效的旧连接，验证自动丢弃并重连成功
        parsed = urllib.parse.urlparse(self.server.base_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        stale_conn = http.client.HTTPConnection(host, port, timeout=5.0)
        stale_conn.connect()
        assert stale_conn.sock is not None
        stale_conn.sock.close()
        key = ("http", host, port, None)
        self.bus.api._http_pool._put_conn(key, stale_conn)

        tok = self.bus.api.get_access_token()
        status, _, raw = self.bus.api._http_pool.request(
            "GET",
            f"{self.server.base_url}/drive/v3/changes/startPageToken",
            headers={"Authorization": f"Bearer {tok}"},
            timeout=5.0,
        )
        self.assertEqual(status, 200)
        self.assertIn("startPageToken", json.loads(raw.decode("utf-8")))


if __name__ == "__main__":
    unittest.main()
