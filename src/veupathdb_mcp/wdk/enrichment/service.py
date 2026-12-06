"""Single entry point for running WDK enrichment analyses, for experiment
endpoints, gene set endpoints, and AI tools alike."""

import asyncio
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, field_validator
from veupathdb import JSONObject, get_logger, strip_html_tags
from veupathdb.domain import SearchContext
from veupathdb.domain.parameters import ParamValue
from veupathdb.errors import ValidationError, VEuPathDBError, VEuPathDBErrorCode
from veupathdb.wdk import (
    NewStepSpec,
    StrategyAPI,
    WDKParameter,
    WDKSearchConfig,
    WDKStepAnalysisConfig,
    WDKStepTree,
    encode_params,
    get_strategy_api,
)

from veupathdb_mcp.catalog.searches import listed_record_type
from veupathdb_mcp.controls.control_helpers import delete_temp_strategy
from veupathdb_mcp.wdk.enrichment.parser import (
    ANALYSIS_TYPE_MAP,
    GO_ONTOLOGY_MAP,
    parse_enrichment_response,
    parse_enrichment_terms,
)
from veupathdb_mcp.wdk.enrichment.types import (
    AmbiguousBackgroundError,
    BackgroundSource,
    EnrichmentAnalysisType,
    EnrichmentResult,
)
from veupathdb_mcp.wdk.params import (
    encode_named_param_value,
    extract_default_params,
    extract_vocab_values,
)
from veupathdb_mcp.wdk.refusal import describe_step_refusal, refused_by_the_site

logger = get_logger(__name__)

# WDK step analysis is unreliable under parallel load, so batches are capped
# process-wide. The cap applies to batches, not to analyses within a batch.
_WDK_ENRICHMENT_SEMAPHORE = asyncio.Semaphore(3)

DEFAULT_ENRICHMENT_STRATEGY_NAME = "enrichment analysis"

_INSTANCE_READS_AT_ONCE = 3
_ORGANISM_COLUMNS = ["gene_source_id", "organism"]
_EVERY_RECORD = {"offset": 0, "numRecords": -1}


class _GeneOrganism(BaseModel):
    """One transcript record's gene and the organism the site shows for it."""

    model_config = ConfigDict(extra="ignore")

    gene_source_id: str
    organism: str

    @field_validator("organism", mode="before")
    @classmethod
    def _shown_text(cls, value: str) -> str:
        return strip_html_tags(value)


@dataclass(frozen=True)
class _AnalyzedGenes:
    """The step's gene count, and its genes counted per organism term."""

    step_count: int
    by_organism: Mapping[str, int]

    def under(self, organism: str | None) -> int:
        return (
            self.step_count if organism is None else self.by_organism.get(organism, 0)
        )


