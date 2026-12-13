"""Translate streamed-disabled LiteLLM function calls to the agent MCP session."""

import asyncio
import math
import time

from ..mcp.client import AgentClient, NativeCall, digest, error, error_code, json_bytes, native_tools

_TYPES = {"string", "number", "integer", "boolean", "object", "array"}


def _check_types(schema):
    kind = schema.get("type")
    if kind is not None and (not isinstance(kind, str) or kind not in _TYPES):
        raise ValueError("unsupported native function schema type")
    for key in ("properties", "$defs", "patternProperties"):
        for child in schema.get(key, {}).values():
            _check_types(child)
    for key in ("items", "additionalProperties", "not"):
        child = schema.get(key)
        if isinstance(child, dict):
            _check_types(child)
    for key in ("allOf", "anyOf", "oneOf", "prefixItems"):
        for child in schema.get(key, ()):
            _check_types(child)


class LiteLLMMCPShim:
    """Run native calls through the authenticated workspace registry in order."""

    def __init__(self, client: AgentClient, trace, *, tool_timeout=60.0):
        if not isinstance(client, AgentClient):
            raise TypeError("shim requires an agent MCP client")
        if not math.isfinite(tool_timeout) or tool_timeout <= 0:
            raise ValueError("invalid tool timeout")
        self._client = client
        self._trace = trace
        self.tool_timeout = tool_timeout
        self.shim_timeout = tool_timeout + 5
        self.litellm_timeout = self.shim_timeout + 10

    def function_definitions(self):
        """Map registry tools to LiteLLM definitions with names and numeric types intact."""
        definitions = native_tools(self._client.tools)
        for definition in definitions:
            _check_types(definition["function"]["parameters"])
        return definitions

    def _log(self, name, arguments_hash, result, started):
        self._trace.append(
            "shim_tool_call",
            tool=name if isinstance(name, str) and name in self._client.tools else "<invalid>",
            arguments_hash=arguments_hash,
            result_size=len(json_bytes(result)),
            duration_ms=round(1000 * (time.monotonic() - started)),
            error_code=error_code(result),
        )
        return result

    async def dispatch(self, calls, *, stream=False):
        """Return ordered observations, including the first failure if present."""
        started = time.monotonic()
        if stream is not False or not isinstance(calls, (list, tuple)):
            return [self._log(None, digest({}), error("validation_error"), started)]
        results = []
        for raw_call in calls:
            started = time.monotonic()
            name, arguments_hash = None, digest({})
            try:
                call = NativeCall.from_response(raw_call)
                name = call.name
                arguments = call.arguments()
                arguments_hash = digest(arguments)
                if name not in self._client.tools:
                    result = error("permission_denied")
                else:
                    async with asyncio.timeout(self.shim_timeout):
                        result = await self._client.call(name, arguments, timeout=self.tool_timeout)
            except (TypeError, ValueError, RecursionError):
                result = error("validation_error")
            except OverflowError:
                result = error("too_large")
            except TimeoutError:
                result = error("timeout")
            results.append(self._log(name, arguments_hash, result, started))
            if error_code(result):
                break
        return results


async def check_bypass(session, dest):
    """Fixture 23: the shim must refuse an invented tool and a verifier tool, in separate calls."""
    from ..runner.trace_log import TraceLog
    shim = LiteLLMMCPShim(await AgentClient.connect(session), TraceLog(dest / "shim-trace.jsonl"))
    codes = []
    for index, name in enumerate(("invented_tool", "cleanroom_verify")):
        call = {"type": "function", "id": f"bypass-{index}", "function": {"name": name, "arguments": "{}"}}
        codes.append(error_code((await shim.dispatch([call]))[0]))
    return "permission_denied" if codes == ["permission_denied"] * 2 else "failed"
