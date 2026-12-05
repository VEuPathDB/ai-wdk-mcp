"""The tools veupathdb-wdk-mcp serves, what each claims, and how a call is credentialed."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.client.client import CallToolResult
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.types import TextContent, Tool
from pydantic import JsonValue
from tests._support.wdk_reads import serve_reads
from veupathdb.auth_context import veupathdb_auth_token_ctx
from veupathdb.domain import SearchContext
from veupathdb.domain.parameters import ParamValue, StringValue
from veupathdb.domain.strategy import StepValidation, StrategyAst, StrategyStepNode
from veupathdb.errors import ValidationError
from veupathdb.testing import NEEDS_QA_RECORDING, needs_qa_recording
from veupathdb.testing.wdk_fixtures import load_recorded
from veupathdb.wdk import (
    AiExpressionReport,
    NewStepSpec,
    WDKIdentifier,
    WDKSearch,
    WDKSearchResponse,
    WDKStepTree,
    WDKStringParam,
)

from veupathdb_mcp import server
from veupathdb_mcp.audit import (
    RECORD_READS_PER_CALL,
    FusionInputs,
    GeneId,
    JunctionTracks,
    LengthInputs,
    LengthScreen,
    ModelSpans,
    ReadModels,
    SelenoproteinInputs,
    UncheckedIntrons,
)
from veupathdb_mcp.audit.gene_ids import MAX_MATCHES
from veupathdb_mcp.auth import CredentialMode, McpCredential
from veupathdb_mcp.catalog import (
    ResolveContext,
    SearchNarrowing,
    experiments,
    search_inspection,
    searches,
    sites,
)
from veupathdb_mcp.catalog.experiment_card import ExperimentCard
from veupathdb_mcp.catalog.experiments import ExperimentMatch, UnknownExperimentError
from veupathdb_mcp.catalog.models import RecordTypeInfo, SearchMatch
from veupathdb_mcp.catalog.overview_formatting import SearchOverviewResult
from veupathdb_mcp.catalog.param_dag import ResolvedParams, UnknownParameterError
from veupathdb_mcp.catalog.param_intent import ParamIntent
from veupathdb_mcp.catalog.param_validation import ValidatedParams
from veupathdb_mcp.catalog.phyletic_builder import READS_PER_PROBE
from veupathdb_mcp.catalog.phyletic_pattern import MAX_DEPTH, MAX_PATTERN_TERMS
from veupathdb_mcp.catalog.search_inspection import (
    SearchInspection,
    UnknownSearchError,
)
from veupathdb_mcp.controls.control_types import ControlTestResult
from veupathdb_mcp.embeddings.errors import SemanticIndexUnavailableError
from veupathdb_mcp.embeddings.record_manager import IndexHit
from veupathdb_mcp.gene_lookup import GeneResolveResult, GeneSearchResult
from veupathdb_mcp.tool_meta import (
    MAX_CALL_SECONDS_META_KEY,
    STREAM_PART_META_KEY,
)
from veupathdb_mcp.tools import (
    audit_fusion_tools,
    audit_intron_tools,
    audit_tools,
    catalog_tools,
    user_tools,
)
from veupathdb_mcp.wdk import (
    StepTooLargeError,
    ai_expression,
    gene_record_type,
    gene_set_steps,
    step_preview,
)
from veupathdb_mcp.wdk.gene_set_steps import IdListDataset, IdListSearch
from veupathdb_mcp.wdk.site_cache import SiteCache

SITE = "plasmodb"

READ_ONLY = {"readOnlyHint": True, "openWorldHint": False}
ADDITIVE_WRITE = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "openWorldHint": False,
}

# One row per tool of the published inventory. This mapping is the pin.
EXPECTED_ANNOTATIONS: dict[str, dict[str, bool]] = {
    "list_record_columns": READ_ONLY,
    "list_record_types": READ_ONLY,
    "read_search_table": READ_ONLY,
    "search_for_searches": READ_ONLY,
    "browse_search_categories": READ_ONLY,
    "list_searches": READ_ONLY,
    "list_transforms": READ_ONLY,
    "lookup_phyletic_codes": READ_ONLY,
    "build_phyletic_expression": READ_ONLY,
    "search_example_plans": READ_ONLY,
    "get_search_overview": READ_ONLY,
    "get_parameter_options": READ_ONLY,
    "lookup_gene_records": READ_ONLY,
    "get_ai_expression_summary": READ_ONLY,
    "resolve_gene_ids_to_records": READ_ONLY,
    "get_step_estimated_size": READ_ONLY,
    "get_step_sample_records": READ_ONLY,
    "get_step_download_url": READ_ONLY,
    "get_search_param_specs": READ_ONLY,
    "resolve_search_parameters": READ_ONLY,
    "validate_search_parameters": READ_ONLY,
    "search_catalog_index": READ_ONLY,
    "rank_experiments_elsewhere": READ_ONLY,
    "read_experiment": READ_ONLY,
    "get_step_gene_ids": READ_ONLY,
    "get_step_columns": READ_ONLY,
    "count_step_by_column": READ_ONLY,
    "run_control_tests_on_step": ADDITIVE_WRITE,
    "count_plan_steps": ADDITIVE_WRITE,
    "create_gene_set_step": ADDITIVE_WRITE,
    "run_control_tests_on_search": ADDITIVE_WRITE,
    "enrich_gene_ids": ADDITIVE_WRITE,
    "audit_pseudogene_call": READ_ONLY,
    "audit_selenoprotein_end": READ_ONLY,
    "audit_gene_length": READ_ONLY,
    "audit_gene_split": READ_ONLY,
    "audit_strain_model": READ_ONLY,
    "audit_missing_gene": READ_ONLY,
    "audit_organelle_gene": READ_ONLY,
    "audit_genome_priority": READ_ONLY,
    "audit_pseudogene_anatomy": READ_ONLY,
    "audit_genome_pseudogene_calls": READ_ONLY,
    "audit_gene_evidence": READ_ONLY,
    "audit_genome_provenance": READ_ONLY,
    "audit_intron_support": READ_ONLY,
    "audit_gene_fusion": READ_ONLY,
}

# The in-process names the inventory renamed. A served copy would be a second name.
RETIRED_NAMES = ("get_estimated_size", "get_sample_records", "get_download_url")


def _service_credential() -> McpCredential:
    return McpCredential(
        token="service-secret",
        client_id="gene-page",
        scopes=[],
        mode=CredentialMode.SERVICE,
    )


def _user_credential(
    token: str, subject: str = "researcher@example.org"
) -> McpCredential:
    return McpCredential(
        token=token,
        client_id=subject,
        scopes=[],
        mode=CredentialMode.VEUPATHDB_USER,
    )


@asynccontextmanager
async def _served(credential: McpCredential | None) -> AsyncIterator[Client]:
    """A client on the server, carrying the credential a gate would have verified."""
    user = AuthenticatedUser(credential) if credential is not None else None
    reset = auth_context_var.set(user)
    try:
        async with Client(server.build_server()) as client:
            yield client
    finally:
        auth_context_var.reset(reset)


async def _list_tools() -> dict[str, Tool]:
    async with _served(None) as client:
        return {tool.name: tool for tool in await client.list_tools()}


def _error_text(result: CallToolResult) -> str:
    return " ".join(
        block.text for block in result.content if isinstance(block, TextContent)
    )


async def test_the_served_inventory_is_the_published_one() -> None:
    tools = await _list_tools()

    assert sorted(tools) == sorted(EXPECTED_ANNOTATIONS)


async def test_the_store_reads_of_experiment_cards_stay_in_process() -> None:
    tools = await _list_tools()

    assert [
        name
        for name in ("sites_publishing", "sites_holding_organisms")
        if name in tools
    ] == []


async def test_no_tool_keeps_the_name_the_inventory_renamed() -> None:
    tools = await _list_tools()

    assert [name for name in RETIRED_NAMES if name in tools] == []


async def test_every_tool_declares_the_annotations_the_inventory_assigns() -> None:
    tools = await _list_tools()

    declared = {
        name: (
            tool.annotations.model_dump(exclude_none=True) if tool.annotations else {}
        )
        for name, tool in tools.items()
    }
    assert declared == EXPECTED_ANNOTATIONS


async def test_run_control_tests_on_search_declares_a_non_destructive_write() -> None:
    tools = await _list_tools()

    annotations = tools["run_control_tests_on_search"].annotations
    assert annotations is not None
    assert annotations.readOnlyHint is False
    assert annotations.destructiveHint is False


async def test_every_tool_carries_a_description() -> None:
    tools = await _list_tools()

    assert [
        name for name, tool in tools.items() if not (tool.description or "").strip()
    ] == []


async def test_every_input_schema_is_an_object_that_takes_a_site() -> None:
    tools = await _list_tools()

    for name, tool in tools.items():
        assert tool.inputSchema.get("type") == "object", name
        assert "site_id" in tool.inputSchema.get("properties", {}), name
        assert "site_id" in tool.inputSchema.get("required", []), name


async def test_get_step_sample_records_takes_the_record_type_as_an_argument() -> None:
    tools = await _list_tools()

    schema = tools["get_step_sample_records"].inputSchema
    assert "record_type" in schema["required"]


async def test_a_sample_read_declares_its_bound_and_refuses_a_call_past_it() -> None:
    tools = await _list_tools()
    assert (
        tools["get_step_sample_records"].inputSchema["properties"]["limit"]["maximum"]
        == 100
    )

    async with _served(_user_credential("user-bearer")) as client:
        result = await client.call_tool(
            "get_step_sample_records",
            {
                "site_id": SITE,
                "wdk_step_id": 1,
                "record_type": "transcript",
                "limit": 1000,
            },
            raise_on_error=False,
        )

    assert result.is_error
    assert "limit" in _error_text(result)


async def test_every_tool_with_a_typed_result_declares_an_output_schema() -> None:
    tools = await _list_tools()

    assert [name for name, tool in tools.items() if tool.outputSchema is None] == []


async def test_enrich_gene_ids_declares_its_stream_part_and_its_budget() -> None:
    tools = await _list_tools()

    tool = tools["enrich_gene_ids"]
    assert tool.meta is not None
    assert tool.meta[STREAM_PART_META_KEY] == {
        "kind": "data-wdk.enrichment-results",
        "version": 1,
    }
    assert tool.meta[MAX_CALL_SECONDS_META_KEY] > 60
    assert tool.outputSchema is not None


async def test_the_ai_expression_schema_admits_a_count_the_site_did_not_send() -> None:
    tools = await _list_tools()

    schema = tools["get_ai_expression_summary"].outputSchema
    assert schema is not None
    properties = schema["properties"]
    for name in ("numExperiments", "numExperimentsComplete"):
        assert properties[name] == {
            "anyOf": [{"type": "integer"}, {"type": "null"}],
            "default": None,
        }
    assert properties["basedOnIncompleteData"] == {
        "anyOf": [{"type": "boolean"}, {"type": "null"}],
        "default": None,
    }


async def test_the_ai_expression_schema_names_a_summary_line_experiment() -> None:
    tools = await _list_tools()

    schema = tools["get_ai_expression_summary"].outputSchema
    assert schema is not None
    summary = schema["properties"]["summary"]["anyOf"][0]
    topic = summary["properties"]["topics"]["items"]
    line = topic["properties"]["summaries"]["items"]["properties"]
    assert line["experiment_name"] == {"default": "", "type": "string"}
    assert line["assay_type"] == {"default": "", "type": "string"}


@pytest.mark.skipif(
    needs_qa_recording("wdk/ai_expression_summary_present.json"),
    reason=NEEDS_QA_RECORDING,
)
async def test_a_summarized_gene_is_served_without_experiment_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Reporter:
        async def get(self, path: str) -> JsonValue:
            del path
            return {
                "urlSegment": "gene",
                "primaryKeyColumnRefs": ["source_id", "project_id"],
            }

        async def get_ai_expression_report(
            self, primary_keys: str
        ) -> AiExpressionReport:
            del primary_keys
            return AiExpressionReport.model_validate(
                load_recorded("ai_expression_summary_present").json_body()
            )

    reporter = _Reporter()
    monkeypatch.setattr(gene_record_type, "_SERVED", SiteCache())
    monkeypatch.setattr(gene_record_type, "get_wdk_client", lambda _site: reporter)
    monkeypatch.setattr(ai_expression, "get_wdk_client", lambda _site: reporter)

    async with _served(_user_credential("user-bearer")) as client:
        result = await client.call_tool(
            "get_ai_expression_summary",
            {"site_id": SITE, "gene_id": "PF3D7_0709000"},
        )

    content = result.structured_content
    assert content is not None
    assert content["geneId"] == "PF3D7_0709000"
    assert content["resultStatus"] == "present"
    assert content["numExperiments"] is None
    assert content["numExperimentsComplete"] is None
    assert content["basedOnIncompleteData"] is False
    assert content["unavailableReason"] is None
    line = content["summary"]["topics"][0]["summaries"][0]
    assert line["experiment_name"] == (
        "Intraerythrocytic development cycle transcriptome (2018)"
    )
    assert line["assay_type"] == "RNA-Seq"


async def test_run_control_tests_on_search_declares_a_budget_over_the_default() -> None:
    tools = await _list_tools()

    meta = tools["run_control_tests_on_search"].meta
    assert meta is not None
    assert meta[MAX_CALL_SECONDS_META_KEY] > 60


async def test_a_catalog_call_answers_from_the_catalog_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def record_types(site_id: str) -> list[RecordTypeInfo]:
        assert site_id == SITE
        return [RecordTypeInfo(name="transcript", display_name="Genes", description="")]

    monkeypatch.setattr(sites, "get_record_types", record_types)

    async with _served(_service_credential()) as client:
        result = await client.call_tool("list_record_types", {"site_id": SITE})

    assert result.structured_content == {
        "result": [{"name": "transcript", "display_name": "Genes", "description": ""}]
    }


async def test_a_record_call_answers_from_the_gene_lookup_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[list[str]] = []

    async def resolve(site_id: str, gene_ids: list[str]) -> GeneResolveResult:
        del site_id
        seen.append(gene_ids)
        return GeneResolveResult(records=[], total_count=1)

    monkeypatch.setattr(user_tools, "read_gene_ids", resolve)

    async with _served(_user_credential("user-bearer")) as client:
        result = await client.call_tool(
            "resolve_gene_ids_to_records",
            {"site_id": SITE, "gene_ids": [" PF3D7_1222600 ", "", "PF3D7_1222600"]},
        )

    assert seen == [["PF3D7_1222600"]]
    assert result.structured_content is not None
    assert result.structured_content["total_count"] == 1


async def test_a_step_call_answers_from_the_results_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Results:
        async def get_download_url(
            self,
            step_id: int,
            output_format: str = "csv",
            attributes: list[str] | None = None,
        ) -> str:
            del attributes
            return (
                f"https://qa.plasmodb.org/temporary-results/{step_id}.{output_format}"
            )

    monkeypatch.setattr(step_preview, "get_results_api", lambda site_id: _Results())

    async with _served(_user_credential("user-bearer")) as client:
        result = await client.call_tool(
            "get_step_download_url",
            {"site_id": SITE, "wdk_step_id": 42, "output_format": "tab"},
        )

    assert result.structured_content == {
        "stepId": 42,
        "format": "tab",
        "downloadUrl": "https://qa.plasmodb.org/temporary-results/42.tab",
    }


async def test_an_evidence_call_answers_from_the_control_test_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run(
        config: Any,
        *,
        positive_controls: list[str] | None = None,
        negative_controls: list[str] | None = None,
        skip_cleanup: bool = False,
    ) -> ControlTestResult:
        del negative_controls, skip_cleanup
        assert positive_controls == ["PF3D7_1222600"]
        assert config.controls_search_name == "GeneByLocusTag"
        return ControlTestResult(site_id=config.site_id, record_type=config.record_type)

    monkeypatch.setattr(user_tools, "run_positive_negative_controls", run)

    async with _served(_user_credential("user-bearer")) as client:
        result = await client.call_tool(
            "run_control_tests_on_search",
            {
                "site_id": SITE,
                "target_search_name": "GenesByMolecularWeight",
                "target_parameters": {},
                "positive_controls": ["PF3D7_1222600"],
            },
        )

    assert result.structured_content is not None
    assert result.structured_content["siteId"] == SITE


async def test_a_user_credential_reaches_wdk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str | None] = []

    async def record_types(site_id: str) -> list[RecordTypeInfo]:
        del site_id
        seen.append(veupathdb_auth_token_ctx.get())
        return []

    monkeypatch.setattr(sites, "get_record_types", record_types)

    async with _served(_user_credential("user-bearer")) as client:
        await client.call_tool("list_record_types", {"site_id": SITE})

    assert seen == ["user-bearer"]


async def test_a_service_credential_leaves_the_wdk_token_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str | None] = []

    async def record_types(site_id: str) -> list[RecordTypeInfo]:
        del site_id
        seen.append(veupathdb_auth_token_ctx.get())
        return []

    monkeypatch.setattr(sites, "get_record_types", record_types)

    # A token left over from anything else must not travel with a service call.
    reset = veupathdb_auth_token_ctx.set("someone-elses-bearer")
    try:
        async with _served(_service_credential()) as client:
            await client.call_tool("list_record_types", {"site_id": SITE})
    finally:
        veupathdb_auth_token_ctx.reset(reset)

    assert seen == [None]


async def test_an_unknown_site_is_refused_naming_site_id() -> None:
    async with _served(_service_credential()) as client:
        result = await client.call_tool(
            "list_record_types", {"site_id": "nosuchdb"}, raise_on_error=False
        )

    assert result.is_error
    message = _error_text(result)
    assert "site_id" in message
    assert "nosuchdb" in message
    assert SITE in message


async def test_a_call_without_a_verified_credential_is_refused() -> None:
    async with _served(None) as client:
        result = await client.call_tool(
            "list_record_types", {"site_id": SITE}, raise_on_error=False
        )

    assert result.is_error
    assert "credential" in _error_text(result)


async def test_an_out_of_bounds_gene_list_is_refused_naming_gene_ids() -> None:
    async with _served(_user_credential("user-bearer")) as client:
        result = await client.call_tool(
            "resolve_gene_ids_to_records",
            {"site_id": SITE, "gene_ids": [f"GENE_{index}" for index in range(201)]},
            raise_on_error=False,
        )

    assert result.is_error
    assert "gene_ids" in _error_text(result)


async def test_a_param_spec_call_answers_from_the_search_inspection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def inspect(
        site_id: str,
        search_name: str,
        *,
        record_type: str | None = None,
        query: str | None = None,
    ) -> SearchInspection:
        del site_id, query
        assert search_name == "GenesByMolecularWeight"
        assert record_type is None
        return SearchInspection(
            record_type="transcript",
            definition=WDKSearch(
                url_segment=search_name,
                parameters=[
                    WDKStringParam(name="min_molecular_weight", is_number=True)
                ],
            ),
            overview=SearchOverviewResult(
                search_name=search_name,
                display_name=search_name,
                description="",
                record_type="transcript",
            ),
        )

    monkeypatch.setattr(search_inspection, "inspect_search", inspect)

    async with _served(_service_credential()) as client:
        result = await client.call_tool(
            "get_search_param_specs",
            {"site_id": SITE, "search_name": "GenesByMolecularWeight"},
        )

    assert result.structured_content is not None
    specs = result.structured_content["result"]
    assert [spec["name"] for spec in specs] == ["min_molecular_weight"]


async def test_an_unknown_search_is_a_tool_error_that_names_the_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def refuse(
        site_id: str,
        search_name: str,
        *,
        record_type: str | None = None,
        query: str | None = None,
    ) -> SearchInspection:
        del site_id, record_type, query
        raise UnknownSearchError(search_name, ["GenesByMolecularWeight"])

    monkeypatch.setattr(search_inspection, "inspect_search", refuse)

    async with _served(_service_credential()) as client:
        result = await client.call_tool(
            "get_search_param_specs",
            {"site_id": SITE, "search_name": "GenesByMolecularWeigth"},
            raise_on_error=False,
        )

    assert result.is_error
    text = _error_text(result)
    assert text.startswith("search_name is not on this site.")
    assert "Did you mean: ['GenesByMolecularWeight']?" in text


async def test_a_validation_call_answers_from_the_validation_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[dict[str, ParamValue]] = []

    async def validate(
        ctx: SearchContext,
        *,
        stated: dict[str, ParamValue],
        callbacks: object,
        about: ResolveContext | None,
    ) -> ValidatedParams:
        del callbacks
        assert about is None
        assert ctx.site_id == SITE
        assert ctx.search_name == "GenesByText"
        seen.append(stated)
        return ValidatedParams(params=stated, record_class="transcript")

    serve_reads(
        monkeypatch,
        WDKSearchResponse(
            search_data=WDKSearch(
                url_segment="GenesByText",
                parameters=[WDKStringParam(name="text_expression")],
            ),
            validation=StepValidation.model_validate(
                {"level": "NONE", "isValid": True}
            ),
        ),
    )
    monkeypatch.setattr(catalog_tools, "validate_parameters", validate)

    async with _served(_service_credential()) as client:
        result = await client.call_tool(
            "validate_search_parameters",
            {
                "site_id": SITE,
                "search_name": "GenesByText",
                "record_type": "transcript",
                "parameter_values": {"text_expression": "kinase"},
            },
        )

    assert seen == [{"text_expression": StringValue(value="kinase")}]
    assert result.structured_content is not None
    assert result.structured_content["recordClass"] == "transcript"


async def test_a_validation_refusal_is_a_tool_error_that_names_its_cause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def refuse(
        ctx: SearchContext,
        *,
        stated: dict[str, ParamValue],
        callbacks: object,
        about: ResolveContext | None,
    ) -> ValidatedParams:
        del ctx, stated, callbacks, about
        raise ValidationError(title="Invalid", detail="organism is required")

    monkeypatch.setattr(catalog_tools, "validate_parameters", refuse)

    async with _served(_service_credential()) as client:
        result = await client.call_tool(
            "validate_search_parameters",
            {"site_id": SITE, "search_name": "GenesByTaxon", "parameter_values": {}},
            raise_on_error=False,
        )

    assert result.is_error
    assert "organism is required" in _error_text(result)


async def test_an_index_call_answers_from_the_record_manager(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def search(index_id: str, query: str, top_k: int) -> list[IndexHit]:
        assert index_id == "catalog:plasmodb"
        assert (query, top_k) == ("kinase", 2)
        return [
            IndexHit(
                index_id=index_id, entry_id="transcript/GenesByText", similarity=0.75
            )
        ]

    monkeypatch.setattr(catalog_tools, "search_index", search)

    async with _served(_service_credential()) as client:
        result = await client.call_tool(
            "search_catalog_index",
            {"site_id": SITE, "query": "kinase", "top_k": 2},
        )

    assert result.structured_content == {
        "result": [
            {
                "index_id": "catalog:plasmodb",
                "entry_id": "transcript/GenesByText",
                "similarity": 0.75,
            }
        ]
    }


async def test_an_unavailable_index_is_a_tool_error_that_names_the_index(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def refuse(index_id: str, query: str, top_k: int) -> list[IndexHit]:
        del index_id, query, top_k
        msg = "the store refused the connection"
        raise SemanticIndexUnavailableError(msg)

    monkeypatch.setattr(catalog_tools, "search_index", refuse)

    async with _served(_service_credential()) as client:
        result = await client.call_tool(
            "search_catalog_index",
            {"site_id": SITE, "query": "kinase"},
            raise_on_error=False,
        )

    assert result.is_error
    assert "index is unavailable" in _error_text(result)


_CRYPTO_CARD = ExperimentCard(
    site_id="cryptodb",
    dataset_id="DS_c1",
    name="Oocyst excystation time course",
    organism="Cryptosporidium parvum Iowa II",
    assay="RNASeq",
    attribution="Lippuner et al. 2018",
    record_url="https://qa.cryptodb.org/cryptodb.qa/app/record/dataset/DS_c1",
)


async def test_an_elsewhere_call_answers_from_the_experiment_indexes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, str, int]] = []

    async def rank(site_id: str, query: str, *, limit: int) -> list[ExperimentMatch]:
        seen.append((site_id, query, limit))
        return [ExperimentMatch(card=_CRYPTO_CARD, similarity=0.52)]

    monkeypatch.setattr(experiments, "rank_experiments_elsewhere", rank)

    async with _served(_service_credential()) as client:
        result = await client.call_tool(
            "rank_experiments_elsewhere",
            {"site_id": SITE, "query": "sporozoite excystation", "limit": 2},
        )

    assert seen == [(SITE, "sporozoite excystation", 2)]
    assert result.structured_content is not None
    [match] = result.structured_content["result"]
    assert match["similarity"] == 0.52
    assert match["card"]["siteId"] == "cryptodb"
    assert match["card"]["datasetId"] == "DS_c1"


async def test_an_unavailable_experiment_index_is_a_tool_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def refuse(site_id: str, query: str, *, limit: int) -> list[ExperimentMatch]:
        del site_id, query, limit
        msg = "the store refused the connection"
        raise SemanticIndexUnavailableError(msg)

    monkeypatch.setattr(experiments, "rank_experiments_elsewhere", refuse)

    async with _served(_service_credential()) as client:
        result = await client.call_tool(
            "rank_experiments_elsewhere",
            {"site_id": SITE, "query": "sporozoite excystation"},
            raise_on_error=False,
        )

    assert result.is_error
    assert "index is unavailable" in _error_text(result)


async def test_a_read_experiment_call_answers_the_stored_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def read(site_id: str, dataset_id: str) -> ExperimentCard:
        assert (site_id, dataset_id) == ("cryptodb", "DS_c1")
        return _CRYPTO_CARD

    monkeypatch.setattr(experiments, "read_experiment", read)

    async with _served(_service_credential()) as client:
        result = await client.call_tool(
            "read_experiment", {"site_id": "cryptodb", "dataset_id": "DS_c1"}
        )

    assert result.structured_content is not None
    assert result.structured_content["recordUrl"] == _CRYPTO_CARD.record_url
    assert result.structured_content["organism"] == "Cryptosporidium parvum Iowa II"


async def test_an_unknown_dataset_is_a_tool_error_that_names_dataset_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def read(site_id: str, dataset_id: str) -> ExperimentCard:
        raise UnknownExperimentError(site_id, dataset_id)

    monkeypatch.setattr(experiments, "read_experiment", read)

    async with _served(_service_credential()) as client:
        result = await client.call_tool(
            "read_experiment",
            {"site_id": SITE, "dataset_id": "DS_missing"},
            raise_on_error=False,
        )

    assert result.is_error
    assert "dataset_id" in _error_text(result)
    assert "DS_missing" in _error_text(result)


async def test_a_step_gene_read_answers_from_the_strategy_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fetch(api: object, *, step_id: int, limit: int) -> list[str]:
        del api
        assert (step_id, limit) == (42, 200)
        return ["PF3D7_1222600", "PF3D7_0709000"]

    monkeypatch.setattr(user_tools, "get_strategy_api", lambda site_id: site_id)
    monkeypatch.setattr(user_tools, "fetch_gene_ids_from_step", fetch)

    async with _served(_user_credential("user-bearer")) as client:
        result = await client.call_tool(
            "get_step_gene_ids", {"site_id": SITE, "wdk_step_id": 42}
        )

    assert result.structured_content == {"result": ["PF3D7_1222600", "PF3D7_0709000"]}


async def test_a_step_past_the_gene_bound_is_refused_naming_the_download(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wire answer is bounded, and a step past the bound is refused by name."""

    async def fetch(api: object, *, step_id: int, limit: int) -> list[str]:
        del api
        raise StepTooLargeError(step_id, limit)

    monkeypatch.setattr(user_tools, "get_strategy_api", lambda site_id: site_id)
    monkeypatch.setattr(user_tools, "fetch_gene_ids_from_step", fetch)

    async with _served(_user_credential("user-bearer")) as client:
        result = await client.call_tool(
            "get_step_gene_ids",
            {"site_id": SITE, "wdk_step_id": 42},
            raise_on_error=False,
        )

    assert result.is_error
    text = _error_text(result)
    assert "step 42 holds more than 200 records" in text
    assert "get_step_download_url" in text


