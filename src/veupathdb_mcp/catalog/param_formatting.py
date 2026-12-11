"""Pure formatting of WDK parameter specs into AI-facing info objects."""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Annotated, Literal, Self

from pydantic import (
    Field,
    JsonValue,
    TypeAdapter,
    ValidationError,
    model_validator,
)
from veupathdb.domain.parameters import (
    PHYLETIC_EXPRESSION_PARAM,
    PHYLETIC_LIST_PARAMS,
    PHYLETIC_MAP_PARAMS,
    FilterFacet,
    FilterFacets,
    ParamGraph,
    ParamKind,
    ParamValue,
    VocabLookup,
    VocabOption,
    WDKTreeBoxVocabNode,
    dedupe_options,
    shown_stated,
    shown_stated_text,
)
from veupathdb.model import CamelModel
from veupathdb.wdk import WDKParameter, phyletic_tree_of

from veupathdb_mcp.catalog.eda_backed import (
    UPLOAD_SENTINEL_NOTE,
    is_upload_sentinel_vocabulary,
)
from veupathdb_mcp.catalog.param_adapters import held_default
from veupathdb_mcp.catalog.phyletic_logic import (
    MAX_EXPRESSION_TERMS,
    MAX_EXPRESSION_WORK,
)
from veupathdb_mcp.catalog.shortlist import shortlist_values
from veupathdb_mcp.catalog.site_cost import CHARACTERS_WITHIN_READ_TIMEOUT
from veupathdb_mcp.catalog.vocab_rendering import (
    entries_of,
    prompts_of,
    render_vocab_tree,
    vocab_options,
)

RADIO_OFF = "N/A"
"""The value a free-text half takes when it states nothing. An empty value is refused."""

# The prompt a site prints in a free-text box, for example "(Example: chr22)".
_EXAMPLE_PROMPT = re.compile(r"\(example:.*\)", re.IGNORECASE | re.DOTALL)

PHYLETIC_LISTS_FORM = (
    "included_species and excluded_species each take one string of species or "
    "clade codes or labels from the phyletic tree, separated by commas. A clade in "
    "included_species keeps a gene only when its ortholog group holds a protein of "
    "every genome under the clade, and a clade in excluded_species keeps a gene only "
    "when its group holds a protein of none of them. No ortholog in any genome of a "
    "clade is the clade in excluded_species. No one pattern states an ortholog in at "
    "least one genome of a clade. profile_pattern is derived from these two "
    "parameters and is never written."
)


_PHYLETIC_EXPRESSION_HELP = (
    "OrthoMCL phyletic pattern expression. A unit is codes joined by '+', then an "
    "operator (>, <, =, >= or <=), then a count: a count ending in T counts the "
    "genomes that hold a protein, and a bare count counts proteins over the listed "
    "genomes. AND and OR join units. The site drops parentheses and reads AND before "
    "OR, so write an OR of AND terms. Two OR conditions in one AND term multiply out "
    "into every pairing of their terms, each term repeating the shared units. <, <= "
    "and >= count only groups with at least one protein in the list; write absence "
    "as L=0T. ALL is every genome. The codes are the clade and genome codes the "
    "phyletic tree carries, such as 'pfal' for P. falciparum or 'hsap' for H. "
    "sapiens. The parameter declares no length limit, but an expression past "
    f"{MAX_EXPRESSION_TERMS} OR terms, {CHARACTERS_WITHIN_READ_TIMEOUT} characters, "
    f"or {MAX_EXPRESSION_WORK} for its OR terms times its characters is refused "
    "before it is sent."
)


_PARAM_KIND_ADAPTER: TypeAdapter[ParamKind] = TypeAdapter(ParamKind)


def _to_param_kind(type_str: str) -> ParamKind:
    try:
        return _PARAM_KIND_ADAPTER.validate_python(type_str)
    except ValidationError:
        return "string"


_PROFILE_PATTERN_HELP = "\n\n".join(
    (
        f"Phylogenetic profile pattern. {PHYLETIC_LISTS_FORM}",
        (
            "CRITICAL: The 'organism' parameter controls which organisms' genes "
            "appear in results. Select every relevant organism by listing the leaf "
            "values from the organism vocabulary tree. A parent term selects the "
            "leaves beneath it. If you only select one organism, you will get 0 "
            "results even if the pattern is correct."
        ),
    )
)


