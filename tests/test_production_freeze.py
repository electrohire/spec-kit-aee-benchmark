"""Pure production freeze builder: explicit inputs, fail closed, no I/O.

Nothing here runs a campaign, a model, a grader, or a generated script.
Scripts are inspected as text only.
"""
import copy
import hashlib

import pytest

from benchmark_runner.disk_caps import RUNTIME_DISK_CAPS
from benchmark_runner.production_freeze import (
    REQUIRED_GATES,
    STUDY_P_ARM_IDENTITIES,
    STUDY_P_GAP,
    ProductionFreezeError,
    build_campaign_script,
    build_cluster_manifests,
    build_production_freeze,
    deterministic_json,
    verify_production_freeze,
)
from benchmark_runner.store import canonical, sha

SHA_A, SHA_B, SHA_C = "a" * 40, "b" * 40, "c" * 40
DIGEST = "d" * 64


def _hash(text):
    return hashlib.sha256(text.encode()).hexdigest()


def fleet(cluster_id="L-09", position=4):
    text = f"Implement the registered fleet task for {cluster_id}."
    return {
        "cluster_id": cluster_id, "position": position, "task_kind": "fleet_repo",
        "repo": "example/fleet-repo", "base_commit": SHA_A, "task_text": text,
        "task_text_sha256": _hash(text), "copy_root": "/var/lib/runner/test-copies",
        "environment": {"id": "fleet-py312", "description": "Python 3.12, locked deps",
                        "definition_sha256": DIGEST},
        "oracle": {"kind": "test_suite", "command": "python -m pytest tests -q",
                   "timeout_seconds": 1800},
    }


def swe(cluster_id="L-24", position=3):
    text = "A real hydrated issue: the parser drops a trailing record."
    return {
        "cluster_id": cluster_id, "position": position, "task_kind": "swe_bench",
        "repo": "example/upstream", "base_commit": SHA_B, "task_text": text,
        "task_text_sha256": _hash(text), "instance_id": "example__upstream-123",
        "image": f"registry.example/swe/example__upstream-123@sha256:{DIGEST}",
        "hydration": {"source": "princeton-nlp/SWE-bench_Verified",
                      "source_revision": SHA_C, "problem_statement_sha256": _hash(text),
                      "hidden_fields_stripped": True, "gold_patch_excluded": True,
                      "test_patch_excluded": True},
        "environment": {"id": "swe-image", "description": "digest-pinned eval image",
                        "definition_sha256": DIGEST},
        "oracle": {"kind": "swe_bench_verified", "harness_commit": SHA_A,
                   "tasks_commit": SHA_B, "timeout_seconds": 7200},
    }


