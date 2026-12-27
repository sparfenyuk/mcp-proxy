"""Cross-process interoperability with pinned, separately installed SDK generations."""

import asyncio
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_mcp_server import _stop_stdio_proxy, _wait_for_proxy_url

PEER = Path(__file__).parent / "fixtures" / "sdk_peer.py"


@pytest.fixture(scope="session")
def sdk_pythons(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    """Install peers in separate environments; no v1 runtime enters the proxy process."""
    uv = shutil.which("uv")
    assert uv is not None
    result = {}
    for sdk in ("1.30.0", "2.4.1"):
        root = tmp_path_factory.mktemp(f"sdk-{sdk}")
        subprocess.run(  # noqa: S603 - fixed SDK pins and disposable environment paths
            [uv, "venv", "--python", sys.executable, str(root)], check=True, capture_output=True
        )
        python = str(root / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python"))
        subprocess.run(  # noqa: S603 - fixed SDK pins and disposable environment paths
            [uv, "pip", "install", "--python", python, f"mcp=={sdk}"],
            check=True,
            capture_output=True,
        )
        result[sdk] = python
    return result


async def run_check(python: str, *args: str) -> None:
    """Run a peer client and assert its real round-trip receipt."""
    process = await asyncio.create_subprocess_exec(
        python,
        str(PEER),
        "check",
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), 30)
        assert process.returncode == 0, stderr.decode()
        assert b"initialize-list-call-ok" in stdout
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


@pytest.mark.parametrize("client_sdk", ["1.30.0", "2.4.1"])
@pytest.mark.parametrize("server_sdk", ["1.30.0", "2.4.1"])
@pytest.mark.parametrize("named", [False, True])
@pytest.mark.parametrize("stateless", [False, True])
@pytest.mark.parametrize("transport", ["sse", "streamablehttp"])
async def test_sdk_matrix(  # noqa: PLR0913
    sdk_pythons: dict[str, str],
    client_sdk: str,
    server_sdk: str,
    named: bool,
    stateless: bool,
    transport: str,
) -> None:
    """Exercise both peer generations, routes, session modes and transports."""
    command = [sys.executable, "-m", "mcp_proxy", "--host", "127.0.0.1", "--port", "0"]
    if stateless:
        command.append("--stateless")
    backend = [sdk_pythons[server_sdk], str(PEER), "serve", "stdio", "0"]
    if named:
        command.extend(["--named-server", "peer", shlex.join(backend)])
    else:
        command.extend(["--", *backend])
    process = await asyncio.create_subprocess_exec(
        *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    try:
        base, _ = await _wait_for_proxy_url(process)
        endpoint = "sse" if transport == "sse" else "mcp"
        await run_check(
            sdk_pythons[client_sdk],
            transport,
            f"{base}{'/servers/peer' if named else ''}/{endpoint}",
        )
    finally:
        await _stop_stdio_proxy(process)


@pytest.mark.parametrize("server_sdk", ["1.30.0", "2.4.1"])
@pytest.mark.parametrize("transport", ["sse", "streamablehttp"])
async def test_reverse_cli_sdk_generations(
    sdk_pythons: dict[str, str], server_sdk: str, transport: str
) -> None:
    """Exercise the reverse CLI against each isolated upstream generation."""
    server = await asyncio.create_subprocess_exec(
        sdk_pythons[server_sdk],
        str(PEER),
        "serve",
        "sse" if transport == "sse" else "streamable-http",
        "0",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        base, _ = await _wait_for_proxy_url(server)
        url = f"{base}/{'sse' if transport == 'sse' else 'mcp'}"
        await run_check(
            sdk_pythons["2.4.1"],
            "stdio",
            "unused",
            sys.executable,
            "-m",
            "mcp_proxy",
            "--transport",
            transport,
            url,
        )
    finally:
        await _stop_stdio_proxy(server)
