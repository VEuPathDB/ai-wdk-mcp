"""Result counts for a strategy plan WDK has not built yet.

A leaf-only plan is counted with parallel anonymous reports. Any other plan
needs a temporary internal WDK strategy, which is deleted once read.
"""

import asyncio
from collections.abc import Mapping

from veupathdb import JSONObject, get_logger
from veupathdb.domain.parameters import ParamValue
from veupathdb.domain.strategy import (
    DEFAULT_COMBINE_OPERATOR,
    CombineOp,
    StrategyAst,
    StrategyStep,
    StrategyStepNode,
    flatten_tree,
    leaves,
    record_class_of,
    walk,
)
from veupathdb.errors import VEuPathDBError, VEuPathDBErrorCode
from veupathdb.wdk import (
    CombinedStepSpec,
    MissingWDKStepIdError,
    NewStepSpec,
    StrategyAPI,
    WDKSearchConfig,
    build_wdk_step_tree,
    encode_params,
    get_strategy_api,
    get_wdk_client,
)

from veupathdb_mcp.catalog.searches import (
    UnlistedSearchError,
    assign_step_record_classes,
    make_record_type_resolver,
)
from veupathdb_mcp.controls.control_helpers import delete_temp_strategy
from veupathdb_mcp.wdk.refusal import refused_by_the_site

__all__ = [
    "DEFAULT_PLAN_COUNTS_STRATEGY_NAME",
    "compute_plan_step_counts",
    "count_search_answer",
    "is_leaf_only_plan",
]

logger = get_logger(__name__)

DEFAULT_PLAN_COUNTS_STRATEGY_NAME = "step counts"


def is_leaf_only_plan(root: StrategyStepNode) -> bool:
    """Whether every step in the plan tree is a search step."""
    return len(leaves(root)) == len(walk(root))


async def compute_plan_step_counts(
    payload: StrategyAst,
    site_id: str,
    *,
    strategy_name: str = DEFAULT_PLAN_COUNTS_STRATEGY_NAME,
) -> dict[str, int | None]:
    """Per-step result counts for a plan, keyed by the plan's own step ids.

    ``strategy_name`` names the temporary strategy a non-leaf-only plan needs.
    A step whose count cannot be read is reported as ``None``.
    """
    all_steps = walk(payload.root)
    record_classes = await _step_record_classes(site_id, all_steps, payload.root)
    if is_leaf_only_plan(payload.root):
        return await _compute_leaf_counts_parallel(site_id, all_steps, record_classes)
    return await _compute_counts_via_temp_strategy(
        get_strategy_api(site_id),
        payload.root,
        all_steps,
        record_classes,
        site_id,
        strategy_name=strategy_name,
    )


# A refusal one search caused: its name, the values it sent, or its answer.
_PER_SEARCH_CODES = frozenset(
    {
        VEuPathDBErrorCode.VALIDATION_ERROR,
        VEuPathDBErrorCode.DATA_PARSING_ERROR,
        VEuPathDBErrorCode.SEARCH_NOT_FOUND,
    }
)


def _answered_about_this_search(error: VEuPathDBError[VEuPathDBErrorCode]) -> bool:
    """Whether the service answered about this one search.

    A WDK refusal names its HTTP status. Any 4xx is an answer about this
    request, including the key an endpoint wants for an anonymous read. A 5xx
    is the service failing to answer at all, which no count may report as a
    size.
    """
    if error.code is VEuPathDBErrorCode.WDK_ERROR:
        return refused_by_the_site(error)
    return error.code in _PER_SEARCH_CODES


def _report_no_count(
    site_id: str, record_type: str, search_name: str, error: Exception
) -> None:
    logger.warning(
        "Anonymous report count failed",
        site_id=site_id,
        record_type=record_type,
        search_name=search_name,
        error=str(error),
    )


async def count_search_answer(
    site_id: str,
    record_type: str,
    search_name: str,
    parameters: Mapping[str, ParamValue],
    *,
    timeout_seconds: float | None = None,
) -> int | None:
    """The records one search answers, from the anonymous report endpoint.

    A report with ``numRecords: 0`` returns only the total, so no step and no
    strategy is created and no user session is needed. ``timeout_seconds``
    bounds the read once it is sent, for a caller on a latency path; the default
    waits as long as the client does.

    Returns None when this one search did not answer. A refusal about the
    site, the caller's identity or the service reaches the caller instead: a
    count states no number for a question it was never asked.
    """
    config = WDKSearchConfig(parameters=encode_params(dict(parameters)))
    report_config: JSONObject = {"pagination": {"offset": 0, "numRecords": 0}}
    try:
        answer = await get_wdk_client(site_id).run_search_report(
            record_type,
            search_name,
            config,
            report_config,
            budget_seconds=timeout_seconds,
        )
        return answer.meta.records_returned()
    except VEuPathDBError as e:
        if not _answered_about_this_search(e):
            raise
        _report_no_count(site_id, record_type, search_name, e)
        return None
    except (TimeoutError, ValueError) as e:
        _report_no_count(site_id, record_type, search_name, e)
        return None


async def _compute_leaf_counts_parallel(
    site_id: str,
    all_steps: list[StrategyStepNode],
    record_classes: dict[str, str],
) -> dict[str, int | None]:
    """Count every leaf step at once with anonymous reports."""
    tasks = [
        count_search_answer(
            site_id,
            record_classes[step.id],
            step.search_name,
            step.parameters,
        )
        for step in all_steps
    ]
    results = await asyncio.gather(*tasks)
    return {step.id: count for step, count in zip(all_steps, results, strict=True)}