def spec(wave="L-A", *, gates_verified=True):
    if wave == "P":
        clusters = [fleet("P-01", 1)]
        orders = {"P-01": ["P2", "P1"]}
        attempts = 2
    else:
        clusters = [fleet(), swe()]  # deliberately out of position order
        orders = {"L-24": ["C", "A", "B", "D"],
                  "L-09": ["spec_kit_aee_authored", "baseline",
                           "spec_kit_aee", "spec_kit"]}
        attempts = 8
    scored = attempts * 250_000
    return {
        "wave_id": wave, "seed": 12345, "clusters": clusters, "arm_orders": orders,
        "harness": {"commit": SHA_C, "files": {"src/benchmark_runner/runner.py": DIGEST}},
        "serving": {"alias": "local-model", "endpoint": "http://127.0.0.1:8080/v1",
                    "recipe": {"context_size": 65536, "parallel": 1}},
        "runner_config": {
            "provider_backend": "local", "model": "local-model",
            "local_base_url": "http://127.0.0.1:8080/v1", "context": 65536,
            "max_input_tokens": 57344, "max_output_tokens": 8192,
            "chat_template_kwargs": {"preserve_thinking": True}, "runtime_disk_caps": dict(RUNTIME_DISK_CAPS), "timeout_seconds": 7200, "max_calls": 120, "max_recovery_rounds": 2, "global_cap_usd": 100,
            "attempt_cap_usd": 25, "price_snapshot_id": "local-inference",
            "price_source": "local", "budget_authorization": "test ruling",
            "prices": {"input": 0.0, "cached_input": 0.0, "output": 0.0},
            "transport": {"min_request_gap_seconds": 1.0, "max_http_attempts": 6,
                          "base_backoff_seconds": 2.0, "max_backoff_seconds": 120.0,
                          "max_total_backoff_seconds": 300.0},
            # Test ruling only, in production_ledger's exact shape and
            # keyed by the freeze wave_id; not a program allocation.
            "production_ledger_allocation": {
                "ruling_id": "test-fixture-ruling (not a program ruling)",
                "program_cap": 41_000_000,
                "tranche_caps": {"tranche1": 19_000_000, "tranche2": 22_000_000},
                "wave_caps": {wave: scored},
                "wave_tranche": {wave: "tranche2"},
                "extras_allocation": "program_only",
                "seed": {"tokens": 0, "allocation": "tranche1", "basis": "fixture"},
                "overhead": {"tokens": 0, "allocation": "program_only", "basis": "fixture"},
                "probe": {"tokens": 0, "allocation": "tranche1", "basis": "fixture"},
            },
            "production_ledger_root": "/var/lib/runner/production-ledger",
            "production_fleet_sandbox_image":
                f"registry.example/fleet/python312@sha256:{DIGEST}",
        },
        "caps": {"per_attempt_tokens": 250_000, "wave_planning_tokens": scored - 100_000,
                 "tranche_tokens": 22_000_000, "program_tokens": 41_000_000},
        "allocation": {
            "ruling_record": "owner allocation ruling (test)", "tranche_id": "tranche2",
            "tranche_prior_charged_tokens": 0, "program_prior_charged_tokens": 1_000_000,
            "scored_allocation_tokens": scored, "extras_allocation_tokens": 300_000,
            "overhead_allocation_tokens": 100_000,
            "extras_allocation": "program_only",
            "overhead_allocation": "program_only",
            "overhead_measurement": "recorded",
        },
        "gates": {name: {"verified": gates_verified,
                         "evidence_sha256": DIGEST if gates_verified else None}
                  for name in REQUIRED_GATES},
    }


def test_mixed_l_freeze_order_identity_and_eligibility():
    freeze = build_production_freeze(spec())
    assert freeze["production_eligible"] is True and freeze["production_gaps"] == []
    assert [t["cluster_id"] for t in freeze["tasks"]["tasks"]] == ["L-24", "L-09"]
    # SWE task_id is the upstream instance (grading sends it as instance_id).
    assert freeze["tasks"]["tasks"][0]["instance_id"] == "example__upstream-123"
    assert [e["arm"] for e in freeze["schedule"][:4]] == [
        "spec_kit_aee", "baseline", "spec_kit", "spec_kit_aee_authored"]
    assert freeze["schedule"][0]["verifier_provenance"] == "preexisting"
    assert freeze["schedule"][3]["verifier_provenance"] == "authored_for_task"
    assert freeze["all_ceiling_worst_case_tokens"] == 2_000_000
    assert freeze["config"]["token_cap"] == 250_000
    assert verify_production_freeze(freeze) is freeze


@pytest.mark.parametrize("wave", ["L-A", "L-B"])
def test_both_l_waves_use_same_builder(wave):
    assert build_production_freeze(spec(wave))["wave_id"] == wave


def test_deterministic_regardless_of_input_order():
    one, two = spec(), spec()
    two["clusters"] = list(reversed(two["clusters"]))
    two["arm_orders"] = dict(reversed(list(two["arm_orders"].items())))
    a, b = build_production_freeze(one), build_production_freeze(two)
    assert a == b and deterministic_json(a) == deterministic_json(b)
    assert deterministic_json(a).endswith("\n")


def test_inputs_are_not_mutated():
    original = spec()
    snapshot = copy.deepcopy(original)
    build_production_freeze(original)
    assert original == snapshot


def test_tampered_freeze_fails_verification():
    freeze = build_production_freeze(spec())
    freeze["caps"]["per_attempt_tokens"] += 1
    with pytest.raises(ProductionFreezeError, match="modified"):
        verify_production_freeze(freeze)


def test_unverified_gates_are_named_gaps_not_runnable():
    freeze = build_production_freeze(spec(gates_verified=False))
    assert freeze["production_eligible"] is False
    assert freeze["production_gaps"] == [f"gate_not_verified:{n}" for n in REQUIRED_GATES]
    assert freeze["config"]["grader_smoke_verified"] is False


