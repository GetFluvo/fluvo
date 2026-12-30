"""Tests for the flow executor engine (#251)."""

from typing import Any

from fluvo.lib.flow import Flow, Step
from fluvo.lib.flow_runner import (
    EXIT_PARTIAL,
    StepOutcome,
    StepResult,
    any_failed,
    run_exit_code,
    run_flows,
)


def _result(status: str) -> StepResult:
    """A StepResult with the given outcome status (ok/partial/failed)."""
    outcome = {
        "ok": StepOutcome(ok=True),
        "partial": StepOutcome(ok=True, fail_file="x_fail.csv", fail_rows=2),
        "failed": StepOutcome(ok=False, error="boom"),
    }[status]
    return StepResult(flow="f", step_id="s", command="import", outcome=outcome)


def test_run_exit_code_zero_when_all_ok() -> None:
    """A run where every step converged exits 0."""
    assert run_exit_code([_result("ok"), _result("ok")]) == 0
    assert run_exit_code([]) == 0


def test_run_exit_code_three_for_partial_only() -> None:
    """A finished run that only rejected rows exits EXIT_PARTIAL (3)."""
    assert run_exit_code([_result("ok"), _result("partial")]) == EXIT_PARTIAL
    assert EXIT_PARTIAL == 3


def test_run_exit_code_one_when_a_step_failed() -> None:
    """A hard failure exits 1 and outranks a partial in the same run."""
    assert run_exit_code([_result("failed")]) == 1
    assert run_exit_code([_result("partial"), _result("failed")]) == 1


def _step(run: str, step_id: str, on_error: str = "abort") -> Step:
    """Build a Step for tests."""
    return Step(run=run, with_={}, id=step_id, on_error=on_error)


def _flow(name: str, steps: list[Step]) -> Flow:
    """Build a Flow for tests."""
    return Flow(name=name, on_error="abort", steps=steps)


def test_runs_all_steps_in_order() -> None:
    """Every step runs, in flow then step order, when all succeed."""
    flows = [
        _flow("a", [_step("import", "a1"), _step("write", "a2")]),
        _flow("b", [_step("export", "b1")]),
    ]
    seen: list[str] = []

    def run_step(
        command: str, with_: dict[str, Any], mapping: Any = None
    ) -> StepOutcome:
        seen.append(command)
        return StepOutcome(ok=True)

    results, aborted = run_flows(flows, run_step)
    assert aborted is False
    assert seen == ["import", "write", "export"]
    assert [r.step_id for r in results] == ["a1", "a2", "b1"]
    assert not any_failed(results)


def test_abort_stops_the_whole_run() -> None:
    """A failing step with on_error=abort stops the run immediately."""
    flows = [
        _flow("a", [_step("import", "a1", "abort"), _step("write", "a2")]),
        _flow("b", [_step("export", "b1")]),
    ]

    def run_step(
        command: str, with_: dict[str, Any], mapping: Any = None
    ) -> StepOutcome:
        return StepOutcome(ok=command != "import")  # import fails

    results, aborted = run_flows(flows, run_step)
    assert aborted is True
    assert [r.step_id for r in results] == ["a1"]  # stopped after the failure
    assert any_failed(results)


def test_continue_records_failure_and_proceeds() -> None:
    """on_error=continue keeps going but the run still counts as failed."""
    flows = [
        _flow(
            "a",
            [_step("import", "a1", "continue"), _step("write", "a2", "continue")],
        ),
        _flow("b", [_step("export", "b1")]),
    ]

    def run_step(
        command: str, with_: dict[str, Any], mapping: Any = None
    ) -> StepOutcome:
        return StepOutcome(ok=command != "import")  # only import fails

    results, aborted = run_flows(flows, run_step)
    assert aborted is False
    assert [r.step_id for r in results] == ["a1", "a2", "b1"]  # all ran
    assert any_failed(results)  # but the run failed overall
    assert results[0].outcome.ok is False


def test_partial_import_fails_the_run_exit_code() -> None:
    """A partial import (fail file has rows) makes the run exit non-zero (#390)."""
    flows = [_flow("a", [_step("import", "a1")])]

    def run_step(
        command: str, with_: dict[str, Any], mapping: Any = None
    ) -> StepOutcome:
        return StepOutcome(ok=True, fail_file="x_fail.csv", fail_rows=3)

    results, aborted = run_flows(flows, run_step)
    assert results[0].outcome.status == "partial"
    assert any_failed(results)  # the dropped rows must not be silent
    assert results[0].outcome.fail_rows == 3


def test_partial_import_aborts_under_default_on_error() -> None:
    """A partial step honours on_error=abort just like a failure (#390).

    The next step must not run — it would load children of rows that were
    never created.
    """
    flows = [_flow("a", [_step("import", "a1", "abort"), _step("write", "a2")])]
    seen: list[str] = []

    def run_step(
        command: str, with_: dict[str, Any], mapping: Any = None
    ) -> StepOutcome:
        seen.append(command)
        if command == "import":
            return StepOutcome(ok=True, fail_file="x_fail.csv", fail_rows=6)
        return StepOutcome(ok=True)

    results, aborted = run_flows(flows, run_step)
    assert aborted is True
    assert seen == ["import"]  # stopped after the partial step
    assert any_failed(results)


def test_partial_import_continues_under_on_error_continue() -> None:
    """on_error=continue keeps going through a partial step, run still fails."""
    flows = [
        _flow(
            "a",
            [_step("import", "a1", "continue"), _step("write", "a2", "continue")],
        )
    ]
    seen: list[str] = []

    def run_step(
        command: str, with_: dict[str, Any], mapping: Any = None
    ) -> StepOutcome:
        seen.append(command)
        if command == "import":
            return StepOutcome(ok=True, fail_file="x_fail.csv", fail_rows=2)
        return StepOutcome(ok=True)

    results, aborted = run_flows(flows, run_step)
    assert aborted is False
    assert seen == ["import", "write"]  # continue ran the next step
    assert any_failed(results)


def test_clean_step_is_not_a_failure() -> None:
    """A step that exits ok with no failed rows converges quietly."""
    flows = [_flow("a", [_step("import", "a1")])]

    def run_step(
        command: str, with_: dict[str, Any], mapping: Any = None
    ) -> StepOutcome:
        return StepOutcome(ok=True)

    results, aborted = run_flows(flows, run_step)
    assert results[0].outcome.status == "ok"
    assert results[0].outcome.succeeded is True
    assert not any_failed(results)
