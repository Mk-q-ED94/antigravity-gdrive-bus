#!/usr/bin/env python3
# -*- coding: utf-8 -*-

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from bus_core import CloudAgentBus, GoogleCloudRestClient  # noqa: E402
from gdrive_bus_mcp import handle_rpc_request  # noqa: E402
from tests.mock_google_server import MockGoogleServer  # noqa: E402


class McpServerTestCase(unittest.TestCase):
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

    def _call_tool(self, name: str, arguments: dict, req_id: int = 1) -> dict:
        resp = handle_rpc_request(
            self.bus,
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
        )
        assert resp is not None
        return resp

    def test_rpc_protocol_and_all_8_tools(self) -> None:
        # Notification returns None
        self.assertIsNone(handle_rpc_request(self.bus, {"jsonrpc": "2.0", "method": "notifications/initialized"}))

        # Non-dict -> -32600
        bad_req = handle_rpc_request(self.bus, ["not", "an", "object"])
        assert bad_req is not None
        self.assertEqual(bad_req["error"]["code"], -32600)

        # Unknown method -> -32601
        unk = handle_rpc_request(self.bus, {"jsonrpc": "2.0", "id": 9, "method": "foo/bar"})
        assert unk is not None
        self.assertEqual(unk["error"]["code"], -32601)

        # tools/list exposes all 8 tools
        listed = handle_rpc_request(self.bus, {"jsonrpc": "2.0", "id": 10, "method": "tools/list"})
        assert listed is not None
        names = [t["name"] for t in listed["result"]["tools"]]
        self.assertEqual(
            names,
            [
                "bus_init_node",
                "bus_list_groups",
                "bus_send",
                "bus_standby",
                "bus_check_inbox",
                "bus_pull_artifact",
                "bus_list_threads",
                "bus_thread_history",
            ],
        )

        # Init two nodes
        r1 = self._call_tool(
            "bus_init_node",
            {"group_id": "mac-ui", "summary": "UI", "workspace_dir": str(self.ws_a)},
        )
        self.assertFalse(r1["result"]["isError"])
        r2 = self._call_tool(
            "bus_init_node",
            {"group_id": "win-cuda", "summary": "CUDA", "workspace_dir": str(self.ws_b)},
        )
        self.assertFalse(r2["result"]["isError"])

        # List groups
        lg = self._call_tool("bus_list_groups", {})
        lg_data = json.loads(lg["result"]["content"][0]["text"])
        self.assertEqual(len(lg_data["groups"]), 2)

        # Send with large attachment
        big = self.ws_a / "weights.bin"
        big_bytes = b"W" * (600 * 1024)
        big.write_bytes(big_bytes)

        send_resp = self._call_tool(
            "bus_send",
            {
                "to_group": "win-cuda",
                "intent": "ARTIFACT_READY",
                "summary": "模型权重已就绪",
                "topic": "权重同步",
                "attach_paths": [str(big)],
                "from_group": "mac-ui",
                "workspace_dir": str(self.ws_a),
            },
        )
        send_data = json.loads(send_resp["result"]["content"][0]["text"])
        tid = send_data["sent_envelope"]["thread_id"]
        att_id = send_data["sent_envelope"]["attachments"][0]["file_id"]
        att_sha = send_data["sent_envelope"]["attachments"][0]["sha256"]

        # Standby receives immediately
        st_resp = self._call_tool(
            "bus_standby",
            {"group_id": "win-cuda", "workspace_dir": str(self.ws_b), "timeout_sec": 2},
        )
        st_data = json.loads(st_resp["result"]["content"][0]["text"])
        self.assertEqual(st_data["status"], "messages_arrived")
        self.assertEqual(st_data["count"], 1)

        # Check inbox now empty
        chk = self._call_tool("bus_check_inbox", {"group_id": "win-cuda", "workspace_dir": str(self.ws_b)})
        chk_data = json.loads(chk["result"]["content"][0]["text"])
        self.assertEqual(chk_data["count"], 0)

        # Pull artifact using group_id resolution
        pull = self._call_tool(
            "bus_pull_artifact",
            {
                "file_id": att_id,
                "thread_id": tid,
                "expected_sha256": att_sha,
                "group_id": "win-cuda",
            },
        )
        pull_data = json.loads(pull["result"]["content"][0]["text"])
        self.assertEqual(Path(pull_data["local_path"]).read_bytes(), big_bytes)

        # Reject path traversal thread_id in bus_pull_artifact
        bad_pull = self._call_tool("bus_pull_artifact", {"file_id": att_id, "thread_id": "../bad"})
        self.assertTrue(bad_pull["result"]["isError"])

        # List threads & thread history
        lt = self._call_tool("bus_list_threads", {"status": "OPEN", "group_id": "mac-ui"})
        lt_data = json.loads(lt["result"]["content"][0]["text"])
        self.assertEqual(lt_data["count"], 1)

        hist = self._call_tool("bus_thread_history", {"thread_id": tid})
        hist_data = json.loads(hist["result"]["content"][0]["text"])
        self.assertEqual(hist_data["count"], 1)
        self.assertEqual(hist_data["messages"][0]["summary"], "模型权重已就绪")

    def test_stdio_subprocess_end_to_end(self) -> None:
        env = dict(os.environ)
        env["AG_BUS_HOME"] = str(self.bus_home)
        env["AG_BUS_API_BASE"] = self.server.base_url

        lines = "\n".join([
            json.dumps({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-11-25"},
            }),
            "{not valid json",
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}),
        ]) + "\n"

        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "gdrive_bus_mcp.py")],
            input=lines,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
            check=True,
        )
        out_msgs = [json.loads(line) for line in proc.stdout.strip().splitlines()]
        self.assertEqual(len(out_msgs), 4)
        self.assertEqual(out_msgs[0]["result"]["serverInfo"]["name"], "antigravity-gdrive-bus")
        self.assertEqual(out_msgs[1]["error"]["code"], -32700)
        self.assertEqual(out_msgs[2]["result"], {})
        self.assertEqual(len(out_msgs[3]["result"]["tools"]), 8)


if __name__ == "__main__":
    unittest.main()
