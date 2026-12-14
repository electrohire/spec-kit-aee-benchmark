"""Production ledger: hard stops, censored charges, bundles, capture.

Fixture configs below are test rulings, plainly labeled as such. They
are not the program's allocation: seed, overhead, probe, and extras
allocation were unruled on the 2026-12-12 record, and the module
under test refuses to run without a config that names them.
"""
import json

import pytest

from benchmark_runner.production_ledger import (
    HardStop, LedgerError, ProductionLedger, build_blinded_bundle,
    capture_audit, delete_bundle, independent_denominator, normalize_diff,
    decision_23_allocation, decision_26_allocation, preserve_attempt,
    reconcile_scheduled_capture, validate_allocation_config,
    verify_preserved)
from benchmark_runner.store import Store
from benchmark_runner.tripwires import behavior_for, classify_halt


def config(**overrides):
    cfg = {
        "ruling_id": "test-fixture-ruling (not a program ruling)",
        "program_cap": 41_000_000,
        "tranche_caps": {"tranche1": 19_000_000, "tranche2": 22_000_000},
        # L-A 40 and L-B 48 attempts at the 250,000 ceiling are the
        # whole of Tranche 2; L-0's recorded line sits in Tranche 1.
        "wave_caps": {"wave_l0": 1_870_000, "wave_la": 10_000_000,
                      "wave_lb": 12_000_000},
        "wave_tranche": {"wave_l0": "tranche1", "wave_la": "tranche2",
                         "wave_lb": "tranche2"},
        "extras_allocation": "tranche1",
        "seed": {"tokens": 2_850_000, "allocation": "tranche1",
                 "basis": "fixture: seed-in reading"},
        "overhead": {"tokens": 0, "allocation": "tranche1",
                     "basis": "fixture only; real U is unrecorded"},
        "probe": {"tokens": 0, "allocation": "tranche1",
                  "basis": "fixture only; real actual unrecorded"},
    }
    cfg.update(overrides)
    return cfg


# -- fail-closed allocation -------------------------------------------------

@pytest.mark.parametrize("line", ["seed", "overhead", "probe",
                                  "extras_allocation", "ruling_id",
                                  "wave_caps", "wave_tranche"])
def test_missing_ruled_line_fails_closed(line):
    cfg = config()
    del cfg[line]
    with pytest.raises(LedgerError, match="missing ruled lines"):
        ProductionLedger(cfg)


def test_unrecorded_overhead_is_not_a_number():
    for bad in (None, "unknown", 1.5, -1, True):
        cfg = config()
        cfg["overhead"] = {"tokens": bad, "allocation": "tranche1",
                           "basis": "unrecorded"}
        with pytest.raises(LedgerError):
            ProductionLedger(cfg)


def test_registered_caps_are_exact():
    with pytest.raises(LedgerError, match="41"):
        ProductionLedger(config(program_cap=41_000_001))
    with pytest.raises(LedgerError, match="tranche_caps"):
        ProductionLedger(config(
            tranche_caps={"tranche1": 19_000_000, "tranche2": 22_000_001}))


def test_overhead_and_probe_cannot_leave_the_cap():
    for line in ("overhead", "probe"):
        cfg = config()
        cfg[line] = {"tokens": 1, "allocation": "outside_program",
                     "basis": "fixture"}
        with pytest.raises(LedgerError):
            ProductionLedger(cfg)
    with pytest.raises(LedgerError, match="extras_allocation"):
        ProductionLedger(config(extras_allocation="outside_program"))


def test_seed_readings_differ_exactly_by_the_seed():
    seed_in = ProductionLedger(config())
    cfg = config()
    cfg["seed"] = {**cfg["seed"], "allocation": "outside_program"}
    seed_out = ProductionLedger(cfg)
    assert seed_in.committed("program") - seed_out.committed("program") == 2_850_000
    assert seed_in.committed("tranche1") == 2_850_000
    assert seed_out.committed("tranche1") == 0
    cfg["seed"] = {**cfg["seed"], "allocation": "program_only"}
    program_only = ProductionLedger(cfg)
    assert program_only.committed("program") == 2_850_000
    assert program_only.committed("tranche1") == 0


