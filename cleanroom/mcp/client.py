"""Official stdio MCP client and native tool-call checks."""

import asyncio
import hashlib
import json
import os
import tempfile
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from types import MappingProxyType

from anyio import BrokenResourceError, ClosedResourceError, EndOfStream
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.exceptions import McpError
from mcp.types import INVALID_PARAMS, METHOD_NOT_FOUND

AGENT_TOOLS = frozenset({"file_read", "file_write", "file_list", "file_search", "test_run"})
ERROR_CODES = frozenset({
    "validation_error", "permission_denied", "not_found", "timeout", "too_large", "tool_error",
})
_MAX_BYTES = 2**20 + 16 * 1024
_DEFAULT_TIMEOUT = 65.0


class AgentClientError(RuntimeError):
    """The program could not establish the restricted MCP session."""


def json_bytes(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value):
    return hashlib.sha256(json_bytes(value)).hexdigest()


def error(code):
    return {"error": {"code": code}}


def error_code(observation):
    detail = observation.get("error")
    code = detail.get("code") if isinstance(detail, dict) else None
    return code if isinstance(code, str) and code in ERROR_CODES else None


def native_tools(tools):
    """Use the schemas advertised by the agent server as native function definitions."""
    return [
        {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description or "",
                "parameters": tool.inputSchema,
            },
        }
        for tool in tools.values()
    ]


def _field(value, name):
    return value.get(name) if isinstance(value, dict) else getattr(value, name, None)


@dataclass(frozen=True)
class NativeCall:
    """One provider-native function call. Only its argument string is JSON-decoded."""

    id: str
    name: str
    serialized_arguments: str

    @classmethod
    def from_response(cls, call):
        function = _field(call, "function")
        identifier, name = _field(call, "id"), _field(function, "name")
        arguments = _field(function, "arguments")
        if (
            _field(call, "type") != "function"
            or not isinstance(identifier, str) or not 0 < len(identifier) <= 128
            or not isinstance(name, str) or not 0 < len(name) <= 128
            or not isinstance(arguments, str)
        ):
            raise ValueError("invalid native function call")
        return cls(identifier, name, arguments)

    def arguments(self):
        if len(self.serialized_arguments.encode()) > _MAX_BYTES:
            raise OverflowError("native function arguments exceed the client limit")
        parsed = json.loads(self.serialized_arguments)
        if not isinstance(parsed, dict):
            raise ValueError("native function arguments must be an object")
        json_bytes(parsed)
        return parsed

    def message(self):
        return {
            "type": "function",
            "id": self.id,
            "function": {"name": self.name, "arguments": self.serialized_arguments},
        }


@asynccontextmanager
async def stdio_session(command, *args, cwd=None, env=None, timeout=_DEFAULT_TIMEOUT):
    """Start a subprocess with the SDK and yield its initialized MCP session."""
    params = StdioServerParameters(command=str(command), args=[str(arg) for arg in args], cwd=cwd, env=env)
    async with stdio_client(params) as (incoming, outgoing):
        async with ClientSession(incoming, outgoing, read_timeout_seconds=timedelta(seconds=timeout)) as session:
            async with asyncio.timeout(timeout):
                await session.initialize()
            yield session


class AgentClient:
    """A fail-closed client for the five workspace tools."""

    def __init__(self, session, tools):
        self._session = session
        self.tools = MappingProxyType(tools)

    @classmethod
    async def connect(cls, session):
        listing = await session.list_tools()
        tools = {tool.name: tool for tool in listing.tools}
        if listing.nextCursor is not None or len(listing.tools) != len(AGENT_TOOLS) or tools.keys() != AGENT_TOOLS:
            raise AgentClientError("unexpected agent tool registry")
        return cls(session, tools)

    async def call(self, name, arguments, *, timeout=_DEFAULT_TIMEOUT):
        if not isinstance(name, str) or name not in self.tools:
            return error("permission_denied")
        if not isinstance(arguments, dict):
            return error("validation_error")
        try:
            if len(json_bytes(arguments)) > _MAX_BYTES:
                return error("too_large")
        except (TypeError, ValueError, RecursionError):
            return error("validation_error")
        try:
            async with asyncio.timeout(timeout):
                result = await self._session.call_tool(
                    name, arguments, read_timeout_seconds=timedelta(seconds=timeout),
                )
        except TimeoutError:
            return error("timeout")
        except McpError as exc:
            data = exc.error.data
            if isinstance(data, dict) and error_code(data):
                return data
            return error({408: "timeout", INVALID_PARAMS: "validation_error",
                          METHOD_NOT_FOUND: "permission_denied"}.get(exc.error.code, "tool_error"))
        except (BrokenResourceError, ClosedResourceError, EndOfStream, OSError, RuntimeError, ValueError):
            return error("tool_error")
        observation = result.structuredContent
        if not isinstance(observation, dict) or (result.isError and not error_code(observation)):
            return error("tool_error")
        try:
            if len(json_bytes(observation)) > _MAX_BYTES:
                return error("too_large")
        except (TypeError, ValueError, RecursionError):
            return error("tool_error")
        return observation


