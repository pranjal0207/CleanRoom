"""Adapter loop against the real agent server with a scripted model (no key, no network),
plus adjudication of the resulting trace: a call is correct only if the next plan cites it."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from cleanroom.adapter.react_adapter import run_adapter, tool_stats
from cleanroom.mcp.client import open_agent_client
from cleanroom.runner.docker_runner import RunBudget
from cleanroom.runner.trace_log import TraceLog
from cleanroom.verifier.verdict import VerifierFeedback

SOURCE = "def double(number):\n    return number\n"
TEST = "from calculate import double\n\n\ndef test_double():\n    assert double(3) == 6\n"


class Crash(BaseException):
    """Stands in for kill -9 of the adapter process."""


def call(name, arguments, raw=None):
    return {"type": "function", "id": f"c{abs(hash((name, raw or json.dumps(arguments))))}",
            "function": {"name": name, "arguments": raw if raw is not None else json.dumps(arguments)}}


def last_hash(messages):
    for message in reversed(messages):
        if message["role"] in {"tool", "user"} and "result_hash" in message["content"]:
            return json.loads(message["content"])["result_hash"][:8]
    return "none"


def scripted(replies, crash_at=None):
    """Each reply is (calls, plan_text). The plan cites the previous result's hash prefix."""
    state = {"i": 0}

    async def completion(model, messages, tools, budget, trace):
        assert not any("idempotency_key" in t["function"]["parameters"]["properties"] for t in tools)
        if state["i"] == crash_at:
            raise Crash
        calls, plan = replies[state["i"]]
        state["i"] += 1
        return SimpleNamespace(content=plan.format(h=last_hash(messages)), tool_calls=calls)
    return completion


class AdapterLoopTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        (self.workspace / "calculate.py").write_text(SOURCE)
        (self.workspace / "test_double.py").write_text(TEST)
        self.addCleanup(self.tmp.cleanup)

    def server(self):
        return open_agent_client(
            sys.executable, "-m", "cleanroom", "mcp-agent-server", "--workspace", str(self.workspace),
            "--trace", str(self.root / "mcp-trace.jsonl"), "--allowed-test", "test_double.py",
            "--local-test-runner")

    async def run_once(self, completion, client_wrapper=None):
        trace = TraceLog(self.root / "adapter-trace.jsonl")
        async with self.server() as client:
            if client_wrapper:
                client = client_wrapper(client)
            async def verify():
                return VerifierFeedback("PASS", "clear")
            return await run_adapter("Fix double()", model="claude-sonnet-5-5", client=client,
                                     run_dir=self.root / "run", trace=trace, budget=RunBudget(120, 10**6),
                                     verify=verify, completion=completion), trace

    async def test_recovers_from_malformed_call_and_adjudicates_citations(self):
        fix = SOURCE.replace("return number", "return number * 2")
        replies = [
            ([call("file_read", {"path": "calculate.py"})], "PLAN:\n1. read\n2. hypothesise\n3. fix\n4. test"),
            ([call("file_read", None, raw='{"path": ')], "PLAN: cite {h}, then fix the file"),  # malformed
            ([call("file_read", {"path": "calculate.py"})], "PLAN: retry after {h}"),
            ([call("file_write", {"path": "calculate.py", "content": fix})], "PLAN: write per {h}"),
            ([call("test_run", {"test_path": "test_double.py"})], "PLAN: run tests after {h}"),
            ([], "PLAN: all done, cited {h}"),
        ]
        feedback, trace = await self.run_once(scripted(replies))
        self.assertEqual(feedback.verdict, "PASS")
        self.assertEqual((self.workspace / "calculate.py").read_text(), fix)
        self.assertEqual((self.workspace / "test_double.py").read_text(), TEST)
        stats = tool_stats(trace.verified_events())
        self.assertEqual((stats["steps"], stats["malformed_rate"], stats["recovery_rate"]), (5, 0.2, 1.0))
        self.assertEqual(stats["accuracy"], 0.8)  # the malformed call is not a correct call
        self.assertFalse(stats["thresholds_met"])  # reported honestly, not rounded up
        events = trace.verified_events()
        self.assertTrue(any(e["event"] == "adapter_plan" for e in events))
        written = [json.loads(line) for line in (self.root / "mcp-trace.jsonl").read_text().splitlines()]
        self.assertEqual([e["fields"]["tool"] for e in written],
                         ["file_read", "file_read", "file_write", "test_run"])  # malformed never reached it

    async def test_forged_or_missing_citation_is_incorrect(self):
        def step(n, code, used, via, text, digest="abcdef012345"):
            return [{"event": "adapter_step", "fields": {"step": n, "result_summary": {
                "error_code": code, "result_hash": digest * 4}}},
                {"event": "adapter_citation", "fields": {"step": n, "used_in_next_plan": used,
                                                         "via": via, "quote": None, "text": text}}]
        events = (step(1, None, True, "hash", "see abcdef01 above")      # genuine
                  + step(2, None, True, "hash", "no citation here")       # flag true, no citation
                  + step(3, None, False, None, "ignored"))                # not used
        self.assertEqual(tool_stats(events)["accuracy"], 1 / 3)
        self.assertIsNone(tool_stats([])["accuracy"])
        no_faults = tool_stats(step(1, None, True, "hash", "abcdef01"))
        self.assertIsNone(no_faults["recovery_rate"])  # N/A, not 100%

    async def test_resume_never_repeats_a_completed_or_uncertain_tool_call(self):
        replies = [
            ([call("file_read", {"path": "calculate.py"})], "PLAN: 1. read 2. fix 3. test"),
            ([call("file_list", {"path": "."})], "PLAN: after {h}"),
            ([call("file_search", {"query": "double"})], "PLAN: after {h}"),
            ([], "PLAN: finished, {h}"),
        ]
        with self.assertRaises((Crash, BaseExceptionGroup)):  # anyio wraps the crash on unwind:  # killed while the model is thinking about step 3
            await self.run_once(scripted(replies, crash_at=2))
        resumed, trace = await self.run_once(scripted(replies[2:]))
        self.assertEqual(resumed.verdict, "PASS")

        class Dies:  # the server acts, then the adapter dies before seeing the reply
            def __init__(self, inner):
                self.inner, self.tools = inner, inner.tools

            async def call(self, name, arguments, **options):
                await self.inner.call(name, arguments, **options)
                raise Crash

        # fresh run directory: crash after the server executed file_write
        (self.root / "run" / "checkpoint.json").unlink()
        (self.root / "mcp-trace.jsonl").unlink()
        (self.root / "adapter-trace.jsonl").unlink()
        write = [call("file_write", {"path": "notes.py", "content": "x = 1\n"})]
        with self.assertRaises((Crash, BaseExceptionGroup)):  # anyio wraps the crash on unwind:
            await self.run_once(scripted([(write, "PLAN: 1. write 2. test")]), client_wrapper=Dies)
        resumed, trace = await self.run_once(scripted([([], "PLAN: stop, {h}")]))
        executed = [json.loads(l)["fields"]["tool"] for l in (self.root / "mcp-trace.jsonl").read_text().splitlines()]
        self.assertEqual(executed, ["file_write"])  # exactly once: the uncertain call was not replayed
        steps = [e["fields"] for e in trace.verified_events() if e["event"] == "adapter_step"]
        self.assertEqual([(s["step"], s["result_summary"]["error_code"]) for s in steps], [(1, "tool_error")])


if __name__ == "__main__":
    unittest.main()