async def _create_combine_wdk_step(
    api: StrategyAPI,
    step: StrategyStepNode,
    record_type: str,
    primary_wdk_id: int,
    secondary_wdk_id: int,
) -> int | None:
    """Create a WDK combine or colocation step."""
    if step.operator == CombineOp.COLOCATE:
        coloc = step.colocation_params
        if coloc is None:
            return None
        # The GenesBySpanLogic AnswerParams are blank at creation and WDK wires
        # them from the step tree later.
        result = await api.create_transform_step(
            NewStepSpec(
                search_name="GenesBySpanLogic",
                search_config=WDKSearchConfig(parameters=coloc.to_wdk_params()),
            ),
            input_step_id=primary_wdk_id,
            record_type="transcript",
        )
        return result.id
    result = await api.create_combined_step(
        CombinedStepSpec(
            primary_step_id=primary_wdk_id,
            secondary_step_id=secondary_wdk_id,
            boolean_operator=step.operator or DEFAULT_COMBINE_OPERATOR,
        ),
        record_type=record_type,
    )
    return result.id


async def _create_wdk_step(
    api: StrategyAPI,
    step: StrategyStepNode,
    record_type: str,
    wdk_step_ids: dict[str, int],
) -> int | None:
    """Create one WDK step and return its WDK id, or None on failure."""
    kind = step.infer_kind()
    params = encode_params(step.parameters)
    try:
        if kind == "search":
            result = await api.create_step(
                NewStepSpec(
                    search_name=step.search_name,
                    search_config=WDKSearchConfig(parameters=params),
                ),
                record_type=record_type,
            )
            return result.id
        if kind == "transform" and step.primary_input_id:
            input_wdk_id = wdk_step_ids.get(step.primary_input_id)
            if input_wdk_id is None:
                return None
            result = await api.create_transform_step(
                NewStepSpec(
                    search_name=step.search_name,
                    search_config=WDKSearchConfig(parameters=params),
                ),
                input_step_id=input_wdk_id,
                record_type=record_type,
            )
            return result.id
        if kind == "combine" and step.primary_input_id and step.secondary_input_id:
            primary_wdk_id = wdk_step_ids.get(step.primary_input_id)
            secondary_wdk_id = wdk_step_ids.get(step.secondary_input_id)
            if primary_wdk_id is None or secondary_wdk_id is None:
                return None
            return await _create_combine_wdk_step(
                api,
                step,
                record_type,
                primary_wdk_id,
                secondary_wdk_id,
            )
    except VEuPathDBError as exc:
        logger.warning(
            "Failed to create step for count computation",
            step_id=step.id,
            error=str(exc),
        )
    return None


async def _read_counts_from_strategy(
    api: StrategyAPI,
    strategy_id: int,
    all_steps: list[StrategyStepNode],
    wdk_step_ids: dict[str, int],
    counts: dict[str, int | None],
) -> None:
    """Read estimatedSize from a WDK strategy into ``counts``."""
    try:
        wdk_strategy = await api.get_strategy(strategy_id)
        for step in all_steps:
            wdk_id = wdk_step_ids.get(step.id)
            if wdk_id is None:
                continue
            wdk_step = wdk_strategy.steps.get(str(wdk_id))
            if wdk_step is not None and wdk_step.estimated_size is not None:
                counts[step.id] = wdk_step.estimated_size
    except VEuPathDBError as e:
        logger.warning("Failed to read counts from strategy payload", error=str(e))


def _listed_record_class(
    site_id: str, steps: dict[str, StrategyStep], step_id: str
) -> str:
    found = record_class_of(step_id, steps)
    if found is None:
        raise UnlistedSearchError(site_id, steps[step_id].search_name or step_id)
    return found


async def _step_record_classes(
    site_id: str, all_steps: list[StrategyStepNode], root: StrategyStepNode
) -> dict[str, str]:
    steps = flatten_tree(root)
    await assign_step_record_classes(steps, await make_record_type_resolver(site_id))
    return {
        step.id: _listed_record_class(site_id, steps, step.id) for step in all_steps
    }


async def _compute_counts_via_temp_strategy(
    api: StrategyAPI,
    root: StrategyStepNode,
    all_steps: list[StrategyStepNode],
    record_classes: dict[str, str],
    site_id: str,
    *,
    strategy_name: str,
) -> dict[str, int | None]:
    """Count a plan through a temporary strategy, deleted once its counts are read."""

    wdk_step_ids: dict[str, int] = {}
    for step in all_steps:
        wdk_id = await _create_wdk_step(
            api, step, record_classes[step.id], wdk_step_ids
        )
        if wdk_id is not None:
            wdk_step_ids[step.id] = wdk_id

    counts: dict[str, int | None] = {step.id: None for step in all_steps}

    # Every step must exist on WDK before the tree can be built.
    if len(wdk_step_ids) != len(all_steps):
        return counts

    try:
        step_tree = build_wdk_step_tree(root, wdk_step_ids)
    except MissingWDKStepIdError:
        return counts

    temp_strategy_id: int | None = None
    try:
        created = await api.create_strategy(
            step_tree=step_tree,
            name=strategy_name,
            description=None,
            is_internal=True,
        )
        temp_strategy_id = created.id
    except VEuPathDBError as exc:
        logger.exception(
            "Failed to create temporary WDK strategy for step counts",
            error=str(exc),
            site_id=site_id,
            step_count=len(all_steps),
        )

    if temp_strategy_id is not None:
        await _read_counts_from_strategy(
            api, temp_strategy_id, all_steps, wdk_step_ids, counts
        )

    await delete_temp_strategy(api, temp_strategy_id)
    return counts
