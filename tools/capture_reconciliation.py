#!/usr/bin/env python3
"""Decision 43 capture reconciliation for one frozen wave.

Reads the denominator from the freeze schedule and the attempt
events from a run store (hash chain verified by Store), prints the
audit as JSON, and exits 2 when the wave halts or is incomplete.
No model call, spend, or write to the store.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from benchmark_runner.production_ledger import reconcile_scheduled_capture
from benchmark_runner.store import Store, read_json


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--freeze", required=True, type=Path)
    parser.add_argument("--store", required=True, type=Path)
    parser.add_argument("--smoke-id", action="append", default=[])
    args = parser.parse_args()
    stamp = lambda: datetime.now(timezone.utc).isoformat()
    print(f"[{stamp()}] capture-reconciliation step 1/2: reading freeze and store",
          file=sys.stderr)
    freeze = read_json(args.freeze)
    events = Store(args.store).events("attempts")
    print(f"[{stamp()}] capture-reconciliation step 2/2: reconciling "
          f"{len(freeze.get('schedule') or [])} scheduled attempts "
          f"against {len(events)} attempt events", file=sys.stderr)
    audit = reconcile_scheduled_capture(freeze, events, smoke_ids=args.smoke_id)
    print(json.dumps(audit, indent=2, sort_keys=True))
    return 0 if audit["complete"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