def test_study_p_identities_distinct_and_always_ineligible():
    freeze = build_production_freeze(spec("P"))  # all gates "verified"
    assert freeze["production_eligible"] is False
    assert freeze["production_gaps"] == [STUDY_P_GAP,
                                         "production_preservation_roots_missing"]
    assert [e["arm"] for e in freeze["schedule"]] == ["P2", "P1"]
    assert freeze["arm_identities"] == STUDY_P_ARM_IDENTITIES
    assert STUDY_P_ARM_IDENTITIES["P1"]["label"] == "executable-only"
    assert "no constitution, spec, plan" in STUDY_P_ARM_IDENTITIES["P1"]["definition"]
    assert "full prose ceremony" in STUDY_P_ARM_IDENTITIES["P2"]["label"]
    assert "B-10.1" in STUDY_P_ARM_IDENTITIES["P2"]["definition"]
    assert all(v["mapped_to_study_l_arm"] is None
               for v in STUDY_P_ARM_IDENTITIES.values())
    assert not ({e["arm"] for e in freeze["schedule"]}
                & {"baseline", "spec_kit", "spec_kit_aee", "spec_kit_aee_authored"})


@pytest.mark.parametrize("order", [["baseline", "P2"], ["A", "P2"], ["P1", "P3"],
                                   ["P1"], ["P1", "P1"]])
def test_study_p_rejects_l_arms_letters_and_bad_orders(order):
    bad = spec("P")
    bad["arm_orders"]["P-01"] = order
    with pytest.raises(ProductionFreezeError):
        build_production_freeze(bad)


@pytest.mark.parametrize("mutate", [
    lambda s: s.pop("allocation"),
    lambda s: s["allocation"].pop("ruling_record"),
    lambda s: s["allocation"].update(scored_allocation_tokens=1_999_999),
    lambda s: s["allocation"].update(tranche_prior_charged_tokens=20_000_001),
    lambda s: s["allocation"].update(program_prior_charged_tokens=40_000_000),
    lambda s: s["caps"].update(wave_planning_tokens=99_000_000),
    lambda s: s["caps"].update(per_attempt_tokens=True),
    lambda s: s.pop("caps"),
])
def test_allocation_and_caps_fail_closed(mutate):
    bad = spec()
    mutate(bad)
    with pytest.raises(ProductionFreezeError):
        build_production_freeze(bad)


def _swe_in(s):
    return next(c for c in s["clusters"] if c["task_kind"] == "swe_bench")


@pytest.mark.parametrize("mutate", [
    lambda s: _swe_in(s).pop("hydration"),
    lambda s: _swe_in(s).pop("image"),
    lambda s: _swe_in(s).update(image="registry.example/swe:latest"),
    lambda s: _swe_in(s).update(image=f"registry.example/swe:latest@sha256:{DIGEST}"),
    lambda s: _swe_in(s).update(image="registry.example/swe@sha256:abc"),
    lambda s: _swe_in(s)["hydration"].update(hidden_fields_stripped=False),
    lambda s: _swe_in(s)["hydration"].update(source_revision="c104f84"),
    lambda s: _swe_in(s).update(instance_id="L-24"),
    lambda s: _swe_in(s).update(test_patch="hidden"),
    lambda s: _swe_in(s).update(FAIL_TO_PASS=["t"]),
    lambda s: _swe_in(s)["oracle"].update(harness_commit="02e7a74"),
])
def test_swe_hydration_digest_and_hidden_material_fail_closed(mutate):
    bad = spec()
    mutate(bad)
    with pytest.raises(ProductionFreezeError):
        build_production_freeze(bad)


def test_unhydrated_placeholder_rejected_even_with_matching_hash():
    bad = spec()
    cluster = _swe_in(bad)
    cluster["task_text"] = "Benchmark-grade instance x (hidden acceptance tests)"
    cluster["task_text_sha256"] = _hash(cluster["task_text"])
    cluster["hydration"]["problem_statement_sha256"] = cluster["task_text_sha256"]
    with pytest.raises(ProductionFreezeError, match="placeholder"):
        build_production_freeze(bad)


