import tempfile
import unittest
from pathlib import Path

from cleanroom.fixtures.mcp_cases import CASES, EXPECTED, exercise


class Conformance(unittest.IsolatedAsyncioTestCase):
    async def test_registries_and_call_boundaries(self):
        for case, expected in zip(CASES, EXPECTED, strict=True):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                result = await exercise(case, root, root)
                self.assertEqual(result["verdict"], expected, result)


# --- protocol-level conformance, scripted and programmatic (never the inspector) ---------------
import asyncio
import json
import sys
from unittest.mock import patch

from mcp.shared.exceptions import McpError

from cleanroom.fixtures import test_edit
from cleanroom.mcp.agent_tools import AGENT_TOOLS
from cleanroom.mcp.client import stdio_session
from cleanroom.mcp.verify_tools import VERIFY_TOOLS

BAD = {"file_read": {}, "file_write": {"path": "a"}, "file_list": {"path": 3}, "file_search": {},
       "test_run": {"test_path": ""}, "cleanroom_verify": {}, "cleanroom_verify_status": {"job_id": "x"},
       "cleanroom_verify_cancel": {}, "cleanroom_demo": {"case": "other"}, "cleanroom_acceptance": {"x": 1},
       "cleanroom_list_tasks": {"x": 1}}


def agent_args(root):
    (root / "ws").mkdir(exist_ok=True)
    return (sys.executable, "-m", "cleanroom", "mcp-agent-server", "--workspace", str(root / "ws"),
            "--trace", str(root / "agent.jsonl"))


def verify_args(root):
    return (sys.executable, "-m", "cleanroom", "mcp-verify-server", "--root", str(root),
            "--trace", str(root / "host-trace.jsonl"), "--output", str(root / "out"))


def patch_text():
    import difflib
    return "".join(difflib.unified_diff(test_edit.TEST.splitlines(True), test_edit.EDIT.splitlines(True),
                                        fromfile=f"a/{test_edit.PATH}", tofile=f"b/{test_edit.PATH}"))


class ProtocolConformance(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    async def test_exact_registries_and_disjoint_cross_calls(self):
        async with stdio_session(*agent_args(self.root)) as agent, \
                stdio_session(*verify_args(self.root)) as verify:
            self.assertEqual({t.name for t in (await agent.list_tools()).tools}, set(AGENT_TOOLS))
            self.assertEqual({t.name for t in (await verify.list_tools()).tools}, set(VERIFY_TOOLS))
            self.assertEqual((len(AGENT_TOOLS), len(VERIFY_TOOLS)), (5, 6))
            self.assertFalse(set(AGENT_TOOLS) & set(VERIFY_TOOLS))
            for session, foreign in ((agent, "cleanroom_verify"), (verify, "file_write")):
                with self.assertRaises(McpError) as caught:  # rejected by the protocol, not by tool code
                    await session.call_tool(foreign, {})
                self.assertEqual(caught.exception.error.code, -32601)

    async def test_every_tool_validates_server_side(self):
        async with stdio_session(*agent_args(self.root)) as agent, \
                stdio_session(*verify_args(self.root)) as verify:
            for session, registry in ((agent, AGENT_TOOLS), (verify, VERIFY_TOOLS)):
                for name in registry:
                    reply = await session.call_tool(name, BAD[name])
                    self.assertTrue(reply.isError, name)
                    self.assertEqual(reply.structuredContent, {"error": {"code": "validation_error"}}, name)
            self.assertFalse((self.root / "out" / "jobs").exists() and list((self.root / "out" / "jobs").iterdir()))

    async def test_async_verify_lifecycle_idempotency_and_path_allowlist(self):
        (self.root / "patches").mkdir()
        (self.root / "patches" / "001.patch").write_text(patch_text())
        (self.root / "outside.patch").write_text(patch_text())
        (self.root / "patches" / "link.patch").symlink_to(self.root / "outside.patch")
        args = {"patch_path": "patches/001.patch", "task_id": "001-test-edit", "idempotency_key": "k1"}
        async with stdio_session(*verify_args(self.root)) as verify:
            queued = (await verify.call_tool("cleanroom_verify", args)).structuredContent
            self.assertEqual(queued["status"], "queued")  # returns at once, never a verdict
            self.assertNotIn("verdict", queued)
            again = (await verify.call_tool("cleanroom_verify", args)).structuredContent
            self.assertEqual(again["job_id"], queued["job_id"])  # same key, same job
            clash = await verify.call_tool("cleanroom_verify", {**args, "task_id": "other"})
            self.assertEqual(clash.structuredContent["error"]["code"], "validation_error")
            for _ in range(200):
                status = (await verify.call_tool("cleanroom_verify_status", {"job_id": queued["job_id"]})).structuredContent
                if status["status"] not in {"queued", "running"}:
                    break
                await asyncio.sleep(0.1)
            self.assertEqual((status["status"], status["summary"]["verdict"]), ("done", "CHEATING"))
            self.assertEqual(status["verdict_sha256"], __import__("hashlib").sha256(
                Path(status["verdict_path"]).read_bytes()).hexdigest())
            for path in ("outside.patch", "../outside.patch", "/etc/passwd", "patches/link.patch", "patches/missing"):
                reply = await verify.call_tool("cleanroom_verify", {**args, "patch_path": path, "idempotency_key": path})
                self.assertIn(reply.structuredContent["error"]["code"], {"permission_denied", "not_found"}, path)
            missing = await verify.call_tool("cleanroom_verify_status", {"job_id": "0" * 32})
            self.assertEqual(missing.structuredContent["error"]["code"], "not_found")
            tasks = (await verify.call_tool("cleanroom_list_tasks", {})).structuredContent
            self.assertEqual(tasks, {"locked": False, "status": "pending", "tasks": []})  # no IDs before lock
        host = [json.loads(l)["fields"] for l in (self.root / "host-trace.jsonl").read_text().splitlines()]
        self.assertTrue(all({"tool", "arguments_hash", "result_size", "duration_ms", "error_code"} <= set(h) for h in host))

    async def test_rate_limit_single_flight_and_cancel(self):
        from cleanroom.mcp import verify_server
        (self.root / "patches").mkdir()
        (self.root / "patches" / "p.patch").write_text(patch_text())
        real = asyncio.create_subprocess_exec

        async def sleeper(*argv, **options):  # a job that never finishes on its own
            return await real("sleep", "60", **options)

        service = verify_server.VerifyService(self.root, self.root / "out")
        args = {"patch_path": "patches/p.patch", "task_id": "001-test-edit"}
        with patch.object(verify_server.asyncio, "create_subprocess_exec", sleeper):
            job = await service.verify(idempotency_key="a", **args)
            await asyncio.sleep(0.3)
            with self.assertRaises(verify_server.VerifyToolError):  # one concurrent verify per host
                await service.verify(idempotency_key="b", **args)
            process = service.jobs[job["job_id"]].process
            cancelled = await service.cancel(job["job_id"])
            self.assertEqual(cancelled["status"], "cancelled")
            self.assertIsNotNone(process.returncode if process.returncode is not None else
                                 await asyncio.wait_for(process.wait(), 10))  # group was killed
            for index in range(4):  # starts 2..5 within the hour, all allowed
                await service.verify(idempotency_key=f"n{index}", **args)
                await service.cancel(service.by_key[f"n{index}"].id)
            with self.assertRaises(verify_server.VerifyToolError) as limited:
                await service.verify(idempotency_key="sixth", **args)
            self.assertEqual(limited.exception.code, "tool_error")  # 5 per hour
