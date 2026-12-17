"""Decision 62 window job wrappers.

Each unit is fail-closed, sealed, and emits UTC timestamped countable
progress.  Fingerprint/duration contact metadata routes only and issue
no completion; smokes/scored work spend only through existing drivers
inside a granted window.  This module never serves a model, registers
a window, or touches another tenant.
"""
from __future__ import annotations

import copy
import math
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .fleet import is_fleet_task
from .preflight import preserve_thinking_provenance
from .production_drivers import (DriverError, _seal, _stamp,
                                 collect_pair_d_fingerprint,
                                 run_smoke_manifest)
from .production_freeze import build_production_freeze
from .production_isolation import validate_pair_d_fingerprint
from .serving import LOOPBACK_LOCAL_BASE_URL
from .store import Store

# Launch-side only; preserve_thinking is request-side (Decision 64).
SERVE_FIELDS = ("grammar", "max_input_tokens", "max_output_tokens")


def request_config_from_record(record: Mapping[str, Any]) -> dict[str, Any]:
    """Runner config from a freeze, candidate, manifest, or config."""
    for candidate in (record.get("config"),
                      (record.get("freeze") or {}).get("config")
                      if isinstance(record.get("freeze"), Mapping) else None,
                      record):
        if isinstance(candidate, Mapping) and "chat_template_kwargs" in candidate:
            return dict(candidate)
    raise DriverError(
        "request freeze carries no chat_template_kwargs config; "
        "preserve_thinking cannot be sourced request-side (Decision 64)")


def _progress(emit, clock, unit, done, total, message):
    emit(f"[{_stamp(clock)}] {unit} {done}/{total}: {message}")


def validate_serve_record(record: Mapping[str, Any]) -> dict[str, Any]:
    missing = [f for f in SERVE_FIELDS if record.get(f) is None]
    if missing:
        raise DriverError(f"serve record missing launch-side fields: {missing}")
    return dict(record)


def fingerprint_record(*, serve_record, request_config=None,
                       endpoint=LOOPBACK_LOCAL_BASE_URL,
                       source=None, emit=print, clock=None):
    """One metadata-only Pair D fingerprint, sealed.

    ``request_config`` is the freeze/smoke runner config whose exact
    chat_template_kwargs prove preserve_thinking; without it the
    validator refuses, however the serve record is staged.
    """
    if isinstance(serve_record, Mapping):
        validate_serve_record(serve_record)
    _progress(emit, clock, "fingerprint", 0, 1, "collecting metadata")
    metadata, argv = (source() if source else
                      collect_pair_d_fingerprint(
                          endpoint, serve_record,
                          request_config=request_config))
    record = validate_pair_d_fingerprint(
        metadata, argv, endpoint=endpoint, request_config=request_config)
    _progress(emit, clock, "fingerprint", 1, 1, record["status"])
    return _seal({"kind": "pair_d_fingerprint", "endpoint": endpoint,
                  "model_calls": 0, **record})


def duration_proof(*, serve_record, request_config=None, hours: float = 3.0,
                   heartbeat_seconds: float = 300,
                   endpoint=LOOPBACK_LOCAL_BASE_URL, source=None,
                   emit=print, clock=None, sleep=time.sleep):
    """Defined multi-hour serving-duration proof, zero scored spend.

    Fingerprint must be admitted and identical in status/checks at
    start and end; heartbeats are countable.  Metadata only.
    """
    if not isinstance(hours, (int, float)) or hours < 2:
        raise DriverError("duration proof is multi-hour: hours must be >= 2")
    if heartbeat_seconds <= 0:
        raise DriverError("heartbeat_seconds must be positive")
    now = clock or time.time
    total = max(1, math.ceil(hours * 3600 / heartbeat_seconds))
    start = fingerprint_record(serve_record=serve_record,
                               request_config=request_config, endpoint=endpoint,
                               source=source, emit=emit, clock=clock)
    if not start["admitted"]:
        raise DriverError("duration proof refused: start fingerprint not admitted")
    began = now()
    for i in range(1, total + 1):
        sleep(min(heartbeat_seconds, max(0.0, began + hours * 3600 - now())))
        _progress(emit, clock, "duration-heartbeats", i, total,
                  "serving identity held, zero scored spend")
    end = fingerprint_record(serve_record=serve_record,
                             request_config=request_config, endpoint=endpoint,
                             source=source, emit=emit, clock=clock)
    ok = end["admitted"] and end.get("checks") == start.get("checks")
    return _seal({"kind": "duration_proof", "hours": hours,
                  "heartbeats": total, "model_calls": 0,
                  "scored_tokens": 0, "ok": ok,
                  "start": start, "end": end,
                  "payload_exit_code": 0 if ok else 2})


