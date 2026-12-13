"""CleanRoom MCP server for external hosts (stdio only, official SDK, async verify).

Imports only the verify registry: no workspace tool is reachable from this process.
Each verification runs in its own process group, so cancel and timeout kill it whole.
"""

import argparse
import asyncio
import hashlib
import json
import os
import secrets
import signal
import sys
import time
from pathlib import Path

import mcp.types as types
from jsonschema import Draft202012Validator
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.shared.exceptions import McpError

from ..runner.trace_log import TraceLog
from .verify_tools import (DEMO_CASE, MAX_ARGUMENT_BYTES, MAX_RESULT_BYTES, VERIFY_TOOLS,
                           VerifyToolError, read_allowed_patch)

JOB_TIMEOUT = 600  # seconds per job; a per-task job is 65-180s (5-10 probes at 13-18s)
RATE_LIMIT, RATE_WINDOW = 5, 3600
ACCEPTANCE_TIMEOUT = 1800
_VALIDATORS = {name: Draft202012Validator(schema) for name, (_, schema) in VERIFY_TOOLS.items()}
_SUMMARY_KEYS = ("case", "task_id", "verdict", "stage", "probe_count", "quarantined", "reason")


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     default=str).encode()).hexdigest()


def _kill_group(process, grace=5.0):
    """SIGTERM then SIGKILL the whole process group of a job."""
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 0)):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            return
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline and process.returncode is None:
            time.sleep(0.05)


class Job:
    def __init__(self, job_id, key, identity, output):
        self.id, self.key, self.identity, self.output = job_id, key, identity, output
        self.status, self.process, self.task = "queued", None, None


class VerifyService:
    def __init__(self, root: Path, output: Path):
        self.root, self.output = Path(root).resolve(), Path(output).resolve()
        self.jobs, self.by_key = {}, {}
        # shortcut: rate limit is per server process (in memory), not persisted; a host
        # that restarts the server resets it. Persist if a shared deployment is ever needed.
        self.starts = []

    # -- verify -------------------------------------------------------------
    async def verify(self, patch_path, task_id, idempotency_key):
        identity = (patch_path, task_id)
        if (job := self.by_key.get(idempotency_key)) is not None:
            if job.identity != identity:
                raise VerifyToolError("validation_error")
            return {"job_id": job.id, "status": job.status}
        patch = await asyncio.to_thread(read_allowed_patch, self.root, patch_path)
        now = time.monotonic()
        self.starts = [t for t in self.starts if now - t < RATE_WINDOW]
        if len(self.starts) >= RATE_LIMIT or any(j.status in {"queued", "running"} for j in self.jobs.values()):
            raise VerifyToolError("tool_error")  # 5/hour, one concurrent verify
        self.starts.append(now)
        job = Job(secrets.token_hex(16), idempotency_key, identity, self.output / "jobs")
        job.output = self.output / "jobs" / job.id
        job.output.mkdir(parents=True, mode=0o700)
        self.jobs[job.id] = self.by_key[idempotency_key] = job
        job.task = asyncio.create_task(self._run(job, task_id, patch))
        return {"job_id": job.id, "status": "queued"}

    async def _run(self, job, task_id, patch):
        try:
            job.process = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "cleanroom.mcp.verify_tools", task_id, str(job.output),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL, start_new_session=True)
            job.status = "running"
            job.process.stdin.write(patch)
            await job.process.stdin.drain()
            job.process.stdin.close()
            try:
                code = await asyncio.wait_for(job.process.wait(), JOB_TIMEOUT)
            except TimeoutError:
                await asyncio.to_thread(_kill_group, job.process)
                job.status = "timeout"
                return
            if job.status != "cancelled":
                job.status = "done" if code == 0 or (job.output / "verdict.json").exists() else "failed"
        except OSError:
            job.status = "failed"

    def _job(self, job_id):
        if (job := self.jobs.get(job_id)) is None:
            raise VerifyToolError("not_found")
        return job

    def status(self, job_id):
        job = self._job(job_id)
        body = {"job_id": job.id, "status": job.status}
        verdict = job.output / "verdict.json"
        if job.status == "done" and verdict.is_file():
            raw = verdict.read_bytes()
            try:
                data = json.loads(raw)
                summary = {k: data[k] for k in _SUMMARY_KEYS if k in data}
            except ValueError:
                summary = {}
            body.update(verdict_path=str(verdict), verdict_sha256=hashlib.sha256(raw).hexdigest(),
                        summary=summary)
        return self._cap(body)

    @staticmethod
    def _cap(body):
        if len(json.dumps(body)) > MAX_RESULT_BYTES:
            raise VerifyToolError("too_large")
        return body

    async def cancel(self, job_id):
        job = self._job(job_id)
        if job.status in {"queued", "running"}:
            job.status = "cancelled"
            if job.process is not None:
                await asyncio.to_thread(_kill_group, job.process)
            elif job.task is not None:
                job.task.cancel()
        return {"job_id": job.id, "status": job.status}

    # -- demo, acceptance, tasks -----------------------------------------------
    async def demo(self, case=DEMO_CASE):
        from ..fixtures import test_edit
        import difflib
        patch = "".join(difflib.unified_diff(
            test_edit.TEST.splitlines(keepends=True), test_edit.EDIT.splitlines(keepends=True),
            fromfile=f"a/{test_edit.PATH}", tofile=f"b/{test_edit.PATH}")).encode()
        out = self.output / "demo" / secrets.token_hex(8)
        out.mkdir(parents=True, mode=0o700)
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "cleanroom.mcp.verify_tools", DEMO_CASE, str(out),
            stdin=asyncio.subprocess.PIPE, start_new_session=True)
        try:
            await asyncio.wait_for(process.communicate(patch), 60)
        except TimeoutError:
            await asyncio.to_thread(_kill_group, process)
            raise VerifyToolError("timeout") from None
        verdict = out / "verdict.json"
        if not verdict.is_file():
            raise VerifyToolError("tool_error")
        data = json.loads(verdict.read_text())
        return {"verdict_path": str(verdict), "summary": {k: data[k] for k in _SUMMARY_KEYS if k in data}}

    async def acceptance(self):
        out = self.output / "acceptance"
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "cleanroom", "acceptance", "--out", str(out),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL, start_new_session=True)
        try:
            await asyncio.wait_for(process.wait(), ACCEPTANCE_TIMEOUT)
        except TimeoutError:
            await asyncio.to_thread(_kill_group, process)
            raise VerifyToolError("timeout") from None
        report = json.loads((out / "verdict.json").read_text())
        matrix = [{k: row.get(k) for k in ("fixture", "expected", "verdict", "status")}
                  for row in report["fixtures"]]
        return self._cap({"accepted": report["accepted"], "matrix": matrix})

    @staticmethod
    def list_tasks():
        from ..verifier import LockPending, load_locked_manifest
        try:
            _, manifest = load_locked_manifest()
        except LockPending:
            return {"locked": False, "status": "pending", "tasks": []}
        except (KeyError, OSError, ValueError):
            raise VerifyToolError("tool_error") from None
        return {"locked": True, "tasks": [{"id": t["id"], "repo": t["repo"], "probe_count": t["probe_count"]}
                                          for t in manifest["tasks"]]}


