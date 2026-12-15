#!/usr/bin/env python3
"""Venue entry point for the production long-job and smoke drivers.

Thin on purpose: the drivers in ``benchmark_runner.production_drivers``
own every gate (per-cluster Pair D fingerprint before each cluster's
first reservation, smoke ``reserve_extra`` against the hard cap, honest
settlement).  This file only reads the frozen manifest and the explicit
records the operator names, prints the sealed summary, and exits with
the payload's own code -- 0 admitted/complete, 2 refused or
incomplete, 3 fingerprint unreachable.  It serves nothing itself; a
campaign or smoke it launches spends only inside the runner, under the
freeze and the ledger.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from benchmark_runner.production_drivers import (  # noqa: E402
    DriverError, FingerprintHalt, run_campaign, run_smoke_manifest)
from benchmark_runner.production_ledger import (  # noqa: E402
    HardStop, ProductionLedger)
from benchmark_runner.serving import LOOPBACK_LOCAL_BASE_URL  # noqa: E402
from benchmark_runner.store import read_json  # noqa: E402


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", type=Path, default=ROOT)
    sub = p.add_subparsers(dest="command", required=True)
    campaign = sub.add_parser("campaign", help="one freeze, sequential clusters")
    campaign.add_argument("manifest", type=Path)
    campaign.add_argument("output", type=Path)
    campaign.add_argument("--serve-record", type=Path, required=True,
                          help="stand-up serve record JSON (launch-side fields)")
    campaign.add_argument("--endpoint", default=LOOPBACK_LOCAL_BASE_URL)
    campaign.add_argument("--heartbeat-seconds", type=float, default=300)
    bound = campaign.add_mutually_exclusive_group()
    bound.add_argument("--max-clusters", type=int)
    bound.add_argument("--max-new-attempts", type=int)
    smoke = sub.add_parser("smoke", help="one ledger-reserved development smoke")
    smoke.add_argument("manifest", type=Path)
    smoke.add_argument("output", type=Path)
    smoke.add_argument("--allocation", type=Path, required=True,
                       help="ruled production ledger allocation JSON")
    smoke.add_argument("--ledger-root", type=Path, required=True)
    smoke.add_argument("--smoke-id", required=True)
    smoke.add_argument("--max-tokens", type=int)
    return p


def main(argv=None, *, campaign_fn=run_campaign,
         smoke_fn=run_smoke_manifest) -> int:
    args = parser().parse_args(argv)
    try:
        manifest = read_json(args.manifest)
        if args.command == "campaign":
            record = campaign_fn(
                args.root, manifest, args.output,
                serve_record=args.serve_record, endpoint=args.endpoint,
                heartbeat_seconds=args.heartbeat_seconds or None,
                max_clusters=args.max_clusters,
                max_new_attempts=args.max_new_attempts)
            code = 0 if record["complete"] or record.get("segment_complete") else 2
            record = {k: v for k, v in record.items() if k != "attempts"}
        else:
            ledger = ProductionLedger(read_json(args.allocation),
                                      root=str(args.ledger_root))
            record = smoke_fn(args.root, manifest, args.output, ledger,
                              args.smoke_id, max_tokens=args.max_tokens)
            code = record["payload_exit_code"]
    except FingerprintHalt as halt:
        record = {"kind": "production_campaign", "complete": False,
                  "cluster_id": halt.cluster_id, "fingerprint": halt.record,
                  "error": str(halt)}
        code = 3 if halt.record.get("exit_code") == 3 else 2
    except (DriverError, HardStop, OSError, ValueError) as exc:
        record = {"complete": False, "error": f"{type(exc).__name__}: {exc}"}
        code = 2
    record["payload_exit_code"] = code
    print(f"PRODUCTION_DRIVER_RESULT {json.dumps(record, sort_keys=True)}",
          flush=True)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