def dual_smokes(root, smokes: Sequence[Mapping[str, Any]], ledger, *,
                serve_record, endpoint=LOOPBACK_LOCAL_BASE_URL,
                fingerprint_source=None, smoke_fn=None, emit=print,
                clock=None):
    """Fingerprint first, then exactly two ledger-reserved smokes."""
    if len(smokes) != 2:
        raise DriverError("dual smoke wrapper requires exactly two smokes")
    configs = [(s.get("manifest") or {}).get("config") or {} for s in smokes]
    if any(preserve_thinking_provenance(dict(c)) is None for c in configs):
        raise DriverError(
            "dual smokes refused: every smoke manifest must carry "
            "request-side chat_template_kwargs exactly "
            "{'preserve_thinking': True} (Decision 64)")
    fp = fingerprint_record(serve_record=serve_record,
                            request_config=configs[0], endpoint=endpoint,
                            source=fingerprint_source, emit=emit, clock=clock)
    if not fp["admitted"]:
        raise DriverError("dual smokes refused: fingerprint not admitted")
    results = []
    for i, smoke in enumerate(smokes, 1):
        _progress(emit, clock, "dual-smokes", i - 1, 2, smoke["smoke_id"])
        results.append((smoke_fn or run_smoke_manifest)(
            root, smoke["manifest"], smoke["output"], ledger,
            smoke["smoke_id"], emit=emit, clock=clock))
        _progress(emit, clock, "dual-smokes", i, 2, smoke["smoke_id"])
        if not results[-1].get("ok"):
            break
    ok = len(results) == 2 and all(r.get("ok") for r in results)
    return _seal({"kind": "dual_smokes", "fingerprint": fp,
                  "smokes": results, "ok": ok,
                  "payload_exit_code": 0 if ok else 2})


def eligible_rebuild(spec: Mapping[str, Any], gates: Mapping[str, Any], *,
                     emit=print, clock=None):
    """Rebuild from the same spec plus all gate evidence; never edit."""
    _progress(emit, clock, "eligible-rebuild", 0, 1, "building freeze")
    rebuilt = copy.deepcopy(dict(spec))
    rebuilt["gates"] = copy.deepcopy(dict(gates))
    freeze = build_production_freeze(rebuilt)
    if not freeze["production_eligible"]:
        raise DriverError(
            f"eligible rebuild refused, gaps: {freeze['production_gaps']}")
    _progress(emit, clock, "eligible-rebuild", 1, 1, freeze["freeze_id"])
    return freeze


def combined_grading(manifest, store_root, *, fleet_fn=None, swe_fn=None,
                     swe_args: Mapping[str, Any] | None = None,
                     emit=print, clock=None):
    """Grade terminal fleet attempts in-image and SWE via grader route.

    Already-graded attempts are skipped.  SWE hidden material stays
    grader-side in the existing route; this wrapper never copies it.
    """
    store = Store(store_root)
    tasks = {t["instance_id"]: t for t in manifest["tasks"]["tasks"]}
    terminal = {}
    for e in store.events("attempts"):
        if e.get("status") not in (None, "started"):
            terminal[e["attempt_id"]] = e
    graded = {e["attempt_id"] for e in store.events("grades")}
    todo = [terminal[e["attempt_id"]] for e in manifest["schedule"]
            if e["attempt_id"] in terminal and e["attempt_id"] not in graded]
    fleet = [a for a in todo if is_fleet_task(tasks[a["task_id"]])]
    swe = [a for a in todo if not is_fleet_task(tasks[a["task_id"]])]
    if fleet and fleet_fn is None:
        from .production_grading import grade_attempt_in_image as fleet_fn
    done = []
    for i, attempt in enumerate(fleet, 1):
        grade = fleet_fn(store, tasks[attempt["task_id"]], attempt)
        if grade is not None:
            done.append(attempt["attempt_id"])
        _progress(emit, clock, "grading-fleet", i, len(fleet),
                  attempt["attempt_id"])
    if swe:
        if swe_fn is None:
            if not swe_args:
                raise DriverError("SWE grading requires grader repo/commit args")
            from .grading import grade as swe_route
            swe_fn = lambda s, attempts: swe_route(s, **dict(swe_args))  # noqa: E731
        swe_fn(store, swe)
        _progress(emit, clock, "grading-swe", len(swe), len(swe),
                  "grader-side route returned")
    grades = {e["attempt_id"] for e in store.events("grades")}
    return _seal({"kind": "combined_grading", "fleet": len(fleet),
                  "swe": len(swe), "graded_total": len(grades),
                  "terminal_total": len(terminal),
                  "ungraded": sorted(set(terminal) - grades)})


