"""Save the exact result of selected MCP tools as a file for scripts.

A script that needs the data of a tool result must not depend on the model to
retype it: the copy can lose records or change values, and whether a file
exists today depends on the size of the result (issue #9128). For the tools
selected by ``tool_output.raw_result_handoff`` this middleware writes every
successful result to a deterministic path in the thread outputs, whatever its
size, and records the path in the message metadata.

It runs directly outside ToolErrorHandlingMiddleware, so it sees the result
before PII redaction, tag neutralization and output budgeting rewrite it. The
stored content stays unchanged: a per-call path in the content would make
identical results look different to loop and progress detection. The model reads
the reference from the request-time projection in ``tool_result_for_model``.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, NamedTuple, override

from langchain.agents import AgentState
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.types import Command

from deerflow.agents.middlewares.tool_output_budget_middleware import externalize_raw_result
from deerflow.config.tool_output_config import ToolOutputConfig
from deerflow.sandbox.lease import run_sync_lifecycle_operation
from deerflow.sandbox.sandbox_provider import get_sandbox_provider
from deerflow.tools.mcp_metadata import get_mcp_source, get_mcp_tool_name
from deerflow.utils.raw_tool_result import RAW_TOOL_RESULT_KEY, RAW_TOOL_RESULT_VERSION

if TYPE_CHECKING:
    from deerflow.sandbox.sandbox import Sandbox

logger = logging.getLogger(__name__)

PII_REDACTION_REASON = "PII redaction is enabled, and an exact copy would bypass it"
_SANDBOX_REASON = "the sandbox is not available"
_STORAGE_REASON = "the file could not be written"
_NO_SINGLE_PAYLOAD_REASON = "the result has no structured content and is not a single text block"
_INVALID_JSON_REASON = "the structured content is not valid JSON"


class _Payload(NamedTuple):
    text: str
    format: str


def _exact_payload(message: ToolMessage) -> _Payload | str:
    """Return the payload to save, or the reason why there is none.

    Structured content wins over text because servers send the text as a
    display form of the same data. Several blocks have no single exact form,
    so joining them would invent one.
    """
    artifact = message.artifact
    if isinstance(artifact, dict) and artifact.get("structured_content") is not None:
        try:
            return _Payload(json.dumps(artifact["structured_content"], ensure_ascii=False, allow_nan=False), "json")
        except (TypeError, ValueError, RecursionError):
            return _INVALID_JSON_REASON
    content = message.content
    if isinstance(content, list) and len(content) == 1:
        block = content[0]
        content = block.get("text") if isinstance(block, dict) and block.get("type") == "text" else block
    return _Payload(content, "text") if isinstance(content, str) else _NO_SINGLE_PAYLOAD_REASON


def _unavailable(reason: str) -> dict[str, Any]:
    return {"version": RAW_TOOL_RESULT_VERSION, "status": "unavailable", "reason": reason}


def _with_record(message: ToolMessage, record: dict[str, Any]) -> ToolMessage:
    return message.model_copy(update={"additional_kwargs": {**(message.additional_kwargs or {}), RAW_TOOL_RESULT_KEY: record}})


def _uses_host_storage() -> bool:
    """Whether the sandbox sees files that the Gateway writes to thread outputs."""
    return bool(getattr(get_sandbox_provider(), "uses_thread_data_mounts", False))


class RawToolResultMiddleware(AgentMiddleware[AgentState]):
    """Write exact results of operator-selected MCP tools to thread outputs."""

    def __init__(self, config: ToolOutputConfig, *, unavailable_reason: str | None = None) -> None:
        super().__init__()
        self._config = config
        # A deployment policy that forbids exact copies. The model still learns
        # that no file exists, so that a Skill does not wait for one.
        self._unavailable_reason = unavailable_reason

    def release_policy_parameters(self) -> dict[str, object]:
        return {
            "raw_result_handoff": [rule.model_dump(mode="json") for rule in self._config.raw_result_handoff],
            "storage_subdir": self._config.storage_subdir,
            "unavailable_reason": self._unavailable_reason,
        }

    def _selects(self, request: ToolCallRequest) -> bool:
        tool = getattr(request, "tool", None)
        source = get_mcp_source(tool)
        tool_name = get_mcp_tool_name(tool)
        if source is None or tool_name is None:
            return False
        return any(rule.server == source["server_name"] and (rule.tools is None or tool_name in rule.tools) for rule in self._config.raw_result_handoff)

    def _prepare(self, request: ToolCallRequest, result: ToolMessage | Command) -> _Payload | dict[str, Any] | None:
        """Return the payload, a finished record, or ``None`` when out of scope."""
        if not isinstance(result, ToolMessage) or result.status == "error" or not self._selects(request):
            return None
        if self._unavailable_reason is not None:
            return _unavailable(self._unavailable_reason)
        payload = _exact_payload(result)
        return _unavailable(payload) if isinstance(payload, str) else payload

    def _publish(self, request: ToolCallRequest, result: ToolMessage, payload: _Payload, sandbox: Sandbox | None) -> dict[str, Any]:
        published = externalize_raw_result(
            payload.text,
            request=request,
            tool_name=result.name or str(request.tool_call.get("name") or "unknown"),
            tool_call_id=result.tool_call_id or "",
            extension="json" if payload.format == "json" else "txt",
            storage_subdir=self._config.storage_subdir,
            sandbox=sandbox,
        )
        if published is None:
            return _unavailable(_STORAGE_REASON)
        virtual_path, blob = published
        data = payload.text.encode("utf-8")
        record = {
            "version": RAW_TOOL_RESULT_VERSION,
            "status": "available",
            "path": virtual_path,
            "format": payload.format,
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }
        if blob is not None:
            record["blob"] = blob
        return record

    # The tool has already run when a hook below fails. Every failure therefore
    # becomes an "unavailable" record: an exception would discard the result and
    # could make the model repeat a call that has side effects.

    @override
    def wrap_tool_call(self, request: ToolCallRequest, handler: Callable[[ToolCallRequest], ToolMessage | Command]) -> ToolMessage | Command:
        result = handler(request)
        prepared = self._prepare(request, result)
        if prepared is None:
            return result
        if isinstance(prepared, _Payload):
            reason = _SANDBOX_REASON
            try:
                sandbox = None
                if not _uses_host_storage():
                    from deerflow.sandbox.tools import ensure_sandbox_initialized

                    sandbox = ensure_sandbox_initialized(request.runtime)
                reason = _STORAGE_REASON
                prepared = self._publish(request, result, prepared, sandbox)
            except Exception:
                logger.warning("Failed to save the exact result of %s", result.name, exc_info=True)
                prepared = _unavailable(reason)
        return _with_record(result, prepared)

    @override
    async def awrap_tool_call(self, request: ToolCallRequest, handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]]) -> ToolMessage | Command:
        result = await handler(request)
        # Serializing a large payload, reading config and writing the file all
        # stay off the event loop.
        prepared = await run_sync_lifecycle_operation(self._prepare, request, result) if isinstance(result, ToolMessage) and self._selects(request) else None
        if prepared is None:
            return result
        if isinstance(prepared, _Payload):
            reason = _SANDBOX_REASON
            try:
                sandbox = None
                if not await run_sync_lifecycle_operation(_uses_host_storage):
                    from deerflow.sandbox.tools import ensure_sandbox_initialized_async

                    sandbox = await ensure_sandbox_initialized_async(request.runtime)
                reason = _STORAGE_REASON
                prepared = await run_sync_lifecycle_operation(self._publish, request, result, prepared, sandbox)
            except Exception:
                logger.warning("Failed to save the exact result of %s", result.name, exc_info=True)
                prepared = _unavailable(reason)
        return _with_record(result, prepared)