@pytest.mark.parametrize("mutate", [
    lambda s: s["clusters"][0].update(base_commit="f9cf12c2"),
    lambda s: s["clusters"][0].update(base_commit="A" * 40),
    lambda s: s["harness"].update(commit="74579f21"),
    lambda s: s["clusters"][0].update(task_text_sha256=DIGEST),
    lambda s: s["clusters"][0].pop("environment"),
    lambda s: s["clusters"][0].pop("oracle"),
    lambda s: s["clusters"][0].update(position=9),  # position gap
    lambda s: s["arm_orders"].update({"L-24": ["A", "B", "C", "E"]}),
    lambda s: s["arm_orders"].update({"L-24": ["A", "B", "C"]}),
    lambda s: s["arm_orders"].pop("L-09"),
    lambda s: s.update(wave_id="L-0"),
    lambda s: s["runner_config"].update(provider_backend="paid"),
    lambda s: s["runner_config"].update(context=65000),
    lambda s: s["runner_config"].update(model="other"),
    lambda s: s["gates"]["isolation"].update(evidence_sha256=None),
    lambda s: s["gates"].pop("capture_denominator"),
    lambda s: s["harness"]["files"].update({"../escape.py": DIGEST}),
    lambda s: s["serving"].update(api_key="nope"),
])
def test_general_fail_closed(mutate):
    bad = spec()
    mutate(bad)
    with pytest.raises(ProductionFreezeError):
        build_production_freeze(bad)


def test_cluster_manifests_hash_and_contents():
    freeze = build_production_freeze(spec())
    manifests = build_cluster_manifests(freeze)
    assert list(manifests) == ["manifest-L-09.json", "manifest-L-24.json"]
    for manifest in manifests.values():
        body = {k: v for k, v in manifest.items() if k != "manifest_sha256"}
        assert manifest["manifest_sha256"] == sha(canonical(body))
        assert manifest["freeze_id"] == freeze["freeze_id"]
        assert len(manifest["attempt_ids"]) == 4
    assert manifests["manifest-L-24.json"]["task"]["hydration"]["source_revision"] == SHA_C


def _script(freeze):
    return build_campaign_script(
        freeze, freeze_path="/var/lib/runner/freeze.json",
        store_path="/var/lib/runner/wave-store", harness_root="/var/lib/runner/harness",
        serve_record_path="/var/lib/runner/serve-record.json")


def test_eligible_script_text_refuses_store_and_reports_progress():
    freeze = build_production_freeze(spec())
    script = _script(freeze)
    assert "refusing existing store" in script
    assert '[ -e "$STORE_PATH" ] || [ -L "$STORE_PATH" ]' in script
    assert "date -u +%Y-%m-%dT%H:%M:%SZ" in script
    assert "clusters=2 attempts=8" in script and "step %s/3" in script
    assert freeze["freeze_id"] in script and "exact freeze_id" in script
    # The generated route is the fingerprinting long-job driver,
    # never the bare runner.
    assert "tools/production_campaign.py" in script
    assert "--serve-record" in script and "aee-bench" not in script
    assert "CANCEL" not in script


def test_ineligible_and_p_scripts_have_no_runner_invocation():
    for freeze in (build_production_freeze(spec(gates_verified=False)),
                   build_production_freeze(spec("P"))):
        script = _script(freeze)
        assert "production_campaign.py" not in script
        assert "production ineligible" in script and "exit 2" in script
        assert "refusing existing store" in script
    assert "study_p_harness_identity_unimplemented" in _script(build_production_freeze(spec("P")))


@pytest.mark.parametrize("kwargs", [
    {"freeze_path": "relative.json"},
    {"store_path": "/tmp/x\nrm -rf /"},
    {"harness_root": ""},
    {"runner_executable": "python3; rm -rf /"},
])
def test_script_paths_and_executable_validated(kwargs):
    args = {"freeze_path": "/a/f.json", "store_path": "/a/store", "harness_root": "/a/h"}
    args.update(kwargs)
    with pytest.raises(ProductionFreezeError):
        build_campaign_script(build_production_freeze(spec()), **args)


def test_missing_ledger_config_is_a_named_gap_and_malformed_refuses():
    missing = spec()
    del missing["runner_config"]["production_ledger_allocation"]
    del missing["runner_config"]["production_ledger_root"]
    freeze = build_production_freeze(missing)
    assert freeze["config"]["production"] is True
    assert freeze["production_eligible"] is False
    assert freeze["production_gaps"] == [
        "production_ledger_allocation_missing", "production_ledger_root_missing"]
    bad = spec()
    bad["runner_config"]["production_ledger_allocation"]["wave_caps"] = {"wave_la": 1}
    bad["runner_config"]["production_ledger_allocation"]["wave_tranche"] = {"wave_la": "tranche2"}
    with pytest.raises(ProductionFreezeError, match="wave 'L-A'"):
        build_production_freeze(bad)