def test_config_refuses_unknown_keys_and_wave_gaps():
    with pytest.raises(LedgerError, match="unknown keys"):
        validate_allocation_config(config(smoke_fund=1))
    with pytest.raises(LedgerError, match="wave_tranche"):
        ProductionLedger(config(wave_tranche={"wave_la": "tranche2"}))
    cfg = config()
    cfg["wave_caps"] = {**cfg["wave_caps"], "wave_la": 22_000_001}
    with pytest.raises(LedgerError, match="exceeds its tranche"):
        ProductionLedger(cfg)
    cfg = config()
    cfg["overhead"] = {"tokens": 0, "allocation": "tranche1"}
    with pytest.raises(LedgerError, match="basis"):
        ProductionLedger(cfg)


# -- censored charges, reservations, hard stops ------------------------------

def test_censored_l0_charges_ceiling_not_measured():
    ledger = ProductionLedger(config())
    # L-0 as recorded: 5 filed, all censored, 963,828 measured inside
    # the 1,250,000 ceiling charges -- the undercount budget_guard made.
    # The per-attempt split below is a fixture summing to that total.
    measured = [187_952, 193_969, 193_969, 193_969, 193_969]
    assert sum(measured) == 963_828
    for i, actual in enumerate(measured):
        ledger.record_charge(f"l0-{i}", "attempt", wave="wave_l0",
                             censored=True, ceiling_tokens=250_000,
                             actual_tokens=actual)
    assert ledger.committed("wave:wave_l0") == 1_250_000
    assert ledger.entries()[-1]["measured_tokens"] == 193_969


def test_tranche2_zero_headroom_exact_fit_then_next_token_refused():
    ledger = ProductionLedger(config())
    assert ledger.ensure_plan_fits("wave_la", 40, 250_000)["planned_tokens"] \
        == 10_000_000
    for i in range(40):
        ledger.reserve_attempt(f"la-{i}", "wave_la", 250_000)
    for i in range(48):
        ledger.reserve_attempt(f"lb-{i}", "wave_lb", 250_000)
    totals = ledger.totals()
    assert totals["tranche2"] == {"committed": 22_000_000, "cap": 22_000_000,
                                  "headroom": 0, "cap_reached": True}
    with pytest.raises(HardStop) as stop:
        ledger.reserve_attempt("one-more", "wave_lb", 1)
    assert stop.value.recorded is False
    assert "one-more" not in {e["id"] for e in ledger.entries()}


def test_extra_charged_to_tranche2_breaks_the_plan_loudly():
    ledger = ProductionLedger(config(extras_allocation="tranche2"))
    ledger.reserve_extra("smoke-1", "smoke", 150_000)
    for i in range(40):
        ledger.reserve_attempt(f"la-{i}", "wave_la", 250_000)
    # 48 x 250,000 no longer fits; the plan raises, never shrinks.
    with pytest.raises(HardStop) as stop:
        ledger.ensure_plan_fits("wave_lb", 48, 250_000)
    assert stop.value.scope == "tranche2"
    assert stop.value.committed + stop.value.requested - stop.value.cap == 150_000


def test_extras_to_tranche1_leave_tranche2_whole_but_draw_program():
    ledger = ProductionLedger(config())
    ledger.reserve_extra("smoke-fleet", "smoke", 150_000)
    ledger.reserve_extra("smoke-swe", "smoke", 150_000)
    assert ledger.committed("tranche2") == 0
    assert ledger.committed("tranche1") == 2_850_000 + 300_000
    assert ledger.committed("program") == 3_150_000
    ledger.ensure_plan_fits("wave_la", 40, 250_000)


def test_program_cap_binds_even_when_tranches_fit():
    cfg = config(extras_allocation="program_only")
    cfg["overhead"] = {"tokens": 1_000_000, "allocation": "program_only",
                       "basis": "fixture"}
    ledger = ProductionLedger(cfg)
    for i in range(40):
        ledger.reserve_attempt(f"la-{i}", "wave_la", 250_000)
    for i in range(48):
        ledger.reserve_attempt(f"lb-{i}", "wave_lb", 250_000)
    # 2.85M seed + 1M overhead + 22M = 25.85M; a 15.15M extra is over
    # the 41M program cap though no tranche is touched.
    with pytest.raises(HardStop) as stop:
        ledger.reserve_extra("huge", "other_extra", 15_150_001)
    assert stop.value.scope == "program"
    ledger.reserve_extra("exact", "other_extra", 15_150_000)
    assert ledger.totals()["program"]["headroom"] == 0