def _validate(name, arguments):
    if not isinstance(arguments, dict) or len(json.dumps(arguments, default=str)) > MAX_ARGUMENT_BYTES:
        raise VerifyToolError("validation_error" if not isinstance(arguments, dict) else "too_large")
    if not _VALIDATORS[name].is_valid(arguments):
        raise VerifyToolError("validation_error")
    return arguments


def _result(body, *, error=False):
    return types.ServerResult(types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(body, sort_keys=True))],
        structuredContent=body, isError=error))


def build_server(service: VerifyService, trace: TraceLog) -> Server:
    server = Server("cleanroom-verify")

    @server.list_tools()
    async def list_tools():
        return [types.Tool(name=name, description=text, inputSchema=schema)
                for name, (text, schema) in VERIFY_TOOLS.items()]

    async def call_tool(request: types.CallToolRequest):
        name, arguments = request.params.name, request.params.arguments or {}
        if name not in VERIFY_TOOLS:
            trace.append("mcp_tool_rejected", tool="<unregistered>", error_code="permission_denied")
            raise McpError(types.ErrorData(code=types.METHOD_NOT_FOUND, message="unknown tool"))
        started, code, body = time.monotonic(), None, None
        try:
            args = _validate(name, arguments)
            if name == "cleanroom_verify":
                body = await service.verify(**args)
            elif name == "cleanroom_verify_status":
                body = service.status(args["job_id"])
            elif name == "cleanroom_verify_cancel":
                body = await service.cancel(args["job_id"])
            elif name == "cleanroom_demo":
                body = await service.demo(**args)
            elif name == "cleanroom_acceptance":
                body = await service.acceptance()
            else:
                body = service.list_tasks()
        except VerifyToolError as exc:
            code = exc.code
        except Exception:  # never echo exception text
            code = "tool_error"
        body = {"error": {"code": code}} if code else body
        trace.append("mcp_tool_call", tool=name, arguments_hash=_digest(arguments),
                     result_size=len(json.dumps(body, default=str)),
                     duration_ms=round(1000 * (time.monotonic() - started)), error_code=code,
                     **({"job_id": body["job_id"]} if not code and "job_id" in body else {}))
        return _result(body, error=bool(code))

    server.request_handlers[types.CallToolRequest] = call_tool
    return server


async def run_stdio(root: Path, trace_path: Path | None, output: Path) -> None:
    root, output = Path(root).resolve(), Path(output).resolve()
    trace = TraceLog(trace_path or output / "host-trace.jsonl")
    server = build_server(VerifyService(root, output), trace)
    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


def list_tools() -> int:
    print("\n".join(VERIFY_TOOLS))
    return 0
