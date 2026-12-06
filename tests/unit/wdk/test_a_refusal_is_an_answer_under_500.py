"""A WDK answer under 500 refuses the request; 500 and over is the service failing."""

from __future__ import annotations

import pytest
from veupathdb.errors import WDKError

from veupathdb_mcp.wdk.refusal import refused_by_the_site


@pytest.mark.parametrize(
    ("status", "refused"),
    [(400, True), (404, True), (422, True), (500, False), (503, False)],
)
def test_a_status_under_500_is_a_refusal(status: int, refused: bool) -> None:
    assert refused_by_the_site(WDKError("answered", status)) is refused