def test_wave_cap_binds_inside_the_tranche():
    ledger = ProductionLedger(config())
    with pytest.raises(HardStop) as stop:
        ledger.reserve_attempt("too-big", "wave_l0", 1_870_001)
    assert stop.value.scope == "wave:wave_l0"


def test_settlement_rules():
    ledger = ProductionLedger(config())
    ledger.reserve_attempt("a", "wave_la", 250_000)
    with pytest.raises(LedgerError, match="unknown"):
        ledger.settle("a")                      # unknown keeps reservation
    with pytest.raises(LedgerError, match="bound violation"):
        ledger.settle("a", actual_tokens=250_001)
    settled = ledger.settle("a", censored=True, actual_tokens=190_000)
    assert settled["tokens"] == 250_000 and settled["measured_tokens"] == 190_000
    ledger.reserve_attempt("b", "wave_la", 250_000)
    assert ledger.settle("b", actual_tokens=90_000)["tokens"] == 90_000
    assert ledger.committed("wave:wave_la") == 340_000
    with pytest.raises(LedgerError, match="no active reservation"):
        ledger.settle("b", actual_tokens=1)


def test_duplicates_and_unknowns_refused():
    ledger = ProductionLedger(config())
    ledger.reserve_attempt("a", "wave_la", 250_000)
    with pytest.raises(LedgerError, match="already"):
        ledger.reserve_attempt("a", "wave_la", 250_000)
    with pytest.raises(LedgerError, match="unknown wave"):
        ledger.reserve_attempt("c", "wave_zz", 1)
    with pytest.raises(LedgerError, match="extra kind"):
        ledger.reserve_extra("e", "free_tokens", 1)
    with pytest.raises(LedgerError, match="wave or an explicit"):
        ledger.record_charge("orphan", "attempt", actual_tokens=1)
    with pytest.raises(LedgerError, match="ceiling"):
        ledger.record_charge("x", "attempt", wave="wave_la", censored=True)


def test_breaching_historical_charge_is_recorded_then_stops():
    ledger = ProductionLedger(config())
    with pytest.raises(HardStop) as stop:
        ledger.record_charge("over", "attempt", wave="wave_l0",
                             actual_tokens=1_870_001)
    assert stop.value.recorded is True
    assert ledger.committed("wave:wave_l0") == 1_870_001


def test_hard_stop_is_a_halting_tripwire(tmp_path):
    store = Store(tmp_path / "run")
    ledger = ProductionLedger(config())
    with pytest.raises(HardStop) as stop:
        ledger.reserve_attempt("a", "wave_l0", 1_870_001,
                               tripwire_store=store,
                               identity={"attempt_id": "a"})
    halt_class, kind = classify_halt("limit", str(stop.value))
    assert (halt_class, kind) == ("premise_equipment", "campaign_budget_exceeded")
    assert behavior_for("limit", halt_class) == "halt_study"
    events = store.events("tripwires")
    assert events[0]["behavior"] == "halt_study"
    assert events[0]["attempt_id"] == "a"


def test_ledger_persists_hash_chained_and_config_bound(tmp_path):
    root = tmp_path / "ledger"
    ledger = ProductionLedger(config(), root)
    ledger.reserve_attempt("a", "wave_la", 250_000)
    ledger.settle("a", censored=True, actual_tokens=10)
    ledger.reserve_extra("s", "smoke", 150_000)
    reopened = ProductionLedger(config(), root)
    assert reopened.committed("wave:wave_la") == 250_000
    assert reopened.committed("program") == 2_850_000 + 250_000 + 150_000
    assert Store(root).verify_stream("production_ledger")["chain_verified"]
    other = config()
    other["seed"] = {**other["seed"], "allocation": "outside_program"}
    with pytest.raises(LedgerError, match="different"):
        ProductionLedger(other, root)


def test_extra_with_wave_draws_the_wave_line():
    ledger = ProductionLedger(config())
    ledger.reserve_extra("s", "smoke", 150_000, wave="wave_la")
    assert ledger.committed("wave:wave_la") == 150_000
    assert ledger.committed("tranche1") == 2_850_000 + 150_000
    with pytest.raises(HardStop):
        ledger.ensure_plan_fits("wave_la", 40, 250_000)


# -- preservation --------------------------------------------------------------

