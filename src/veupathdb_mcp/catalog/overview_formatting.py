"""Formats WDK search parameters into a required/optional overview."""

from pydantic import Field, JsonValue
from veupathdb.domain.parameters import FilterFacet, VocabOption
from veupathdb.model import CamelModel
from veupathdb.wdk import WDKSearch

from veupathdb_mcp.catalog.eda_backed import (
    eda_backed_guidance,
    eda_backed_search,
)
from veupathdb_mcp.catalog.param_formatting import ParameterInfo
from veupathdb_mcp.catalog.param_sheet import build_sheet

OVERVIEW_FACET_MAX = 25


class ParamOverviewEntry(CamelModel):
    """One parameter in a search overview, with the values it accepts."""

    name: str
    display_name: str
    type: str
    description: str
    stated_schema: dict[str, JsonValue]
    organism_param: bool = False
    default: JsonValue = None
    min: float | None = None
    max: float | None = None
    vocabulary: list[VocabOption] = Field(default_factory=list)
    vocabulary_total: int = 0
    vocabulary_note: str | None = None
    controls_vocab_of: list[str] | None = None
    filter_facets: list[FilterFacet] = Field(default_factory=list)


class DependencyEntry(CamelModel):
    """Dependency info for a single dependent parameter."""

    depends_on: list[str]
    instruction: str


class SearchOverviewResult(CamelModel):
    """Complete search overview for LLM consumption."""

    search_name: str
    display_name: str
    description: str
    record_type: str
    required: list[ParamOverviewEntry] = Field(default_factory=list)
    optional: list[ParamOverviewEntry] = Field(default_factory=list)
    dependencies: dict[str, DependencyEntry] = Field(default_factory=dict)
    # Empty for a search that carries no EDA analysis document.
    eda_guidance: str = ""


def _build_dependency_section(
    infos: list[ParameterInfo],
) -> dict[str, DependencyEntry]:
    """Name the parents a caller states for each dependent parameter."""
    return {
        info.name: DependencyEntry(
            depends_on=info.stated_parents,
            instruction=(
                f"Set {', '.join(info.stated_parents)} first, then read the "
                "parameter again with its parents bound"
            ),
        )
        for info in infos
        if info.stated_parents
    }


def format_search_overview(
    *,
    definition: WDKSearch,
    record_type: str,
    infos: list[ParameterInfo],
    query: str,
) -> SearchOverviewResult:
    """Split the parameters into required and optional entries with their values.

    Hidden parameters are excluded. ``query`` ranks a vocabulary too large to
    travel whole.
    """
    described = eda_backed_search(definition)
    by_name = {info.name: info for info in infos}
    required: list[ParamOverviewEntry] = []
    optional: list[ParamOverviewEntry] = []

    for sheet in build_sheet(infos, query=query, facet_limit=OVERVIEW_FACET_MAX):
        info = by_name[sheet.name]
        entry = ParamOverviewEntry(
            name=sheet.name,
            display_name=sheet.display_name,
            type=sheet.type,
            description=sheet.help,
            stated_schema=info.stated_schema,
            organism_param=sheet.organism_param,
            default=sheet.default,
            min=sheet.min,
            max=sheet.max,
            vocabulary=sheet.vocabulary,
            vocabulary_total=sheet.vocabulary_total,
            vocabulary_note=sheet.vocabulary_note,
            controls_vocab_of=info.stated_children or None,
            filter_facets=sheet.filter_facets,
        )
        if sheet.required:
            required.append(entry)
        else:
            optional.append(entry)

    return SearchOverviewResult(
        search_name=definition.url_segment,
        display_name=definition.display_name or definition.url_segment,
        description=definition.description or definition.summary,
        record_type=record_type,
        required=required,
        optional=optional,
        dependencies=_build_dependency_section(infos),
        eda_guidance="" if described is None else eda_backed_guidance(described),
    )
