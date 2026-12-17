#!/usr/bin/env python3
"""Venue entry points for Decision 62 window units.

Fingerprint/duration are metadata-only.  Smokes spend only through the
ledger-reserved driver inside a granted window.  Nothing here serves a
model, registers a window, or touches another tenant.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from benchmark_runner.production_drivers import DriverError  # noqa: E402
from benchmark_runner.production_ledger import ProductionLedger  # noqa: E402
from benchmark_runner.production_window import (  # noqa: E402
    b43_pooled_extraction, combined_grading, dual_smokes, duration_proof,
    eligible_rebuild, fingerprint_record, request_config_from_record,
    segment_command)
from benchmark_runner.serving import LOOPBACK_LOCAL_BASE_URL  # noqa: E402
from benchmark_runner.store import read_json, write_json  # noqa: E402


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", type=Path, default=ROOT)
    sub = p.add_subparsers(dest="command", required=True)
    for name in ("fingerprint", "duration"):
        q = sub.add_parser(name)
        q.add_argument("--serve-record", type=Path, required=True)
        q.add_argument("--request-freeze", type=Path, required=True,
                       help="freeze/candidate/smoke manifest whose runner "
                            "config proves request-side preserve_thinking")
        q.add_argument("--endpoint", default=LOOPBACK_LOCAL_BASE_URL)
        if name == "duration":
            q.add_argument("--hours", type=float, default=3.0)
            q.add_argument("--heartbeat-seconds", type=float, default=300)
    q = sub.add_parser("dual-smokes")
    q.add_argument("config", type=Path,
                   help="JSON: serve_record, allocation, ledger_root, "
                        "smokes[{smoke_id,manifest_path,output}]")
    q = sub.add_parser("rebuild")
    q.add_argument("spec", type=Path); q.add_argument("gates", type=Path)
    q.add_argument("output", type=Path)
    q = sub.add_parser("grading")
    q.add_argument("manifest", type=Path); q.add_argument("store", type=Path)
    q.add_argument("--swe-args", type=Path)
    q = sub.add_parser("b43-extract")
    q.add_argument("manifest", type=Path); q.add_argument("store", type=Path)
    q.add_argument("--allocation", type=Path, required=True)
    q.add_argument("--ledger-root", type=Path, required=True)
    q.add_argument("--contrast", action="append", required=True,
                   help="registered confirmatory pair ARM:ARM, repeatable")
    q = sub.add_parser("segment-command")
    q.add_argument("freeze", type=Path); q.add_argument("store", type=Path)
    q.add_argument("--serve-record", type=Path, required=True)
    q.add_argument("--max-clusters", type=int, default=1)
    return p


def main(argv=None) -> int:
    a = parser().parse_args(argv)
    try:
        if a.command == "fingerprint":
            record = fingerprint_record(
                serve_record=read_json(a.serve_record),
                request_config=request_config_from_record(
                    read_json(a.request_freeze)),
                endpoint=a.endpoint)
            code = record.get("exit_code", 0 if record["admitted"] else 2)
        elif a.command == "duration":
            record = duration_proof(
                serve_record=read_json(a.serve_record),
                request_config=request_config_from_record(
                    read_json(a.request_freeze)),
                hours=a.hours, endpoint=a.endpoint,
                                    heartbeat_seconds=a.heartbeat_seconds)
            code = record["payload_exit_code"]
        elif a.command == "dual-smokes":
            cfg = read_json(a.config)
            ledger = ProductionLedger(read_json(cfg["allocation"]),
                                      root=cfg["ledger_root"])
            smokes = [{"smoke_id": s["smoke_id"],
                       "manifest": read_json(s["manifest_path"]),
                       "output": s["output"]} for s in cfg["smokes"]]
            record = dual_smokes(a.root, smokes, ledger,
                                 serve_record=read_json(cfg["serve_record"]))
            code = record["payload_exit_code"]
        elif a.command == "rebuild":
            freeze = eligible_rebuild(read_json(a.spec), read_json(a.gates))
            write_json(a.output, freeze, exclusive=True)
            record, code = {"kind": "eligible_rebuild",
                            "freeze_id": freeze["freeze_id"],
                            "production_eligible": True}, 0
        elif a.command == "grading":
            record = combined_grading(
                read_json(a.manifest), a.store,
                swe_args=read_json(a.swe_args) if a.swe_args else None)
            code = 0 if not record["ungraded"] else 2
        elif a.command == "b43-extract":
            ledger = ProductionLedger(read_json(a.allocation),
                                      root=str(a.ledger_root))
            record = b43_pooled_extraction(
                read_json(a.manifest), a.store, ledger.entries(),
                contrasts=[c.split(":") for c in a.contrast])
            code = 0
        else:
            record = {"kind": "segment_command", "argv": segment_command(
                a.root, a.freeze, a.store, a.serve_record,
                max_clusters=a.max_clusters)}
            code = 0
    except (DriverError, OSError, ValueError, KeyError) as exc:
        record, code = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 2
    record["payload_exit_code"] = code
    print(f"PRODUCTION_WINDOW_RESULT {json.dumps(record, sort_keys=True)}",
          flush=True)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
