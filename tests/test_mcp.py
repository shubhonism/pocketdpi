import asyncio
import json
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from pocketdpi.mcp import McpServer


def test_the_official_client_can_use_it(pocketdpi):
    """Start the real command and talk to it with the MCP SDK."""
    uin = pocketdpi.person("Amina Diallo")["uin"]
    command = StdioServerParameters(
        command=sys.executable,
        args=["-c", "from pocketdpi.cli import main; main()", "mcp", "--url", pocketdpi.url],
    )

    async def talk():
        async with stdio_client(command) as streams, ClientSession(*streams) as session:
            await session.initialize()
            tools = (await session.list_tools()).tools
            account = await session.call_tool("find_account", {"national_id": uin})
            fa = json.loads(account.content[0].text)["account"]
            order = {"account": fa, "amount": "25.00", "reference": "mcp-1"}
            paid = await session.call_tool("send_payment", order)
            wrong = await session.call_tool("find_account", {"national_id": "1"})
            return [tool.name for tool in tools], json.loads(paid.content[0].text), wrong

    names, paid, wrong = asyncio.run(talk())
    assert len(names) == 6
    assert paid["status"] == "done"
    assert "No such person" in wrong.content[0].text
    assert pocketdpi.payments()[0]["amount"] == "25.00"


def test_protocol_edges(pocketdpi):
    server = McpServer(pocketdpi)

    def send(method, request_id=1, **params):
        return server.handle(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        )

    assert server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert server.handle([])["error"]["code"] == -32600
    assert send("nope")["error"]["code"] == -32601
    assert send("tools/call", name="nope")["error"]["code"] == -32602
    assert send("ping")["result"] == {}
    old = send("initialize", protocolVersion="2024-11-05")["result"]
    assert old["protocolVersion"] == "2024-11-05"
    for arguments in ({}, {"national_id": ""}, {"id": "1"}):
        assert send("tools/call", name="find_account", arguments=arguments)["result"]["isError"]
    found = send("tools/call", name="find_person", arguments={"name": "Maya Okoro"})["result"]
    assert json.loads(found["content"][0]["text"])["matches"] == 2
    pocketdpi.fault("/mapper", status=503)
    broken = send("tools/call", name="find_account", arguments={"national_id": "1"})["result"]
    assert "503" in broken["content"][0]["text"]
