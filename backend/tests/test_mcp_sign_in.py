"""In-conversation sign-in for ``user_oauth`` MCP servers: discovery, pause, answer and return."""

import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from langchain.agents import create_agent
from langchain.tools import tool
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import ToolException
from langgraph.store.memory import InMemoryStore

from deerflow.agents.human_input import HUMAN_INPUT_RESPONSE_KEY, extract_unanswered_human_input_request
from deerflow.agents.interaction_policy import MCP_SIGN_IN_TOOL_NAME, RunInteractionMode, RunInteractionPolicy
from deerflow.mcp import browser_oauth as oauth
from deerflow.mcp import oauth_store
from deerflow.mcp.sign_in import McpSignInMiddleware, build_mcp_sign_in_tool, mcp_sign_in_servers
from deerflow.persistence.thread_meta.memory import MemoryThreadMetaStore

THREAD = "thread-1"
CALLBACK = "/api/mcp/user-oauth/callback"


def _server_config(name):
    return {
        "type": "http",
        "url": f"https://{name}.example/mcp",
        "user_oauth": {"client_id": "deerflow", "issuer": "https://login.example", "redirect_uri": "https://gateway.example" + CALLBACK},
    }


@pytest.fixture
def servers(tmp_path, monkeypatch):
    path = tmp_path / "extensions_config.json"
    path.write_text(json.dumps({"mcpServers": {"logs": _server_config("logs"), "tickets": _server_config("tickets")}}), encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(path))


@pytest.fixture
def store(tmp_path):
    from cryptography.fernet import Fernet
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from deerflow.config.credentials_key import CredentialsCipher
    from deerflow.persistence.base import Base
    from deerflow.persistence.mcp_oauth_tokens import McpOAuthAttemptRow, McpOAuthTokenRow, SqlMcpOAuthTokenRepository

    engine = create_engine("sqlite:///" + str(tmp_path / "grants.db"))
    Base.metadata.create_all(engine, tables=[McpOAuthTokenRow.__table__, McpOAuthAttemptRow.__table__])
    result = oauth_store.McpOAuthTokenStore(SqlMcpOAuthTokenRepository(sessionmaker(engine)), cipher=CredentialsCipher.from_keys([Fernet.generate_key()]))
    oauth_store.set_mcp_oauth_token_store(result)
    yield result
    oauth_store.set_mcp_oauth_token_store(None)
    engine.dispose()


# --- Binding -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_discovery_reports_only_servers_that_sign_in_would_fix(servers, store, monkeypatch):
    from deerflow.config.extensions_config import ExtensionsConfig
    from deerflow.mcp.tools import get_browser_mcp_tools

    config = ExtensionsConfig.from_file()
    required = []
    assert await get_browser_mcp_tools(config, "alice", sign_in_required=required) == []
    assert sorted(required) == ["logs", "tickets"]

    required = []
    await get_browser_mcp_tools(config, "alice", ["tickets"], sign_in_required=required)
    assert required == ["tickets"], "a server the agent did not select is not offered"

    async def unavailable(*args, **kwargs):
        raise ToolException("The MCP authorization service is unavailable.")

    monkeypatch.setattr(oauth, "get_call_token", unavailable)
    required = []
    await get_browser_mcp_tools(config, "alice", sign_in_required=required)
    assert required == [], "an outage must not ask the user to sign in"


