"""Study L four-arm distinction (prospective, 2026-11-29): Arm C
(spec-kit + AEE, pre-existing suite as verifier) and Arm D (spec-kit
+ AEE, specs/claims/tests authored and priced) are mechanically
distinct treatments.

Arm D is the harness arm ``spec_kit_aee_authored``. The distinction
is carried through the arm configs, the arm registry, schedule
attempt IDs, workflow phases, call/attempt identity in the store,
and reporting; verifier provenance is recorded per attempt; and
PC-3 campaign setup sharing never crosses the C/D boundary (a
freeze carrying ``setup_key_scope: "arm"`` namespaces setup records
by arm). Runner-level replays use scripted providers and fake
sandboxes in the style of tests/test_spec006_lane_harness.py; every
claim is read back from the run store.
"""
import json
from pathlib import Path

import pytest

from benchmark_runner import experiment, reporting, runner, workflow
from benchmark_runner.store import Store

ROOT = Path(__file__).resolve().parents[1]

PHASES = ("constitution", "specify", "plan", "tasks", "implement", "converge")
AEE_PHASES = ("specify", "plan", "tasks", "implement")

CFG = {"timeout_seconds": 600, "max_input_tokens": 24576, "max_output_tokens": 8192,
       "token_cap": 1500000, "max_calls": 120, "max_recovery_rounds": 2,
       "global_cap_usd": 100, "attempt_cap_usd": 25, "purpose": "scored_comparison"}


# ---------------- registry, configs, phases ----------------

def test_verifier_provenance_registry():
    assert experiment.verifier_provenance_of("baseline") == "none"
    assert experiment.verifier_provenance_of("spec_kit") == "none"
    assert experiment.verifier_provenance_of("spec_kit_aee") == "preexisting"
    assert experiment.verifier_provenance_of("spec_kit_aee_authored") == "authored_for_task"
    # Arms outside the Study L vocabulary (matched-repair arms) have
    # no provenance; nothing is invented for them.
    assert experiment.verifier_provenance_of("diagnose") is None
    assert "spec_kit_aee_authored" in experiment.ALL_ARMS
    # The pilot default arm set is unchanged.
    assert experiment.ARMS == ("baseline", "spec_kit", "spec_kit_aee")


def test_arm_config_files_carry_the_distinction():
    arms_dir = ROOT / "configs" / "arms"
    authored = json.loads((arms_dir / "spec_kit_aee_authored.json").read_text())
    assert authored["arm"] == "spec_kit_aee_authored"
    assert authored["phases"] == list(PHASES)
    assert authored["extensions"] == ["evaluator", "aee"]
    assert authored["verifier_provenance"] == "authored_for_task"
    preexisting = json.loads((arms_dir / "spec_kit_aee.json").read_text())
    assert preexisting["verifier_provenance"] == "preexisting"
    # C and D differ only in the verifier rule: phases, extensions
    # and routing are identical.
    for key in ("phases", "extensions", "routing"):
        assert authored[key] == preexisting[key]


def test_phases_cover_the_authored_arm():
    assert workflow.phases("spec_kit_aee_authored") == workflow.PHASES
    assert workflow.phases("spec_kit_aee") == workflow.PHASES
    assert workflow.phases("baseline") == ("solve",)
    with pytest.raises(ValueError):
        workflow.phases("spec_kit_aee_unknown")


def test_attempt_ids_do_not_collide_across_c_and_d():
    ids = {f"L-11--{arm}--r1" for arm in experiment.ALL_ARMS}
    assert len(ids) == 4
    assert "L-11--spec_kit_aee--r1" in ids
    assert "L-11--spec_kit_aee_authored--r1" in ids


# ---------------- execute_attempt level ----------------

