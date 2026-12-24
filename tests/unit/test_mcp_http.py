from __future__ import annotations

import asyncio
import base64
from http import HTTPStatus
from typing import Any

import aiohttp
import pytest

from src.llm.base import Picture, ToolHandler, ToolOutput, ToolSpec
from src.llm.mcp_http import ToolServer, serve_tools

PNG = b"\x89PNG\r\n\x1a\n-not-a-real-picture"
SCHEMA = {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}


def tool(name: str, call) -> ToolHandler:
    return ToolHandler(ToolSpec(name, f"the {name} tool", SCHEMA), call)


async def echo(args: dict[str, Any]) -> tuple[str, bool]:
    return f"echo: {args['text']}", False


async def fail(args: dict[str, Any]) -> tuple[str, bool]:
    return "error: no such file", True


async def picture(args: dict[str, Any]) -> tuple[str, bool]:
    return ToolOutput("a picture", [Picture("image/png", PNG)]), False


def handlers() -> list[ToolHandler]:
    return [tool("echo", echo), tool("fail", fail), tool("view_image", picture)]


def auth(server: ToolServer) -> dict[str, str]:
    return {"Authorization": f"Bearer {server.token}"}


async def post(server: ToolServer, message: Any, headers: dict[str, str] | None = None) -> tuple[int, Any]:
    """Send one JSON-RPC message with the token of the server; returns the status and the JSON body (or None)."""
    async with aiohttp.ClientSession() as http:
        async with http.post(server.url, json=message, headers=auth(server) if headers is None else headers) as answer:
            body = await answer.json() if answer.content_type == "application/json" else None
            return answer.status, body


def request(method: str, params: dict[str, Any] | None = None, request_id: int = 1) -> dict[str, Any]:
    message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


async def test_the_official_client_lists_and_calls_the_tools():
    pytest.importorskip("mcp", reason="the mcp package (installed with the dev extra) is not installed")
    from mcp import ClientSession
    from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

    async with serve_tools(handlers()) as server:
        async with create_mcp_http_client(headers=auth(server)) as http:
            async with streamable_http_client(server.url, http_client=http) as streams:
                async with ClientSession(streams[0], streams[1]) as session:
                    started = await session.initialize()
                    listed = await session.list_tools()
                    said = await session.call_tool("echo", {"text": "ping"})
                    failed = await session.call_tool("fail", {"text": "x"})
                    shown = await session.call_tool("view_image", {"text": "x"})

    assert started.server_info.name == "adw"
    assert [t.name for t in listed.tools] == ["echo", "fail", "view_image"]
    assert listed.tools[0].description == "the echo tool" and listed.tools[0].input_schema == SCHEMA
    assert (said.content[0].text, said.is_error) == ("echo: ping", False)
    assert (failed.content[0].text, failed.is_error) == ("error: no such file", True)
    assert shown.content[0].text == "a picture"
    assert (shown.content[1].type, shown.content[1].mime_type) == ("image", "image/png")
    assert base64.b64decode(shown.content[1].data) == PNG


async def test_initialize_confirms_a_known_revision_and_names_its_newest_for_an_unknown_one():
    async with serve_tools(handlers()) as server:
        _, known = await post(server, request("initialize", {"protocolVersion": "2025-03-26"}))
        _, unknown = await post(server, request("initialize", {"protocolVersion": "2099-01-01"}))

    assert known["result"]["protocolVersion"] == "2025-03-26"
    assert known["result"]["capabilities"] == {"tools": {}}
    assert unknown["result"]["protocolVersion"] == "2025-11-25"


async def test_the_discover_probe_is_answered_method_not_found():
    # What makes the Antigravity CLI and the official client go on with ``initialize``.
    async with serve_tools(handlers()) as server:
        status, body = await post(server, request("server/discover", request_id=7))

    assert status == HTTPStatus.OK
    assert body["id"] == 7 and body["error"]["code"] == -32601


async def test_a_notification_is_accepted_without_a_body():
    async with serve_tools(handlers()) as server:
        status, body = await post(server, {"jsonrpc": "2.0", "method": "notifications/initialized"})

    assert (status, body) == (HTTPStatus.ACCEPTED, None)


async def test_a_request_without_the_token_is_rejected():
    async with serve_tools(handlers()) as server:
        missing, _ = await post(server, request("tools/list"), headers={})
        wrong, _ = await post(server, request("tools/list"), headers={"Authorization": "Bearer wrong"})
        async with serve_tools(handlers()) as other:
            foreign, _ = await post(server, request("tools/list"), headers=auth(other))

    assert (missing, wrong, foreign) == (HTTPStatus.UNAUTHORIZED,) * 3


