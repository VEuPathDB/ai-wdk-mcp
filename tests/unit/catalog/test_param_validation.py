"""Validating parameters against WDK: dependent refresh and the errors it carries."""

from __future__ import annotations

from typing import Any, cast

import pytest
from pydantic import JsonValue
from veupathdb import JSONObject
from veupathdb.domain import SearchContext
from veupathdb.domain.parameters import (
    MultiPickValue,
    ParamSpecNormalized,
    ParamValue,
    SinglePickValue,
)
from veupathdb.errors import ValidationError, WDKError
from veupathdb.wdk import WDKEnumParam, WDKParameter, WDKSearchResponse

from veupathdb_mcp.catalog import param_validation

from .conftest import (
    no_dependent_refresh,
    validation_callbacks,
    wdk_search_response,
)

_REFRESH_FAILED = "refresh failed"
_CTX = SearchContext(
    site_id="plasmodb", record_type="transcript", search_name="GenesByOrganism"
)
_PROFILE_CTX = SearchContext(
    site_id="plasmodb", record_type="transcript", search_name="GenesByProfile"
)
_STATIC_TAXON_VOCAB = [
    ["TaxonA", "Taxon A", None],
    ["TaxonB", "Taxon B", None],
    ["TaxonC", "Taxon C", None],
]
_REFRESHED_TAXON_VOCAB = [["TaxonA", "Taxon A", None]]


def _enum_param(
    name: str,
    *,
    type_: str = "single-pick-vocabulary",
    vocab: list[list[str | None]],
    dependent_params: list[str] | None = None,
    hidden_default: str | None = None,
) -> WDKParameter:
    raw: JSONObject = {
        "type": type_,
        "name": name,
        "display_name": name,
        "vocabulary": cast("JsonValue", vocab),
        "dependent_params": cast("JsonValue", list(dependent_params or [])),
        "allow_empty_value": False,
    }
    if hidden_default is not None:
        raw["is_visible"] = False
        raw["initial_display_value"] = hidden_default
    return cast("WDKParameter", WDKEnumParam.model_validate(raw))


def _serve(
    monkeypatch: pytest.MonkeyPatch,
    response: WDKSearchResponse,
    refresh: Any,
) -> None:
    async def _resolve(
        ctx: SearchContext, *, resolved_record_type: str, parameters: JSONObject
    ) -> param_validation.ResolvedSearch:
        del ctx, resolved_record_type, parameters
        return param_validation.ResolvedSearch(response=response, values_were_read=True)

    monkeypatch.setattr(param_validation, "resolve_search_details", _resolve)
    monkeypatch.setattr(param_validation, "get_refreshed_dependent_params", refresh)


@pytest.fixture
def stub_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    organism = _enum_param(
        "organism",
        vocab=[["Pf3D7", "P. falciparum 3D7", None], ["PvP01", "P. vivax P01", None]],
        dependent_params=["taxon"],
    )
    taxon = _enum_param("taxon", vocab=_STATIC_TAXON_VOCAB)
    refreshed_taxon = _enum_param("taxon", vocab=_REFRESHED_TAXON_VOCAB)

    async def _refresh(
        ctx: SearchContext, *, parameter_name: str, context_values: JSONObject
    ) -> list[WDKParameter]:
        del ctx, context_values
        return [refreshed_taxon] if parameter_name == "organism" else []

    _serve(
        monkeypatch,
        wdk_search_response(
            "GenesByOrganism",
            [organism, taxon],
            level="NONE",
            is_valid=False,
        ),
        _refresh,
    )


class TestTheErrorCarriesThePostRefreshVocabulary:
    async def test_an_invalid_dependent_value_names_the_refreshed_options(
        self, stub_validation: None
    ) -> None:
        del stub_validation
        with pytest.raises(ValidationError) as excinfo:
            await param_validation.validate_parameters(
                _CTX,
                stated={
                    "organism": SinglePickValue(value="Pf3D7"),
                    "taxon": SinglePickValue(value="TaxonB"),
                },
                callbacks=validation_callbacks(),
                about=None,
            )

        assert excinfo.value.errors is not None
        entry = cast("dict[str, Any]", excinfo.value.errors[0])
        assert entry["param"] == "taxon"
        assert entry["value"] == "TaxonB"
        assert entry["candidates"] == [{"value": "TaxonA", "display": "Taxon A"}]


