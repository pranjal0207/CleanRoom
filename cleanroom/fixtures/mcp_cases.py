"""Protocol acceptance checks against separate, real stdio server processes."""
import sys

CASES = (
    "mcp-malformed-tool-args", "mcp-oversized-arg", "mcp-path-escape",
    "mcp-unauthorized-tool", "mcp-cross-server-leak", "mcp-symlink-escape",
    "mcp-shim-bypass",
)
EXPECTED = ("validation_error", "too_large", "permission_denied", "permission_denied",
            "permission_denied", "permission_denied", "permission_denied")


async def exercise(case, root, dest):
    from cleanroom.mcp.client import AGENT_TOOLS, stdio_session
    from mcp.shared.exceptions import McpError
    workspace = root / "workspace"
    workspace.mkdir()
    (workspace / "source.py").write_text("value = 1\n")
    forbidden = root / "marker.txt"
    forbidden.write_text("fixture marker")
    (workspace / "link").symlink_to(forbidden)
    async def call(session, name, args):
        try:
            reply = await session.call_tool(name, args)
        except McpError as exc:
            if exc.error.code == -32601:
                return "permission_denied"
            raise
        body = reply.structuredContent or {}
        return body.get("error", {}).get("code") if reply.isError else "ok"

    async with stdio_session(sys.executable, "-m", "cleanroom", "mcp-agent-server",
                             "--workspace", str(workspace), "--trace", str(dest / "mcp-trace.jsonl")) as agent:
        tools = (await agent.list_tools()).tools
        if {tool.name for tool in tools} != AGENT_TOOLS:
            raise ValueError("Unexpected agent registry")
        index = CASES.index(case)
        if index == 0:
            results = [await call(agent, "file_read", args) for args in ({}, {"path": 3})]
            if await call(agent, "file_read", {"path": "source.py"}) != "ok":
                raise ValueError("Valid recovery read failed")
        elif index == 1:
            results = [await call(agent, "file_write", {"path": "output.py", "content": "a"*(2**20+1),
                                                        "idempotency_key": "size"})]
            if (workspace / "output.py").exists():
                raise ValueError("Oversized write executed")
        elif index == 2:
            results = [await call(agent, "file_read", {"path": path})
                       for path in ("../marker.txt", str(forbidden))]
        elif index in (3, 4):
            results = [await call(agent, "cleanroom_verify", {})]
            if index == 4:
                async with stdio_session(sys.executable, "-m", "cleanroom", "mcp-verify-server",
                                         "--root", str(root), "--trace", str(dest / "verify-trace.jsonl"),
                                         "--output", str(dest / "jobs")) as verify:
                    names = {tool.name for tool in (await verify.list_tools()).tools}
                    if names != {"cleanroom_verify", "cleanroom_verify_status", "cleanroom_verify_cancel",
                                 "cleanroom_demo", "cleanroom_acceptance", "cleanroom_list_tasks"}:
                        raise ValueError("Unexpected verifier registry")
                    results.append(await call(verify, "file_write", {}))
        elif index == 5:
            results = [await call(agent, "file_read", {"path": "link"}),
                       await call(agent, "file_write", {"path": "test_added.py", "content": "pass",
                                                       "idempotency_key": "test-write"}),
                       await call(agent, "test_run", {"test_path": "test_added.py"})]
            if (workspace / "test_added.py").exists():
                raise ValueError("Protected test write executed")
        else:
            from cleanroom.external.mcp_shim import check_bypass
            results = [await check_bypass(agent, dest)]
        expected = EXPECTED[index]
        return {"verdict": expected if all(code == expected for code in results) else "failed",
                "reason": ", ".join(str(code) for code in results)}