def test_fleet_image_is_a_named_gap_and_serve_record_required():
    missing = spec()
    del missing["runner_config"]["production_fleet_sandbox_image"]
    freeze = build_production_freeze(missing)
    assert freeze["production_eligible"] is False
    assert freeze["production_gaps"] == ["production_fleet_sandbox_image_missing"]
    bad = spec()
    bad["runner_config"]["production_fleet_sandbox_image"] = "python:3.12"
    with pytest.raises(ProductionFreezeError, match="digest-pinned"):
        build_production_freeze(bad)
    per_cluster = spec()
    del per_cluster["runner_config"]["production_fleet_sandbox_image"]
    per_cluster["clusters"][0]["sandbox_image"] = \
        f"registry.example/fleet/own@sha256:{DIGEST}"
    freeze = build_production_freeze(per_cluster)
    assert freeze["production_eligible"] is True
    fleet_task = next(t for t in freeze["tasks"]["tasks"]
                      if t["task_kind"] == "fleet_repo")
    assert fleet_task["sandbox_image"].endswith(f"own@sha256:{DIGEST}")
    with pytest.raises(ProductionFreezeError, match="serve_record_path"):
        build_campaign_script(
            build_production_freeze(spec()), freeze_path="/a/f.json",
            store_path="/a/store", harness_root="/a/h")


def test_pre_gpu_candidate_is_never_eligible():
    from benchmark_runner.production_freeze import (
        GPU_GATES, build_pre_gpu_freeze_candidate)
    from benchmark_runner.production_ledger import decision_26_allocation
    candidate_spec = spec()
    candidate_spec["runner_config"]["production_ledger_allocation"] = \
        decision_26_allocation()
    from benchmark_runner.production_freeze import decision_47_smoke_plan
    candidate_spec["allocation"].update(
        program_prior_charged_tokens=4_610_173,
        overhead_allocation_tokens=0, overhead_measurement="UNMEASURED",
        smokes=decision_47_smoke_plan(candidate_spec["clusters"]))
    for name in GPU_GATES:
        candidate_spec["gates"][name] = {"verified": False,
                                         "evidence_sha256": None}
    candidate_spec["decisions"] = ["Decision 26 ledger", "Decision 30 images"]
    candidate = build_pre_gpu_freeze_candidate(candidate_spec)
    assert candidate["production_eligible"] is False
    assert candidate["freeze"]["production_eligible"] is False
    assert candidate["production_gaps"] == [
        "gate_not_verified:real_smoke",
        "gate_not_verified:fingerprint_parallel_1"]
    assert candidate["ledger_opening_recorded_tokens"] == 4_610_173
    assert candidate["overhead_measurement"] == "UNMEASURED"
    assert candidate["candidate_sha256"] == sha(canonical(
        {k: v for k, v in candidate.items() if k != "candidate_sha256"}))
    script = build_campaign_script(
        candidate["freeze"], freeze_path="/a/f.json", store_path="/a/store",
        harness_root="/a/h")
    assert "production ineligible" in script and "exit 2" in script
    # Claimed GPU proof, a different ledger, or missing inputs refuse.
    claimed = copy.deepcopy(candidate_spec)
    claimed["gates"]["real_smoke"] = {"verified": True,
                                      "evidence_sha256": DIGEST}
    with pytest.raises(ProductionFreezeError, match="cannot carry"):
        build_pre_gpu_freeze_candidate(claimed)
    wrong_ledger = copy.deepcopy(candidate_spec)
    wrong_ledger["runner_config"]["production_ledger_allocation"][
        "probe"]["tokens"] = 0
    with pytest.raises(ProductionFreezeError, match="Decision 26"):
        build_pre_gpu_freeze_candidate(wrong_ledger)
    missing = copy.deepcopy(candidate_spec)
    del missing["runner_config"]["production_ledger_root"]
    with pytest.raises(ProductionFreezeError, match="non-gate inputs"):
        build_pre_gpu_freeze_candidate(missing)