def preserved_files(tmp_path):
    repo = tmp_path / "copy"
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "mod.py").write_text("x = 1\n")
    (repo / "README.md").write_text("copy\n")
    return {"repository_copy": repo, "diff": b"diff bytes",
            "transcripts": b"{}\n", "metering": b'{"tokens": 250000}',
            "oracle_output": b""}


def test_preserve_verify_refuse_overwrite_and_deletion(tmp_path):
    root = tmp_path / "raw"
    manifest = preserve_attempt(
        root, "attempt-1", files=preserved_files(tmp_path),
        base_commit="a" * 40, freeze_id="b" * 64,
        harness_identity="benchmark@74579f21")
    assert set(manifest["items"]["repository_copy"]["files"]) == \
        {"src/mod.py", "README.md"}
    assert verify_preserved(root, "attempt-1")["manifest_sha256"] == \
        manifest["manifest_sha256"]
    with pytest.raises(LedgerError, match="overwrite"):
        preserve_attempt(root, "attempt-1", files=preserved_files(tmp_path),
                         base_commit="a" * 40, freeze_id="b" * 64,
                         harness_identity="h")
    with pytest.raises(LedgerError, match="deletion is refused"):
        delete_bundle(root, "attempt-1")


def test_preservation_detects_alteration_extra_and_missing(tmp_path):
    for mutate in ("alter", "extra", "missing"):
        root = tmp_path / mutate
        preserve_attempt(root, "a1", files=preserved_files(tmp_path / mutate),
                         base_commit="a" * 40, freeze_id="f",
                         harness_identity="h")
        target = root / "a1" / "diff" / "diff"
        if mutate == "alter":
            target.write_bytes(b"other")
        elif mutate == "extra":
            (root / "a1" / "diff" / "planted").write_bytes(b"x")
        else:
            target.unlink()
        with pytest.raises(LedgerError, match="does not match"):
            verify_preserved(root, "a1")


def test_preservation_requires_the_whole_list(tmp_path):
    files = preserved_files(tmp_path)
    del files["oracle_output"]
    with pytest.raises(LedgerError, match="exactly"):
        preserve_attempt(tmp_path / "r", "a1", files=files,
                         base_commit="a", freeze_id="f", harness_identity="h")
    with pytest.raises(LedgerError, match="invalid bundle id"):
        preserve_attempt(tmp_path / "r", "../escape",
                         files=preserved_files(tmp_path), base_commit="a",
                         freeze_id="f", harness_identity="h")
    files = preserved_files(tmp_path)
    (tmp_path / "copy" / "link.py").symlink_to(tmp_path / "copy" / "src" / "mod.py")
    with pytest.raises(LedgerError, match="symlink"):
        preserve_attempt(tmp_path / "r", "a2", files=files,
                         base_commit="a", freeze_id="f", harness_identity="h")


# -- blinding (B-7.1 field by field) -------------------------------------------

DIFF = """From deadbeef Mon Sep 17 00:00:00 2001
Author: spec_kit_aee_authored <a@example.invalid>
Date: Thu, 1 Jan 2026 00:00:00 +0000
Subject: [PATCH] authored flow work

diff --git a/src/widget.py b/src/widget.py
index 1111111..2222222 100644
--- a/src/widget.py\t2026-12-12 10:00:00
+++ b/src/widget.py\t2026-12-12 11:00:00
@@ -1 +1 @@
-x = 1
+x = 2  # spec_kit_aee_authored was here
diff --git a/src/aee_helper.py b/src/aee_helper.py
index 3333333..4444444 100644
--- a/src/aee_helper.py
+++ b/src/aee_helper.py
@@ -1 +1 @@
-y = 1
+y = 2
diff --git a/specs/001/plan.md b/specs/001/plan.md
--- a/specs/001/plan.md
+++ b/specs/001/plan.md
@@ -1 +1 @@
-plan
+more plan
diff --git a/claims.json b/claims.json
--- a/claims.json
+++ b/claims.json
@@ -1 +1 @@
-{}
+{"claim": 1}
diff --git a/run.log b/run.log
--- a/run.log
+++ b/run.log
@@ -1 +1 @@
-log
+log2
"""


def test_normalized_diff_field_by_field():
    result = normalize_diff(DIFF)
    text = result["diff"]
    assert result["kept_files"] == ["src/widget.py", "neutral-1.py"]
    assert result["dropped_files"] == 3
    for absent in ("Author:", "Date:", "Subject:", "index 1111111",
                   "2026-12-12", "specs/", "claims.json", "run.log",
                   "aee_helper", "spec_kit_aee_authored", "spec_kit"):
        assert absent not in text
    assert "+x = 2" in text and "--- a/src/widget.py\n" in text


