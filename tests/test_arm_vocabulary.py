"""Arm-vocabulary drift guards (slop pass BEN-05/BEN-12, 2026-12-02).

The arm names live in exactly one place — benchmark_runner.arms —
and every consumer imports them from there. These tests fail if a
consumer's vocabulary drifts from the canonical one again: the
telemetry enum omitting the authored arm is the accident that
halted Wave L-0 production, and lifecycle / the upstream adapter
rejecting the fourth arm is the same family. The lifecycle,
adapter and reporting checks are behavioural (they run the code
paths), not import-only.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from benchmark_runner import arms, cli, experiment, fleet, matched_repair
from benchmark_runner import reporting, schema, study_l, workflow
from benchmark_runner.lifecycle import summarize
from benchmark_runner.store import Store
from benchmark_runner.upstream_workflow_adapter import (
    PHASES as ADAPTER_PHASES,
)
from benchmark_runner.upstream_workflow_adapter import Workflow

ROOT = Path(__file__).resolve().parents[1]


def test_consumers_share_the_canonical_vocabulary():
    assert experiment.ARMS is arms.ARMS
    assert experiment.ALL_ARMS is arms.ALL_ARMS
    assert experiment.AUTHORED_ARM == arms.AUTHORED_ARM
    assert experiment.VERIFIER_PROVENANCE is arms.VERIFIER_PROVENANCE
    assert experiment.verifier_provenance_of is arms.verifier_provenance_of
    assert fleet.ARM_LETTERS is arms.ARM_LETTERS
    assert fleet.LETTER_ARMS is arms.LETTER_ARMS
    assert workflow.AEE_ARMS is arms.AEE_ARMS
    assert matched_repair.MATCHED_ARMS is arms.MATCHED_ARMS
    assert cli.ALL_ARMS is arms.ALL_ARMS
    assert cli.MATCHED_ARMS is arms.MATCHED_ARMS


def test_vocabulary_internal_consistency():
    assert arms.ALL_ARMS == arms.ARMS + (arms.AUTHORED_ARM,)
    assert set(arms.ARM_LETTERS) == set(arms.ALL_ARMS)
    assert sorted(arms.LETTER_ARMS) == ["A", "B", "C", "D"]
    assert set(arms.AEE_ARMS) <= set(arms.ALL_ARMS)
    assert set(arms.VERIFIER_PROVENANCE) == set(arms.ALL_ARMS)
    assert not set(arms.MATCHED_ARMS) & set(arms.ALL_ARMS)
    # The Study L assignment orders are campaign data, but every arm
    # they name must be in the canonical vocabulary.
    for order in study_l.ARM_ORDERS.values():
        assert set(order) == set(arms.ALL_ARMS)


def test_telemetry_enum_covers_every_campaign_arm():
    # The Wave L-0 arm D regression guard: a campaign arm missing
    # from the telemetry enum fails identity validation (or worse,
    # validation after the HTTP request). The enum is derived from
    # arms.TELEMETRY_ARMS; pin both the derivation and the coverage.
    assert schema.ARM_ENUM == list(arms.TELEMETRY_ARMS)
    assert set(arms.ALL_ARMS) <= set(schema.ARM_ENUM)
    assert set(arms.MATCHED_ARMS) <= set(schema.ARM_ENUM)


def test_cli_accepts_the_authored_arm():
    args = cli.parser().parse_args(
        ["--root", str(ROOT), "run", "m.json", "out",
         "--arm", "spec_kit_aee_authored"])
    assert args.arm == "spec_kit_aee_authored"


def _lifecycle_document(arm_stages):
    schedule = [dict(project="p", seed=1, arm=arm, stage=stage)
                for arm, stages in arm_stages.items() for stage in stages]
    return dict(schema="lifecycle-v1", campaign_id="vocabulary-fixture",
                scope="arm vocabulary fixture", schedule=schedule,
                milestones=[])


def test_lifecycle_summarizes_a_four_arm_document(tmp_path):
    document = _lifecycle_document({arm: (1, 2) for arm in arms.ALL_ARMS})
    report = summarize(document, tmp_path)
    assert set(report["arms"]) == set(arms.ALL_ARMS)
    assert set(report["paired_trajectories"][0]["arms"]) == set(arms.ALL_ARMS)


def test_lifecycle_three_arm_document_keeps_its_shape(tmp_path):
    document = _lifecycle_document({arm: (1, 2) for arm in arms.ARMS})
    report = summarize(document, tmp_path)
    assert set(report["arms"]) == set(arms.ARMS)


def test_lifecycle_rejects_arms_outside_the_campaign_vocabulary(tmp_path):
    document = _lifecycle_document({"diagnose": (1, 2)})
    with pytest.raises(ValueError, match="invalid schedule"):
        summarize(document, tmp_path)


def test_lifecycle_milestone_parity_binds_every_declared_arm(tmp_path):
    arm_stages = {arm: (1, 2) for arm in arms.ALL_ARMS}
    arm_stages[arms.AUTHORED_ARM] = (1,)
    with pytest.raises(ValueError, match="same milestones"):
        summarize(_lifecycle_document(arm_stages), tmp_path)


def test_upstream_adapter_accepts_the_authored_arm(tmp_path):
    w = Workflow(ROOT, tmp_path / "flow", "spec_kit_aee_authored",
                 "public task")
    assert w.arm == "spec_kit_aee_authored"


def test_upstream_adapter_still_rejects_non_campaign_arms(tmp_path):
    with pytest.raises(ValueError, match="unknown registered treatment"):
        Workflow(ROOT, tmp_path / "flow", "diagnose", "public task")


def test_adapter_phases_are_the_document_phases_of_the_canonical_set():
    assert ADAPTER_PHASES == ("constitution", "specify", "plan", "tasks")
    assert ADAPTER_PHASES == tuple(
        phase for phase in workflow.PHASES
        if phase not in ("implement", "converge"))


def _fixture(store, arm, task, repeat, resolved, cost="1"):
    attempt_id = f"{task}-{arm}-{repeat}"
    store.append("attempts", dict(
        attempt_id=attempt_id, task_id=task, repeat=repeat, arm=arm,
        status="completed", duration_seconds=2, assessment_outcome=None))
    store.append("calls", dict(
        attempt_id=attempt_id, call_id=attempt_id, request_id=attempt_id,
        cost=cost, input_tokens=100, cached_input_tokens=20,
        output_tokens=30, reasoning_tokens=10))
    log = store.artifact(f"SYNTHETIC GRADER LOG {attempt_id}".encode())
    store.append("grades", dict(
        attempt_id=attempt_id, task_id=task, run_id=f"bench-{attempt_id}",
        resolved=resolved, reason=None, grader_exit_code=0, log=log,
        reports=[]))


def test_reporting_compares_the_authored_arm_against_every_pilot_arm(tmp_path):
    store = Store(tmp_path)
    for arm in arms.ALL_ARMS:
        _fixture(store, arm, "task", 1, True)
    report = reporting.aggregate(store, synthetic=True)
    assert set(arms.ALL_ARMS) <= set(report["arms"])
    for pilot in arms.ARMS:
        assert f"spec_kit_aee_authored_vs_{pilot}" in report["comparisons"]


def test_arm_configs_match_the_canonical_vocabulary():
    for path in sorted((ROOT / "configs" / "arms").glob("*.json")):
        data = json.loads(path.read_text())
        assert data["arm"] == path.stem
        assert data["arm"] in arms.ALL_ARMS
        if data["arm"] == "baseline":
            # The baseline arm runs no workflow: its phase list is
            # the single solve step, the documented exception.
            assert data["phases"] == ["solve"]
        else:
            assert data["phases"] == list(workflow.PHASES)
        if "verifier_provenance" in data:
            assert (data["verifier_provenance"]
                    == arms.VERIFIER_PROVENANCE[data["arm"]])