def b43_pooled_extraction(manifest, store_root, ledger_entries, *,
                          contrasts: Sequence[Sequence[str]],
                          study: str = "L"):
    """Blinded B-4.3 packet: exact pooled scalars, no labeled output.

    ``contrasts`` are the registered confirmatory arm pairs, supplied
    explicitly rather than invented here.  Missing/unfiled capture or
    uncharged terminal attempts refuse; censored attempts charge the
    ceiling (the ledger entry) and are never accepted.
    """
    if not contrasts or any(len(c) != 2 for c in contrasts):
        raise DriverError("registered confirmatory contrasts are required")
    store = Store(store_root)
    schedule = list(manifest["schedule"])
    terminal, started = {}, set()
    for e in store.events("attempts"):
        (started.add(e["attempt_id"]) if e.get("status") == "started"
         else terminal.__setitem__(e["attempt_id"], e))
    missing = [e["attempt_id"] for e in schedule
               if e["attempt_id"] not in terminal]
    if missing:
        raise DriverError(
            f"B-4.3 extraction refused: {len(missing)} scheduled attempts "
            "missing or unfiled")
    ledger = {e["id"]: e for e in ledger_entries}
    grades = {e["attempt_id"]: e for e in store.events("grades")}
    costs, censored = {}, 0
    for e in schedule:
        entry = ledger.get(e["attempt_id"])
        if not entry or entry.get("status") != "charged" \
                or type(entry.get("tokens")) is not int or entry["tokens"] <= 0:
            raise DriverError("B-4.3 extraction refused: uncharged terminal attempt")
        costs[e["attempt_id"]] = entry["tokens"]
        censored += entry.get("censored") is True
    accepted = sum(
        1 for e in schedule
        if ledger[e["attempt_id"]].get("censored") is not True
        and (grades.get(e["attempt_id"]) or {}).get("resolved") is True)
    by_cluster_arm = {}
    for e in schedule:
        by_cluster_arm[(e.get("cluster_id") or e["task_id"], e["arm"])] = e
    clusters = sorted({c for c, _ in by_cluster_arm})
    diffs_by_contrast = []
    for a, b in contrasts:
        diffs = [math.log(costs[by_cluster_arm[(c, b)]["attempt_id"]])
                 - math.log(costs[by_cluster_arm[(c, a)]["attempt_id"]])
                 for c in clusters
                 if (c, a) in by_cluster_arm and (c, b) in by_cluster_arm]
        diffs_by_contrast.append(diffs)
    pairs = sum(len(d) for d in diffs_by_contrast)
    sd = None
    if all(len(d) >= 2 for d in diffs_by_contrast):
        ss = sum(sum((x - sum(d) / len(d)) ** 2 for x in d)
                 for d in diffs_by_contrast)
        dof = sum(len(d) - 1 for d in diffs_by_contrast)
        sd = math.sqrt(ss / dof) if dof else None
    return {"study": study,
            "pooled_within_pair_sd_log_cost": sd,
            "pooled_accepted_count": accepted,
            "pooled_censored_count": censored,
            "realized_cluster_denominator": len(clusters),
            "realized_deliverable_denominator": len(schedule),
            "realized_pair_denominator": pairs}


def segment_command(harness_root, freeze_path, store_path, serve_record, *,
                    max_clusters: int = 1, executable: str = "python3"):
    """One scored segment job command (per-cluster by default)."""
    if type(max_clusters) is not int or max_clusters <= 0:
        raise DriverError("max_clusters must be a positive integer")
    return [executable, str(Path(harness_root) / "tools/production_campaign.py"),
            "--root", str(harness_root), "campaign", str(freeze_path),
            str(store_path), "--serve-record", str(serve_record),
            "--max-clusters", str(max_clusters)]