def test_blinded_bundle_has_no_arm_identity_and_key_is_separate(tmp_path):
    blinded, key = tmp_path / "blinded", tmp_path / "custody" / "arm-key.json"
    bundle = build_blinded_bundle(
        blinded, key, blinded_id="item-001", attempt_id="L-24-D-secret",
        arm="spec_kit_aee_authored", task_statement="Fix the widget.",
        diff_text=DIFF, acceptance={"passed": 7, "failed": 2})
    assert set(bundle) == {"schema", "blinded_id", "task_statement",
                           "normalized_diff", "acceptance", "content_sha256"}
    on_disk = (blinded / "item-001" / "bundle.json").read_text()
    for absent in ("spec_kit", "baseline", "L-24-D-secret", "authored"):
        assert absent not in on_disk
    entry = json.loads(key.read_text())["item-001"]
    assert entry["arm"] == "spec_kit_aee_authored"
    assert entry["attempt_id"] == "L-24-D-secret"
    assert entry["content_sha256"] == bundle["content_sha256"]
    with pytest.raises(LedgerError, match="overwrite"):
        build_blinded_bundle(blinded, key, blinded_id="item-001",
                             attempt_id="z", arm="baseline",
                             task_statement="t", diff_text="",
                             acceptance={"passed": 0, "failed": 0})


def test_blinding_refusals(tmp_path):
    blinded = tmp_path / "blinded"
    good = dict(blinded_id="i1", attempt_id="a1", arm="baseline",
                task_statement="t", diff_text="",
                acceptance={"passed": 1, "failed": 0})
    with pytest.raises(LedgerError, match="outside"):
        build_blinded_bundle(blinded, blinded / "key.json", **good)
    with pytest.raises(LedgerError, match="counts only"):
        build_blinded_bundle(blinded, tmp_path / "k.json",
                             **{**good, "acceptance": {"passed": 1, "failed": 0,
                                                       "cases": ["t1"]}})
    with pytest.raises(LedgerError, match="names an arm"):
        build_blinded_bundle(blinded, tmp_path / "k.json",
                             **{**good, "blinded_id": "baseline-1"})
    with pytest.raises(LedgerError, match="unknown arm"):
        build_blinded_bundle(blinded, tmp_path / "k.json",
                             **{**good, "arm": "P1"})
    with pytest.raises(LedgerError, match="unexamined"):
        normalize_diff("just some prose about a change")
    assert normalize_diff("")["diff"] == ""


# -- capture denominator (B-6.1) ------------------------------------------------

def test_capture_planted_missing_record_flagged():
    denominator = independent_denominator(
        [{"kind": "tagged_delivery_commit", "id": f"d-{i}"} for i in range(100)])
    audit = capture_audit(denominator, denominator[:-1],
                          denominator_source="tagged_delivery_commits")
    assert audit["missing"] == ["d-99"]
    assert audit["completeness"] == 0.99 and audit["investigate"] is False
    audit = capture_audit(denominator, denominator[:-3],
                          denominator_source="tagged_delivery_commits")
    assert audit["investigate"] is True            # 3% > 2%
    assert audit["verdict"] == "capture bar met"   # 97% >= 95%
    audit = capture_audit(denominator, denominator[:94],
                          denominator_source="git_pr_records")
    assert audit["verdict"] == "UNMEASURED (instrumentation)"


def test_capture_never_the_hooks_own_count():
    with pytest.raises(LedgerError, match="hooks"):
        capture_audit(["a"], ["a"], denominator_source="lifecycle_hooks")
    with pytest.raises(LedgerError, match="merged PRs"):
        independent_denominator([{"kind": "lifecycle_record", "id": "a"}])
    with pytest.raises(LedgerError, match="empty"):
        capture_audit([], [], denominator_source="git_pr_records")
    audit = capture_audit(["a", "a", "b"], ["a", "a", "c"],
                          denominator_source="git_pr_records")
    assert audit["unexpected"] == ["c"] and audit["missing"] == ["b"]
    assert audit["duplicate_denominator_ids"] == 1
    assert audit["duplicate_captured_ids"] == 1
    assert audit["denominator"] == 2



# -- Decision 43 scheduled denominator ---------------------------------------