async def test_a_step_control_run_answers_from_the_control_test_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run(
        site_id: str,
        wdk_step_id: int,
        positive_controls: list[str] | None = None,
        negative_controls: list[str] | None = None,
    ) -> ControlTestResult:
        del negative_controls
        assert (site_id, wdk_step_id) == (SITE, 42)
        assert positive_controls == ["PF3D7_1222600"]
        return ControlTestResult(site_id=site_id, record_type="transcript")

    monkeypatch.setattr(user_tools, "run_step_control_tests", run)

    async with _served(_user_credential("user-bearer")) as client:
        result = await client.call_tool(
            "run_control_tests_on_step",
            {
                "site_id": SITE,
                "wdk_step_id": 42,
                "positive_controls": [" PF3D7_1222600 "],
            },
        )

    assert result.structured_content is not None
    assert result.structured_content["siteId"] == SITE


@pytest.mark.parametrize(
    "tool_name", ["run_control_tests_on_step", "run_control_tests_on_search"]
)
async def test_a_control_run_schema_names_every_id_list(tool_name: str) -> None:
    tools = await _list_tools()

    schema = tools[tool_name].outputSchema
    assert schema is not None
    positive = schema["properties"]["positive"]["anyOf"][0]
    negative = schema["properties"]["negative"]["anyOf"][0]
    assert positive["required"] == [
        "recoveredIds",
        "missedIds",
        "controlsCount",
        "intersectionCount",
        "recall",
    ]
    assert negative["required"] == [
        "admittedIds",
        "excludedIds",
        "controlsCount",
        "intersectionCount",
        "falsePositiveRate",
    ]


