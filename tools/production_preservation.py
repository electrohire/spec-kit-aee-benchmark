#!/usr/bin/env python3
"""Close or re-verify one production wave's preservation.

Roots come from the freeze (the builder binds the registered raw,
blinded and arm-key roots); this file exposes no root argument.
``close`` runs after separate grading and seals the raw and blinded
bundles whole-wave or refuses; ``verify`` writes nothing.  Nothing
is moved or deleted: Decision 24's GitHub release archive still
owes the checker amendment and a restore test.  No model call.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from benchmark_runner.production_preservation import (  # noqa: E402
    PreservationError, close_wave, verify_closed_wave)
from benchmark_runner.store import Store, read_json  # noqa: E402


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("close", "verify"))
    parser.add_argument("--freeze", required=True, type=Path)
    parser.add_argument("--store", required=True, type=Path)
    args = parser.parse_args(argv)

    def stamp():
        return datetime.now(timezone.utc).isoformat()

    manifest = read_json(args.freeze)
    total = len(manifest.get("schedule") or [])
    print(f"[{stamp()}] production-preservation attempts 0/{total}: "
          f"{args.command} wave {(manifest.get('config') or {}).get('wave_id')}",
          file=sys.stderr)
    try:
        if args.command == "close":
            record = close_wave(
                manifest, Store(args.store),
                progress=lambda done, count, attempt: print(
                    f"[{stamp()}] production-preservation attempts "
                    f"{done}/{count}: sealed {attempt}", file=sys.stderr))
        else:
            record = verify_closed_wave(manifest, Store(args.store))
    except (PreservationError, OSError, ValueError, KeyError) as exc:
        print(json.dumps({"ok": False, "payload_exit_code": 2,
                          "error": f"{type(exc).__name__}: {exc}"},
                         sort_keys=True))
        return 2
    print(json.dumps({**record, "payload_exit_code": 0},
                     indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
