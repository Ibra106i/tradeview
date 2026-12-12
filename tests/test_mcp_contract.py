"""Contract checks: upstream routes and a frozen tool surface.

The tool names and input schemas are the compatibility promise with
TradingView-aware agents, so a rename or an argument change must fail CI. The
second test proves every route a tool calls exists on the real FastAPI app, not
just on the test fake.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from app.config import Settings
from app.main import create_app
from app.mcp.server import OMITTED_TOOLS
from tests.mcp_helpers import (
    FakeApi,
    call_every_tool,
    close,
    make_server,
    tool_snapshot_async,
)

FIXTURE = Path(__file__).parent / "fixtures" / "mcp_tools.json"
OMITTED = {
    "get_economic_data",
    "get_economic_symbols",
    "get_documents",
    "get_document_view",
    "get_economic_calendar",
}


def _matches(template: str, path: str) -> bool:
    template_parts = [part for part in template.split("/") if part]
    path_parts = [part for part in path.split("/") if part]
    if len(template_parts) != len(path_parts):
        return False
    for wanted, actual in zip(template_parts, path_parts):
        if wanted.startswith("{") and wanted.endswith("}"):
            continue
        if wanted != actual:
            return False
    return True


def _route_exists(spec: dict, method: str, path: str) -> bool:
    for template, operations in spec.get("paths", {}).items():
        if _matches(template, path) and method.lower() in operations:
            return True
    return False


async def test_frozen_tool_surface(tmp_path):
    fake = FakeApi()
    pair = await make_server(fake, audit_path=tmp_path / "audit.jsonl")
    try:
        snapshot = await tool_snapshot_async(pair[0])
    finally:
        await close(pair)

    frozen = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert snapshot == frozen
    names = {tool["name"] for tool in frozen["tools"]}
    assert len(names) == frozen["count"] == 35
    assert not (names & OMITTED)
    assert "run_indicator" in names and "list_markets" in names
    assert {tool["name"] for tool in frozen["tools"] if tool["read_only"] is False}


async def test_every_tool_call_hits_a_real_openapi_route(tmp_path):
    fake = FakeApi()
    pair = await make_server(fake, audit_path=tmp_path / "audit.jsonl")
    try:
        results = await call_every_tool(pair[0])
    finally:
        await close(pair)

    for name, result in results.items():
        assert result.is_error is False, (name, result.content[0].text)

    app = create_app(Settings(data_dir=tmp_path, provider_chain="yfinance"))
    spec = app.openapi()
    missing = [
        (call["method"], call["path"])
        for call in fake.calls
        if not _route_exists(spec, call["method"], call["path"])
    ]
    assert not missing
    assert len({(call["method"], call["path"]) for call in fake.calls}) >= 30


async def test_omitted_tools_answer_not_supported(tmp_path):
    fake = FakeApi()
    pair = await make_server(fake, audit_path=tmp_path / "audit.jsonl")
    server, _context = pair
    try:
        names = {tool.name for tool in await server.list_tools()}
        assert names.isdisjoint(OMITTED_TOOLS)
        for name in OMITTED_TOOLS:
            result = await server.call_tool(name, {})
            assert result.is_error is True
            assert result.structured_content["error"].startswith("not_supported:")
            assert name in result.content[0].text
        assert fake.calls == []
    finally:
        await close(pair)


async def test_guides_cover_every_tool_and_omissions_are_explained(tmp_path):
    fake = FakeApi()
    pair = await make_server(fake, audit_path=tmp_path / "audit.jsonl")
    try:
        server, _context = pair
        tools = await server.list_tools()
        prompts = await server.list_prompts()
    finally:
        await close(pair)

    names = {tool.name for tool in tools}
    prompt_names = {prompt.name for prompt in prompts}
    assert {f"{name}_guide" for name in names} <= prompt_names
    assert "omitted_capabilities" in prompt_names

    instructions = server.instructions or ""
    assert "not_supported" in instructions
    assert all(re.search(name, instructions) for name in OMITTED)