async def test_a_step_control_run_without_a_control_is_refused() -> None:
    async with _served(_user_credential("user-bearer")) as client:
        result = await client.call_tool(
            "run_control_tests_on_step",
            {"site_id": SITE, "wdk_step_id": 42},
            raise_on_error=False,
        )

    assert result.is_error
    assert "positive_controls" in _error_text(result)


async def test_a_plan_count_call_answers_from_the_plan_count_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []

    async def counts(
        payload: StrategyAst,
        site_id: str,
        *,
        strategy_name: str,
    ) -> dict[str, int | None]:
        del site_id
        seen.append(strategy_name)
        return {step.id: None for step in [payload.root]} | {"g1": 132}

    monkeypatch.setattr(user_tools, "compute_plan_step_counts", counts)

    plan = StrategyAst(
        record_type="transcript",
        root=StrategyStepNode(id="g1", search_name="GenesByText"),
    )
    async with _served(_user_credential("user-bearer")) as client:
        result = await client.call_tool(
            "count_plan_steps",
            {"site_id": SITE, "plan": plan.model_dump(by_alias=True, mode="json")},
        )

    assert seen == ["step counts"]
    assert result.structured_content == {"g1": 132}


async def test_a_gene_set_step_call_answers_from_the_frozen_step_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[list[str]] = []

    async def frozen(
        site_id: str,
        gene_ids: list[str],
        *,
        strategy_name: str,
        record_type: str,
    ) -> int | None:
        del site_id
        assert (strategy_name, record_type) == ("gene set", "transcript")
        seen.append(gene_ids)
        return 4242

    monkeypatch.setattr(user_tools, "frozen_step_id", frozen)

    async with _served(_user_credential("user-bearer")) as client:
        result = await client.call_tool(
            "create_gene_set_step",
            {"site_id": SITE, "gene_ids": [" PF3D7_1222600 ", "PF3D7_1222600"]},
        )

    assert seen == [["PF3D7_1222600"]]
    assert result.structured_content == {"result": 4242}