class EnrichmentService:
    """Unified enrichment dispatcher.

    One instance serves one run, so the background it tests against is set
    when it is built.
    """

    def __init__(
        self,
        background: BackgroundSource | None = None,
        *,
        strategy_name: str = DEFAULT_ENRICHMENT_STRATEGY_NAME,
    ) -> None:
        self._background = background
        self._strategy_name = strategy_name

    def _background_organism(self) -> str | None:
        return None if self._background is None else self._background.organism

    async def run_batch(
        self,
        *,
        site_id: str,
        analysis_types: list[EnrichmentAnalysisType],
        step_id: int | None = None,
        search_name: str | None = None,
        parameters: dict[str, ParamValue] | None = None,
    ) -> tuple[list[EnrichmentResult], list[str]]:
        """Run multiple enrichment analyses concurrently on a shared step.

        Without a step id, one temporary step and strategy serves every
        analysis type, which keeps the WDK call count low.
        """
        errors: list[str] = []

        if step_id is not None:
            async with _WDK_ENRICHMENT_SEMAPHORE:
                return await self._run_analyses_on_step(
                    site_id, step_id, analysis_types, errors, reuse=True
                )

        if not search_name or parameters is None:
            msg = "Either step_id or search_name+parameters required"
            raise ValidationError(detail=msg)

        record_type = await listed_record_type(
            SearchContext(site_id, "transcript", search_name)
        )
        api = get_strategy_api(site_id)
        step = await api.create_step(
            NewStepSpec(
                search_name=search_name,
                search_config=WDKSearchConfig(parameters=encode_params(parameters)),
                custom_name="Enrichment target",
            ),
            record_type=record_type,
        )
        shared_step_id = step.id
        root = WDKStepTree(step_id=shared_step_id)
        strategy_id: int | None = None

        async with _WDK_ENRICHMENT_SEMAPHORE:
            try:
                created = await api.create_strategy(
                    step_tree=root,
                    name=self._strategy_name,
                    description=None,
                    is_internal=True,
                )
                strategy_id = created.id

                return await self._run_analyses_on_step(
                    site_id, shared_step_id, analysis_types, errors, reuse=False
                )
            finally:
                await delete_temp_strategy(api, strategy_id)

    async def _analyzed_genes(self, api: StrategyAPI, step_id: int) -> _AnalyzedGenes:
        """The genes an analysis tests: the step's, or those of the organism it sends.

        The plugins restrict the step's genes to the form's organism term
        (ApiCommonWebsite ``EnrichmentPluginUtil.getOrgSpecificIdSql``).
        """
        if self._background_organism() is None:
            return _AnalyzedGenes(await api.get_step_count(step_id), {})
        answer = await api.get_step_records(
            step_id, attributes=_ORGANISM_COLUMNS, pagination=_EVERY_RECORD
        )
        rows = {
            (row.organism, row.gene_source_id)
            for row in (
                _GeneOrganism.model_validate(r.attributes) for r in answer.records
            )
        }
        return _AnalyzedGenes(0, Counter(organism for organism, _ in rows))

    async def _held_analyses(
        self, api: StrategyAPI, step_id: int
    ) -> list[WDKStepAnalysisConfig]:
        """The step's analyses that read back; one that does not is not reusable."""
        gate = asyncio.Semaphore(_INSTANCE_READS_AT_ONCE)

        async def read(analysis_id: int) -> WDKStepAnalysisConfig | None:
            async with gate:
                try:
                    return await api.get_step_analysis(step_id, analysis_id)
                except VEuPathDBError as exc:
                    logger.warning(
                        "Step analysis not readable",
                        analysis_id=analysis_id,
                        error=str(exc),
                    )
                    return None

        listed = await api.list_step_analyses(step_id)
        read_back = await asyncio.gather(*(read(a.analysis_id) for a in listed))
        return [held for held in read_back if held is not None]

    async def _held_result(
        self,
        api: StrategyAPI,
        step_id: int,
        held: Sequence[WDKStepAnalysisConfig],
        wdk_analysis_type: str,
        analysis_params: JSONObject,
    ) -> JSONObject | None:
        same = next(
            (
                h
                for h in held
                if h.status == "COMPLETE"
                and h.analysis_name == wdk_analysis_type
                and h.parameters == analysis_params
            ),
            None,
        )
        if same is None:
            return None
        return await api.get_analysis_result(step_id, same.analysis_id)

    async def _execute_analysis(
        self,
        api: StrategyAPI,
        step_id: int,
        analysis_type: EnrichmentAnalysisType,
        analyzed: _AnalyzedGenes,
        held: Sequence[WDKStepAnalysisConfig],
    ) -> EnrichmentResult:
        """Run one analysis on a step and parse the result.

        Parameter names and defaults come from the WDK analysis form metadata.
        The GO ontology and the background organism are the two overrides.
        """
        wdk_analysis_type = ANALYSIS_TYPE_MAP.get(analysis_type)
        if not wdk_analysis_type:
            return EnrichmentResult(
                analysis_type=analysis_type,
                terms=[],
                total_genes_analyzed=0,
                background_size=0,
            )

        # Analysis creation validates with no fill, so the form's values are the
        # only source of the parameters it demands.
        form_meta = await api.get_analysis_type(step_id, wdk_analysis_type)
        wdk_params: list[WDKParameter] = form_meta.search_data.parameters or []
        # The form lists the organisms in the result. The plugin tests one of
        # them against its own genome, so a result of several needs a choice.
        organisms = extract_vocab_values(wdk_params, "organism")
        if self._background_organism() is None and len(organisms) > 1:
            raise AmbiguousBackgroundError(organisms)
        analysis_params: JSONObject = extract_default_params(wdk_params)
        logger.debug(
            "Fetched analysis form defaults",
            analysis_type=wdk_analysis_type,
            param_names=list(analysis_params.keys()),
        )

        # The set of GO ontologies differs per site.
        if analysis_type in GO_ONTOLOGY_MAP:
            requested_ontology = GO_ONTOLOGY_MAP[analysis_type]
            available = extract_vocab_values(wdk_params, "goAssociationsOntologies")

            if available and requested_ontology not in available:
                logger.info(
                    "GO ontology not available on this site, skipping",
                    analysis_type=analysis_type,
                    requested=requested_ontology,
                    available=available,
                )
                return EnrichmentResult(
                    analysis_type=analysis_type,
                    terms=[],
                    total_genes_analyzed=0,
                    background_size=0,
                )

            analysis_params["goAssociationsOntologies"] = encode_named_param_value(
                wdk_params, "goAssociationsOntologies", requested_ontology
            )

        # The organism parameter picks the background genome. WDK refuses one
        # that no gene in the result belongs to.
        background_organism = self._background_organism()
        sent_organism: str | None = None
        if background_organism is not None:
            sent_organism = str(
                encode_named_param_value(wdk_params, "organism", background_organism)
            )
            analysis_params["organism"] = sent_organism

        result = await self._held_result(
            api, step_id, held, wdk_analysis_type, analysis_params
        )
        if result is None:
            result = await self._run_analysis(
                api, step_id, wdk_analysis_type, analysis_params
            )

        envelope = parse_enrichment_response(result)
        terms = parse_enrichment_terms(envelope.result_data, analysis_type)

        return EnrichmentResult(
            analysis_type=analysis_type,
            terms=terms,
            total_genes_analyzed=analyzed.under(sent_organism),
        )

    async def _run_analysis(
        self,
        api: StrategyAPI,
        step_id: int,
        wdk_analysis_type: str,
        analysis_params: JSONObject,
    ) -> JSONObject:
        logger.info(
            "Running enrichment analysis",
            wdk_type=wdk_analysis_type,
            step_id=step_id,
            params=analysis_params,
        )

        # The WDK step analysis endpoint returns 5xx under load, so retry it.
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                return await api.run_step_analysis(
                    step_id=step_id,
                    analysis_type=wdk_analysis_type,
                    parameters=analysis_params,
                )
            except VEuPathDBError as exc:
                last_err = exc
                err_str = str(exc)
                if "500" in err_str or "502" in err_str or "503" in err_str:
                    logger.warning(
                        "WDK enrichment 5xx, retrying",
                        attempt=attempt + 1,
                        analysis_type=wdk_analysis_type,
                        error=err_str,
                    )
                    await asyncio.sleep(2**attempt)
                    continue
                raise
        if last_err is not None:
            raise last_err
        raise VEuPathDBError(
            code=VEuPathDBErrorCode.INTERNAL_ERROR,
            title="Enrichment analysis failed",
            status=500,
            detail="the analysis did not answer after retries",
        )

    async def _run_analyses_on_step(
        self,
        site_id: str,
        step_id: int,
        analysis_types: list[EnrichmentAnalysisType],
        errors: list[str],
        *,
        reuse: bool,
    ) -> tuple[list[EnrichmentResult], list[str]]:
        """Run multiple analysis types on a single step concurrently.

        Analyses run in parallel to keep total time under the proxy timeout.
        On a step the caller holds, a complete analysis of the same type and
        values is read again rather than added again.
        """
        api = get_strategy_api(site_id)
        analyzed = await self._analyzed_genes(api, step_id)
        held = await self._held_analyses(api, step_id) if reuse else []

        def _not_run(
            analysis_type: EnrichmentAnalysisType, raw: str, *, refused: bool
        ) -> EnrichmentResult:
            logger.warning("Enrichment failed", analysis_type=analysis_type, error=raw)
            error_msg = describe_step_refusal(raw) or raw
            errors.append(f"{analysis_type}: {error_msg}")
            return EnrichmentResult(
                analysis_type=analysis_type,
                terms=[],
                error=error_msg,
                refused=refused,
            )

        async def _run_one(
            analysis_type: EnrichmentAnalysisType,
        ) -> EnrichmentResult:
            try:
                return await self._execute_analysis(
                    api, step_id, analysis_type, analyzed, held
                )
            except VEuPathDBError as exc:
                return _not_run(
                    analysis_type, str(exc), refused=refused_by_the_site(exc)
                )
            except RuntimeError as exc:
                return _not_run(analysis_type, str(exc), refused=False)

        results = list(await asyncio.gather(*[_run_one(t) for t in analysis_types]))
        return results, errors