class ParameterInfo(CamelModel):
    """Formatted WDK parameter info for AI tool consumption."""

    kind: Literal["parameter_info"] = "parameter_info"
    name: str
    display_name: str
    type: str
    required: bool
    is_visible: bool
    # WDK marks a parameter only the site sets with ``isReadOnly``.
    is_read_only: bool = False
    # WDK reports numeric bounds as ``type: "string"`` with ``isNumber: true``.
    is_number: bool = False
    # `catalog.organism_parameter_of` names it: the `highlightReferenceOrganisms`
    # mark in `organismProperties`, or an organism list of the site's organisms.
    organism_param: bool = False
    help: str
    stated_schema: dict[str, JsonValue] = Field(default_factory=dict)
    # The default in the form a caller states it back. None when WDK holds none.
    default: JsonValue = None
    # The default as WDK holds it on the wire.
    default_value: str | None = Field(default=None, exclude=True)
    min: float | None = None
    max: float | None = None
    allowed_values: list[VocabOption] | None = None
    # The count the shown list was cut from. None when the list travels whole.
    allowed_values_total: int | None = None
    allowed_values_tree: str | None = None
    allowed_values_note: str | None = None
    # Set when the vocabulary is the published one because the site did not narrow it.
    not_narrowed: str | None = None
    # The shown entries that carry the request's words. None when no request ranked the read.
    allowed_values_from_request: int | None = None
    # The terms of the entries the site ships as a prompt, left out of every list.
    prompt_values: list[str] = Field(default_factory=list)
    # The phrasings a query read, when one narrowed the vocabulary.
    vocab_lookup: VocabLookup | None = None
    stated_parents: list[str] = Field(default_factory=list)
    stated_children: list[str] = Field(default_factory=list)
    wire_parents: list[str] = Field(default_factory=list, exclude=True)
    wire_children: list[str] = Field(default_factory=list, exclude=True)
    site_set: bool = Field(exclude=True)
    note: str | None = None
    filter_fields: list[FilterFacet] = Field(default_factory=list)
    filter_fields_note: str | None = None
    filter_leaves: list[FilterFacet] = Field(default_factory=list, exclude=True)
    # Flattened vocabulary leaves for internal matching. Never sent to the model.
    vocab_leaves: list[VocabOption] = Field(default_factory=list, exclude=True)
    # `type` is the WDK ParamKind; `kind` is the model discriminator.
    param_kind: ParamKind = "string"

    @model_validator(mode="after")
    def _derive_param_kind(self) -> Self:
        self.param_kind = _to_param_kind(self.type)
        return self

    @property
    def bindable(self) -> bool:
        return not self.site_set

    @property
    def site_value(self) -> str | None:
        return self.default_value if self.site_set else None

    def vocabulary(self) -> list[VocabOption]:
        """The whole option list when it was flattened, else the capped view."""
        return dedupe_options(self.vocab_leaves or self.allowed_values or [])

    def facets(self) -> FilterFacets:
        """Every facet with every member the site sent, else the shown view."""
        return FilterFacets(self.filter_leaves or self.filter_fields)

    def shown_for(self, query: str) -> Self:
        facets = self.facets()
        shown = shown_facets(facets, query)
        note = cut_facets_note(self.name, facets, shown)
        return self.model_copy(
            update={"filter_fields": shown, "filter_fields_note": note}
        )

    def is_placeholder(self, value: str) -> bool:
        """Whether a value is the site's prompt text, a prompt entry of the
        vocabulary, or the radio off value.

        Any other term the vocabulary offers is a value, whatever it reads.
        """
        if value in self.prompt_values:
            return True
        if any(option.value == value for option in self.vocabulary()):
            return False
        text = value.strip()
        return text.casefold() == RADIO_OFF.casefold() or bool(
            _EXAMPLE_PROMPT.fullmatch(text)
        )


class ParameterNotOnSearch(CamelModel):
    """Returned when ``parameter_id`` is not a parameter of ``search_name``.

    This is a normal tool return, so it does not consume retry budget.
    """

    kind: Literal["parameter_not_on_search"] = "parameter_not_on_search"
    search_name: str
    requested_parameter_id: str
    message: str
    suggestions: list[str]
    valid_parameter_ids: list[str]


class ParentContextRequired(CamelModel):
    """Returned when a dependent parameter is read with no parent value bound.

    The vocabulary is generated under the parents, so without them there is no
    single answer to give. This is a normal tool return.
    """

    kind: Literal["parent_context_required"] = "parent_context_required"
    search_name: str
    parameter_id: str
    parent_parameter_ids: list[str]
    message: str


GetParameterOptionsResult = Annotated[
    ParameterInfo | ParameterNotOnSearch | ParentContextRequired,
    Field(discriminator="kind"),
]


# ---------------------------------------------------------------------------
# Typed API (accepts list[WDKParameter])
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _VocabFields:
    allowed_values: list[VocabOption] | None = None
    allowed_values_total: int | None = None
    allowed_values_tree: str | None = None
    allowed_values_note: str | None = None
    allowed_values_from_request: int | None = None


# The entries a whole vocabulary shows; a query reaches the rest.
_MAX_VOCAB_ENTRIES = 50
# The entries a query-narrowed vocabulary shows. A narrowed list travels whole below it.
_MAX_NARROWED_ENTRIES = 300


