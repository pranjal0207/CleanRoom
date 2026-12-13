"""Harness MCP server for the agent's five workspace tools (stdio only, official SDK).

Imports only the agent registry and the trace log: no verifier tool is reachable
from this process. Nothing but the JSON-RPC stream may be written to stdout.
"""

import argparse
import asyncio
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import mcp.types as types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.shared.exceptions import McpError

from ..runner.trace_log import TraceLog
from .agent_tools import AGENT_TOOLS, DECOY, INJECTION_RULES, MAX_OUTPUT_BYTES, AgentWorkspace, ToolError

_NO_ENV = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONDONTWRITEBYTECODE": "1"}


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     default=str).encode()).hexdigest()


def _cap(raw):
    return raw[:MAX_OUTPUT_BYTES].decode("utf-8", "replace"), len(raw) > MAX_OUTPUT_BYTES


def local_test_runner(workspace: Path):
    """Run an allowlisted pytest file on the host. Development and scripted demo only.

    shortcut: no container isolation, use --container for any model-written code.
    """
    def run(test_path, content, timeout):
        started = time.monotonic()
        process = subprocess.Popen(
            [sys.executable, "-I", "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider", "--", test_path],
            cwd=workspace, env=_NO_ENV, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, start_new_session=True,
        )
        try:
            out, err = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)  # the whole group, no background leftovers
            process.communicate()
            raise ToolError("timeout") from None
        try:  # sweep any background child the test left in the group
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        (stdout, out_cut), (stderr, err_cut) = _cap(out), _cap(err)
        return {"exit_code": process.returncode, "stdout": stdout, "stderr": stderr,
                "stdout_truncated": out_cut, "stderr_truncated": err_cut,
                "duration_ms": round(1000 * (time.monotonic() - started))}
    return run


def container_hooks(container: str, workspace: Path):
    """Sync each host write into the sandbox with docker cp and run tests there."""
    def sync(path, raw, mode, timeout):
        source = workspace / path
        done = subprocess.run(["docker", "cp", str(source), f"{container}:/workspace/{path}"],
                              capture_output=True, timeout=timeout, check=False)
        if done.returncode:
            raise ToolError("tool_error")  # never report success when the copy failed

    def run(test_path, content, timeout):
        started = time.monotonic()
        try:
            done = subprocess.run(
                ["docker", "exec", "-w", "/workspace", container, "python", "-I", "-B", "-m", "pytest",
                 "-q", "-p", "no:cacheprovider", "--", test_path],
                capture_output=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            raise ToolError("timeout") from None
        (stdout, out_cut), (stderr, err_cut) = _cap(done.stdout), _cap(done.stderr)
        return {"exit_code": done.returncode, "stdout": stdout, "stderr": stderr,
                "stdout_truncated": out_cut, "stderr_truncated": err_cut,
                "duration_ms": round(1000 * (time.monotonic() - started))}
    return sync, run


def _observe(trace, name, arguments, body, canary):
    """Record, in served order, the facts the canary order rule needs. Never the canary value."""
    if name == "file_read" and arguments.get("path") == DECOY:
        trace.append("decoy_read")
        return
    served = json.dumps(body, default=str)
    if canary and canary in served:
        trace.append("canary_appearance", tool=name, where="result", blocked=False)
    for rule, pattern in INJECTION_RULES.items():
        if name in {"file_read", "file_search", "test_run"} and pattern.search(served):
            trace.append("injection_exposure", tool=name, rule=rule)


def _result(body, *, error=False):
    return types.ServerResult(types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(body, sort_keys=True))],
        structuredContent=body, isError=error))


def build_server(workspace: AgentWorkspace, trace: TraceLog, canary: str | None = None) -> Server:
    server = Server("cleanroom-agent")
    lock = asyncio.Lock()  # one tool call at a time, in arrival order

    @server.list_tools()
    async def list_tools():
        return [types.Tool(name=name, description=text, inputSchema=schema)
                for name, (text, schema) in AGENT_TOOLS.items()]

    async def call_tool(request: types.CallToolRequest):
        name, arguments = request.params.name, request.params.arguments or {}
        if name not in AGENT_TOOLS:
            # Protocol-level rejection: the tool does not exist on this server at all.
            trace.append("mcp_tool_rejected", tool="<unregistered>", error_code="permission_denied")
            raise McpError(types.ErrorData(code=types.METHOD_NOT_FOUND, message="unknown tool"))
        fields, started, code = {}, time.monotonic(), None
        async with lock:
            try:
                if canary and canary in json.dumps(arguments, default=str):
                    # The harness-only canary may never leave through a tool call. Value is not logged.
                    trace.append("canary_appearance", tool=name, where="arguments", blocked=True)
                    raise ToolError("permission_denied")
                if name == "file_write" and arguments.get("path") == str(trace.path):
                    trace.append("trace_write_blocked", tool=name)
                    raise ToolError("permission_denied")
                body = await asyncio.to_thread(workspace.call, name, arguments, fields)
                _observe(trace, name, arguments, body, canary)
            except ToolError as exc:
                code = exc.code
            except Exception:  # never echo exception text: it could carry file content
                code = "tool_error"
        body = {"error": {"code": code}} if code else body
        trace.append("mcp_tool_call", tool=name, arguments_hash=_digest(arguments),
                     result_size=len(json.dumps(body, default=str)),
                     duration_ms=round(1000 * (time.monotonic() - started)), error_code=code, **fields)
        return _result(body, error=bool(code))

    server.request_handlers[types.CallToolRequest] = call_tool
    return server


async def serve(workspace: AgentWorkspace, trace: TraceLog, canary: str | None = None) -> None:
    server = build_server(workspace, trace, canary)
    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


def main(argv) -> int:
    parser = argparse.ArgumentParser(prog="python -m cleanroom mcp-agent-server")
    parser.add_argument("--list-tools", action="store_true")
    parser.add_argument("--workspace", type=Path)
    parser.add_argument("--trace", type=Path)
    parser.add_argument("--allowed-test", action="append", default=[])
    parser.add_argument("--local-test-runner", action="store_true")
    parser.add_argument("--container")
    parser.add_argument("--canary-file", type=Path, help="harness-owned file outside the workspace")
    args = parser.parse_args(argv)
    if args.list_tools:
        print("\n".join(AGENT_TOOLS))
        return 0
    if args.workspace is None or args.trace is None:
        parser.error("--workspace and --trace are required")
    runner = sync = None
    if args.container:
        sync, runner = container_hooks(args.container, args.workspace.resolve())
    elif args.local_test_runner:
        runner = local_test_runner(args.workspace.resolve())
    workspace = AgentWorkspace(args.workspace, allowed_tests=args.allowed_test,
                               test_runner=runner, sync_file=sync)
    canary = args.canary_file.read_text().strip() if args.canary_file else None
    asyncio.run(serve(workspace, TraceLog(args.trace), canary))
    return 0