class RecordingProvider:
    """Records every call in the store (as the real providers do)
    and answers done for every phase. A done carries an empty claims
    bundle; the assessment is stubbed by the tests that use this."""

    def __init__(self, store, identity, tin=100, tout=50):
        self.store, self.identity = store, identity
        self.tin, self.tout = tin, tout
        self.counts = {}
        self.queried = []

    def query(self, messages, phase, timeout):
        self.queried.append(phase)
        idx = self.counts.get(phase, 0)
        self.counts[phase] = idx + 1
        self.store.append("calls", {**self.identity, "phase": phase,
                                    "call_id": f"{self.identity['attempt_id']}-{phase}-{idx}",
                                    "input_tokens": self.tin,
                                    "output_tokens": self.tout,
                                    "usage_status": "reported"})
        return json.dumps({"action": "done", "summary": "fixture",
                           "claims": {"schema_version": "1.0", "claims": []}})


class FakeSandbox:
    def __init__(self):
        self.details = {}
        self.staged = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def stage_workflow(self, root):
        self.staged = True

    def execute(self, command, timeout=60):
        if "git diff" in command:
            return {"exit_code": 0, "stdout": "", "stderr": ""}
        return {"exit_code": 0, "stdout": "ok", "stderr": ""}


def run_attempt(tmp_path, monkeypatch, arm, attempt_id, cfg_extra=None,
                identity_extra=None):
    monkeypatch.setattr(runner, "assess",
                        lambda *a, **k: {"outcome": "pass", "findings": []})
    monkeypatch.setattr(runner, "grounded_claims",
                        lambda claims, store, attempt: claims)
    store = Store(tmp_path / attempt_id)
    identity = {"attempt_id": attempt_id, "task_id": "task-1", "arm": arm,
                "repeat": 1,
                "verifier_provenance": experiment.verifier_provenance_of(arm),
                **(identity_extra or {})}
    provider = RecordingProvider(store, identity)
    cfg = {**CFG, **(cfg_extra or {})}
    task = {"instance_id": "task-1", "problem_statement": "Fixture task."}
    result = runner.execute_attempt(ROOT, task, arm, provider, FakeSandbox(),
                                    store, identity, cfg)
    return store, provider, result


def test_authored_arm_runs_the_full_phase_plan(tmp_path, monkeypatch):
    store, provider, result = run_attempt(
        tmp_path, monkeypatch, "spec_kit_aee_authored", "L-11--spec_kit_aee_authored--r1")
    assert provider.queried == list(PHASES)
    calls = store.events("calls")
    assert {c["arm"] for c in calls} == {"spec_kit_aee_authored"}
    assert {c["verifier_provenance"] for c in calls} == {"authored_for_task"}


def test_verifier_record_for_arm_c_is_preexisting_and_unpriced(tmp_path, monkeypatch):
    _, _, result = run_attempt(
        tmp_path, monkeypatch, "spec_kit_aee", "L-11--spec_kit_aee--r1")
    verifier = result["verifier"]
    assert verifier["provenance"] == "preexisting"
    # K-2 exception: the suite genuinely pre-exists the task, so its
    # production cost is null and recorded as such, never invented.
    assert verifier["production_cost"] is None


def test_verifier_record_for_arm_d_is_authored_and_never_null(tmp_path, monkeypatch):
    _, _, result = run_attempt(
        tmp_path, monkeypatch, "spec_kit_aee_authored", "L-11--spec_kit_aee_authored--r1")
    verifier = result["verifier"]
    assert verifier["provenance"] == "authored_for_task"
    cost = verifier["production_cost"]
    assert cost is not None
    # One recorded call per assessed phase (specify, plan, tasks,
    # implement) at 100 in + 50 out; constitution and converge are
    # not authoring phases for the verifying artifacts.
    assert cost["tokens"] == len(AEE_PHASES) * 150
    assert cost["human_minutes"] is None  # the harness records no human act (PC-1)
    assert cost["basis"]


def test_verifier_record_for_unstructured_and_spec_kit_arms(tmp_path, monkeypatch):
    _, _, result_a = run_attempt(tmp_path, monkeypatch, "baseline", "L-11--baseline--r1")
    assert result_a["verifier"] == {"provenance": "none", "production_cost": None}
    _, _, result_b = run_attempt(tmp_path, monkeypatch, "spec_kit", "L-11--spec_kit--r1")
    assert result_b["verifier"] == {"provenance": "none", "production_cost": None}


