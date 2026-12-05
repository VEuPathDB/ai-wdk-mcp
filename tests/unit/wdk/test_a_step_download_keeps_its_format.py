from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from veupathdb.auth_context import veupathdb_auth_token_ctx
from veupathdb.wdk import DownloadFormat, TemporaryResultsAPI, VEuPathDBClient

from veupathdb_mcp.tool_payloads import StepDownloadUrl
from veupathdb_mcp.tools.user_tools import get_step_download_url
from veupathdb_mcp.wdk import step_preview

_STEP = 4401
_BASE = "https://plasmodb.invalid/service"


class _Site:
    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []

    def answer(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/service/temporary-results":
            self.created.append(json.loads(request.content))
            return httpx.Response(200, json={"id": "abc"})
        return httpx.Response(404)


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Site]:
    held = _Site()
    client = VEuPathDBClient(
        base_url=_BASE, site_id="plasmodb", transport=httpx.MockTransport(held.answer)
    )
    monkeypatch.setattr(
        step_preview,
        "get_results_api",
        lambda site_id: TemporaryResultsAPI(client, user_id="1"),
    )
    reset = veupathdb_auth_token_ctx.set("a-registered-token")
    yield held
    veupathdb_auth_token_ctx.reset(reset)


@pytest.mark.parametrize(
    ("output_format", "attachment"), [("csv", "csv"), ("tab", "text")]
)
async def test_a_table_download_is_the_sites_tabular_report(
    site: _Site, output_format: DownloadFormat, attachment: str
) -> None:
    served = await get_step_download_url(
        "plasmodb", _STEP, output_format=output_format, attributes=["primary_key"]
    )

    assert (served, site.created) == (
        StepDownloadUrl(
            step_id=_STEP,
            format=output_format,
            download_url=f"{_BASE}/temporary-results/abc",
        ),
        [
            {
                "stepId": _STEP,
                "reportName": "attributesTabular",
                "reportConfig": {
                    "attributes": ["primary_key"],
                    "includeHeader": True,
                    "attachmentType": attachment,
                },
            }
        ],
    )


async def test_a_json_download_is_the_standard_report(site: _Site) -> None:
    await get_step_download_url(
        "plasmodb", _STEP, output_format="json", attributes=["gene_product"]
    )

    assert site.created == [
        {
            "stepId": _STEP,
            "reportName": "standard",
            "reportConfig": {"attributes": ["gene_product"]},
        }
    ]