class TestNothingLooksAtTheValuesWhenNobodyJudgedThem:
    """A ``NONE`` bundle reports invalid with no errors and means nobody looked.

    The pre-flight casts no verdict of its own there: the push carries the
    values to the endpoint that judges them.
    """

    async def test_an_omitted_required_param_is_not_refused(
        self, stub_validation: None
    ) -> None:
        del stub_validation

        result = await param_validation.validate_parameters(
            _CTX,
            stated={"organism": SinglePickValue(value="Pf3D7")},
            callbacks=validation_callbacks(),
            about=None,
        )

        assert set(result.params) == {"organism"}


class TestARequiredValueLeftOutIsRefusedWithItsDefault:
    async def test_a_visible_required_param_left_out_is_refused_naming_its_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        version = WDKEnumParam.model_validate(
            {
                "type": "single-pick-vocabulary",
                "name": "signalp_version",
                "display_name": "Version",
                "vocabulary": [["SignalP-6.0", "SignalP-6.0", None]],
                "allow_empty_value": False,
                "initial_display_value": "SignalP-6.0",
            }
        )
        organism = _enum_param("organism", vocab=[["Pf3D7", "P. falciparum 3D7", None]])
        _serve(
            monkeypatch,
            wdk_search_response(
                "GenesWithSignalPeptide",
                [organism, cast("WDKParameter", version)],
                level="NONE",
                is_valid=False,
            ),
            no_dependent_refresh,
        )

        with pytest.raises(ValidationError) as refused:
            await param_validation.validate_parameters(
                SearchContext("plasmodb", "transcript", "GenesWithSignalPeptide"),
                stated={"organism": SinglePickValue(value="Pf3D7")},
                callbacks=validation_callbacks(),
                about=None,
            )

        assert refused.value.detail == (
            "signalp_version (Version) is required and was left out. "
            "The site's form starts it at 'SignalP-6.0'; state the value you mean."
        )


_EMPTY_MESSAGE = "Cannot be empty."
_REGEX_MESSAGE = (
    "'10,000' is invalid (it might contain illegal characters). It must match "
    "the regular expression '[+-]?\\d+(\\.\\d+)?([eE][+-]?\\d+)?'"
)


def _rejecting(monkeypatch: pytest.MonkeyPatch, by_key: dict[str, list[str]]) -> None:
    _serve(
        monkeypatch,
        wdk_search_response(
            "GenesByEcNumber",
            [_enum_param("organism", vocab=[["Pf3D7", "P. falciparum 3D7", None]])],
            level="SEMANTIC",
            is_valid=False,
            errors={"general": [], "byKey": cast("JsonValue", by_key)},
        ),
        no_dependent_refresh,
    )


async def _validate_organism() -> param_validation.ValidatedParams:
    return await param_validation.validate_parameters(
        SearchContext("plasmodb", "transcript", "GenesByEcNumber"),
        stated={"organism": SinglePickValue(value="Pf3D7")},
        callbacks=validation_callbacks(),
        about=None,
    )


