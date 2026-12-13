"""Host-only bridge: one Unix-socket client <-> one MCP server's stdin/stdout.

Forwards raw bytes. No parsing, no tool logic, no file access. One client per run
session: the first connection closes the listener and removes the socket file, so a
second connection is refused. If the server dies the client is dropped (fail closed);
there is no shared-volume fallback.

    python -m cleanroom.runner.mcp_bridge --socket PATH -- <server command...>
"""

import argparse
import asyncio
import os
import signal
import sys
from pathlib import Path


async def serve(socket_path: Path, command: list[str]) -> int:
    socket_path = Path(socket_path)
    process = await asyncio.create_subprocess_exec(
        *command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, start_new_session=True)
    finished = asyncio.Event()
    accepted = False

    async def pump(reader, writer):
        try:
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
        except (ConnectionError, BrokenPipeError):
            pass
        finally:
            finished.set()

    async def client(reader, writer):
        nonlocal accepted
        if accepted:  # defensive: the listener is already closed after the first accept
            writer.close()
            return
        accepted = True
        listener.close()
        socket_path.unlink(missing_ok=True)
        tasks = [asyncio.create_task(pump(reader, process.stdin)),
                 asyncio.create_task(pump(process.stdout, writer))]
        await finished.wait()
        for task in tasks:
            task.cancel()
        writer.close()

    old = os.umask(0o077)  # socket is created 0700, harness UID only
    try:
        listener = await asyncio.start_unix_server(client, path=str(socket_path))
    finally:
        os.umask(old)
    try:
        await asyncio.wait({asyncio.create_task(finished.wait()),
                            asyncio.create_task(process.wait())}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        listener.close()
        socket_path.unlink(missing_ok=True)
        try:
            os.killpg(process.pid, signal.SIGKILL)  # whole group, with the run
        except ProcessLookupError:
            pass
    return 0 if accepted else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m cleanroom.runner.mcp_bridge")
    parser.add_argument("--socket", type=Path, required=True)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("server command required")
    return asyncio.run(serve(args.socket, command))


if __name__ == "__main__":
    sys.exit(main())
