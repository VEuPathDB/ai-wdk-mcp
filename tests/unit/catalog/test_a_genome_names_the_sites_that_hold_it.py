"""A component site holds an organism when its genome list names the organism
or one of its strains."""

from __future__ import annotations

import asyncio
import time

import pytest
from veupathdb.errors import WDKError

from veupathdb_mcp.catalog import OrganismHolders, organisms, sites_holding_organism

_GENOMES = {
    "toxodb": ["Neospora caninum Liverpool", "Toxoplasma gondii ME49"],
    "plasmodb": ["Plasmodium falciparum 3D7", "Plasmodium vivax P01"],
    "hostdb": ["Homo sapiens REF"],
}


_BUDGET = 0.05
_HANG = 10.0


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    read: list[str] = []

    async def genomes(site_id: str) -> list[str]:
        read.append(site_id)
        if site_id == "cryptodb":
            msg = "cryptodb did not answer"
            raise WDKError(msg)
        if site_id == "giardiadb":
            await asyncio.sleep(_HANG)
        return _GENOMES.get(site_id, [])

    monkeypatch.setattr(organisms, "list_organisms", genomes)
    return read


async def test_a_genome_with_no_dataset_names_its_site(asked: list[str]) -> None:
    assert [
        (await sites_holding_organism(name, budget_seconds=_BUDGET)).sites
        for name in ("Toxoplasma gondii ME49", "Homo sapiens REF")
    ] == [["toxodb"], ["hostdb"]]


async def test_a_species_names_the_site_of_its_strains(asked: list[str]) -> None:
    assert (
        await sites_holding_organism("plasmodium  falciparum", budget_seconds=_BUDGET)
    ).sites == ["plasmodb"]


async def test_a_part_of_a_name_names_no_site(asked: list[str]) -> None:
    assert (
        await sites_holding_organism("Toxoplasma gondii ME4", budget_seconds=_BUDGET)
    ).sites == []


async def test_veupathdb_itself_is_never_read(asked: list[str]) -> None:
    await sites_holding_organism("Toxoplasma gondii ME49", budget_seconds=_BUDGET)

    assert "veupathdb" not in asked
    assert "toxodb" in asked


async def test_a_site_that_does_not_answer_is_named_beside_the_holders(
    asked: list[str],
) -> None:
    held = await sites_holding_organism(
        "Toxoplasma gondii ME49", budget_seconds=_BUDGET
    )

    assert held == OrganismHolders(
        sites=["toxodb"], unanswered=["cryptodb", "giardiadb"]
    )


async def test_a_site_that_hangs_past_the_budget_does_not_hold_the_answer(
    asked: list[str],
) -> None:
    start = time.monotonic()

    held = await sites_holding_organism(
        "Toxoplasma gondii ME49", budget_seconds=_BUDGET
    )

    assert ("giardiadb" in held.unanswered, time.monotonic() - start < _HANG / 2) == (
        True,
        True,
    )
