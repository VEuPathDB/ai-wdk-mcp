"""The name a control run writes into WDK is the name its cleanup matches."""

from datetime import timedelta
from typing import Any, cast

import pytest
from tests._support.control_run_wdk import (
    FakeCleanupAPI,
    RunFakeAPI,
    patch_control_run,
    wdk_time,
)
from veupathdb.wdk import (
    StrategyAPI,
    WDKIdentifier,
    WDKStepTree,
    WDKStrategySummary,
    tag_internal_wdk_strategy_name,
)

from veupathdb_mcp.controls.account_writes import RunWrites
from veupathdb_mcp.controls.control_helpers import (
    cleanup_internal_control_test_strategies,
)
from veupathdb_mcp.controls.control_tests import run_positive_negative_controls
from veupathdb_mcp.controls.control_types import (
    DEFAULT_CONTROL_TEST_STRATEGY_NAME,
    IntersectionConfig,
)


def _summary(strategy_id: int, name: str, **kwargs: Any) -> WDKStrategySummary:
    return WDKStrategySummary(
        strategy_id=strategy_id, name=name, root_step_id=1, **kwargs
    )


def _internal(strategy_id: int, display_name: str) -> WDKStrategySummary:
    return _summary(
        strategy_id,
        tag_internal_wdk_strategy_name(display_name),
        created_time=wdk_time(timedelta(days=3)),
    )


def _config(**kwargs: Any) -> IntersectionConfig:
    return IntersectionConfig(
        site_id="plasmodb",
        record_type="transcript",
        target_search_name="GenesByMolecularWeight",
        target_parameters={},
        controls_search_name="GeneByLocusTag",
        controls_param_name="ds_gene_ids",
        **kwargs,
    )


class TestTheDefaultNamesNoProduct:
    def test_the_default_is_neutral(self) -> None:
        assert DEFAULT_CONTROL_TEST_STRATEGY_NAME == "control test"

    def test_a_config_carries_the_default(self) -> None:
        assert _config().internal_strategy_name == DEFAULT_CONTROL_TEST_STRATEGY_NAME


class TestCleanupMatchesTheNameTheRunWrote:
    async def test_the_default_name_is_recognised(self) -> None:
        api = FakeCleanupAPI()

        await cleanup_internal_control_test_strategies(
            api,
            [_internal(11, "control test 3")],
            _config(),
        )

        assert api.deleted == [11]

    async def test_a_caller_supplied_name_is_recognised(self) -> None:
        api = FakeCleanupAPI()

        await cleanup_internal_control_test_strategies(
            api,
            [_internal(12, "Strategist control test")],
            _config(internal_strategy_name="Strategist control test"),
        )

        assert api.deleted == [12]

    async def test_another_run_s_name_is_left_alone(self) -> None:
        api = FakeCleanupAPI()

        await cleanup_internal_control_test_strategies(
            api,
            [_internal(13, "Strategist control test")],
            _config(),
        )

        assert api.deleted == []

    async def test_a_public_strategy_is_never_deleted(self) -> None:
        api = FakeCleanupAPI()

        await cleanup_internal_control_test_strategies(
            api,
            [_summary(14, "control test")],
            _config(),
        )

        assert api.deleted == []


@pytest.fixture
def run_api(monkeypatch: pytest.MonkeyPatch) -> RunFakeAPI:
    return patch_control_run(monkeypatch, RunFakeAPI())


class TestTheRunWritesTheNameItWasGiven:
    async def test_the_default_name_reaches_wdk(self, run_api: RunFakeAPI) -> None:
        await run_positive_negative_controls(
            _config(), positive_controls=["PF3D7_0100100"]
        )

        [written] = run_api.created_strategy_names
        assert written.startswith(f"{DEFAULT_CONTROL_TEST_STRATEGY_NAME} ")

    async def test_a_caller_supplied_name_reaches_wdk(
        self, run_api: RunFakeAPI
    ) -> None:
        await run_positive_negative_controls(
            _config(internal_strategy_name="Strategist control test"),
            positive_controls=["PF3D7_0100100"],
        )

        [written] = run_api.created_strategy_names
        assert written.startswith("Strategist control test ")


class TestOneConfigWritesAndMatches:
    @pytest.mark.parametrize(
        "name", [DEFAULT_CONTROL_TEST_STRATEGY_NAME, "Strategist control test"]
    )
    async def test_a_run_s_leftover_is_matched_by_the_same_config(
        self, run_api: RunFakeAPI, name: str
    ) -> None:
        config = _config(internal_strategy_name=name)
        await run_positive_negative_controls(
            config, positive_controls=["PF3D7_0100100"]
        )
        written = run_api.created_strategy_names[0]
        leftover = _internal(77, written)

        cleanup_api = FakeCleanupAPI()
        await cleanup_internal_control_test_strategies(cleanup_api, [leftover], config)

        assert cleanup_api.deleted == [77]


class _NamedStrategies:
    def __init__(self) -> None:
        self.names: list[str] = []

    async def create_strategy(self, **kwargs: Any) -> WDKIdentifier:
        self.names.append(kwargs["name"])
        return WDKIdentifier(id=len(self.names))


def _tree(*step_ids: int) -> WDKStepTree:
    tree = WDKStepTree(step_id=step_ids[0])
    for step_id in step_ids[1:]:
        tree = WDKStepTree(step_id=step_id, primary_input=tree)
    return tree


class TestARunNamesItsStrategyByWhatItWrote:
    async def _name(self, tree: WDKStepTree) -> str:
        api = _NamedStrategies()
        await RunWrites(cast("StrategyAPI", api)).strategy(tree, "control test")
        return api.names[0]

    async def test_runs_that_write_the_same_steps_write_the_same_name(self) -> None:
        assert await self._name(_tree(101, 102)) == await self._name(_tree(101, 102))

    async def test_runs_that_write_other_steps_write_other_names(self) -> None:
        first, other = (
            await self._name(_tree(101, 102)),
            await self._name(_tree(101, 103)),
        )

        assert first != other
        assert first.startswith("control test ")