def _wave(n=40):
    schedule = [{"attempt_id": f"a-{i}"} for i in range(n)]
    return {"wave_id": "L-A", "schedule": schedule,
            "config": {"purpose": "scored_comparison",
                       "schedule_entries": list(schedule)}}


def _events(n=40, status="completed"):
    return [{"attempt_id": f"a-{i}", "status": s}
            for i in range(n) for s in ("started", status)]


def test_decision43_denominator_is_the_frozen_schedule():
    audit = reconcile_scheduled_capture(_wave(), _events())
    assert audit["denominator"] == 40 and audit["captured"] == 40
    assert audit["complete"] is True and audit["halt"] is False
    # Hooks reporting fewer attempts cannot shrink the denominator.
    audit = reconcile_scheduled_capture(_wave(), _events(10))
    assert audit["denominator"] == 40 and audit["captured"] == 10
    assert audit["verdict"] == "UNMEASURED (instrumentation)"


def test_decision43_planted_missing_record_halts():
    events = [e for e in _events()
              if not (e["attempt_id"] == "a-39" and e["status"] == "completed")]
    audit = reconcile_scheduled_capture(_wave(), events)
    assert audit["missing"] == ["a-39"] and audit["unfiled_started"] == ["a-39"]
    assert audit["halt"] is True and audit["complete"] is False
    assert audit["verdict"].startswith("HALT")


def test_decision43_model_limited_smokes_and_anomalies():
    events = _events(39) + [
        {"attempt_id": "a-39", "status": "started"},
        {"attempt_id": "a-39", "status": "limit", "patch": "x"},
        {"attempt_id": "smoke-1", "status": "started"},
        {"attempt_id": "smoke-1", "status": "completed"}]
    audit = reconcile_scheduled_capture(_wave(), events, smoke_ids=["smoke-1"])
    assert audit["complete"] is True and audit["model_limited"] == ["a-39"]
    row = audit["attempts"][-1]
    assert row["terminal"] is True and row["acceptance"] == "not_accepted"
    assert audit["smokes_separate"] == ["smoke-1"] and audit["denominator"] == 40
    # Unnamed extra, duplicate terminal, and skipped never pass silently.
    audit = reconcile_scheduled_capture(
        _wave(3), _events(2) + [{"attempt_id": "a-0", "status": "limit"},
                                {"attempt_id": "a-2", "status": "skipped"},
                                {"attempt_id": "ghost", "status": "completed"}])
    assert audit["unexpected"] == ["ghost"] and audit["anomalies"] == ["a-0"]
    assert "a-2" in audit["missing"] and audit["complete"] is False
    with pytest.raises(LedgerError, match="also a scheduled"):
        reconcile_scheduled_capture(_wave(), [], smoke_ids=["a-0"])
    with pytest.raises(LedgerError, match="disagree"):
        bad = _wave(2); bad["config"]["schedule_entries"] = bad["schedule"][:1]
        reconcile_scheduled_capture(bad, [])
    with pytest.raises(LedgerError, match="non-empty"):
        reconcile_scheduled_capture({"schedule": []}, [])


# -- Decision 23 (2026-12-12 14:26 ET) --------------------------------------
# Overhead/probe numbers below are stated test actuals, not program
# actuals: U and the probe actual were unrecorded on the Leg 3 record.

def _d23(**overrides):
    args = {"overhead_actual_tokens": 100_000,
            "overhead_basis": "fixture stated actual (not program U)",
            "probe_actual_tokens": 50_000,
            "probe_basis": "fixture stated actual (not the program probe)"}
    args.update(overrides)
    return decision_23_allocation(**args)


def test_decision_23_seed_counts_tranche1_only():
    cfg = _d23()
    assert cfg["seed"]["tokens"] == 2_850_000
    assert cfg["seed"]["allocation"] == "tranche1"
    assert "estimated:true" in cfg["seed"]["basis"]
    assert "Decision 23" in cfg["ruling_id"]
    assert cfg["wave_caps"] == {"L-0": 1_870_000, "L-A": 10_000_000,
                                "L-B": 12_000_000}
    assert "P" not in cfg["wave_caps"]
    ledger = ProductionLedger(cfg)
    assert ledger.committed("tranche1") == 2_850_000
    assert ledger.committed("tranche2") == 0
    # Overhead and probe actuals count the 41M cap, no tranche.
    assert ledger.committed("program") == 2_850_000 + 100_000 + 50_000


