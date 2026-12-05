"""The ASGI app the veupathdb-wdk-mcp container serves."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager

import httpx
import pytest
from mcp.shared.auth import ProtectedResourceMetadata
from mcp.types import CallToolResult, JSONRPCResponse, ListToolsResult, TextContent
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.applications import Starlette
from veupathdb.wdk import (
    open_search_gate,
    open_strategy_gate,
    search_gate,
    strategy_gate,
    use_search_gate,
    use_strategy_gate,
)

from veupathdb_mcp import __main__ as entrypoint
from veupathdb_mcp import __version__
from veupathdb_mcp.__main__ import HEALTH_PATH, ServerHealth, build_app
from veupathdb_mcp.metadata import DEFAULT_MCP_PATH
from veupathdb_mcp.search_line import ExpensiveSearch, install_search_line
from veupathdb_mcp.server import SERVER_NAME, TOOLS, build_server
from veupathdb_mcp.strategy_line import install_strategy_line

BASE_URL = "https://wdk-mcp.test"
METADATA_PATH = "/.well-known/oauth-protected-resource/mcp"
SERVICE_SECRET = "wdk-mcp-service-secret-0123456789ab"
UNSERVED_SITE = "not-a-veupathdb-site"

_NO_CREDENTIAL = "The call carried no verified credential."


@pytest.fixture
def mcp_deployment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("WDK_MCP_BASE_URL", BASE_URL)
    monkeypatch.setenv("WDK_MCP_SERVICE_TOKENS", f"gene-page:{SERVICE_SECRET}")
    return


@asynccontextmanager
async def _serving() -> AsyncIterator[httpx.AsyncClient]:
    """The container's app, with the lifespan uvicorn would have run."""
    app: Starlette = build_app()
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://wdk-mcp.test"
        ) as client,
    ):
        yield client


async def _rpc(
    client: httpx.AsyncClient,
    method: str,
    params: dict[str, object] | None = None,
    token: str | None = None,
) -> httpx.Response:
    headers = {
        "accept": "application/json, text/event-stream",
        "content-type": "application/json",
    }
    if token is not None:
        headers["authorization"] = f"Bearer {token}"
    return await client.post(
        DEFAULT_MCP_PATH,
        headers=headers,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
    )


def _rpc_result(response: httpx.Response) -> object:
    """The JSON-RPC result carried by the response's single SSE frame."""
    frame = next(
        line.removeprefix("data: ")
        for line in response.text.splitlines()
        if line.startswith("data: ")
    )
    return JSONRPCResponse.model_validate_json(frame).result


def _error_text(result: CallToolResult) -> str:
    return " ".join(
        block.text for block in result.content if isinstance(block, TextContent)
    )


async def test_the_health_route_answers_a_probe_without_a_credential(
    mcp_deployment: None,
) -> None:
    del mcp_deployment

    async with _serving() as client:
        response = await client.get(HEALTH_PATH)

    assert response.status_code == 200
    health = ServerHealth.model_validate_json(response.content)
    assert health.status == "healthy"
    assert health.server == SERVER_NAME


async def test_the_protected_resource_document_is_served_without_a_credential(
    mcp_deployment: None,
) -> None:
    del mcp_deployment

    async with _serving() as client:
        response = await client.get(METADATA_PATH)

    assert response.status_code == 200
    document = ProtectedResourceMetadata.model_validate_json(response.content)
    assert str(document.resource) == f"{BASE_URL}{DEFAULT_MCP_PATH}"


async def test_an_uncredentialed_tools_list_is_refused_with_the_challenge(
    mcp_deployment: None,
) -> None:
    del mcp_deployment

    async with _serving() as client:
        response = await _rpc(client, "tools/list")

    assert response.status_code == 401
    challenge = response.headers["www-authenticate"]
    assert f'resource_metadata="{BASE_URL}{METADATA_PATH}"' in challenge


async def test_a_credentialed_tools_list_serves_the_published_inventory(
    mcp_deployment: None,
) -> None:
    del mcp_deployment

    async with _serving() as client:
        response = await _rpc(client, "tools/list", token=SERVICE_SECRET)

    assert response.status_code == 200
    listing = ListToolsResult.model_validate(_rpc_result(response))
    assert sorted(tool.name for tool in listing.tools) == sorted(
        row.fn.__name__ for row in TOOLS
    )


