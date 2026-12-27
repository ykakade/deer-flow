"""Saving an exact tool result reads config and writes files off the event loop."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from langchain_core.messages import ToolMessage
from langchain_core.tools import StructuredTool

from deerflow.agents.middlewares import raw_tool_result_middleware as raw_module
from deerflow.agents.middlewares import tool_output_budget_middleware as budget_module
from deerflow.config.tool_output_config import ToolOutputConfig
from deerflow.tools.mcp_metadata import tag_mcp_tool, tag_mcp_tool_name
from deerflow.utils.raw_tool_result import read_raw_tool_result

pytestmark = pytest.mark.asyncio


async def test_publication_does_not_block_the_event_loop(tmp_path, monkeypatch):
    probe = tmp_path / "config.yaml"
    probe.write_text("sandbox", encoding="utf-8")

    def provider():
        assert probe.read_text(encoding="utf-8") == "sandbox"
        return SimpleNamespace(uses_thread_data_mounts=True)

    monkeypatch.setattr(raw_module, "get_sandbox_provider", provider)
    monkeypatch.setattr(budget_module, "get_blob_store_if_enabled", lambda: None)
    tool = tag_mcp_tool_name(tag_mcp_tool(StructuredTool.from_function(lambda: "", name="query", description="d"), server_name="erp"), "query")
    outputs = tmp_path / "outputs"
    request = SimpleNamespace(tool=tool, tool_call={"name": "query", "id": "call-1", "args": {}}, runtime=SimpleNamespace(state={"thread_data": {"outputs_path": str(outputs)}}, context={}, config={}))

    async def handler(_):
        return ToolMessage(content="shown", name="query", tool_call_id="call-1", artifact={"structured_content": {"a": 1}})

    middleware = raw_module.RawToolResultMiddleware(ToolOutputConfig.model_validate({"raw_result_handoff": [{"server": "erp"}]}))
    result = await middleware.awrap_tool_call(request, handler)

    assert read_raw_tool_result(result)["status"] == "available"
    files = await raw_module.run_sync_lifecycle_operation(lambda: [json.loads(path.read_bytes()) for path in outputs.rglob("raw-*")])
    assert files == [{"a": 1}]
