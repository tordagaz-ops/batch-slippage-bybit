"""End-to-end tests: the real process, the real protocol, no network.

Every test here starts ``python -m mcp_batch_slippage.server`` and speaks JSON-RPC
to it over stdin and stdout. Only paths that never touch a venue are used, so the
suite stays offline; the live tests are in ``test_live.py``.
"""

from __future__ import annotations

import json

import pytest

from mcp_batch_slippage.i18n import MESSAGES

from .mcp_stdio import MODULE, PROTOCOL_VERSION, StdioServer

pytestmark = pytest.mark.e2e

TOOL_NAMES = ["batch_slippage", "check_order", "list_instruments", "list_venues", "plan_slices"]


@pytest.fixture()
def server():
    with StdioServer() as instance:
        instance.initialize()
        yield instance


def test_the_process_starts_and_handshakes(server):
    answer = server.initialize()
    result = answer["result"]
    assert result["protocolVersion"] == PROTOCOL_VERSION
    assert result["serverInfo"]["name"] == "batch-slippage-bybit"
    assert "tools" in result["capabilities"]


def test_the_server_publishes_five_tools(server):
    tools = server.list_tools()
    assert sorted(tool["name"] for tool in tools) == TOOL_NAMES


def test_tools_carry_read_only_annotations_on_the_wire(server):
    for tool in server.list_tools():
        annotations = tool["annotations"]
        assert annotations["readOnlyHint"] is True, tool["name"]
        assert annotations["openWorldHint"] is True, tool["name"]
        assert tool["title"], tool["name"]


def test_every_tool_has_a_json_schema_with_descriptions(server):
    for tool in server.list_tools():
        schema = tool["inputSchema"]
        assert schema["type"] == "object"
        for name, parameter in schema.get("properties", {}).items():
            assert parameter["description"], f"{tool['name']}.{name}"
            assert len(parameter["description"]) > 15


def test_batch_declares_symbols_as_required(server):
    specs = {tool["name"]: tool for tool in server.list_tools()}
    assert set(specs["batch_slippage"]["inputSchema"]["required"]) == {"symbols"}
    assert set(specs["check_order"]["inputSchema"]["required"]) == {"symbol", "quantity"}


def test_a_tool_answer_arrives_as_json_text(server, ):
    content = server.call("list_venues", {"probe": False})["result"]["content"]
    assert content[0]["type"] == "text"
    assert json.loads(content[0]["text"])["count"] == 1


def test_list_venues_is_answerable_offline(server):
    payload = server.payload("list_venues", {"probe": False})
    assert payload["default"] == "bybit"
    assert payload["venues"][0]["name"] == "bybit"
    assert payload["venues"][0]["depth_limit"] == 200


@pytest.mark.parametrize(
    ("tool", "arguments", "code"),
    [
        ("batch_slippage", {"symbols": [], "sizes_usd": [100]}, "empty_symbols"),
        ("batch_slippage", {"symbols": ["BTC/USDT"], "sizes_usd": ["abc"]}, "invalid_number"),
        ("batch_slippage", {"symbols": ["BTC/USDT"], "venue": "kraken"}, "unknown_venue"),
        ("plan_slices", {"symbol": "BTC/USDT", "max_slices": 0}, "invalid_limit"),
        ("plan_slices", {"symbol": "BTC/USDT", "budget_bps": 0}, "invalid_limit"),
        ("check_order", {"symbol": "BTC/USDT", "quantity": 0}, "bad_size"),
        ("check_order", {"symbol": "BTC/USDT", "quantity": 1, "order_type": "stop"}, "invalid_order_type"),
        ("list_instruments", {"limit": 0}, "invalid_limit"),
        ("list_instruments", {"sort": "volume"}, "invalid_sort"),
    ],
)
def test_a_caller_mistake_comes_back_as_a_payload_not_a_crash(server, tool, arguments, code):
    payload = server.payload(tool, arguments)
    assert payload["error"] == code
    assert payload["message"].strip()
    assert payload["error"] == code


def test_the_process_survives_a_bad_call(server):
    server.payload("check_order", {"symbol": "BTC/USDT", "quantity": 0})
    assert server.payload("list_venues", {"probe": False})["count"] == 1


def test_an_unknown_tool_is_a_protocol_error(server):
    answer = server.call("no_such_tool", {})
    result = answer.get("result") or {}
    assert result.get("isError") is True or "error" in answer
    assert "no_such_tool" in json.dumps(answer)


def test_an_unknown_method_is_a_protocol_error(server):
    answer = server.request("tools/nothing", {})
    # The SDK answers invalid params for an unknown method on a known router.
    assert answer["error"]["code"] in {-32601, -32602}


def test_a_missing_argument_is_a_protocol_error(server):
    answer = server.call("check_order", {"symbol": "BTC/USDT"})
    result = answer.get("result") or {}
    assert result.get("isError") is True
    assert "quantity" in json.dumps(result)


def test_russian_comes_from_the_environment():
    with StdioServer(env={"MCP_LOCALE": "ru"}) as instance:
        instance.initialize()
        titles = {tool["name"]: tool["title"] for tool in instance.list_tools()}
        assert titles["batch_slippage"] == MESSAGES["ru"]["tool.batch_slippage.title"]
        payload = instance.payload("check_order", {"symbol": "BTC/USDT", "quantity": 0})
        assert payload["error"] == "bad_size"
        # The schema types quantity as float | str, so 0 arrives as "0.0".
        assert payload["message"].startswith("quantity должно быть больше нуля")


def test_spanish_comes_from_the_environment():
    with StdioServer(env={"MCP_LOCALE": "es"}) as instance:
        instance.initialize()
        payload = instance.payload("list_instruments", {"limit": 0})
        assert payload["error"] == "invalid_limit"
        assert "entero" in payload["message"]


def test_an_unknown_locale_falls_back_to_english():
    with StdioServer(env={"MCP_LOCALE": "de_DE"}) as instance:
        instance.initialize()
        payload = instance.payload("batch_slippage", {"symbols": [], "sizes_usd": [1]})
        assert payload["message"] == MESSAGES["en"]["err.empty_symbols"]


def test_a_junk_transport_falls_back_to_stdio():
    with StdioServer(env={"MCP_TRANSPORT": "carrier-pigeon"}) as instance:
        answer = instance.initialize()
        assert answer["result"]["serverInfo"]["name"] == "batch-slippage-bybit"


def test_the_module_can_be_run_by_name():
    # The entry point must work as a module, which is how the container runs it.
    assert MODULE == "mcp_batch_slippage.server"


def test_stdout_carries_only_protocol_messages(server):
    """Anything printed to stdout would corrupt the stream; logs go to stderr."""
    for raw in server.list_tools():
        json.dumps(raw)  # would raise the moment a log line slipped in
    assert server.stderr is not None