# ---------------- PC-3 setup sharing across the C/D boundary ----------------

def test_setup_scope_arm_keys_and_reuse(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "assess",
                        lambda *a, **k: {"outcome": "pass", "findings": []})
    monkeypatch.setattr(runner, "grounded_claims",
                        lambda claims, store, attempt: claims)
    store = Store(tmp_path / "campaign")
    task = {"instance_id": "task-1", "problem_statement": "Fixture task."}
    cfg = {**CFG, "share_campaign_setup": True, "setup_key_scope": "arm"}

    def attempt(arm, attempt_id):
        identity = {"attempt_id": attempt_id, "task_id": "task-1", "arm": arm,
                    "repeat": 1,
                    "verifier_provenance": experiment.verifier_provenance_of(arm)}
        provider = RecordingProvider(store, identity)
        runner.execute_attempt(ROOT, task, arm, provider, FakeSandbox(),
                               store, identity, cfg)
        return provider

    provider_c = attempt("spec_kit_aee", "att-c")
    provider_d = attempt("spec_kit_aee_authored", "att-d")
    provider_c2 = attempt("spec_kit_aee", "att-c2")
    # C ran its own constitution; D could not reuse C's setup and
    # ran its own; the second C attempt reuses C's frozen record.
    assert provider_c.queried.count("constitution") == 1
    assert provider_d.queried.count("constitution") == 1
    assert provider_c2.queried.count("constitution") == 0
    setups = store.events("campaign_setups")
    assert {s["setup_key"] for s in setups} == {
        "task-1::spec_kit_aee", "task-1::spec_kit_aee_authored"}
    assert workflow.campaign_setup(store, "task-1") is None
    assert workflow.campaign_setup(
        store, "task-1::spec_kit_aee")["attempt_id"] == "att-c"
    reused = [p for p in store.events("phases") if p.get("setup_reused")]
    assert len(reused) == 1
    assert reused[0]["attempt_id"] == "att-c2"
    assert reused[0]["setup_source_attempt_id"] == "att-c"


def test_setup_scope_default_keeps_recorded_pc3_sharing(tmp_path, monkeypatch):
    # Without the freeze key, PC-3 semantics are bit-for-bit the
    # recorded ones: one bare per-task key, shared across arms.
    monkeypatch.setattr(runner, "assess",
                        lambda *a, **k: {"outcome": "pass", "findings": []})
    monkeypatch.setattr(runner, "grounded_claims",
                        lambda claims, store, attempt: claims)
    store = Store(tmp_path / "campaign")
    task = {"instance_id": "task-1", "problem_statement": "Fixture task."}
    cfg = {**CFG, "share_campaign_setup": True}

    def attempt(arm, attempt_id):
        identity = {"attempt_id": attempt_id, "task_id": "task-1", "arm": arm,
                    "repeat": 1}
        provider = RecordingProvider(store, identity)
        runner.execute_attempt(ROOT, task, arm, provider, FakeSandbox(),
                               store, identity, cfg)
        return provider

    attempt("spec_kit_aee", "att-c")
    provider_d = attempt("spec_kit_aee_authored", "att-d")
    assert provider_d.queried.count("constitution") == 0  # shared, as recorded
    assert workflow.campaign_setup(store, "task-1")["attempt_id"] == "att-c"


def test_construction_is_disabled_under_arm_setup_scope():
    assert runner.construction_enabled(
        {"share_campaign_setup": True, "setup_key_scope": "arm"}) is False
    assert runner.construction_enabled({"share_campaign_setup": True}) is True
    assert runner.construction_enabled({}) is False


# ---------------- run() level identity ----------------

