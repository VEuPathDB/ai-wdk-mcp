from __future__ import annotations

import pytest
from pydantic import TypeAdapter
from tests._support.group_cloud_site import recorded_tree
from tests._support.group_count_site import install
from veupathdb import JSONObject
from veupathdb.domain.parameters import species_of
from veupathdb.errors import ValidationError

from veupathdb_mcp.catalog import (
    CountTerm,
    PhyleticPattern,
    write_phyletic_expression,
)

TREE = recorded_tree()
PATTERN: TypeAdapter[PhyleticPattern] = TypeAdapter(PhyleticPattern)
_LABELS = {node.code: node.label for node in TREE.nodes() if not node.clade}


def _counted(raw: JSONObject) -> CountTerm:
    return CountTerm.model_validate({"kind": "count", "of": raw, "condition": "absent"})


def _genomes(raw: JSONObject) -> frozenset[str]:
    return _counted(raw).of.genomes(TREE)


def _of_species(name: str) -> frozenset[str]:
    return frozenset(
        code for code, label in _LABELS.items() if species_of(label) == name
    )


def test_a_species_holds_every_genome_the_taxonomy_lists_under_it() -> None:
    held = _genomes({"kind": "codes", "codes": ["Plasmodium falciparum"]})

    assert held == _of_species("Plasmodium falciparum")
    assert len(held) == 20
    assert {"pfac", "pfai", "pfal"} <= held


def test_a_genus_holds_every_genome_of_its_species() -> None:
    held = _genomes({"kind": "codes", "codes": ["Plasmodium"]})

    assert len(held) == 63
    assert "pyoy" in held
    assert held < _genomes({"kind": "codes", "codes": ["HAEM"]})


def test_a_clade_is_named_by_its_label() -> None:
    assert _genomes({"kind": "codes", "codes": ["Haemosporida"]}) == _genomes(
        {"kind": "codes", "codes": ["HAEM"]}
    )


def test_a_genome_is_named_by_its_label() -> None:
    assert _genomes({"kind": "codes", "codes": ["Plasmodium falciparum 3D7"]}) == {
        "pfal"
    }


def test_a_set_excludes_the_genomes_it_names() -> None:
    held = _genomes(
        {
            "kind": "codes",
            "codes": ["Plasmodium falciparum"],
            "excluding": ["Plasmodium falciparum 3D7"],
        }
    )

    assert held == _of_species("Plasmodium falciparum") - {"pfal"}
    assert len(held) == 19


def test_each_species_of_a_genus_counts_every_species_on_its_own() -> None:
    counted = _counted({"kind": "each_species_of", "codes": ["Plasmodium"]})

    parts = counted.of.parts(TREE)

    assert _of_species("Plasmodium falciparum") in parts
    assert frozenset().union(*parts) == _genomes(
        {"kind": "codes", "codes": ["Plasmodium"]}
    )


def test_a_name_the_taxonomy_lacks_is_refused_by_name() -> None:
    with pytest.raises(ValidationError, match="Plasmodium imaginarium"):
        _genomes({"kind": "codes", "codes": ["Plasmodium imaginarium"]})


def test_an_exclusion_that_leaves_nothing_is_refused() -> None:
    with pytest.raises(ValidationError, match="holds no genome"):
        _genomes(
            {
                "kind": "codes",
                "codes": ["pfal"],
                "excluding": ["Plasmodium falciparum"],
            }
        )


async def test_the_expression_names_every_strain_the_species_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install(monkeypatch, lambda _expression: 7, TREE)
    pattern = PATTERN.validate_python(
        {
            "kind": "all_of",
            "terms": [
                {
                    "kind": "count",
                    "of": {"kind": "codes", "codes": ["pfal"]},
                    "measure": "genomes",
                    "condition": "at_least",
                    "value": 1,
                },
                {
                    "kind": "count",
                    "of": {
                        "kind": "codes",
                        "codes": ["Plasmodium falciparum"],
                        "excluding": ["pfal"],
                    },
                    "condition": "absent",
                },
            ],
        }
    )

    result = await write_phyletic_expression("orthomcl", pattern)

    assert set(result.codes) == _of_species("Plasmodium falciparum")
