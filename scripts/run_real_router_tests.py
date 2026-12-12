"""Scheduled local home for the 2 real token-router tests (Decision 17).

Tool-only tests: the pinned token-router CLI, never a model call
(the wiring raises if its report says model_called). Token cap is
therefore zero. Fail closed: missing pins, digest mismatch, or a
skip in this home is a failure, not green. No serving, no paid APIs.
"""
import datetime
import hashlib
import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

NODEIDS = [
    "tests/test_token_router_wiring.py::"
    "test_real_router_unplanted_output_takes_targeted_read",
    "tests/test_token_router_wiring.py::"
    "test_real_router_genuine_failure_text_is_selected",
]


def guard(env=os.environ):
    script, digest = env.get("TOKEN_ROUTER_SCRIPT"), env.get(
        "TOKEN_ROUTER_SHA256")
    if not script or not digest:
        raise SystemExit("refused: TOKEN_ROUTER_SCRIPT/SHA256 unset")
    path = Path(script)
    if not path.is_file():
        raise SystemExit("refused: pinned router script absent")
    if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
        raise SystemExit("refused: router digest mismatch")
    return script, digest


def main():
    script, digest = guard()
    today = datetime.date.today().isoformat()
    out = Path(f"reports/router-tests/{today}.json")
    junit = out.with_suffix(".xml")
    out.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", *NODEIDS, "-q",
         f"--junitxml={junit}"], capture_output=True, text=True)
    suite = ET.parse(junit).getroot()
    suite = suite if suite.tag == "testsuite" else suite[0]
    counts = {k: int(suite.get(k, 0))
              for k in ("tests", "failures", "errors", "skipped")}
    record = {"date": today, "nodeids": NODEIDS, "counts": counts,
              "tokens_used": 0, "token_cap": 0,
              "router_sha256": digest,
              "repo_head": subprocess.check_output(
                  ["git", "rev-parse", "HEAD"], text=True).strip()}
    out.write_text(json.dumps(record, indent=1, sort_keys=True) + "\n")
    print(proc.stdout[-2000:])
    if proc.returncode or counts["skipped"] or counts["tests"] != 2:
        raise SystemExit(f"router home failed: {counts}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