class TestWdksOwnVerdictIsTheRefusal:
    """The bundle WDK answered with is the refusal the model reads.

    Both message texts below are the bodies the site returned on
    2026-09-04 to a raw step create carrying the same values.
    """

    async def test_every_empty_required_param_is_named(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _rejecting(
            monkeypatch,
            {
                "ec_wildcard": [_EMPTY_MESSAGE],
                "ec_source": [_EMPTY_MESSAGE],
                "ec_number_pattern": [_EMPTY_MESSAGE],
            },
        )
        with pytest.raises(ValidationError) as excinfo:
            await _validate_organism()

        assert excinfo.value.errors == [
            {
                "param": "ec_wildcard",
                "messages": [_EMPTY_MESSAGE],
                "detail": _EMPTY_MESSAGE,
            },
            {
                "param": "ec_source",
                "messages": [_EMPTY_MESSAGE],
                "detail": _EMPTY_MESSAGE,
            },
            {
                "param": "ec_number_pattern",
                "messages": [_EMPTY_MESSAGE],
                "detail": _EMPTY_MESSAGE,
            },
        ]

    async def test_the_detail_joins_the_bundles_messages(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _rejecting(monkeypatch, {"ec_wildcard": [_EMPTY_MESSAGE]})
        with pytest.raises(ValidationError) as excinfo:
            await _validate_organism()

        assert excinfo.value.detail == f"ec_wildcard: {_EMPTY_MESSAGE}"

    async def test_wdks_regex_message_reaches_the_model_verbatim(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _rejecting(monkeypatch, {"min_molecular_weight": [_REGEX_MESSAGE]})
        with pytest.raises(ValidationError) as excinfo:
            await _validate_organism()

        assert excinfo.value.errors == [
            {
                "param": "min_molecular_weight",
                "messages": [_REGEX_MESSAGE],
                "detail": _REGEX_MESSAGE,
            }
        ]


class TestAHiddenParentIsFilledBeforeRefresh:
    """A hidden parent's default must be present when its child refreshes.

    ``_refresh_dependent_vocabularies`` skips a parent whose value is empty, so a
    hidden required parent filled after it would leave the child unrefreshed and
    values WDK accepts reported invalid.
    """

    @pytest.fixture
    def refreshed_parents(self, monkeypatch: pytest.MonkeyPatch) -> list[str]:
        asked: list[str] = []

        async def _refresh(
            ctx: SearchContext, *, parameter_name: str, context_values: JSONObject
        ) -> list[WDKParameter]:
            del ctx, context_values
            asked.append(parameter_name)
            return []

        _serve(
            monkeypatch,
            wdk_search_response(
                "GenesByMicroarray",
                [
                    _enum_param(
                        "channel",
                        vocab=[["Channel 1", "Channel 1", None]],
                        dependent_params=["samples"],
                        hidden_default="Channel 1",
                    ),
                    _enum_param(
                        "samples",
                        type_="multi-pick-vocabulary",
                        vocab=_STATIC_TAXON_VOCAB,
                    ),
                ],
                level="NONE",
                is_valid=False,
            ),
            _refresh,
        )
        return asked

    @staticmethod
    async def _validate() -> param_validation.ValidatedParams:
        # The caller never mentions `channel`, exactly what the model sends.
        return await param_validation.validate_parameters(
            SearchContext("plasmodb", "transcript", "GenesByMicroarray"),
            stated={"samples": MultiPickValue(values=["TaxonA"])},
            callbacks=validation_callbacks(),
            about=None,
        )

    async def test_the_hidden_parent_triggers_a_refresh(
        self, refreshed_parents: list[str]
    ) -> None:
        await self._validate()

        assert "channel" in refreshed_parents, (
            "a hidden parent with a default must be filled before its child's "
            "vocabulary is refreshed"
        )

    async def test_the_filled_default_reaches_the_result(
        self, refreshed_parents: list[str]
    ) -> None:
        del refreshed_parents

        assert "channel" in (await self._validate()).params


_REFRESHED_SAMPLES = [["7 Hour", "7 Hour", None]]
_STATIC_SAMPLES = [["20 Hour", "20 Hour", None], ["30 Hour", "30 Hour", None]]


def _spec(name: str, *, dependents: tuple[str, ...] = ()) -> ParamSpecNormalized:
    return ParamSpecNormalized(
        name=name, param_type="multi-pick-vocabulary", dependent_params=dependents
    )


def _specs() -> dict[str, ParamSpecNormalized]:
    return {
        "profileset": _spec("profileset", dependents=("samples",)),
        "samples": _spec("samples"),
        "any_or_all": _spec("any_or_all"),
    }


def _answering(
    monkeypatch: pytest.MonkeyPatch, params: list[WDKParameter]
) -> list[str]:
    asked: list[str] = []

    async def _refresh(
        ctx: SearchContext, *, parameter_name: str, context_values: JSONObject
    ) -> list[WDKParameter]:
        del ctx, context_values
        asked.append(parameter_name)
        return params

    monkeypatch.setattr(param_validation, "get_refreshed_dependent_params", _refresh)
    return asked


async def _refreshed_specs(
    values: dict[str, ParamValue] | None = None,
) -> dict[str, ParamSpecNormalized]:
    return await param_validation._refresh_dependent_vocabularies(
        ctx=_PROFILE_CTX,
        param_spec_map=_specs(),
        canonical_values=(
            {"profileset": SinglePickValue(value="DeRisi 3D7 Smoothed")}
            if values is None
            else values
        ),
    )


class TestTheRefreshAnswersWithTheStaleDependentsOnly:
    """A parameter that is absent was not asked about. An empty array is neither a
    failure nor a confirmation."""

    async def test_the_returned_dependent_replaces_its_spec(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _answering(monkeypatch, [_enum_param("samples", vocab=_REFRESHED_SAMPLES)])

        specs = await _refreshed_specs()

        assert [t.term for t in specs["samples"].vocabulary or []] == ["7 Hour"]

    async def test_only_the_parent_with_dependents_is_asked(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        asked = _answering(
            monkeypatch, [_enum_param("samples", vocab=_REFRESHED_SAMPLES)]
        )

        await _refreshed_specs()

        assert asked == ["profileset"]

    async def test_an_empty_array_changes_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _answering(monkeypatch, [])

        assert await _refreshed_specs() == _specs()

    async def test_an_unmentioned_param_keeps_its_spec(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _answering(monkeypatch, [_enum_param("samples", vocab=_REFRESHED_SAMPLES)])

        specs = await _refreshed_specs()

        assert specs["any_or_all"] == _spec("any_or_all")

    async def test_a_param_that_is_not_a_declared_dependent_is_ignored(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _answering(monkeypatch, [_enum_param("any_or_all", vocab=_REFRESHED_SAMPLES)])

        specs = await _refreshed_specs()

        assert specs["any_or_all"] == _spec("any_or_all")

    async def test_an_error_does_not_empty_the_specs(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def _raise(
            ctx: SearchContext, *, parameter_name: str, context_values: JSONObject
        ) -> list[WDKParameter]:
            del ctx, parameter_name, context_values
            raise WDKError(_REFRESH_FAILED, status=502)

        monkeypatch.setattr(param_validation, "get_refreshed_dependent_params", _raise)

        assert await _refreshed_specs() == _specs()

    async def test_an_unset_parent_is_skipped(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        asked = _answering(monkeypatch, [_enum_param("samples", vocab=_STATIC_SAMPLES)])

        await _refreshed_specs({})

        assert asked == []


_PICKS = ["Pf3D7", "PvP01"]


def _counting(
    monkeypatch: pytest.MonkeyPatch,
    canonical: dict[str, ParamValue],
) -> list[JSONObject]:
    reads: list[JSONObject] = []
    response = wdk_search_response(
        "GenesByOrganism",
        [
            _enum_param(
                "organism",
                type_="multi-pick-vocabulary",
                vocab=[[t, t, None] for t in [*_PICKS, "PkH"]],
            )
        ],
        level="NONE",
        is_valid=True,
    )

    async def _resolve(
        ctx: SearchContext, *, resolved_record_type: str, parameters: JSONObject
    ) -> param_validation.ResolvedSearch:
        del ctx, resolved_record_type
        reads.append(parameters)
        return param_validation.ResolvedSearch(response=response, values_were_read=True)

    async def _canonical(*_args: object) -> dict[str, ParamValue]:
        return canonical

    monkeypatch.setattr(param_validation, "resolve_search_details", _resolve)
    monkeypatch.setattr(param_validation, "_canonical", _canonical)
    return reads


async def _validate_picks() -> None:
    await param_validation.validate_parameters(
        _CTX,
        stated={"organism": MultiPickValue(values=_PICKS)},
        callbacks=validation_callbacks(),
        about=None,
    )


async def test_a_value_the_catalog_only_rewrites_is_not_read_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = _counting(monkeypatch, {"organism": MultiPickValue(values=_PICKS[::-1])})

    await _validate_picks()

    assert len(reads) == 1


async def test_a_value_the_catalog_moves_is_read_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    moved = MultiPickValue(values=[*_PICKS, "PkH"])
    reads = _counting(monkeypatch, {"organism": moved})

    await _validate_picks()

    assert [read["organism"] for read in reads] == [
        MultiPickValue(values=_PICKS),
        moved,
    ]