async def test_a_request_of_a_web_page_is_refused():
    async with serve_tools(handlers()) as server:
        status, _ = await post(server, request("tools/list"), headers={**auth(server), "Origin": "http://evil.test"})

    assert status == HTTPStatus.FORBIDDEN


async def test_only_post_is_served():
    async with serve_tools(handlers()) as server:
        async with aiohttp.ClientSession(headers=auth(server)) as http:
            async with http.get(server.url) as got, http.delete(server.url) as deleted:
                statuses = (got.status, deleted.status, got.headers.get("Allow"))

    assert statuses == (HTTPStatus.METHOD_NOT_ALLOWED, HTTPStatus.METHOD_NOT_ALLOWED, "POST")


async def test_the_server_listens_on_the_loopback_address_only():
    async with serve_tools(handlers()) as server:
        assert server.url.startswith("http://127.0.0.1:") and server.url.endswith("/mcp")
        assert server.tool_names == ["echo", "fail", "view_image"]


async def test_the_server_knows_whether_a_client_asked_for_the_tools():
    async with serve_tools(handlers()) as server:
        await post(server, request("initialize", {"protocolVersion": "2025-11-25"}))
        before = server.tools_listed
        await post(server, request("tools/list"))

    assert (before, server.tools_listed) == (False, True)


async def test_a_malformed_request_is_answered_with_an_error():
    async with serve_tools(handlers()) as server:
        async with aiohttp.ClientSession(headers=auth(server)) as http:
            async with http.post(server.url, data=b"{not json") as answer:
                no_json = (answer.status, (await answer.json())["error"]["code"])
        no_object, body = await post(server, [request("ping")])
        _, unknown_tool = await post(server, request("tools/call", {"name": "shell", "arguments": {}}))
        _, bad_arguments = await post(server, request("tools/call", {"name": "echo", "arguments": "ping"}))

    assert no_json == (HTTPStatus.BAD_REQUEST, -32700)
    assert (no_object, body["error"]["code"]) == (HTTPStatus.BAD_REQUEST, -32600)
    assert unknown_tool["error"] == {"code": -32602, "message": "Unknown tool: shell"}
    assert bad_arguments["error"]["code"] == -32602


async def test_a_call_without_arguments_gets_an_empty_object():
    seen: list[dict[str, Any]] = []

    async def note(args: dict[str, Any]) -> tuple[str, bool]:
        seen.append(args)
        return "ok", False

    async with serve_tools([tool("note", note)]) as server:
        _, body = await post(server, request("tools/call", {"name": "note"}))

    assert seen == [{}] and body["result"] == {"content": [{"type": "text", "text": "ok"}], "isError": False}


async def test_the_calls_run_one_at_a_time():
    running = 0
    most = 0

    async def slow(args: dict[str, Any]) -> tuple[str, bool]:
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.05)
        running -= 1
        return args["text"], False

    async with serve_tools([tool("slow", slow)]) as server:
        answers = await asyncio.gather(*(
            post(server, request("tools/call", {"name": "slow", "arguments": {"text": str(n)}}, n)) for n in range(4)))

    assert most == 1
    assert sorted(body["result"]["content"][0]["text"] for _, body in answers) == ["0", "1", "2", "3"]


async def test_closing_the_server_cancels_a_running_call():
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def stuck(args: dict[str, Any]) -> tuple[str, bool]:
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return "never", False

    server = ToolServer([tool("stuck", stuck)])
    await server.start()
    call = asyncio.ensure_future(post(server, request("tools/call", {"name": "stuck", "arguments": {}})))
    await asyncio.wait_for(started.wait(), 5)
    await asyncio.wait_for(server.aclose(), 5)

    assert cancelled.is_set()
    with pytest.raises(aiohttp.ClientError):
        await call


async def test_a_call_is_cancelled_when_its_client_goes_away():
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def stuck(args: dict[str, Any]) -> tuple[str, bool]:
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return "never", False

    async with serve_tools([tool("stuck", stuck)]) as server:
        call = asyncio.ensure_future(post(server, request("tools/call", {"name": "stuck", "arguments": {}})))
        await asyncio.wait_for(started.wait(), 5)
        call.cancel()  # the connection of the client is closed with it
        await asyncio.wait_for(cancelled.wait(), 5)
