"""Ask the user to authorize a ``user_oauth`` MCP server from the conversation.

``request_mcp_sign_in`` ends the turn on a ``human_input_request`` card. The card
starts the browser flow and its answer starts the next run, which discovers the
server's tools with the new grant. Authorization URLs, codes and tokens stay
between the browser and the Gateway; the model sees configured server names only.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from hashlib import sha256
from typing import Any, override

from langchain.agents import AgentState
from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain.tools import tool
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import BaseTool
from langgraph.graph import END
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.runtime import Runtime
from langgraph.types import Command

from deerflow.agents.human_input import read_human_input_response
from deerflow.agents.interaction_policy import MCP_SIGN_IN_TOOL_NAME
from deerflow.agents.middlewares.tool_call_metadata import clone_ai_message_with_tool_calls

logger = logging.getLogger(__name__)

MCP_SIGN_IN_SOURCE = "mcp_sign_in"
MCP_SIGN_IN_SERVERS_METADATA_KEY = "deerflow_mcp_sign_in_servers"
_SKIP_OPTION_ID = "skip"


@tool(MCP_SIGN_IN_TOOL_NAME)
def request_mcp_sign_in(server_name: str) -> str:
    """Ask the user to sign in to an MCP server."""
    # McpSignInMiddleware answers the call. Reaching the body means that this
    # assembly has no way to show the card.
    return f"Sign-in for {json.dumps(server_name)} is not available in this conversation."


def build_mcp_sign_in_tool(servers: Collection[str], pending: Collection[str]) -> BaseTool:
    """Bind the sign-in tool to the caller's selected ``user_oauth`` servers.

    ``pending`` servers have no usable grant, so none of their tools are bound.
    The others stay requestable because a grant can end during the run.
    """
    names = sorted(servers)
    waiting = sorted(set(pending) & set(names))
    description = [
        "Ask the user to sign in to an MCP server, using a sign-in card in this conversation.",
        "The turn pauses until the user answers, and the server's tools become available after sign-in.",
        "Call this tool alone. Do not ask for credentials and do not write sign-in links yourself.",
    ]
    if waiting:
        description.append(
            f"These servers are configured but the user is not signed in, so their tools are missing from your tool list: {json.dumps(waiting, ensure_ascii=False)}. "
            "When the request needs one of them, call this tool instead of saying that the integration does not exist."
        )
    description.append(f"Also call it when a tool of one of these servers reports that it must be connected or reconnected: {json.dumps(names, ensure_ascii=False)}. Do not call it for a request that needs none of these servers.")
    return request_mcp_sign_in.model_copy(update={"description": " ".join(description), "metadata": {MCP_SIGN_IN_SERVERS_METADATA_KEY: names}})


def mcp_sign_in_servers(tools: Sequence[Any]) -> tuple[str, ...]:
    """Servers the host-built sign-in tool accepts, or ``()`` when it is not bound."""
    for candidate in tools:
        if getattr(candidate, "name", None) == MCP_SIGN_IN_TOOL_NAME:
            names = (getattr(candidate, "metadata", None) or {}).get(MCP_SIGN_IN_SERVERS_METADATA_KEY)
            return tuple(names) if isinstance(names, list) else ()
    return ()


def _sign_in_request(message: object) -> Mapping[str, Any] | None:
    artifact = message.artifact if isinstance(message, ToolMessage) else None
    request = artifact.get("human_input") if isinstance(artifact, Mapping) else None
    if isinstance(request, Mapping) and request.get("kind") == "human_input_request" and request.get("source") == MCP_SIGN_IN_SOURCE:
        return request
    return None


def _declined_in_this_request(messages: Sequence[object], server_name: str) -> bool:
    """Whether the user chose "Not now" for this server since their last message.

    The answer starts a new run, so the choice is read from history. Hidden human
    messages (card answers, injected context) belong to the same user request.
    """
    declined: set[str] = set()
    for message in reversed(messages):
        if isinstance(message, HumanMessage):
            response = read_human_input_response(message.additional_kwargs)
            if response is None:
                if message.additional_kwargs.get("hide_from_ui") is not True:
                    return False
            elif response["source"] == MCP_SIGN_IN_SOURCE and response["response_kind"] == "option" and response["option_id"] == _SKIP_OPTION_ID:
                declined.add(response["request_id"])
        elif (request := _sign_in_request(message)) is not None:
            if request.get("server_key") == server_name and request.get("request_id") in declined:
                return True
    return False


class McpSignInMiddleware(AgentMiddleware):
    """Turn ``request_mcp_sign_in`` into a card that pauses the conversation."""

    def __init__(self, servers: Collection[str]) -> None:
        super().__init__()
        self._servers = frozenset(servers)

    def release_policy_parameters(self) -> dict[str, object]:
        return {"servers": sorted(self._servers)}

    def _requested_server(self, tool_call: Mapping[str, Any]) -> str | None:
        args = tool_call.get("args")
        name = args.get("server_name") if isinstance(args, Mapping) else None
        return name if isinstance(name, str) and name in self._servers else None

    def _keep_only_sign_in(self, state: AgentState) -> dict[str, Any] | None:
        """Drop sibling calls: their results would send the graph back to the model."""
        messages = state.get("messages") or []
        last = messages[-1] if messages else None
        if not isinstance(last, AIMessage) or len(last.tool_calls) < 2:
            return None
        selected = next(
            (call for call in last.tool_calls if call["name"] == MCP_SIGN_IN_TOOL_NAME and (server := self._requested_server(call)) is not None and not _declined_in_this_request(messages, server)),
            None,
        )
        if selected is None:
            return None
        logger.warning("%s was emitted with %d other tool call(s); dropping them so the turn can pause", MCP_SIGN_IN_TOOL_NAME, len(last.tool_calls) - 1)
        return {"messages": [clone_ai_message_with_tool_calls(last, [selected])]}

    def _answer(self, request: ToolCallRequest) -> ToolMessage | Command:
        call_id = str(request.tool_call.get("id") or "")

        def refuse(content: str) -> ToolMessage:
            return ToolMessage(content=content, tool_call_id=call_id, name=MCP_SIGN_IN_TOOL_NAME, status="error")

        server = self._requested_server(request.tool_call)
        if server is None:
            return refuse(f"Unknown server. Servers that support sign-in here: {json.dumps(sorted(self._servers), ensure_ascii=False)}.")
        state = request.state if isinstance(request.state, Mapping) else {}
        messages = state.get("messages") or []
        if _declined_in_this_request(messages, server):
            return refuse(f"The user chose to continue without {json.dumps(server, ensure_ascii=False)}. Do not ask again for this request. Continue without it and say what is missing.")

        # Some providers reuse call IDs across responses, so bind the request to
        # the message that issued it.
        issuer = next((m.id for m in reversed(messages) if isinstance(m, AIMessage) and any(call.get("id") == call_id for call in m.tool_calls)), None)
        request_id = f"mcp-sign-in:{call_id}:{sha256(f'{issuer}:{server}'.encode()).hexdigest()[:12]}"
        payload = {
            "version": 1,
            "kind": "human_input_request",
            "source": MCP_SIGN_IN_SOURCE,
            "request_id": request_id,
            "tool_call_id": call_id,
            "server_key": server,
            "title": "Sign-in required",
            "question": f"Sign in to {server} to continue",
            "input_mode": "single_choice",
            "options": [
                {"id": "connected", "label": "Continue", "value": "I signed in. Continue with my request."},
                {"id": _SKIP_OPTION_ID, "label": "Not now", "value": "Not now. Continue without this server."},
            ],
        }
        waiting = ToolMessage(id=request_id, content="Waiting for the user to sign in.", tool_call_id=call_id, name=MCP_SIGN_IN_TOOL_NAME, artifact={"human_input": payload})
        return Command(update={"messages": [waiting]}, goto=END)

    @staticmethod
    def _is_sign_in_call(request: ToolCallRequest) -> bool:
        # A remote tool with the same name keeps its own implementation.
        return request.tool_call.get("name") == MCP_SIGN_IN_TOOL_NAME and MCP_SIGN_IN_SERVERS_METADATA_KEY in (getattr(request.tool, "metadata", None) or {})

    @override
    def wrap_tool_call(self, request: ToolCallRequest, handler: Callable[[ToolCallRequest], ToolMessage | Command]) -> ToolMessage | Command:
        return self._answer(request) if self._is_sign_in_call(request) else handler(request)

    @override
    async def awrap_tool_call(self, request: ToolCallRequest, handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]]) -> ToolMessage | Command:
        return self._answer(request) if self._is_sign_in_call(request) else await handler(request)

    @override
    def after_model(self, state: AgentState, runtime: Runtime) -> dict[str, Any] | None:
        return self._keep_only_sign_in(state)

    @override
    async def aafter_model(self, state: AgentState, runtime: Runtime) -> dict[str, Any] | None:
        return self._keep_only_sign_in(state)

    @override
    @hook_config(can_jump_to=["end"])
    def before_model(self, state: AgentState, runtime: Runtime) -> dict[str, Any] | None:
        # ``goto=END`` does not cancel the graph's own tools-to-model edge.
        messages = state.get("messages") or []
        return {"jump_to": "end"} if messages and _sign_in_request(messages[-1]) is not None else None

    @override
    @hook_config(can_jump_to=["end"])
    async def abefore_model(self, state: AgentState, runtime: Runtime) -> dict[str, Any] | None:
        return self.before_model(state, runtime)