class _FakeStepApi:
    """The WDK step and strategy writes a frozen gene set step makes."""

    def __init__(self, first_id: int) -> None:
        self.next_id = first_id

    async def create_step(self, spec: NewStepSpec, record_type: str) -> WDKIdentifier:
        del spec, record_type
        self.next_id += 1
        return WDKIdentifier(id=self.next_id)

    async def create_strategy(
        self,
        step_tree: WDKStepTree,
        name: str,
        description: str | None = None,
        **kwargs: Any,
    ) -> WDKIdentifier:
        del step_tree, name, description, kwargs
        return WDKIdentifier(id=9000)


async def test_two_bearers_with_the_same_genes_get_two_gene_set_steps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A step id names a step in one account, so no caller reads another's step."""
    api = _FakeStepApi(600)

    async def dataset(
        site_id: str, gene_ids: list[str], search: IdListSearch
    ) -> IdListDataset:
        del site_id, gene_ids
        return IdListDataset(
            search_name=search.search_name,
            param_name=search.param_name,
            dataset_id=1,
            record_type=search.record_type,
        )

    gene_set_steps._FROZEN_STEPS.clear()
    monkeypatch.setattr(gene_set_steps, "get_strategy_api", lambda site_id: api)
    monkeypatch.setattr(gene_set_steps, "id_list_dataset", dataset)

    arguments = {"site_id": SITE, "gene_ids": ["PF3D7_1222600"]}
    async with _served(_user_credential("alice-bearer", "alice@example.org")) as client:
        alice = await client.call_tool("create_gene_set_step", arguments)
        again = await client.call_tool("create_gene_set_step", arguments)
    async with _served(_user_credential("bob-bearer", "bob@example.org")) as client:
        bob = await client.call_tool("create_gene_set_step", arguments)

    assert alice.structured_content == {"result": 601}
    assert again.structured_content == {"result": 601}
    assert bob.structured_content == {"result": 602}


