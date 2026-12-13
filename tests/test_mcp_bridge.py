"""The bridge forwards MCP bytes for exactly one client and never offers a second socket."""
import asyncio
import json
import stat
import sys
import tempfile
import unittest
from pathlib import Path


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_client_forwards_mcp_and_second_is_refused(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            root = Path(tmp)
            (root / "workspace").mkdir()
            sock = root / "agent.sock"
            bridge = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "cleanroom.runner.mcp_bridge", "--socket", str(sock), "--",
                sys.executable, "-m", "cleanroom", "mcp-agent-server", "--workspace",
                str(root / "workspace"), "--trace", str(root / "trace.jsonl"))
            try:
                for _ in range(100):
                    if sock.exists():
                        break
                    await asyncio.sleep(0.05)
                self.assertEqual(stat.S_IMODE(sock.stat().st_mode), 0o700)
                reader, writer = await asyncio.open_unix_connection(str(sock))
                send = lambda message: writer.write(json.dumps(message).encode() + b"\n")
                send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                    "protocolVersion": "2025-06-18", "capabilities": {},
                    "clientInfo": {"name": "bridge-test", "version": "0"}}})
                reply = json.loads(await asyncio.wait_for(reader.readline(), 20))
                self.assertEqual(reply["result"]["serverInfo"]["name"], "cleanroom-agent")
                send({"jsonrpc": "2.0", "method": "notifications/initialized"})
                send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
                listing = json.loads(await asyncio.wait_for(reader.readline(), 20))
                self.assertEqual({t["name"] for t in listing["result"]["tools"]},
                                 {"file_read", "file_write", "file_list", "file_search", "test_run"})
                with self.assertRaises((ConnectionRefusedError, FileNotFoundError)):
                    await asyncio.open_unix_connection(str(sock))  # one client only
                writer.close()
                await asyncio.wait_for(bridge.wait(), 20)  # client gone: bridge exits, socket removed
                self.assertFalse(sock.exists())
            finally:
                if bridge.returncode is None:
                    bridge.kill()


if __name__ == "__main__":
    unittest.main()