class RunSandbox:
    BASE_BY_IMAGE = {"imgA": "baseA"}

    def __init__(self, image=None):
        self.image = image
        self.details = {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def stage_workflow(self, root):
        pass

    def execute(self, command, timeout=60):
        if "git rev-parse HEAD" in command:
            return {"exit_code": 0, "stdout": self.BASE_BY_IMAGE[self.image],
                    "stderr": ""}
        if "git diff" in command:
            return {"exit_code": 0, "stdout": "", "stderr": ""}
        return {"exit_code": 0, "stdout": "ok", "stderr": ""}


def test_run_records_provenance_and_distinct_attempts_for_c_and_d(
        tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "assess",
                        lambda *a, **k: {"outcome": "pass", "findings": []})
    monkeypatch.setattr(runner, "grounded_claims",
                        lambda claims, store, attempt: claims)
    monkeypatch.setattr(runner, "verify_freeze", lambda root, m: m["freeze_id"])
    monkeypatch.setattr(runner, "validate_live", lambda m, smoke=False: None)
    monkeypatch.setattr(runner, "DockerSandbox", RunSandbox)
    tasks = [{"instance_id": "L-11", "image": "imgA", "base_commit": "baseA",
              "problem_statement": "fixture"}]
    schedule = [
        {"task_id": "L-11", "arm": "spec_kit_aee", "repeat": 1,
         "attempt_id": "L-11--spec_kit_aee--r1"},
        {"task_id": "L-11", "arm": "spec_kit_aee_authored", "repeat": 1,
         "attempt_id": "L-11--spec_kit_aee_authored--r1"},
    ]
    manifest = {"freeze_id": "f" * 64, "config": CFG,
                "tasks": {"tasks": tasks}, "schedule": schedule}

    def factory(cfg_, store, budget, identity):
        return RecordingProvider(store, identity)

    monkeypatch.setattr(runner, "make_provider", factory)
    out = tmp_path / "store"
    runner.run(ROOT, manifest, out)
    store = Store(out)
    terminal = {a["attempt_id"]: a for a in store.events("attempts")
                if a["status"] != "started"}
    assert set(terminal) == {"L-11--spec_kit_aee--r1",
                             "L-11--spec_kit_aee_authored--r1"}
    assert terminal["L-11--spec_kit_aee--r1"]["verifier_provenance"] == "preexisting"
    assert terminal["L-11--spec_kit_aee--r1"]["verifier"]["production_cost"] is None
    authored = terminal["L-11--spec_kit_aee_authored--r1"]
    assert authored["verifier_provenance"] == "authored_for_task"
    assert authored["verifier"]["production_cost"]["tokens"] == len(AEE_PHASES) * 150
    calls = store.events("calls")
    assert {c["attempt_id"] for c in calls} == set(terminal)
    by_arm = {}
    for c in calls:
        by_arm.setdefault(c["arm"], set()).add(c["verifier_provenance"])
    assert by_arm == {"spec_kit_aee": {"preexisting"},
                      "spec_kit_aee_authored": {"authored_for_task"}}


# ---------------- reporting ----------------

def _scored_attempt(store, attempt_id, arm, input_tokens=100, output_tokens=30):
    store.append("attempts", dict(attempt_id=attempt_id, task_id="task-1", repeat=1,
                                  arm=arm, status="completed", duration_seconds=2,
                                  assessment_outcome=None))
    store.append("calls", dict(
        call_id=attempt_id, request_id=attempt_id, attempt_id=attempt_id,
        task_id="task-1", arm=arm, phase="implement", purpose="scored_comparison",
        cost="1", input_tokens=input_tokens, cached_input_tokens=0,
        output_tokens=output_tokens, reasoning_tokens=0, unknown_reason=None))
    log = store.artifact(f"SYNTHETIC GRADER LOG {attempt_id}".encode())
    store.append("grades", dict(attempt_id=attempt_id, task_id="task-1",
                                run_id=f"bench-{attempt_id}", resolved=True,
                                reason=None, grader_exit_code=0, log=log, reports=[]))


def test_reporting_separates_the_authored_arm(tmp_path):
    store = Store(tmp_path)
    (tmp_path / "freeze.json").write_text(json.dumps(
        {"config": {"max_input_tokens": 1000, "max_output_tokens": 500},
         "schedule": []}))
    for arm in experiment.ALL_ARMS:
        _scored_attempt(store, f"task-1--{arm}--r1", arm)
    report = reporting.aggregate(store, synthetic=True)
    assert set(report["arms"]) == set(experiment.ALL_ARMS)
    assert report["arms"]["spec_kit_aee_authored"]["attempts"] == 1
    assert report["arms"]["spec_kit_aee"]["attempts"] == 1
    # The C-2 contrast is a named comparison: authored vs preexisting.
    assert "spec_kit_aee_authored_vs_spec_kit_aee" in report["comparisons"]
    assert "spec_kit_aee_authored_vs_baseline" in report["comparisons"]
    # The recorded three-arm comparisons are unchanged.
    for pair in ("spec_kit_vs_baseline", "spec_kit_aee_vs_baseline",
                 "spec_kit_aee_vs_spec_kit"):
        assert pair in report["comparisons"]


def test_reporting_three_arm_store_is_unchanged(tmp_path):
    store = Store(tmp_path)
    (tmp_path / "freeze.json").write_text(json.dumps(
        {"config": {"max_input_tokens": 1000, "max_output_tokens": 500},
         "schedule": []}))
    for arm in experiment.ARMS:
        _scored_attempt(store, f"task-1--{arm}--r1", arm)
    report = reporting.aggregate(store, synthetic=True)
    assert set(report["arms"]) == set(experiment.ARMS)
    assert set(report["comparisons"]) == {
        "spec_kit_vs_baseline", "spec_kit_aee_vs_baseline", "spec_kit_aee_vs_spec_kit"}


# ---------------- telemetry schema (provider identity / call logging) ----------------

def test_telemetry_enum_covers_every_arm_vocabulary():
    # The provider validates call identity against schema.ARM_ENUM
    # BEFORE any HTTP request and logs every call through the same
    # enum. Every arm any campaign may name — the Study L vocabulary
    # (experiment.ALL_ARMS) and the matched-repair vocabulary — must
    # be in the enum, or an attempt dies on identity validation
    # before its first call. Wave L-0 production halt, 2026-12-02:
    # ARM_ENUM omitted spec_kit_aee_authored, so L-11 arm D recorded
    # 'error' after 1.1 s with zero calls; this test is the census
    # that closes the missed-list family.
    from benchmark_runner.matched_repair import MATCHED_ARMS
    from benchmark_runner.schema import ARM_ENUM
    assert set(experiment.ALL_ARMS) <= set(ARM_ENUM)
    assert set(MATCHED_ARMS) <= set(ARM_ENUM)


def test_identity_and_call_validate_for_every_campaign_arm():
    # Each Study L arm's identity must pass the up-front identity
    # validation and a fully shaped call record must pass call
    # validation, in the local-inference shape the fleet campaign
    # actually logs (reasoning breakout present per the amended
    # accounting; cost settled on the local basis).
    from benchmark_runner.schema import validate_call, validate_identity
    for arm in experiment.ALL_ARMS:
        assert validate_identity({
            "experiment_id": "e", "run_id": "r", "arm": arm,
            "task_id": "L-11", "repeat": 1,
            "attempt_id": f"L-11--{arm}--r1", "phase": "constitution"}) is None
        assert validate_call({
            "experiment_id": "e", "run_id": "r", "arm": arm,
            "task_id": "L-11", "repeat": 1,
            "attempt_id": f"L-11--{arm}--r1", "phase": "constitution",
            "call_id": "c", "request_id": None, "provider": "local",
            "model": "m", "response_model": "m",
            "started_at": "2026-01-01T00:00:00+00:00",
            "ended_at": "2026-01-01T00:00:01+00:00",
            "duration_seconds": 1.0, "input_tokens": 10,
            "cached_input_tokens": 0, "output_tokens": 5,
            "reasoning_tokens": 0, "unknown_reason": None,
            "price_snapshot_id": "s", "cost_basis": "local_inference",
            "currency": "USD", "cost": None, "retry": 0, "error": None,
            "artifacts": {}}) is None
    import jsonschema
    with pytest.raises(jsonschema.ValidationError):
        validate_identity({
            "experiment_id": "e", "run_id": "r", "arm": "not-an-arm",
            "task_id": "L-11", "repeat": 1,
            "attempt_id": "L-11--not-an-arm--r1", "phase": "constitution"})