async def test_the_verified_credential_reaches_the_tool_layer(
    mcp_deployment: None,
) -> None:
    """The served stack installs the auth context the tool layer reads."""
    del mcp_deployment

    async with _serving() as client:
        response = await _rpc(
            client,
            "tools/call",
            {"name": "list_record_types", "arguments": {"site_id": UNSERVED_SITE}},
            token=SERVICE_SECRET,
        )

    assert response.status_code == 200
    result = CallToolResult.model_validate(_rpc_result(response))
    assert result.isError is True
    message = _error_text(result)
    assert _NO_CREDENTIAL not in message
    assert UNSERVED_SITE in message


def test_the_server_declares_the_deployments_version() -> None:
    assert build_server().version == __version__


def _served_port(monkeypatch: pytest.MonkeyPatch) -> int:
    ports: list[int] = []

    def serve(app: Starlette, *, host: str, port: int) -> None:
        del app, host
        ports.append(port)

    monkeypatch.setattr(entrypoint.uvicorn, "run", serve)
    entrypoint.main()
    [port] = ports
    return port


@pytest.mark.usefixtures("mcp_deployment")
def test_the_server_serves_on_8100_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("WDK_MCP_PORT", raising=False)

    assert _served_port(monkeypatch) == 8100


@pytest.mark.usefixtures("mcp_deployment")
def test_the_server_serves_on_the_port_the_environment_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WDK_MCP_PORT", "18123")

    assert _served_port(monkeypatch) == 18123


@pytest.fixture
def open_gate() -> Iterator[None]:
    use_search_gate(open_search_gate)
    use_strategy_gate(open_strategy_gate)
    yield
    use_search_gate(open_search_gate)
    use_strategy_gate(open_strategy_gate)


@pytest.mark.usefixtures("mcp_deployment", "open_gate")
async def test_a_server_with_a_database_joins_the_expensive_search_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://index@db.invalid/index")

    async with _serving():
        installed = search_gate()

    assert installed is not open_search_gate


@pytest.mark.usefixtures("mcp_deployment", "open_gate")
async def test_a_server_with_a_database_joins_the_strategy_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://index@db.invalid/index")

    async with _serving():
        installed = strategy_gate()

    assert installed is not open_strategy_gate


@pytest.mark.usefixtures("mcp_deployment", "open_gate")
async def test_a_server_without_a_database_keeps_the_open_strategy_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)

    async with _serving():
        installed = strategy_gate()

    assert installed is open_strategy_gate


@pytest.mark.usefixtures("mcp_deployment", "open_gate")
async def test_a_server_without_a_database_keeps_the_open_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)

    async with _serving():
        installed = search_gate()

    assert installed is open_search_gate


@pytest.mark.usefixtures("mcp_deployment", "open_gate")
async def test_the_served_line_uses_the_configured_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://index@db.invalid/index")
    monkeypatch.setenv("SEARCH_LINE_POOL_SIZE", "2")
    monkeypatch.setenv("SEARCH_LINE_MAX_OVERFLOW", "0")
    monkeypatch.setenv("SEARCH_LINE_POOL_TIMEOUT_SECONDS", "90")
    built: list[AsyncEngine] = []

    def recorded(
        database_url: str,
        expensive: ExpensiveSearch | None = None,
        *,
        pool_size: int,
        max_overflow: int,
        pool_timeout: float | None,
    ) -> AsyncEngine:
        assert expensive is None
        engine = install_search_line(
            database_url,
            pool_size=pool_size,
            max_overflow=max_overflow,
            pool_timeout=pool_timeout,
        )
        built.append(engine)
        return engine

    monkeypatch.setattr(entrypoint, "install_search_line", recorded)

    async with _serving():
        pass

    [engine] = built
    assert engine.pool.size() == 2
    assert engine.pool.timeout() == pytest.approx(90.0)


@pytest.mark.usefixtures("mcp_deployment", "open_gate")
async def test_the_strategy_line_has_a_pool_of_its_own_not_the_index_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://index@db.invalid/index")
    monkeypatch.setenv("STRATEGY_LINE_POOL_SIZE", "3")
    monkeypatch.setenv("STRATEGY_LINE_MAX_OVERFLOW", "0")
    monkeypatch.setenv("STRATEGY_LINE_POOL_TIMEOUT_SECONDS", "45")
    built: list[AsyncEngine] = []

    def recorded(
        database_url: str,
        *,
        pool_size: int,
        max_overflow: int,
        pool_timeout: float | None,
    ) -> AsyncEngine:
        engine = install_strategy_line(
            database_url,
            pool_size=pool_size,
            max_overflow=max_overflow,
            pool_timeout=pool_timeout,
        )
        built.append(engine)
        return engine

    monkeypatch.setattr(entrypoint, "install_strategy_line", recorded)

    async with _serving():
        pass

    [engine] = built
    assert engine.pool.size() == 3
    assert engine.pool.timeout() == pytest.approx(45.0)