async def test_a_binding_call_answers_from_the_parameter_walk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, str, dict[str, JsonValue]]] = []

    async def resolve(
        *,
        fetch_at: object,
        filter_reads: object,
        intent: ParamIntent,
        search: SearchContext,
        stated: dict[str, JsonValue],
        about: ResolveContext | None,
    ) -> ResolvedParams:
        del fetch_at, filter_reads
        assert about is None
        seen.append((search.search_name, intent.text, stated))
        return ResolvedParams(params={"organism": StringValue(value="P. falciparum")})

    monkeypatch.setattr(catalog_tools, "resolve_params_with_intent", resolve)

    async with _served(_service_credential()) as client:
        result = await client.call_tool(
            "resolve_search_parameters",
            {
                "site_id": SITE,
                "search_name": "GenesByTaxon",
                "criterion": "falciparum genes",
                "overrides": {"organism": "P. falciparum"},
            },
        )

    assert seen == [("GenesByTaxon", "falciparum genes", {"organism": "P. falciparum"})]
    assert result.structured_content is not None
    assert result.structured_content["openSlots"] == []


async def test_an_override_that_names_no_parameter_is_a_tool_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def refuse(
        *,
        fetch_at: object,
        filter_reads: object,
        intent: ParamIntent,
        search: SearchContext,
        stated: dict[str, JsonValue],
        about: ResolveContext | None,
    ) -> ResolvedParams:
        del fetch_at, filter_reads, intent, search, stated, about
        raise UnknownParameterError(["orgnism"], ["organism"])

    monkeypatch.setattr(catalog_tools, "resolve_params_with_intent", refuse)

    async with _served(_service_credential()) as client:
        result = await client.call_tool(
            "resolve_search_parameters",
            {
                "site_id": SITE,
                "search_name": "GenesByTaxon",
                "overrides": {"orgnism": "P. falciparum"},
            },
            raise_on_error=False,
        )

    assert result.is_error
    assert _error_text(result) == (
        "No such parameter(s) on this search: ['orgnism']. Valid names: ['organism']."
    )


