"""A component site holds an organism when its genome list names the organism
or one of its strains."""

from __future__ import annotations

import asyncio
import time

import pytest
from veupathdb.errors import WDKError

from veupathdb_mcp.catalog import OrganismHolders, organisms, sites_holding_organisms

_GENOMES = {
    "toxodb": ["Neospora caninum Liverpool", "Toxoplasma gondii ME49"],
    "plasmodb": ["Plasmodium falciparum 3D7", "Plasmodium vivax P01"],
    "hostdb": ["Homo sapiens REF"],
}


_BUDGET = 0.05
_HANG = 10.0


async def _held(name: str) -> OrganismHolders:
    return (await sites_holding_organisms([name], budget_seconds=_BUDGET))[name]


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
        (await _held(name)).sites
        for name in ("Toxoplasma gondii ME49", "Homo sapiens REF")
    ] == [["toxodb"], ["hostdb"]]


async def test_a_species_names_the_site_of_its_strains(asked: list[str]) -> None:
    assert (await _held("plasmodium  falciparum")).sites == ["plasmodb"]


async def test_a_part_of_a_name_names_no_site(asked: list[str]) -> None:
    assert (await _held("Toxoplasma gondii ME4")).sites == []


async def test_veupathdb_itself_is_never_read(asked: list[str]) -> None:
    await _held("Toxoplasma gondii ME49")

    assert "veupathdb" not in asked
    assert "toxodb" in asked


async def test_a_site_that_does_not_answer_is_named_beside_the_holders(
    asked: list[str],
) -> None:
    held = await _held("Toxoplasma gondii ME49")

    assert held == OrganismHolders(
        sites=["toxodb"], unanswered=["cryptodb", "giardiadb"]
    )


async def test_a_site_that_hangs_past_the_budget_does_not_hold_the_answer(
    asked: list[str],
) -> None:
    start = time.monotonic()

    held = await _held("Toxoplasma gondii ME49")

    assert ("giardiadb" in held.unanswered, time.monotonic() - start < _HANG / 2) == (
        True,
        True,
    )


async def test_many_names_read_each_site_once(asked: list[str]) -> None:
    names = ["Toxoplasma gondii ME49", "Plasmodium falciparum", "Homo sapiens", "x"]

    held = await sites_holding_organisms(names, budget_seconds=_BUDGET)

    assert sorted(asked) == sorted(set(asked))
    assert {name: answer.sites for name, answer in held.items()} == {
        "Toxoplasma gondii ME49": ["toxodb"],
        "Plasmodium falciparum": ["plasmodb"],
        "Homo sapiens": ["hostdb"],
        "x": [],
    }


async def test_every_name_names_the_sites_that_did_not_answer(
    asked: list[str],
) -> None:
    held = await sites_holding_organisms(
        ["Toxoplasma gondii ME49", "Plasmodium vivax P01"], budget_seconds=_BUDGET
    )

    assert [answer.unanswered for answer in held.values()] == [
        ["cryptodb", "giardiadb"],
        ["cryptodb", "giardiadb"],
    ]


async def test_no_name_reads_no_site(asked: list[str]) -> None:
    assert (await sites_holding_organisms(["  "], budget_seconds=_BUDGET), asked) == (
        {"  ": OrganismHolders()},
        [],
    )