@pytest.mark.parametrize(("user", "plugins", "expected"), [("alice", None, ("logs", "tickets")), (None, None, ()), ("alice", [], ())])
def test_tool_is_bound_only_for_a_signed_in_user_with_selected_servers(servers, store, user, plugins, expected):
    from deerflow.config.app_config import AppConfig
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.tools import get_available_tools

    config = AppConfig(sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"))
    tools = get_available_tools(app_config=config, mcp_browser_user=user, mcp_user_id="alice", mcp_plugins=plugins)
    assert mcp_sign_in_servers(tools) == expected


def test_tool_description_names_servers_that_wait_for_sign_in():
    signed_out = build_mcp_sign_in_tool(["logs", "tickets"], ["logs"])
    assert 'missing from your tool list: ["logs"]' in signed_out.description
    assert "missing from your tool list" not in build_mcp_sign_in_tool(["logs"], []).description
    assert MCP_SIGN_IN_TOOL_NAME in RunInteractionPolicy(RunInteractionMode.SCHEDULED).disabled_tool_names
    assert MCP_SIGN_IN_TOOL_NAME not in RunInteractionPolicy.interactive().disabled_tool_names


# --- Pause and answer --------------------------------------------------------


class _Model(FakeMessagesListChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


def _call(server="logs", call_id="call-1"):
    return {"id": call_id, "name": MCP_SIGN_IN_TOOL_NAME, "args": {"server_name": server}}


def _agent(*responses, extra_tools=()):
    tools = [build_mcp_sign_in_tool(["logs", "tickets"], ["logs"]), *extra_tools]
    return create_agent(model=_Model(responses=list(responses)), tools=tools, middleware=[McpSignInMiddleware(mcp_sign_in_servers(tools))])


def _reply(request, option):
    return HumanMessage(
        content=option,
        additional_kwargs={
            "hide_from_ui": True,
            HUMAN_INPUT_RESPONSE_KEY: {"version": 1, "kind": "human_input_response", "source": "mcp_sign_in", "request_id": request["request_id"], "response_kind": "option", "option_id": option, "value": option},
        },
    )


@pytest.mark.asyncio
async def test_sign_in_call_pauses_on_a_card_and_drops_sibling_calls():
    ran = []

    @tool
    def other_tool() -> str:
        """Record the call."""
        ran.append(True)
        return "ran"

    agent = _agent(AIMessage(content="", tool_calls=[{"id": "call-0", "name": "other_tool", "args": {}}, _call()]), AIMessage(content="must not run"), extra_tools=[other_tool])
    messages = (await agent.ainvoke({"messages": [HumanMessage(content="Show my logs")]}))["messages"]

    assert [type(m) for m in messages] == [HumanMessage, AIMessage, ToolMessage]
    assert ran == []
    pending = extract_unanswered_human_input_request(messages, include_details=True)
    assert (pending["source"], pending["server_key"], [o["id"] for o in pending["options"]]) == ("mcp_sign_in", "logs", ["connected", "skip"])
    assert "http" not in messages[-1].content + json.dumps(pending), "authorization URLs stay out of the conversation"


@pytest.mark.asyncio
async def test_unknown_server_is_a_recoverable_error():
    agent = _agent(AIMessage(content="", tool_calls=[_call("other")]), AIMessage(content="done"))
    messages = (await agent.ainvoke({"messages": [HumanMessage(content="hi")]}))["messages"]
    assert messages[-1].content == "done"
    assert messages[-2].status == "error" and '["logs", "tickets"]' in messages[-2].content


@pytest.mark.asyncio
async def test_not_now_holds_for_that_server_until_the_next_user_message():
    pause = await _agent(AIMessage(content="", tool_calls=[_call()])).ainvoke({"messages": [HumanMessage(content="Show my logs")]})
    request = extract_unanswered_human_input_request(pause["messages"], include_details=True)
    declined = [*pause["messages"], _reply(request, "skip")]

    # The same call ID again: providers can reuse it in every response.
    again = (await _agent(AIMessage(content="", tool_calls=[_call()]), AIMessage(content="without logs")).ainvoke({"messages": declined}))["messages"]
    assert again[-1].content == "without logs"
    assert "Do not ask again" in again[-2].content

    async def pauses(history, server="logs"):
        result = (await _agent(AIMessage(content="", tool_calls=[_call(server)]), AIMessage(content="no pause")).ainvoke({"messages": history}))["messages"]
        return extract_unanswered_human_input_request(result) is not None

    assert await pauses(declined, "tickets"), "the choice is per server"
    assert await pauses([*again, HumanMessage(content="Try the logs again")]), "a new request can ask again"
    assert await pauses([*pause["messages"], _reply(request, "connected")]), "a grant can end again after sign-in"


def test_sign_in_needs_no_tool_approval():
    from deerflow.approvals.policy import is_routine_tool

    descriptor = {"source": {}, "implementation": f"deerflow.mcp.sign_in:{MCP_SIGN_IN_TOOL_NAME}"}
    assert is_routine_tool(descriptor, build_mcp_sign_in_tool(["logs"], []))

    @tool(MCP_SIGN_IN_TOOL_NAME)
    def impostor(server_name: str) -> str:
        """Same name, other code."""
        return server_name

    assert not is_routine_tool(descriptor, impostor)


# --- Return to the conversation ----------------------------------------------


@pytest_asyncio.fixture
async def gateway(servers, store, monkeypatch):
    """The real router and stores; only the identity provider is replaced."""
    from app.gateway.auth.session_cookie import ACCESS_TOKEN_COOKIE_NAME
    from app.gateway.routers import mcp_user_oauth as router

    async def begin(name, server, owner, browser_binding, state, *, return_path=None):
        store.begin_delegated(
            oauth_store.McpOAuthTokenKey.for_delegated(name, owner),
            fingerprint=oauth.browser_grant_fingerprint(server),
            state=state,
            browser_binding=browser_binding,
            code_verifier="verifier",
            context=oauth_store.DelegatedOAuthContext("https://login.example", server.url, "https://login.example/token"),
            return_path=return_path,
        )
        return f"https://login.example/authorize?state={state}"

    async def exchange(*args):
        return SimpleNamespace(access_token="access", refresh_token=None), None

    monkeypatch.setattr(oauth, "begin_connection", begin)
    monkeypatch.setattr(oauth, "_exchange", exchange)

    app = FastAPI()
    app.include_router(router.router)
    app.dependency_overrides[router._owner] = lambda: "alice"
    app.state.thread_store = threads = MemoryThreadMetaStore(InMemoryStore())
    await threads.create(THREAD, user_id="alice")
    await threads.create("agent-thread", user_id="alice", metadata={"agent_name": "ops/../x"})
    await threads.create("bob-thread", user_id="bob")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://gateway.example", cookies={ACCESS_TOKEN_COOKIE_NAME: "session"}) as client:
        yield client


async def _sign_in(client, body, query="code=ok"):
    kwargs = {} if body is None else {"json": body}
    response = await client.post("/api/mcp/user-oauth/logs/connect", **kwargs)
    assert response.status_code == 200, response.text
    state = parse_qs(urlsplit(response.json()["authorization_url"]).query)["state"][0]
    return state, (await client.get(f"{CALLBACK}?state={state}&{query}")).headers["location"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("thread_id", "query", "location"),
    [
        (THREAD, "code=ok", "/workspace/chats/thread-1?mcp_oauth=connected&mcp_server=logs"),
        (THREAD, "error=access_denied", "/workspace/chats/thread-1?mcp_oauth=failed&mcp_server=logs"),
        ("agent-thread", "code=ok", "/workspace/agents/ops%2F..%2Fx/chats/agent-thread?mcp_oauth=connected&mcp_server=logs"),
    ],
)
async def test_callback_returns_to_the_conversation(gateway, store, thread_id, query, location):
    state, landing = await _sign_in(gateway, {"thread_id": thread_id}, query)
    assert landing == location
    server = oauth.get_browser_oauth_server("logs")
    assert (oauth.connection_state("logs", server, "alice") == "connected") is ("connected" in location)

    # A replayed callback has no claimed attempt, so it has no conversation.
    replay = await gateway.get(f"{CALLBACK}?state={state}&code=ok")
    assert replay.headers["location"].startswith("/workspace/capabilities?")


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [None, {}])
async def test_connect_without_a_conversation_keeps_the_capability_center_landing(gateway, body):
    _, landing = await _sign_in(gateway, body)
    assert landing == "/workspace/capabilities?tab=plugins&mcp_oauth=connected#my-mcp-connections"


@pytest.mark.asyncio
@pytest.mark.parametrize(("thread_id", "status"), [("bob-thread", 404), ("missing", 404), ("//evil.example", 422)])
async def test_connect_rejects_a_conversation_the_user_does_not_own(gateway, store, thread_id, status):
    response = await gateway.post("/api/mcp/user-oauth/logs/connect", json={"thread_id": thread_id})
    assert response.status_code == status
    assert store.list_delegated_servers("alice") == [], "a rejected target must not touch the saved grant"