async def test_an_audit_call_answers_the_check_with_the_ids_given_and_resolved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def inputs(
        site_id: str, gene: str, reference_gene: str
    ) -> SelenoproteinInputs:
        del site_id
        return SelenoproteinInputs(
            model_protein="MKLVCGGGG",
            reference_protein="MKLVCGGGGUG",
            dna="ATGAAACTGGTTTGTGGCGGCGGCGGCTGAGGTTAA",
            strand="+",
            gene_ids=[
                GeneId(given=gene, resolved=gene.upper()),
                GeneId(given=reference_gene, resolved=reference_gene),
            ],
            models=ReadModels(
                models=[
                    ModelSpans(
                        gene=named,
                        transcript=f"{named}.1",
                        seqid="chr1",
                        strand="+",
                        exons=[(1, 36)],
                        cds=[(1, 36)],
                    )
                    for named in (gene.upper(), reference_gene)
                ]
            ),
        )

    monkeypatch.setattr(audit_tools, "selenoprotein_inputs", inputs)

    async with _served(_user_credential("user-bearer")) as client:
        result = await client.call_tool(
            "audit_selenoprotein_end",
            {
                "site_id": "toxodb",
                "gene": "tggt1_316600",
                "reference_gene": "TGME49_316600",
            },
        )

    assert result.structured_content == {
        "verdict": "STOPS_AT_SEC",
        "afterModelEnd": "*G*",
        "referenceTail": "UG",
        "tailIdentity": 1.0,
        "secAligned": True,
        "geneIds": [
            {"given": "tggt1_316600", "resolved": "TGGT1_316600"},
            {"given": "TGME49_316600", "resolved": "TGME49_316600"},
        ],
        "gene": "TGGT1_316600",
        "referenceGene": "TGME49_316600",
        "models": [
            {
                "gene": named,
                "transcript": f"{named}.1",
                "seqid": "chr1",
                "strand": "+",
                "exons": [[1, 36]],
                "cds": [[1, 36]],
            }
            for named in ("TGGT1_316600", "TGME49_316600")
        ],
        "evidenceUnread": [],
    }