def _from_request(shown: list[VocabOption], lookup: VocabLookup | None) -> int | None:
    """The shown entries that carry the request's words, when the request ranked."""
    if lookup is None or not lookup.request_terms:
        return None
    carried = set(lookup.request_values())
    return sum(option.value in carried for option in shown)


def _request_note(held: int, lookup: VocabLookup) -> str:
    words = ", ".join(f"'{term}'" for term in lookup.request_terms)
    total = len(lookup.request_values())
    if not total:
        return f" No entry the query kept carries the request's words {words}."
    if held == total:
        return (
            f" The list holds all {total} entries whose labels carry the request's "
            f"words {words}, first."
        )
    return (
        f" The list holds {held} of the {total} entries whose labels carry the "
        f"request's words {words}."
    )


def _accession_note(lookup: VocabLookup | None) -> str | None:
    names = None if lookup is None else lookup.accession
    if names is None or not names.one_token:
        return None
    return (
        f"{names.one_token} of {names.entries} entries carry a name of one token "
        f"past their accession, and {names.nameless} of them carry no name, so a "
        "lookup by name does not reach them. An entry no label names can still be "
        "on the site."
    )


def _capped_vocab_fields(
    options: list[VocabOption], lookup: VocabLookup | None
) -> _VocabFields:
    """The wire view of an option list, with the total and a note when cut.

    A narrowed list travels whole up to the larger cap.
    """
    if not options:
        return _VocabFields()
    cap = _MAX_VOCAB_ENTRIES if lookup is None else _MAX_NARROWED_ENTRIES
    shown = options[:cap]
    held = _from_request(shown, lookup)
    unreached = _accession_note(lookup)
    if len(options) <= cap:
        return _VocabFields(
            allowed_values=shown,
            allowed_values_note=unreached,
            allowed_values_from_request=held,
        )
    note = (
        f"Showing {cap} of {len(options)} values (list truncated). "
        "Use the exact value/ID you need; it does not have to appear in this list."
    )
    if held is not None and lookup is not None:
        note += _request_note(held, lookup)
    if unreached is not None:
        note += f" {unreached}"
    return _VocabFields(
        allowed_values=shown,
        allowed_values_total=len(options),
        allowed_values_note=note,
        allowed_values_from_request=held,
    )


def _format_vocabulary(param: WDKParameter, lookup: VocabLookup | None) -> _VocabFields:
    vocabulary = param.vocabulary
    if param.type == "multi-pick-vocabulary" and isinstance(
        vocabulary, WDKTreeBoxVocabNode
    ):
        tree_lines = render_vocab_tree(vocabulary, max_lines=80)
        if tree_lines:
            tree_text = "\n".join(tree_lines)
            truncated = any("use query=" in line for line in tree_lines)
            suffix = "\n(Pass a parent node to auto-select all its children)"
            if truncated:
                suffix += (
                    f"\nNote: tree truncated; read {param.name} again with "
                    f"query='<keyword>' to see values for a specific category."
                )
            return _VocabFields(allowed_values_tree=tree_text + suffix)
    elif vocabulary is not None:
        return _capped_vocab_fields(vocab_options(vocabulary), lookup)

    return _VocabFields()


@dataclass(frozen=True)
class ParentValues:
    """The parent values a read was fetched under, and the parents' defaults."""

    applied: Mapping[str, ParamValue] = field(default_factory=dict)
    defaults: Mapping[str, ParamValue] = field(default_factory=dict)