def test_decision_23_extras_draw_hard_cap_not_tranche2_scored():
    ledger = ProductionLedger(_d23())
    ledger.reserve_extra("smoke-1", "smoke", 400_000)
    ledger.reserve_extra("unfiled-1", "unfiled", 100_000)
    # All 88 scored attempts still fit Tranche 2 exactly afterwards.
    for i in range(40):
        ledger.reserve_attempt(f"L-A-{i}", "L-A", 250_000)
    for i in range(48):
        ledger.reserve_attempt(f"L-B-{i}", "L-B", 250_000)
    assert ledger.committed("tranche2") == 22_000_000
    assert ledger.committed("wave:L-A") == 10_000_000
    assert ledger.committed("program") == 3_000_000 + 500_000 + 22_000_000
    # But hard-cap headroom is a cap: the token past 41M refuses.
    headroom = 41_000_000 - ledger.committed("program")
    ledger.reserve_extra("smoke-2", "smoke", headroom)
    assert ledger.committed("program") == 41_000_000
    with pytest.raises(HardStop) as stop:
        ledger.reserve_extra("smoke-3", "smoke", 1)
    assert stop.value.scope == "program"


@pytest.mark.parametrize("overrides,match", [
    ({"overhead_actual_tokens": None}, "actuals only"),
    ({"overhead_basis": None}, "actuals only"),
    ({"overhead_basis": "  "}, "overhead_basis"),
    ({"overhead_actual_tokens": -1}, "overhead_actual_tokens"),
    ({"probe_actual_tokens": None}, "probe_actual_tokens"),
    ({"probe_basis": None}, "probe_actual_tokens"),
    ({"probe_actual_tokens": 300_001}, "sub-cap"),
])
def test_decision_23_missing_actuals_fail_closed(overrides, match):
    with pytest.raises(LedgerError, match=match):
        _d23(**overrides)
    with pytest.raises(LedgerError, match="actuals only"):
        decision_23_allocation()


def test_decision_26_opening_recorded_spend_and_disclosure():
    ledger = ProductionLedger(decision_26_allocation())
    assert ledger.committed("program") == 4_610_173
    assert ledger.committed("tranche1") == 4_100_000
    assert ledger.committed("tranche2") == 0
    assert ledger.committed("wave:L-0") == 1_250_000
    by_id = {e["id"]: e for e in ledger.entries()}
    assert by_id["opening:probe"]["tokens"] == 193_956
    assert "not an exact actual" in by_id["opening:probe"]["basis"]
    assert by_id["opening:overhead"]["measurement"] == "UNMEASURED"
    assert ledger.recorded_spend_disclosure() == {
        "program_cap_scope": "recorded spend",
        "overhead_measurement": "UNMEASURED",
        "establishes_total_including_overhead": False}
    # Extras/probe do not consume Tranche 2 scored capacity.
    assert ledger.ensure_plan_fits("L-A", 40, 250_000)["planned_tokens"] == 10_000_000


def test_decision_26_unmeasured_and_opening_charges_fail_closed():
    cfg = decision_26_allocation(); cfg["overhead"]["tokens"] = 1
    with pytest.raises(LedgerError, match="UNMEASURED"):
        ProductionLedger(cfg)
    cfg = decision_26_allocation(); cfg["opening_charges"][1]["id"] = cfg["opening_charges"][0]["id"]
    with pytest.raises(LedgerError, match="unique"):
        ProductionLedger(cfg)
    cfg = decision_26_allocation(); cfg["opening_charges"][0]["allocation"] = "tranche2"
    with pytest.raises(LedgerError, match="match its tranche"):
        ProductionLedger(cfg)


def test_decision_47_plan_extras_program_only():
    ledger = ProductionLedger(decision_26_allocation())
    for i in range(40):
        ledger.reserve_attempt(f"la-{i}", "L-A", 250_000)
    plan = ledger.ensure_plan_fits("L-B", 48, 250_000,
                                   extras_reserve_tokens=300_000)
    assert plan["planned_by_scope"] == {
        "wave:L-B": 12_000_000, "tranche2": 12_000_000,
        "program": 12_300_000}
    with pytest.raises(HardStop) as stop:
        ledger.ensure_plan_fits("L-B", 48, 250_000,
                                extras_reserve_tokens=14_389_828)
    assert stop.value.scope == "program"
