"""Check the wheel's model catalog, console entry point, and MCP handshake."""

import asyncio
import shutil
import sysconfig
from datetime import timedelta
from importlib.metadata import version
from tempfile import TemporaryDirectory

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from rigol_mcp.drivers import driver_for
from rigol_mcp.models import capabilities_for


async def test_installed_package():
    assert capabilities_for("RIGOL,DHO802,SERIAL,1").analog_channel_count == 2
    assert capabilities_for("RIGOL,DS1104Z-PLUS,SERIAL,1").analog_channel_count == 4
    assert driver_for("RIGOL,MHO98,SERIAL,1").name == "MHO900"

    executable = shutil.which("rigol-mcp", path=sysconfig.get_path("scripts"))
    assert executable, "The installed distribution must provide the rigol-mcp command"
    with TemporaryDirectory() as workdir:
        params = StdioServerParameters(command=executable, args=["--transport", "stdio"], cwd=workdir)
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=15)) as client:
                hello = await client.initialize()
                assert hello.serverInfo.name == "rigol-mcp"
                assert hello.serverInfo.version == version("rigol-mcp")
                tools = {tool.name: tool for tool in (await client.list_tools()).tools}
                assert {"single", "arm_single", "arm_and_get_waveforms"} <= tools.keys()
                assert tools["get_waveform"].inputSchema["properties"]["return_points"]["type"] == "boolean"


if __name__ == "__main__":
    asyncio.run(test_installed_package())