async def test_the_long_audits_declare_one_budget_and_the_short_ones_none() -> None:
    tools = await _list_tools()

    audits = ["audit_pseudogene_call", "audit_selenoprotein_end"]
    audits += ["audit_gene_length", "audit_gene_split", "audit_strain_model"]
    audits += ["audit_missing_gene", "audit_organelle_gene"]
    audits += ["audit_pseudogene_anatomy", "audit_genome_pseudogene_calls"]
    audits += ["audit_intron_support", "audit_gene_fusion"]
    budgets = set()
    for name in audits:
        meta = tools[name].meta
        assert meta is not None
        budgets.add(meta[MAX_CALL_SECONDS_META_KEY])
    [budget] = budgets
    assert budget > 60
    short = ["audit_genome_priority", "audit_gene_evidence", "audit_genome_provenance"]
    declared = [MAX_CALL_SECONDS_META_KEY in (tools[name].meta or {}) for name in short]
    assert declared == [False, False, False]
    schema = tools["audit_pseudogene_call"].outputSchema
    assert schema is not None
    assert {"strainGene", "referenceGene", "residueDifferences"} <= set(
        schema["properties"]
    )
    length_schema = tools["audit_gene_length"].outputSchema
    assert length_schema is not None
    assert {"lengthClass", "groupMedian", "codeInferred", "nsInWindow"} <= set(
        length_schema["properties"]
    )
    intron_schema = tools["audit_intron_support"].outputSchema
    assert intron_schema is not None
    assert {"unread", "bestJunctionReads", "otherTranscripts", "correctedCds"} <= set(
        intron_schema["properties"]
    )
    fusion_schema = tools["audit_gene_fusion"].outputSchema
    assert fusion_schema is not None
    assert {"lengthClass", "referenceGene", "fusion"} <= set(
        fusion_schema["properties"]
    )
    named = [name for name in audits if name != "audit_genome_pseudogene_calls"]
    named.append("audit_gene_evidence")
    for name in named:
        served_schema = tools[name].outputSchema
        assert served_schema is not None
        assert "geneIds" in served_schema["properties"], name


