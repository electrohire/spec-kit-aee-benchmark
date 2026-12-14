#!/usr/bin/env python3
"""Venue entry point for production staging (CPU only, zero model calls).

Registered roots only: this file exposes no root, parent, or manifest
argument, so the production route can stage only
``/var/lib/runner/spec-kit-aee-benchmark-production`` from the wave's
own fleet manifest.  ``copies`` takes one JSON spec naming the gated
digest-pinned ``images`` per cluster and the gate-cloned ``sources``
per repo (both exact-set checked by the library); ``ledger``
establishes the one Decision 26 ledger; ``verify`` re-audits a wave's
staged copies.  Progress is UTC-timestamped and countable; the payload
exit code is 0 staged/verified, 2 refused.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from benchmark_runner.production_staging import (  # noqa: E402
    StagingError, establish_production_ledger, registered_roots,
    stage_fleet_copies, verify_staged_copies)


def progress(done, total, label):
    print(f"[{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}] "
          f"production-staging step {done}/{total}: {label}", flush=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    copies = sub.add_parser("copies", help="per-arm fleet copies, one wave")
    copies.add_argument("--wave", choices=("L-A", "L-B"), required=True)
    copies.add_argument("--spec", type=Path, required=True,
                        help='JSON {"images": {cluster: digest}, '
                             '"sources": {repo: gate clone path}}')
    sub.add_parser("ledger", help="the one Decision 26 production ledger")
    verify = sub.add_parser("verify", help="re-audit a wave's staged copies")
    verify.add_argument("--wave", choices=("L-A", "L-B"), required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "copies":
            spec = json.loads(args.spec.read_text())
            if set(spec) != {"images", "sources"}:
                raise StagingError("spec must name exactly images and sources")
            record = stage_fleet_copies(args.wave, spec["images"],
                                        spec["sources"], progress=progress)
        elif args.command == "ledger":
            progress(1, 1, "Decision 26 ledger")
            record = establish_production_ledger()
        else:
            record = verify_staged_copies(
                registered_roots(args.wave)["copy_root"], progress=progress)
        code = 0
    except (StagingError, OSError, ValueError, KeyError) as exc:
        record = {"ok": False, "error": f"{type(exc).__name__}: {exc}",
                  "model_calls": 0}
        code = 2
    record["payload_exit_code"] = code
    print(f"PRODUCTION_STAGING_RESULT {json.dumps(record, sort_keys=True)}",
          flush=True)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
