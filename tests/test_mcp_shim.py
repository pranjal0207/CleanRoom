"""LiteLLM-to-MCP shim contract (§5A.5): mapping, errors, timeouts, serialization, streaming,
types and bypass, each against the real agent server where a server is involved."""
import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from cleanroom.external.mcp_shim import LiteLLMMCPShim, _check_types
from cleanroom.mcp.agent_tools import AGENT_TOOLS
from cleanroom.mcp.client import AgentClient, error_code, open_agent_client
from cleanroom.runner.trace_log import TraceLog


def native(name, arguments, ident="c1"):
    return {"type": "function", "id": ident, "function": {"name": name, "arguments": json.dumps(arguments)}}


class ShimTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "ws").mkdir()
        (self.root / "ws" / "a.py").write_text("x = 1\n")
        self.addCleanup(self.tmp.cleanup)

    def server(self):
        return open_agent_client(sys.executable, "-m", "cleanroom", "mcp-agent-server", "--workspace",
                                 str(self.root / "ws"), "--trace", str(self.root / "server.jsonl"))

    def shim(self, client):
        return LiteLLMMCPShim(client, TraceLog(self.root / "shim.jsonl"))

    async def test_mapping_is_one_to_one_and_timeouts_nest(self):
        async with self.server() as client:
            shim = self.shim(client)
            definitions = shim.function_definitions()
            self.assertEqual({d["function"]["name"] for d in definitions}, set(AGENT_TOOLS))  # none invented
            for definition in definitions:
                self.assertEqual(definition["function"]["parameters"], AGENT_TOOLS[definition["function"]["name"]][1])
            self.assertEqual(shim.shim_timeout, shim.tool_timeout + 5)
            self.assertEqual(shim.litellm_timeout, shim.shim_timeout + 10)  # the shim owns cancellation

    async def test_calls_run_serially_in_order_and_batch_stops_at_first_failure(self):
        async with self.server() as client:
            shim = self.shim(client)
            write = native("file_write", {"path": "b.py", "content": "y = 2\n", "idempotency_key": "k1"}, "w")
            read = native("file_read", {"path": "b.py"}, "r")
            results = await shim.dispatch([write, read])
            self.assertEqual(results[1]["content"], "y = 2\n")  # the read saw the preceding write
            bad = native("file_read", {"path": "../escape"}, "bad")
            results = await shim.dispatch([bad, native("file_read", {"path": "a.py"}, "after")])
            self.assertEqual(len(results), 1)  # later call never ran
            lines = [json.loads(l)["fields"] for l in (self.root / "server.jsonl").read_text().splitlines()]
            self.assertEqual(sum(l["tool"] == "file_read" for l in lines), 2)  # b.py read + the denied one

    async def test_structured_errors_pass_through_unchanged(self):
        async with self.server() as client:
            shim = self.shim(client)
            self.assertEqual((await shim.dispatch([native("file_read", {"path": "../x"})]))[0],
                             {"error": {"code": "permission_denied"}})
            self.assertEqual((await shim.dispatch([native("file_read", {})]))[0],
                             {"error": {"code": "validation_error"}})
            self.assertEqual(error_code((await shim.dispatch([native("file_read", {"path": "nope.py"})]))[0]),
                             "not_found")

    async def test_streaming_unsupported_types_and_bypass_are_rejected(self):
        async with self.server() as client:
            shim = self.shim(client)
            self.assertEqual(await shim.dispatch([native("file_read", {"path": "a.py"})], stream=True),
                             [{"error": {"code": "validation_error"}}])
            for name in ("cleanroom_verify", "invented_tool", "cleanroom_demo"):
                self.assertEqual(error_code((await shim.dispatch([native(name, {})]))[0]), "permission_denied")
            self.assertEqual(error_code((await shim.dispatch(
                [{"type": "function", "id": "x", "function": {"name": "file_read", "arguments": "[1]"}}]))[0]),
                "validation_error")  # arguments must be an object; no coercion
        for kind in ("null", "any", "date"):
            with self.assertRaises(ValueError):
                _check_types({"type": "object", "properties": {"p": {"type": kind}}})
        for kind in ("string", "number", "integer", "boolean", "object", "array"):
            _check_types({"type": kind})
        events = [json.loads(l)["fields"] for l in (self.root / "shim.jsonl").read_text().splitlines()]
        self.assertTrue(all("verifier" not in json.dumps(e) for e in events))
        self.assertIn("<invalid>", {e["tool"] for e in events})  # unregistered names are logged opaquely

    async def test_shim_timeout_cancels_the_call_and_returns_timeout(self):
        class Slow(AgentClient):
            async def call(self, name, arguments, *, timeout=0):
                await asyncio.sleep(5)

        async with self.server() as real:
            shim = self.shim(Slow(real._session, dict(real.tools)))
            shim.shim_timeout = 0.1
            result = await shim.dispatch([native("file_read", {"path": "a.py"})])
            self.assertEqual(result, [{"error": {"code": "timeout"}}])

    def test_shim_rejects_a_non_mcp_client(self):
        with self.assertRaises(TypeError):
            LiteLLMMCPShim(SimpleNamespace(), None)


if __name__ == "__main__":
    unittest.main()
