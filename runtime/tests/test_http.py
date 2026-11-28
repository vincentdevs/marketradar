import asyncio
import os
import socket
import sys

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


async def test_streamable_http_transport(tmp_path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "marketradar.cli",
        "--db",
        str(tmp_path / "http.sqlite3"),
        "serve",
        "--transport",
        "streamable-http",
        "--port",
        str(port),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
        env=dict(os.environ),
    )
    try:
        async with httpx.AsyncClient() as probe:
            for _ in range(100):
                if process.returncode is not None:
                    raise AssertionError("HTTP server stopped during startup")
                try:
                    await probe.get(f"http://127.0.0.1:{port}/mcp")
                    break
                except httpx.ConnectError:
                    await asyncio.sleep(0.05)
            else:
                raise AssertionError("HTTP server did not become available")
        async with streamable_http_client(f"http://127.0.0.1:{port}/mcp") as (read, write, _):
            async with ClientSession(read, write) as client:
                assert (await client.initialize()).serverInfo.name == "MarketRadar"
                assert len((await client.list_tools()).tools) == 19
                result = await client.call_tool("radar_status", {})
                assert result.structuredContent["data"]["database_ready"] and not result.isError
    finally:
        process.terminate()
        await asyncio.wait_for(process.wait(), timeout=10)