def format_typed_param(
    param: WDKParameter,
    graph: ParamGraph,
    parent_values: ParentValues | None = None,
    phyletic_options: list[VocabOption] | None = None,
    lookup: VocabLookup | None = None,
    *,
    organism: bool,
) -> ParameterInfo:
    """Format one typed WDK parameter for the model.

    The note names the parent values the vocabulary was fetched under.
    ``phyletic_options`` is the clade tree a phyletic species list takes.
    ``lookup`` is the query that narrowed the vocabulary, if one did.
    """
    name = param.name
    help_text = param.help or ""
    if name == "profile_pattern":
        help_text = _PROFILE_PATTERN_HELP
    if name == PHYLETIC_EXPRESSION_PARAM:
        help_text = _PHYLETIC_EXPRESSION_HELP
    if phyletic_options is not None:
        help_text = "\n".join(filter(None, (help_text, PHYLETIC_LISTS_FORM)))

    if is_upload_sentinel_vocabulary(param.vocabulary):
        vocab = _VocabFields(allowed_values_note=UPLOAD_SENTINEL_NOTE)
        leaves: list[VocabOption] = []
    elif phyletic_options is not None:
        # The tree is the list's only vocabulary, so it must reach the wire through
        # ``allowed_values``: ``vocab_leaves`` is excluded from serialization.
        vocab = _capped_vocab_fields(dedupe_options(phyletic_options), lookup)
        leaves = phyletic_options
    else:
        vocab = _format_vocabulary(param, lookup)
        leaves = entries_of(param.vocabulary)

    note: str | None = None
    parents = list(graph.stated_parents.get(name, ()))
    if parents:
        context = (parent_values or ParentValues()).applied
        applied = {p: context[p] for p in parents if p in context}
        if applied:
            shown = ", ".join(
                f"{p}={shown_stated_text(v)}" for p, v in sorted(applied.items())
            )
            note = (
                f"The allowed values for this param change based on the value of "
                f"{', '.join(parents)}. The values below are the vocabulary under "
                f"{shown} -- the values already bound for this search. A different "
                f"parent value yields a DIFFERENT list, so do not conclude a value "
                f"does not exist without re-reading under the parent you mean."
            )
        else:
            defaults = (parent_values or ParentValues()).defaults
            used = {p: defaults[p] for p in parents if p in defaults}
            under = (
                ", ".join(
                    f"{p}={shown_stated_text(v)}" for p, v in sorted(used.items())
                )
                if used
                else "the search defaults"
            )
            note = (
                f"The allowed values for this param change based on the value of "
                f"{', '.join(parents)}. No parent value was supplied, so the values "
                f"below are the vocabulary under {under}. A different parent value "
                f"yields a DIFFERENT list. Re-read with "
                f"context_values={{'{parents[0]}': '<your chosen value>'}} before "
                f"concluding that any value does or does not exist."
            )

    facets = FilterFacets.of(param)
    held = held_default(param)
    return ParameterInfo(
        name=name,
        display_name=param.shown_name,
        type=param.type,
        required=param.required,
        is_visible=param.is_visible,
        is_read_only=param.is_read_only,
        help=help_text,
        stated_schema=param.stated_schema(),
        default=None if held is None else shown_stated(held),
        default_value=param.initial_display_value,
        is_number=param.is_number,
        organism_param=organism,
        min=param.min,
        max=param.max,
        allowed_values=vocab.allowed_values,
        allowed_values_total=vocab.allowed_values_total,
        allowed_values_tree=vocab.allowed_values_tree,
        allowed_values_note=vocab.allowed_values_note,
        allowed_values_from_request=vocab.allowed_values_from_request,
        prompt_values=prompts_of(param.vocabulary),
        vocab_lookup=lookup,
        stated_parents=parents,
        stated_children=list(graph.stated_children.get(name, ())),
        wire_parents=list(graph.wire_parents.get(name, ())),
        wire_children=list(graph.wire_children.get(name, ())),
        site_set=param.site_set,
        note=note,
        filter_leaves=facets.root,
        # Always flattened, because ``allowed_values`` is capped and can omit a value.
        vocab_leaves=leaves,
    ).shown_for("")


def shown_facets(
    facets: FilterFacets, query: str, *, max_members: int | None = None
) -> list[FilterFacet]:
    """Each facet with the members a model reads of it, ranked by ``query``."""
    return [
        facet.model_copy(
            update={
                "members": shortlist_values(facet.members, query, limit=max_members)
            }
        )
        for facet in facets.root
    ]


def cut_facets_note(
    name: str, whole: FilterFacets, shown: list[FilterFacet]
) -> str | None:
    sent = {facet.term: len(facet.members) for facet in whole.root}
    cut = [
        f"{facet.display} ({len(facet.members)} of {sent[facet.term]})"
        for facet in shown
        if len(facet.members) < sent[facet.term]
    ]
    if not cut:
        return None
    return (
        f"Facets {', '.join(cut)} show part of their members; read {name} "
        "again with query='<keyword>' to read the rest."
    )


def phyletic_options_for(
    params: list[WDKParameter], parameter_id: str
) -> list[VocabOption] | None:
    """The clade tree one phyletic species list takes.

    The two lists carry no WDK vocabulary of their own, so a read of either
    shows the tree instead. ``None`` for any other parameter.
    """
    if parameter_id not in PHYLETIC_LIST_PARAMS:
        return None
    tree = phyletic_tree_of(params)
    return None if tree is None else tree.labels()


def format_param_info_typed(
    params: list[WDKParameter], *, organism: str | None
) -> list[ParameterInfo]:
    """Format typed WDK parameters for the model. Phyletic structural params are dropped."""
    graph = ParamGraph.of(params)
    tree = phyletic_tree_of(params)
    labels = tree.labels() if tree is not None else None
    return [
        format_typed_param(
            p,
            graph,
            phyletic_options=labels if p.name in PHYLETIC_LIST_PARAMS else None,
            organism=p.name == organism,
        )
        for p in params
        if p.name not in PHYLETIC_MAP_PARAMS
    ]
