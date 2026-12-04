from __future__ import annotations

from typing import cast

import pytest
from pydantic import JsonValue
from veupathdb import JSONObject
from veupathdb.domain import SearchContext
from veupathdb.domain.parameters import ParamValue, StringValue
from veupathdb.errors import ValidationError
from veupathdb.wdk import WDKEnumParam, WDKParameter, WDKStringParam

from veupathdb_mcp.catalog import param_validation
from veupathdb_mcp.catalog.param_validation import validate_parameters

from .conftest import no_dependent_refresh, validation_callbacks, wdk_search_response

_CTX = SearchContext(
    site_id="microsporidiadb",
    record_type="transcript",
    search_name="GenesByOrthologPattern",
)
_TERMS = [
    ["eint", "Encephalitozoon intestinalis ATCC 50506", None],
    ["ecun", "Encephalitozoon cuniculi GB-M1", None],
]
_INDENTS = [["eint", "1", None], ["ecun", "1", None]]


def _map_param(name: str, entries: list[list[str | None]]) -> WDKParameter:
    raw: JSONObject = {
        "type": "multi-pick-vocabulary",
        "name": name,
        "display_name": name,
        "display_type": "checkBox",
        "is_visible": False,
        "allow_empty_value": True,
        "initial_display_value": "[]",
        "vocabulary": cast("JsonValue", entries),
    }
    return cast("WDKParameter", WDKEnumParam.model_validate(raw))


def _ortholog_pattern() -> list[WDKParameter]:
    return [
        WDKStringParam(
            name="profile_pattern",
            display_name="profile_pattern",
            is_visible=False,
            allow_empty_value=False,
            initial_display_value="%",
        ),
        *(
            WDKStringParam(
                name=name,
                display_name=name,
                allow_empty_value=True,
                initial_display_value="",
            )
            for name in ("included_species", "excluded_species")
        ),
        _map_param("phyletic_term_map", _TERMS),
        _map_param("phyletic_indent_map", _INDENTS),
    ]


def _signal_peptide() -> list[WDKParameter]:
    return [
        WDKStringParam(
            name="min_score", display_name="min_score", initial_display_value="0.5"
        ),
        WDKStringParam(
            name="algorithm",
            display_name="algorithm",
            is_visible=False,
            is_read_only=True,
            initial_display_value="signalp",
        ),
    ]


def _serve(monkeypatch: pytest.MonkeyPatch, parameters: list[WDKParameter]) -> None:
    response = wdk_search_response(_CTX.search_name, parameters)

    async def _details(
        ctx: SearchContext,
        *,
        resolved_record_type: str,
        parameters: dict[str, ParamValue],
    ) -> param_validation.ResolvedSearch:
        del ctx, resolved_record_type, parameters
        return param_validation.ResolvedSearch(response=response, values_were_read=True)

    monkeypatch.setattr(param_validation, "resolve_search_details", _details)
    monkeypatch.setattr(
        param_validation, "get_refreshed_dependent_params", no_dependent_refresh
    )


@pytest.fixture
def ortholog_pattern(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, _ortholog_pattern())


async def test_stated_lists_send_their_pattern(ortholog_pattern: None) -> None:
    del ortholog_pattern
    validated = await validate_parameters(
        _CTX,
        stated={
            "included_species": StringValue(value="eint"),
            "excluded_species": StringValue(value="ecun"),
        },
        callbacks=validation_callbacks(),
        about=None,
    )

    assert validated.params["profile_pattern"] == StringValue(value="%ecun:N%eint:Y%")


async def test_a_changed_list_replaces_the_held_pattern(
    ortholog_pattern: None,
) -> None:
    del ortholog_pattern
    validated = await validate_parameters(
        _CTX,
        stated={"excluded_species": StringValue(value="eint")},
        context={
            "included_species": StringValue(value="ecun"),
            "excluded_species": StringValue(value="ecun"),
            "profile_pattern": StringValue(value="%ecun:N%eint:Y%"),
        },
        callbacks=validation_callbacks(),
        about=None,
    )

    assert validated.params["profile_pattern"] == StringValue(value="%ecun:Y%eint:N%")


async def test_lists_that_select_nothing_are_refused(ortholog_pattern: None) -> None:
    del ortholog_pattern
    with pytest.raises(ValidationError, match="select no species"):
        await validate_parameters(
            _CTX,
            stated={
                "included_species": StringValue(value=""),
                "excluded_species": StringValue(value=""),
            },
            callbacks=validation_callbacks(),
            about=None,
        )


async def test_stated_lists_win_over_a_stated_pattern(ortholog_pattern: None) -> None:
    del ortholog_pattern
    validated = await validate_parameters(
        _CTX,
        stated={
            "included_species": StringValue(value="eint"),
            "excluded_species": StringValue(value="ecun"),
            "profile_pattern": StringValue(value="%ecun:Y%eint:Y%"),
        },
        callbacks=validation_callbacks(),
        about=None,
    )

    assert validated.params["profile_pattern"] == StringValue(value="%ecun:N%eint:Y%")


async def test_a_search_without_species_lists_is_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve(monkeypatch, _signal_peptide())

    validated = await validate_parameters(
        SearchContext("microsporidiadb", "transcript", "GenesWithSignalPeptide"),
        stated={"min_score": StringValue(value="0.7")},
        callbacks=validation_callbacks(),
        about=None,
    )

    assert validated.params == {
        "min_score": StringValue(value="0.7"),
        "algorithm": StringValue(value="signalp"),
    }
