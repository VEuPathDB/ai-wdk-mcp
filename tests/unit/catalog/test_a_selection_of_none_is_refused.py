from __future__ import annotations

import pytest
from veupathdb.domain.parameters import StringValue
from veupathdb.wdk import WDKStringParam

from veupathdb_mcp.catalog import (
    PhyleticListError,
    PhyleticNoSelection,
    is_phyletic_sheet,
    phyletic_values_required,
)

from .conftest import phyletic_search_params


async def test_lists_that_bind_give_the_three_values() -> None:
    values = await phyletic_values_required(
        phyletic_search_params(),
        {
            "included_species": StringValue(value="pfal"),
            "excluded_species": StringValue(value="hsap"),
        },
        "plasmodb",
    )

    assert values == {
        "profile_pattern": StringValue(value="%hsap:N%pfal:Y%"),
        "included_species": StringValue(value="pfal"),
        "excluded_species": StringValue(value="hsap"),
    }


async def test_empty_lists_select_none() -> None:
    with pytest.raises(PhyleticListError) as refused:
        await phyletic_values_required(
            phyletic_search_params(),
            {
                "included_species": StringValue(value=""),
                "excluded_species": StringValue(value=""),
            },
            "plasmodb",
        )

    assert refused.value.refused == PhyleticNoSelection()


async def test_no_stated_list_selects_none() -> None:
    with pytest.raises(PhyleticListError) as refused:
        await phyletic_values_required(phyletic_search_params(), {}, "plasmodb")

    assert refused.value.refused == PhyleticNoSelection()


async def test_a_search_without_the_binding_is_a_misuse() -> None:
    with pytest.raises(ValueError, match="no phyletic binding") as refused:
        await phyletic_values_required(
            [WDKStringParam(name="included_species")],
            {"included_species": StringValue(value="pfal")},
            "plasmodb",
        )

    assert type(refused.value) is ValueError


def test_the_declarations_of_a_phyletic_search_name_its_sheet() -> None:
    assert is_phyletic_sheet(phyletic_search_params())


def test_the_declarations_of_another_search_do_not() -> None:
    assert not is_phyletic_sheet([WDKStringParam(name="included_species")])
