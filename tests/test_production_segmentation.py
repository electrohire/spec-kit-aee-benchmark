"""Decision 62 segmentation and window wrappers; offline fakes only."""
import pytest

from benchmark_runner import runner
from benchmark_runner.production_drivers import DriverError, run_campaign
from benchmark_runner.production_freeze import build_campaign_script, build_production_freeze
from benchmark_runner.production_ledger import LedgerError, ProductionLedger
from benchmark_runner.production_window import (
    b43_pooled_extraction, combined_grading, dual_smokes, duration_proof,
    eligible_rebuild, fingerprint_record, segment_command)
from benchmark_runner.store import Store
from test_production_freeze import spec
from test_production_gate_a import ARGV, CLOCK, allocation, campaign_manifest, fake_captures, metadata

SERVE = {"grammar": False,
         "max_input_tokens": 57344, "max_output_tokens": 8192}
REQUEST = {"chat_template_kwargs": {"preserve_thinking": True}}


def resumable_fake(root, manifest, output, before_attempt=None,
                   max_new_attempts=None):
    store = Store(output)
    done = {e["attempt_id"] for e in store.events("attempts")
            if e["status"] != "started"}
    new = 0
    for entry in manifest["schedule"]:
        if entry["attempt_id"] in done:
            continue
        if max_new_attempts is not None and new >= max_new_attempts:
            break
        new += 1
        before_attempt(entry)
        store.append("attempts", {**entry, "status": "started"})
        store.append("attempts", {**entry, "status": "completed"})
    return store.events("attempts")


def campaign(tmp_path, seen, **kw):
    return run_campaign(".", campaign_manifest(), tmp_path / "store",
                        fingerprint_source=lambda c: (seen.append(c) or (metadata(), ARGV)),
                        run_fn=resumable_fake, emit=lambda s: None, clock=CLOCK,
                        heartbeat_seconds=None,
                        preservation_verifier=fake_captures, **kw)


def test_segment_bound_mid_cluster_resume_refingerprints(tmp_path):
    seen = []
    first = campaign(tmp_path, seen, max_new_attempts=1)
    assert first["segment_complete"] and not first["complete"]
    assert first["attempts_done"] == first["segment_newly_terminal"] == 1
    second = campaign(tmp_path, seen, max_clusters=1)
    assert second["segment_clusters"] == ["L-24"]
    assert second["segment_bound_new_attempts"] == 1 and second["segment_complete"]
    assert seen == ["L-24", "L-24"]  # restart re-fingerprints current cluster
    last = campaign(tmp_path, seen, max_clusters=1)
    assert last["complete"] and last["attempts_done"] == 4
    with pytest.raises(DriverError):
        campaign(tmp_path, [], max_clusters=1, max_new_attempts=1)


def test_started_attempt_halts_and_bound_validated(tmp_path, monkeypatch):
    manifest = campaign_manifest()
    manifest["config"] = {"purpose": "scored_comparison",
                          "global_cap_usd": 100, "attempt_cap_usd": 25}
    monkeypatch.setattr(runner, "verify_freeze", lambda r, m: m)
    monkeypatch.setattr(runner, "validate_live", lambda m, smoke=False: None)
    store = Store(tmp_path / "s")
    store.append("attempts", {**manifest["schedule"][0], "status": "started"})
    events = runner.run(tmp_path, manifest, tmp_path / "s", max_new_attempts=1)
    assert events[-1]["status"] == "infrastructure_failure"
    assert len({e["attempt_id"] for e in events}) == 1
    with pytest.raises(ValueError):
        runner.run(tmp_path, manifest, tmp_path / "x", max_new_attempts=0)


def test_ledger_duplicate_reservation_refused(tmp_path):
    ledger = ProductionLedger(allocation(), root=str(tmp_path))
    ledger.reserve_attempt("a", "L-A", 250_000)
    with pytest.raises(LedgerError):
        ledger.reserve_attempt("a", "L-A", 250_000)


def test_segment_script_resume_safe():
    freeze = build_production_freeze(spec())
    text = build_campaign_script(
        freeze, freeze_path="/a/f.json", store_path="/a/store",
        harness_root="/a/h", serve_record_path="/a/serve.json", max_clusters=1)
    assert "--max-clusters 1" in text and "without freeze.json" in text
    assert "refusing existing store:" not in text


def test_fingerprint_duration_and_dual_smokes():
    source = lambda: (metadata(), ARGV)  # noqa: E731
    assert fingerprint_record(serve_record=SERVE, request_config=REQUEST, source=source,
                              emit=lambda s: None, clock=CLOCK)["admitted"]
    now = [1797000000.0]
    record = duration_proof(
        serve_record=SERVE, request_config=REQUEST, hours=2, heartbeat_seconds=3600, source=source,
        emit=lambda s: None, clock=lambda: now[0],
        sleep=lambda s: now.__setitem__(0, now[0] + s))
    assert record["ok"] and record["heartbeats"] == 2 and record["model_calls"] == 0
    smokes = [{"smoke_id": x, "manifest": {"config": dict(REQUEST)},
                   "output": x} for x in "ab"]
    got = dual_smokes(".", smokes, None, serve_record=SERVE,
                      fingerprint_source=source,
                      smoke_fn=lambda *a, **k: {"ok": True},
                      emit=lambda s: None, clock=CLOCK)
    assert got["ok"] and len(got["smokes"]) == 2
    assert segment_command("/h", "/f", "/s", "/r")[-2:] == ["--max-clusters", "1"]


def test_rebuild_grading_and_b43(tmp_path):
    original = spec(gates_verified=False)
    gates = spec()["gates"]
    assert eligible_rebuild(original, gates, emit=lambda s: None,
                            clock=CLOCK)["production_eligible"]
    manifest = campaign_manifest()
    manifest["tasks"]["tasks"][0]["task_kind"] = "fleet_repo"
    store = Store(tmp_path / "store")
    entries = []
    for i, e in enumerate(manifest["schedule"]):
        store.append("attempts", {**e, "status": "completed"})
        entries.append({"id": e["attempt_id"], "status": "charged",
                        "tokens": 1000 * (i + 2), "censored": i == 3})
    def fleet(s, task, attempt):
        s.append("grades", {"attempt_id": attempt["attempt_id"], "resolved": True})
        return {}
    def swe(s, attempts):
        for a in attempts:
            s.append("grades", {"attempt_id": a["attempt_id"], "resolved": True})
    graded = combined_grading(manifest, tmp_path / "store", fleet_fn=fleet,
                              swe_fn=swe, emit=lambda s: None, clock=CLOCK)
    assert graded["graded_total"] == 4 and not graded["ungraded"]
    packet = b43_pooled_extraction(
        manifest, tmp_path / "store", entries,
        contrasts=[("baseline", "spec_kit")])
    assert set(packet) == {"study", "pooled_within_pair_sd_log_cost",
                           "pooled_accepted_count", "pooled_censored_count",
                           "realized_cluster_denominator",
                           "realized_deliverable_denominator",
                           "realized_pair_denominator"}
    assert packet["pooled_censored_count"] == 1
    assert packet["pooled_accepted_count"] == 3
    assert not any("arm" in k or "baseline" in str(v) for k, v in packet.items())
