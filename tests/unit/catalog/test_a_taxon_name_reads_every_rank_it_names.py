from __future__ import annotations

from copy import deepcopy
from typing import Any

from veupathdb.domain.parameters import PhyleticTree
from veupathdb.testing.wdk_fixtures import load_recorded
from veupathdb.wdk import WDKAnswer, ortho_taxonomy_of

from veupathdb_mcp.catalog.phyletic_pattern import CodeSet

_SPECIES = "Plasmodium falciparum"
_BARE = "pfxx"


def _with_a_bare_species_genome() -> PhyleticTree:
    body: dict[str, Any] = deepcopy(load_recorded("orthomcl_taxonomy").body)
    taxons = body["records"][0]["tables"]["Taxons"]
    strain = next(row for row in taxons if row["three_letter_abbrev"] == "pfag")
    taxons.append(
        {
            **strain,
            "orthomcl_clade_id": "999001",
            "three_letter_abbrev": _BARE,
            "name": _SPECIES,
        }
    )
    tree = ortho_taxonomy_of(WDKAnswer.model_validate(body))
    assert tree is not None
    return tree


def _read(tree: PhyleticTree, name: str) -> frozenset[str]:
    return CodeSet(kind="codes", codes=[name]).genomes(tree)


def _strains(tree: PhyleticTree) -> frozenset[str]:
    return frozenset(
        node.code
        for node in tree.nodes()
        if not node.clade and node.label.startswith(f"{_SPECIES} ")
    )


def test_a_species_name_covers_the_genome_it_labels_and_every_strain() -> None:
    tree = _with_a_bare_species_genome()
    strains = _strains(tree)

    assert (len(strains), _read(tree, _SPECIES)) == (20, strains | {_BARE})


def test_a_genome_s_full_label_is_that_genome() -> None:
    tree = _with_a_bare_species_genome()

    assert [
        _read(tree, "Plasmodium falciparum 7G8"),
        _read(tree, "plasmodium falciparum 3d7"),
        _read(tree, "Plasmodium chabaudi chabaudi"),
    ] == [frozenset({"pfag"}), frozenset({"pfal"}), frozenset({"pcha"})]


def test_a_genus_name_covers_every_species_under_it() -> None:
    tree = _with_a_bare_species_genome()
    genus = _read(tree, "Plasmodium")

    assert {_BARE, "pfal", "pfag", "pcha", "pccb"} <= genus
    assert all(
        node.label.startswith("Plasmodium ")
        for node in tree.nodes()
        if node.code in genus
    )