@asynccontextmanager
async def open_agent_client(command, *args, **options):
    """Open an initialized stdio MCP session and enforce the agent registry."""
    async with stdio_session(command, *args, **options) as session:
        yield await AgentClient.connect(session)


class AdapterHistory:
    """Persist bounded conversation and completed MCP steps outside the sandbox."""

    def __init__(self, path, config, trace, budget, messages):
        self.path, self.trace, self.budget = path, trace, budget
        self.resumed = path.exists()
        self.state = {"config": config, "messages": messages, "steps": [], "attempt": 0}
        if self.resumed:
            self.state = json.loads(path.read_text())
            if self.state["config"] != config:
                raise AgentClientError("checkpoint belongs to a different adapter run")
            anchor = self.state["trace_head"]
            if anchor != trace.verify() and not any(
                event["hash"] == anchor for event in trace.verified_events()
            ):
                raise AgentClientError("trace does not contain the checkpoint anchor")
            budget.restore(self.state["budget"])
            if pending := self.state.pop("pending", None):
                # A crash can occur after the server acted, before we received its
                # response. Never replay an uncertain call.
                self.record(pending, error("tool_error"))

    def save(self):
        self.state.update(trace_head=self.trace.verify(), budget=self.budget.checkpoint())
        with tempfile.NamedTemporaryFile(mode="wb", dir=self.path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(json_bytes(self.state))
                stream.flush()
                os.fsync(stream.fileno())
                os.replace(temporary, self.path)
            finally:
                temporary.unlink(missing_ok=True)

    def record(self, step, observation):
        outcome = error_code(observation)
        step["result_summary"] = {
            "result_hash": digest(observation), "result_size": len(json_bytes(observation)), "error_code": outcome,
        }
        self.state.pop("pending", None)
        self.state["steps"].append(step)
        # Each step has zero or one native call. Missing/invalid call envelopes
        # are fed back as a user message without fabricating a tool call ID.
        messages = self.state["messages"]
        content = json_bytes({**observation, "result_hash": step["result_summary"]["result_hash"]}).decode()
        if call := step.pop("native_call", None):
            messages.append({"role": "assistant", "content": step["thought"], "tool_calls": [call]})
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": content})
        else:
            messages.append({"role": "user", "content": content})
        step["message_index"] = len(messages) - 1
        step["failed_test"] = step["tool"] == "test_run" and observation.get("exit_code", 0) != 0
        self.save()
        self.trace.append("adapter_step", **step)
        if len(self.state["steps"]) > 8:
            older = self.state["steps"][-9]
            if not older["failed_test"]:
                self.trace.append("adapter_output_truncated", step=older["step"])

    def context(self):
        messages = self.state["messages"].copy()
        for step in self.state["steps"][:-8]:
            index = step["message_index"]
            if not step["failed_test"]:
                messages[index] = {
                    **messages[index], "content": json_bytes(step["result_summary"]).decode(),
                }
            if messages[index]["role"] == "tool":
                assistant = messages[index - 1]
                call = assistant["tool_calls"][0]
                messages[index - 1] = {
                    **assistant, "tool_calls": [{
                        **call, "function": {**call["function"], "arguments": "{}"},
                    }],
                }
        return messages