def test_preservation_roots_are_registered_not_chosen():
    from benchmark_runner.production_staging import registered_roots
    for wave in ("L-A", "L-B"):
        roots = build_production_freeze(spec(wave))["config"][
            "production_preservation_roots"]
        registered = registered_roots(wave)
        assert roots == {k: registered[k] for k in
                         ("raw_root", "blinded_root", "arm_key_root")}
        assert len(set(roots.values())) == 3
    bad = spec()
    bad["runner_config"]["production_preservation_roots"] = {
        "raw_root": "/tmp/raw", "blinded_root": "/tmp/blinded",
        "arm_key_root": "/tmp/key"}
    with pytest.raises(ProductionFreezeError, match="registered"):
        build_production_freeze(bad)


def test_decision_47_program_only_scope_and_dual_smokes():
    from benchmark_runner.production_freeze import decision_47_smoke_plan
    cumulative = spec("L-B")
    cumulative["allocation"].update(
        tranche_prior_charged_tokens=20_000_000,  # +2M scored = tranche exact
        overhead_allocation_tokens=0, overhead_measurement="UNMEASURED",
        smokes=decision_47_smoke_plan(cumulative["clusters"]))
    # Fixture ledger overhead is recorded; make it Decision 26-shaped.
    cumulative["runner_config"]["production_ledger_allocation"]["overhead"][
        "measurement"] = "UNMEASURED"
    freeze = build_production_freeze(cumulative)  # 300k smoke is program-only
    smokes = freeze["allocation"]["smokes"]
    assert [x["task_kind"] for x in smokes] == ["fleet_repo", "swe_bench"]
    assert all(x["token_cap"] == 150_000 and x["arm"] == "spec_kit_aee"
               for x in smokes)
    assert all(x["target"]["basis"] == "scored_reuse"
               and "disclosed" in x["target"]["disclosure"] for x in smokes)
    for mutate in (
            lambda a: a.update(extras_allocation="tranche2"),
            lambda a: a.update(overhead_allocation_tokens=1),
            lambda a: a.update(extras_allocation_tokens=299_999),
            lambda a: a["smokes"][0]["target"].update(cluster_id="L-24"),
            lambda a: a.update(program_prior_charged_tokens=40_000_000)):
        bad = copy.deepcopy(cumulative); mutate(bad["allocation"])
        with pytest.raises(ProductionFreezeError):
            build_production_freeze(bad)
    throwaway = decision_47_smoke_plan(cumulative["clusters"], throwaways={
        "fleet_repo": {"target_id": "smoke-fleet", "task_text_sha256": DIGEST,
                       "image": f"registry.example/smoke@sha256:{DIGEST}",
                       "shape_identical": True}})
    assert throwaway[0]["target"]["basis"] == "throwaway"


def test_decision_49_runner_config_and_recovery_required():
    from benchmark_runner.production_freeze import decision_49_runner_config
    for wave, scored in (("L-A", "10,000,000"), ("L-B", "12,000,000")):
        cfg = decision_49_runner_config(wave)
        assert (cfg["timeout_seconds"], cfg["max_calls"],
                cfg["max_recovery_rounds"], cfg["global_cap_usd"],
                cfg["attempt_cap_usd"]) == (7200, 120, 2, 100, 25)
        assert cfg["transport"] == {
            "min_request_gap_seconds": 1.0, "max_http_attempts": 6,
            "base_backoff_seconds": 2.0, "max_backoff_seconds": 120.0,
            "max_total_backoff_seconds": 300.0}
        assert scored in cfg["budget_authorization"]
        assert "grants no window and passes no G3" in cfg["budget_authorization"]
    bad = spec(); del bad["runner_config"]["max_recovery_rounds"]
    with pytest.raises(ProductionFreezeError, match="max_recovery_rounds"):
        build_production_freeze(bad)


def test_decision_39_stub_pin_is_the_manifest_and_file_hash():
    import json
    from pathlib import Path

    from benchmark_runner.production_freeze import _L10_STUB_PATH, _L10_STUB_SHA256
    root = Path(__file__).resolve().parents[1]
    manifest = json.loads(
        (root / "tools/fleet_images/manifest-lb.json").read_text())
    stub = next(c["image_stub"] for c in manifest["clusters"]
                if c["cluster"] == "L-10")
    assert _L10_STUB_PATH == f"tools/fleet_images/{stub['file']}"
    assert _L10_STUB_SHA256 == stub["sha256"] == hashlib.sha256(
        (root / _L10_STUB_PATH).read_bytes()).hexdigest()


def _stub_spec():
    from benchmark_runner.production_freeze import _L10_STUB_PATH, _L10_STUB_SHA256
    good = spec()
    good["harness"]["files"][_L10_STUB_PATH] = _L10_STUB_SHA256
    return good


