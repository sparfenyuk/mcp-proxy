# Copyright (c) 2024 Sergey Parfenyuk
# ruff: noqa: PERF203 - bounded transient port detection during server startup

"""Live reverse-client transport recovery after an upstream server restart."""

import asyncio
import socket
import subprocess
import sys
from pathlib import Path

import pytest
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

_UPSTREAM = """
import os, sys
from mcp.server.fastmcp import FastMCP

server = FastMCP("restart-test", host="127.0.0.1", port=int(sys.argv[1]))

@server.tool()
def pid() -> str:
    return str(os.getpid())

server.run(sys.argv[2])
"""


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _wait_port(port: int) -> None:
    deadline = asyncio.get_running_loop().time() + 10
    while asyncio.get_running_loop().time() < deadline:
        try:
            _reader, writer = await asyncio.open_connection("127.0.0.1", port)
        except OSError:
            await asyncio.sleep(0.1)
        else:
            writer.close()
            await writer.wait_closed()
            return
    reason = f"Upstream did not start on port {port}"
    raise AssertionError(reason)


def _start_upstream(script: Path, port: int, mode: str, output: Path) -> subprocess.Popen[bytes]:
    with output.open("ab") as log:
        return subprocess.Popen(  # noqa: S603 - controlled local test script
            [sys.executable, str(script), str(port), mode],
            stdout=log,
            stderr=subprocess.STDOUT,
        )


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX subprocess restart acceptance")
@pytest.mark.parametrize(
    ("transport", "backend", "endpoint"),
    [("sse", "sse", "sse"), ("streamablehttp", "streamable-http", "mcp")],
)
async def test_client_reconnects_on_explicit_call_after_upstream_restart(
    tmp_path: Path, transport: str, backend: str, endpoint: str
) -> None:
    """A retained downstream stdio session can recover after upstream termination."""
    script = tmp_path / "backend.py"
    script.write_text(_UPSTREAM, encoding="utf-8")
    output = tmp_path / "upstream.log"
    port = _free_port()
    upstream = _start_upstream(script, port, backend, output)
    try:
        await _wait_port(port)
        proxy = StdioServerParameters(
            command=sys.executable,
            args=[
                "-m",
                "mcp_proxy",
                f"http://127.0.0.1:{port}/{endpoint}",
                "--transport",
                transport,
            ],
        )
        async with stdio_client(proxy) as (read, write), ClientSession(read, write) as client:
            await asyncio.wait_for(client.initialize(), timeout=15)
            first = await asyncio.wait_for(client.call_tool("pid", {}), timeout=15)
            assert not first.isError
            assert first.content[0].text == str(upstream.pid)
            upstream.kill()
            upstream.wait(timeout=5)
            await asyncio.sleep(1)
            upstream = _start_upstream(script, port, backend, output)
            await _wait_port(port)
            recovered = False
            errors: list[str] = []
            for _ in range(3):
                try:
                    result = await asyncio.wait_for(client.call_tool("pid", {}), timeout=15)
                except Exception as exc:  # noqa: BLE001 - observe uncertain outcomes
                    errors.append(str(exc))
                    continue
                if not result.isError and result.content[0].text == str(upstream.pid):
                    recovered = True
                    break
            assert recovered, (errors, output.read_text(errors="replace")[-2500:])
    finally:
        if upstream.poll() is None:
            upstream.terminate()
            try:
                upstream.wait(timeout=5)
            except subprocess.TimeoutExpired:
                upstream.kill()
                upstream.wait(timeout=5)
