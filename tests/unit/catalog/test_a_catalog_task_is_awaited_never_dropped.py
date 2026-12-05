from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from structlog.testing import capture_logs

from veupathdb_mcp.catalog import discovery_service
from veupathdb_mcp.catalog.discovery import CatalogPolicy
from veupathdb_mcp.catalog.discovery_service import (
    CatalogTasks,
    DiscoveryService,
    settle_catalog_tasks,
)

MIB = 1024 * 1024


class _SyncError(RuntimeError):
    pass


async def _fails() -> None:
    raise _SyncError


async def test_a_sync_that_raises_is_logged() -> None:
    tasks = CatalogTasks()

    with capture_logs() as logs:
        tasks.spawn(_fails(), name="index-sync-plasmodb")
        await tasks.settle()

    [failed] = [log for log in logs if log["log_level"] == "error"]
    assert failed["task"] == "index-sync-plasmodb"
    assert isinstance(failed["exc_info"], _SyncError)
    assert tasks.running == 0


async def test_a_sync_still_running_is_awaited_by_the_settle() -> None:
    tasks = CatalogTasks()
    release = asyncio.Event()
    written: list[str] = []

    async def sync() -> None:
        await release.wait()
        written.append("plasmodb")

    tasks.spawn(sync(), name="index-sync-plasmodb")
    asyncio.get_running_loop().call_soon(release.set)
    await tasks.settle()

    assert (written, tasks.running) == (["plasmodb"], 0)


async def test_a_sync_spawned_while_settling_is_awaited_too() -> None:
    tasks = CatalogTasks()
    written: list[str] = []

    async def second() -> None:
        written.append("second")

    async def first() -> None:
        tasks.spawn(second(), name="second")
        written.append("first")

    tasks.spawn(first(), name="first")
    await tasks.settle()

    assert written == ["first", "second"]


class _SyncingCatalog:
    def __init__(self, site_id: str, *, spawn: object, **host: object) -> None:
        del host
        self.site_id = site_id
        self.spawn = spawn
        self.synced = False

    async def load(self, client: object) -> None:
        del client
        self.spawn(self._sync(), name=f"index-sync-{self.site_id}")

    async def _sync(self) -> None:
        await asyncio.sleep(0)
        self.synced = True

    @property
    def memory_bytes(self) -> int:
        return MIB


class _Router:
    def get_client(self, site_id: str) -> str:
        return f"client-{site_id}"


async def test_the_service_awaits_the_sync_a_catalog_load_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(discovery_service, "SearchCatalog", _SyncingCatalog)
    monkeypatch.setattr(discovery_service, "get_site_router", _Router)
    service = DiscoveryService(
        cache_dir=Path("/nonexistent"),
        budget_bytes=100 * MIB,
        policy=CatalogPolicy(),
    )
    monkeypatch.setitem(discovery_service._discovery_holder, "v", service)

    catalog = await service.get_catalog("plasmodb")
    await settle_catalog_tasks()

    assert catalog.synced is True


async def test_no_service_built_settles_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delitem(discovery_service._discovery_holder, "v", raising=False)

    await settle_catalog_tasks()

    assert "v" not in discovery_service._discovery_holder
