from __future__ import annotations

import pytest
from veupathdb import JSONObject
from veupathdb.domain import SearchContext
from veupathdb.domain.parameters import ParamValue, StringValue
from veupathdb.errors import ValidationError
from veupathdb.wdk import WDKParameter, WDKStringParam

from veupathdb_mcp.catalog import param_validation
from veupathdb_mcp.catalog.param_validation import validate_parameters

from .conftest import (
    hidden_map_param,
    no_dependent_refresh,
    validation_callbacks,
    wdk_search_response,
)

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
        hidden_map_param("phyletic_term_map", _TERMS),
        hidden_map_param("phyletic_indent_map", _INDENTS),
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


def _serve(
    monkeypatch: pytest.MonkeyPatch,
    parameters: list[WDKParameter],
    *,
    errors: JSONObject | None = None,
) -> list[dict[str, ParamValue]]:
    response = wdk_search_response(
        _CTX.search_name,
        parameters,
        level="SEMANTIC" if errors is None else "DISPLAYABLE",
        is_valid=errors is None,
        errors=errors,
    )
    sent: list[dict[str, ParamValue]] = []

    async def _details(
        ctx: SearchContext,
        *,
        resolved_record_type: str,
        parameters: dict[str, ParamValue],
    ) -> param_validation.ResolvedSearch:
        del ctx, resolved_record_type
        sent.append(dict(parameters))
        return param_validation.ResolvedSearch(response=response, values_were_read=True)

    monkeypatch.setattr(param_validation, "resolve_search_details", _details)
    monkeypatch.setattr(
        param_validation, "get_refreshed_dependent_params", no_dependent_refresh
    )
    return sent


@pytest.fixture
def ortholog_pattern(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, ParamValue]]:
    return _serve(monkeypatch, _ortholog_pattern())


async def test_stated_lists_send_their_pattern(
    ortholog_pattern: list[dict[str, ParamValue]],
) -> None:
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
    assert ortholog_pattern[-1]["profile_pattern"] == StringValue(
        value="%ecun:N%eint:Y%"
    )


async def test_a_changed_list_replaces_the_held_pattern(
    ortholog_pattern: list[dict[str, ParamValue]],
) -> None:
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
    assert ortholog_pattern[-1]["profile_pattern"] == StringValue(
        value="%ecun:Y%eint:N%"
    )
    assert ortholog_pattern[-1]["excluded_species"] == StringValue(value="eint")


async def test_lists_that_select_nothing_are_refused(
    ortholog_pattern: list[dict[str, ParamValue]],
) -> None:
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


async def test_stated_lists_win_over_a_stated_pattern(
    ortholog_pattern: list[dict[str, ParamValue]],
) -> None:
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


async def test_a_list_naming_an_unknown_species_is_refused_with_candidates(
    ortholog_pattern: list[dict[str, ParamValue]],
) -> None:
    del ortholog_pattern
    with pytest.raises(ValidationError) as refused:
        await validate_parameters(
            _CTX,
            stated={"included_species": StringValue(value="Encephalitozoon hellem")},
            callbacks=validation_callbacks(),
            about=None,
        )

    assert (refused.value.detail or "").startswith(
        "included_species names no entry ['Encephalitozoon hellem']. Nearest entries: "
    )


async def test_a_verdict_on_the_unchanged_held_list_passes_the_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve(
        monkeypatch,
        _ortholog_pattern(),
        errors={"general": [], "byKey": {"excluded_species": ["Retired code"]}},
    )

    validated = await validate_parameters(
        _CTX,
        stated={"included_species": StringValue(value="eint")},
        context={
            "included_species": StringValue(value=""),
            "excluded_species": StringValue(value="ecun"),
            "profile_pattern": StringValue(value="%ecun:N%"),
        },
        callbacks=validation_callbacks(),
        about=None,
    )

    assert validated.params == {
        "included_species": StringValue(value="eint"),
        "profile_pattern": StringValue(value="%ecun:N%eint:Y%"),
    }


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


async def test_a_list_name_on_another_search_states_only_itself(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve(
        monkeypatch,
        [WDKStringParam(name="included_species", display_name="included_species")],
    )

    validated = await validate_parameters(
        _CTX,
        stated={"included_species": StringValue(value="eint")},
        callbacks=validation_callbacks(),
        about=None,
    )

    assert validated.params == {"included_species": StringValue(value="eint")}