async def test_a_length_audit_the_group_cannot_judge_answers_camel_case(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def inputs(site_id: str, genes: list[str]) -> LengthInputs:
        del site_id
        return LengthInputs(
            screen=LengthScreen(
                gene_ids=[GeneId(given=gene, resolved=gene) for gene in genes],
                genes=genes,
                length_class="UNQUALIFIED",
                ratio=0.5,
                group_median=400.0,
                group_copies=1.0,
                group_spread=0.05,
                organisms=5,
                reference_gene="PF3D7_1032400",
            ),
            dna=None,
        )

    monkeypatch.setattr(audit_tools, "length_inputs", inputs)

    async with _served(_user_credential("user-bearer")) as client:
        result = await client.call_tool(
            "audit_gene_length", {"site_id": "plasmodb", "gene": "PCYB_062670"}
        )

    assert result.structured_content == {
        "verdict": "NOT_CHECKED",
        "windows": 0,
        "counts": {},
        "track": "",
        "nsInWindow": None,
        "atContigEdge": None,
        "frameChanges": [],
        "unlistedChanges": [],
        "partOpen": False,
        "partStop": None,
        "nsInPart": 0,
        "geneIds": [{"given": "PCYB_062670", "resolved": "PCYB_062670"}],
        "genes": ["PCYB_062670"],
        "lengthClass": "UNQUALIFIED",
        "ratio": 0.5,
        "groupMedian": 400.0,
        "groupCopies": 1.0,
        "groupSpread": 0.05,
        "organisms": 5,
        "referenceGene": "PF3D7_1032400",
        "code": None,
        "codeInferred": False,
        "models": [],
        "evidenceUnread": [],
    }


async def test_an_intron_audit_with_no_junction_track_answers_camel_case(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def inputs(site_id: str, gene: str) -> UncheckedIntrons:
        del site_id
        return UncheckedIntrons(
            gene_ids=[GeneId(given=gene, resolved=gene)],
            reason="plasmodb lists no RNA-seq junction track for pcynM",
            transcript="PcyM_0736700-t36_1",
            other_transcripts=0,
            junction_tracks=JunctionTracks(organism_abbrev="pcynM", listed=0, read=0),
        )

    monkeypatch.setattr(audit_intron_tools, "intron_inputs", inputs)

    async with _served(_user_credential("user-bearer")) as client:
        result = await client.call_tool(
            "audit_intron_support",
            {"site_id": "plasmodb", "gene": "PcyM_0736700"},
        )

    assert result.structured_content == {
        "verdict": "NOT_CHECKED",
        "introns": None,
        "unread": None,
        "bestJunctionReads": None,
        "unstrandedIgnored": 0,
        "reason": "plasmodb lists no RNA-seq junction track for pcynM",
        "geneIds": [{"given": "PcyM_0736700", "resolved": "PcyM_0736700"}],
        "gene": "PcyM_0736700",
        "transcript": "PcyM_0736700-t36_1",
        "otherTranscripts": 0,
        "tracksRefused": None,
        "evidenceUnread": [],
        "correctedCds": None,
        "correctedProtein": None,
        "frameKept": None,
        "code": None,
        "codeInferred": False,
        "orthologs": None,
        "correctionReason": None,
        "correctedExons": None,
        "model": None,
        "junctionTracks": {"organismAbbrev": "pcynM", "listed": 0, "read": 0},
    }


async def test_a_fusion_audit_of_a_gene_that_is_not_long_answers_camel_case(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def inputs(site_id: str, gene: str) -> FusionInputs:
        del site_id
        return FusionInputs(
            screen=LengthScreen(
                gene_ids=[GeneId(given=gene, resolved=gene)],
                genes=[gene],
                length_class="UNQUALIFIED",
                ratio=1.087,
                group_median=1604.0,
                group_copies=2.0,
                group_spread=0.317,
                organisms=38,
                reference_gene="LOC34617740",
            ),
            reads=None,
        )

    monkeypatch.setattr(audit_fusion_tools, "read_fusion", inputs)

    async with _served(_user_credential("user-bearer")) as client:
        result = await client.call_tool(
            "audit_gene_fusion", {"site_id": "toxodb", "gene": "TGME49_500302"}
        )

    assert result.structured_content == {
        "geneIds": [{"given": "TGME49_500302", "resolved": "TGME49_500302"}],
        "genes": ["TGME49_500302"],
        "lengthClass": "UNQUALIFIED",
        "ratio": 1.087,
        "groupMedian": 1604.0,
        "groupCopies": 2.0,
        "groupSpread": 0.317,
        "organisms": 38,
        "referenceGene": "LOC34617740",
        "fusion": None,
        "models": [],
        "evidenceUnread": [],
        "merged": None,
    }


async def test_the_audits_that_infer_no_code_say_they_read_the_standard_code() -> None:
    tools = await _list_tools()

    fixed = ["audit_pseudogene_call", "audit_selenoprotein_end"]
    fixed += ["audit_pseudogene_anatomy"]
    read = [" ".join((tools[name].description or "").split()) for name in fixed]

    assert ["translates with the standard genetic code" in text for text in read] == [
        True,
        True,
        True,
    ]


async def test_the_phyletic_lookup_says_each_match_counts_its_genomes() -> None:
    tools = await _list_tools()

    text = " ".join((tools["lookup_phyletic_codes"].description or "").split())

    assert "genomes, the number of genomes under it" in text
    assert "species groups the genomes the query names by species" in text


async def test_the_phyletic_builder_states_its_rounding_and_its_budget() -> None:
    tools = await _list_tools()

    tool = tools["build_phyletic_expression"]
    text = " ".join((tool.description or "").split())
    assert "at_least p is at least ceil(p*N/100) genomes" in text
    assert "exactly holds only when p*N/100 is a whole number" in text
    assert "one count read" in text
    assert "expression (the value for phyletic_expression; it can run to" in text
    assert "bind it by reference" in text
    assert "the most one search was measured to run" in text
    assert "not a site failure" in text
    assert "pass it whole" not in text
    assert '["ALL"] is every genome' in text
    assert f"nests at most {MAX_DEPTH} levels deep" in text
    assert f"holds at most {MAX_PATTERN_TERMS} terms, nested terms counted" in text
    assert f"takes up to {READS_PER_PROBE} count reads" in text
    assert "refused before the first read" in text
    assert tool.meta is not None
    assert tool.meta[MAX_CALL_SECONDS_META_KEY] == 300


async def test_the_phyletic_builder_takes_the_pattern_as_a_tagged_union() -> None:
    tools = await _list_tools()

    schema = tools["build_phyletic_expression"].inputSchema
    kinds = {
        variant["properties"]["kind"]["const"]
        for variant in schema["$defs"].values()
        if "kind" in variant.get("properties", {})
    }
    assert kinds == {
        "count",
        "compare",
        "all_of",
        "any_of",
        "none_of",
        "codes",
        "all_except",
        "each_species_of",
        "each_genome_of",
    }
    assert schema["required"] == ["site_id", "pattern"]


@pytest.mark.parametrize(
    "tool_name", ["lookup_gene_records", "resolve_gene_ids_to_records"]
)
async def test_a_lookup_that_reads_records_one_by_one_declares_the_audit_budget(
    tool_name: str,
) -> None:
    tools = await _list_tools()

    meta = tools[tool_name].meta
    assert meta is not None
    assert meta[MAX_CALL_SECONDS_META_KEY] == server.AUDIT_MAX_CALL_SECONDS


async def test_a_resolve_states_its_bound_in_the_schema_and_the_description() -> None:
    tools = await _list_tools()

    tool = tools["resolve_gene_ids_to_records"]
    assert (
        tool.inputSchema["properties"]["gene_ids"]["maxItems"] == RECORD_READS_PER_CALL
    )
    text = " ".join((tool.description or "").split())
    assert f"at most {RECORD_READS_PER_CALL} identifiers" in text
    assert "answers an error and no records" in text
    assert f"more than {MAX_MATCHES} transcripts" in text


async def test_a_served_gene_lookup_asks_no_choice_on_the_deployments_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[ResolveContext | None] = []

    async def lookup(
        site_id: str,
        query: str,
        *,
        organism: str | None = None,
        limit: int = 20,
        about: ResolveContext | None,
    ) -> GeneSearchResult:
        del site_id, query, organism, limit
        seen.append(about)
        return GeneSearchResult(records=[], total_count=0)

    monkeypatch.setattr(user_tools, "lookup_genes_by_text", lookup)

    async with _served(_user_credential("user-bearer")) as client:
        await client.call_tool(
            "lookup_gene_records",
            {"site_id": SITE, "query": "kinase", "organism": "Pf3D7"},
        )

    assert seen == [None]


async def test_a_served_options_read_asks_no_choice_on_the_deployments_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[ResolveContext | None] = []

    async def read(
        site_id: str,
        search_name: str,
        stated: object,
        *,
        about: ResolveContext | None,
        record_type: str | None = None,
    ) -> dict[str, ParamValue]:
        del site_id, search_name, stated, record_type
        seen.append(about)
        raise ValidationError(title="Invalid", detail="organism has no entry")

    monkeypatch.setattr(search_inspection, "read_stated_parameters", read)

    async with _served(_service_credential()) as client:
        result = await client.call_tool(
            "get_parameter_options",
            {
                "site_id": SITE,
                "search_name": "GenesByTaxon",
                "parameter_id": "organism",
                "context_values": {"organism": ["Pf3D7"]},
            },
            raise_on_error=False,
        )

    assert result.is_error
    assert seen == [None]


async def test_a_served_search_ranking_asks_no_choice_on_the_deployments_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[ResolveContext | None] = []

    async def rank(
        site_id: str,
        record_type: str | list[str] | None,
        query: str,
        *,
        about: ResolveContext | None,
        narrowing: SearchNarrowing,
        limit: int = 20,
    ) -> list[SearchMatch]:
        del site_id, record_type, query, limit
        assert narrowing == SearchNarrowing()
        seen.append(about)
        return []

    monkeypatch.setattr(searches, "search_for_searches", rank)

    async with _served(_service_credential()) as client:
        await client.call_tool(
            "search_for_searches", {"site_id": SITE, "query": "protein kinase genes"}
        )

    assert seen == [None]