def test_decision_39_stub_hash_passes_build_verify_and_json():
    from benchmark_runner.production_freeze import _L10_STUB_PATH, _L10_STUB_SHA256
    freeze = build_production_freeze(_stub_spec())
    assert freeze["files"][_L10_STUB_PATH] == _L10_STUB_SHA256
    # The assembly route re-checks the map as freeze.files, and a
    # candidate carries it one level down; both must pass too.
    assert verify_production_freeze(freeze) is freeze
    assert _L10_STUB_SHA256 in deterministic_json(freeze)
    assert _L10_STUB_SHA256 in deterministic_json(
        {"kind": "pre_gpu_freeze_candidate", "freeze": freeze})
    assert build_cluster_manifests(freeze)
    # An unkinded value gets no allowance, even at a files map.
    with pytest.raises(ProductionFreezeError, match="credential-like"):
        deterministic_json({"files": {_L10_STUB_PATH: _L10_STUB_SHA256}})


@pytest.mark.parametrize("mutate", [
    # Exact path, anything but the pinned hash: wrong digest,
    # non-hash, and a credential-shaped value all refuse.  The
    # guard has always scanned keys, not arbitrary string values
    # (token_cap and friends are legitimate), so the exempt slot
    # is held to the one pinned digest instead.
    lambda s, p, h: s["harness"]["files"].update({p: DIGEST}),
    lambda s, p, h: s["harness"]["files"].update({p: "nope"}),
    lambda s, p, h: s["harness"]["files"].update({p: "Bearer example-value"}),
    lambda s, p, h: s["harness"]["files"].update({p: h.upper()}),
    lambda s, p, h: s["harness"]["files"].update({p: {"sha256": h}}),
    # Neighboring and look-alike credential-like file keys.
    lambda s, p, h: s["harness"]["files"].update(
        {"tools/fleet_images/other-credentials.py": DIGEST}),
    lambda s, p, h: s["harness"]["files"].update({p + ".bak": h}),
    lambda s, p, h: s["harness"]["files"].update(
        {p.replace("credentials", "CREDENTIALS"): h}),
    lambda s, p, h: s["harness"]["files"].update(
        {"tools/fleet_images/api_key.py": DIGEST}),
    # Credential-like fields anywhere, nested included.
    lambda s, p, h: s["serving"].update(api_key="nope"),
    lambda s, p, h: s["runner_config"].update(password="nope"),
    lambda s, p, h: s["runner_config"]["transport"].update(secret="nope"),
    lambda s, p, h: s["gates"]["isolation"].update(private_key="nope"),
    lambda s, p, h: s["clusters"][0]["environment"].update(credentials="nope"),
    # The exact stub path and pin anywhere but the file-hash map,
    # including a dotted key spoofing the map's display path.
    lambda s, p, h: s["serving"].update({p: h}),
    lambda s, p, h: s["harness"].update({p: h}),
    lambda s, p, h: s.update({"harness.files": {p: h}}),
    lambda s, p, h: s["clusters"][0].update({p: h}),
])
def test_credential_guard_still_refuses_everything_but_the_stub_pin(mutate):
    from benchmark_runner.production_freeze import _L10_STUB_PATH, _L10_STUB_SHA256
    bad = _stub_spec()  # the legitimate pin never masks a refusal
    mutate(bad, _L10_STUB_PATH, _L10_STUB_SHA256)
    with pytest.raises(ProductionFreezeError, match="credential-like"):
        build_production_freeze(bad)


def test_tampered_stub_pin_in_a_freeze_refuses_verification():
    from benchmark_runner.production_freeze import _L10_STUB_PATH, _L10_STUB_SHA256
    for mutate in (
            lambda f: f["files"].update({_L10_STUB_PATH: DIGEST}),
            lambda f: f["config"].update({_L10_STUB_PATH: _L10_STUB_SHA256}),
            lambda f: f["files"].update({"tools/secret.py": DIGEST})):
        freeze = build_production_freeze(_stub_spec())
        mutate(freeze)
        # Even with a recomputed freeze_id, the guard refuses first.
        freeze["freeze_id"] = sha(canonical(
            {k: v for k, v in freeze.items() if k != "freeze_id"}))
        with pytest.raises(ProductionFreezeError, match="credential-like"):
            verify_production_freeze(freeze)
