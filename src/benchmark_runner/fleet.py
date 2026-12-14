"""Study L fleet-repo tasks (Amendment 1 B-3.1).

A fleet task names a repository, a base commit and a task statement.
Each arm executes in its own directory copy of the repository at the
base commit (``<copy_root>/<instance_id>-<arm letter>``, the letters
of the Study L assignment artifact), and the repository's own test
suite at the base commit is the acceptance grading input: a fresh
checkout at the base commit, the attempt's patch applied, the suite
run. Fleet grading mirrors the upstream grader's record shape so the
reporting fold treats both families identically.
"""
from __future__ import annotations

import re
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Any

from .arms import ARM_LETTERS, LETTER_ARMS
from .store import Store, read_json, sha, utc

_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_COMMIT = re.compile(r"^[0-9a-f]{40}$")


def is_fleet_task(task: dict[str, Any]) -> bool:
    return task.get("task_kind") == "fleet_repo"


def validate_fleet_task(task: dict[str, Any]) -> dict[str, Any]:
    """Fail closed on a malformed fleet task; return it unchanged."""
    if not is_fleet_task(task):
        raise ValueError(f"task {task.get('instance_id')!r} is not a fleet task")
    if not _REPO.match(str(task.get("repo", ""))):
        raise ValueError("fleet task repo must be an owner/name slug")
    if not _COMMIT.match(str(task.get("base_commit", ""))):
        raise ValueError("fleet task base_commit must be a full commit hash")
    if not str(task.get("problem_statement", "")).strip():
        raise ValueError("fleet task problem_statement must not be empty")
    if not str(task.get("copy_root", "")).strip():
        raise ValueError("fleet task copy_root must name the staged copies")
    acceptance = task.get("acceptance")
    if not isinstance(acceptance, dict) or acceptance.get("kind") != "test_suite":
        raise ValueError("fleet task acceptance must be the repo test suite")
    if not str(acceptance.get("command", "")).strip():
        raise ValueError("fleet task acceptance command must not be empty")
    return task


def copy_path(task: dict[str, Any], arm: str) -> Path:
    """The per-arm directory copy of a fleet task (B-3.1)."""
    if arm not in ARM_LETTERS:
        raise ValueError(f"no fleet copy letter for arm {arm!r}")
    return Path(task["copy_root"]) / f"{task['instance_id']}-{ARM_LETTERS[arm]}"


def _run(command: list[str], cwd: Path, timeout: int) -> subprocess.CompletedProcess:
    return subprocess.run(
        command, cwd=cwd, capture_output=True, text=True, timeout=timeout
    )


def grade_attempt(store: Store, task: dict[str, Any], attempt: dict[str, Any],
                  *, timeout: int = 1800) -> dict[str, Any] | None:
    """Grade one fleet attempt against the repo suite at the base
    commit. Returns the grades record, or None when the attempt has no
    patch artifact to grade (mirroring the upstream grader)."""
    patch_info = attempt.get("patch")
    if not patch_info:
        return None
    run_id = "bench-" + uuid.uuid4().hex
    copy = copy_path(task, attempt["arm"])
    patch_bytes = (store.root / patch_info["path"]).read_bytes()
    if sha(patch_bytes) != patch_info.get("sha256"):
        raise ValueError(f"patch checksum mismatch for {attempt['attempt_id']}")
    log_parts: list[str] = []
    resolved: bool | None = None
    suite_exit: int | None = None
    grader_exit = 0
    reason = ""
    with tempfile.TemporaryDirectory(prefix="fleet-grade-") as tmp:
        checkout = Path(tmp) / "checkout"
        clone = _run(["git", "clone", "--quiet", str(copy), str(checkout)],
                     Path(tmp), 300)
        log_parts.append(clone.stdout + clone.stderr)
        if clone.returncode != 0:
            grader_exit = clone.returncode
            reason = "could not clone the arm copy for grading"
        else:
            head = _run(["git", "rev-parse", "HEAD"], checkout, 60).stdout.strip()
            if head != task["base_commit"]:
                grader_exit = 1
                reason = "arm copy is not at the task base commit"
            else:
                patch_file = Path(tmp) / "attempt.patch"
                patch_file.write_bytes(patch_bytes)
                # An empty patch is an attempt that changed nothing:
                # it applies trivially and the suite judges the base
                # tree as it stands. git apply rejects empty input,
                # so it is handled here rather than as a patch fault.
                if patch_bytes.strip():
                    applied = _run(["git", "apply", "--whitespace=nowarn",
                                    str(patch_file)], checkout, 120)
                    log_parts.append(applied.stdout + applied.stderr)
                    applied_ok = applied.returncode == 0
                else:
                    applied_ok = True
                if not applied_ok:
                    grader_exit = applied.returncode
                    reason = "patch does not apply to a clean base checkout"
                else:
                    suite = subprocess.run(
                        ["bash", "-lc", task["acceptance"]["command"]],
                        cwd=checkout, capture_output=True, text=True,
                        timeout=timeout,
                    )
                    log_parts.append(suite.stdout + suite.stderr)
                    suite_exit = suite.returncode
                    if suite_exit == 0:
                        resolved = True
                        reason = "repo test suite passes at the base commit"
                    elif suite_exit == 1:
                        resolved = False
                        reason = "repo test suite fails at the base commit"
                    else:
                        grader_exit = suite_exit
                        reason = ("repo test suite did not complete "
                                  f"(exit {suite_exit})")
    log = store.artifact("\n".join(log_parts).encode())
    record = {
        "attempt_id": attempt["attempt_id"],
        "task_id": attempt["task_id"],
        "run_id": run_id,
        "resolved": resolved,
        "reason": reason,
        "timestamp": utc(),
        "grader_exit_code": grader_exit,
        "suite_exit_code": suite_exit,
        "acceptance_command": task["acceptance"]["command"],
        "grader": "fleet_repo_suite",
        "log": log,
        "reports": [],
    }
    store.append("grades", record)
    return record


def grade_store(store: Store, *, docker_runner=None) -> list[dict[str, Any]]:
    """Grade every ungraded fleet attempt recorded in the store.

    A declared production freeze (``production: True`` or a Study L/P
    ``wave_id``, the runner's own declaration rule) grades only inside
    each cluster's digest-pinned image through
    ``production_grading``; there is no host fallback, so a missing
    staging record or a drifted digest refuses instead of stamping a
    host-environment grade.  Non-production stores keep the recorded
    host route exactly.
    """
    manifest = read_json(store.root / "freeze.json")
    cfg = manifest.get("config") or {}
    production = cfg.get("production") is True \
        or cfg.get("wave_id") in ("L-A", "L-B", "P")
    if production and cfg.get("wave_id") not in ("L-A", "L-B"):
        raise ValueError("production fleet grading is Study L only; "
                         f"wave_id {cfg.get('wave_id')!r} has no image route")
    tasks = {task["instance_id"]: task
             for task in manifest["tasks"]["tasks"] if is_fleet_task(task)}
    attempts = {row["attempt_id"]: row for row in store.events("attempts")}
    graded = {row["attempt_id"] for row in store.events("grades")}
    results = []
    for attempt_id in sorted(attempts):
        attempt = attempts[attempt_id]
        if attempt_id in graded or attempt["task_id"] not in tasks:
            continue
        if production:
            # Deferred: production_grading reads this module's copy
            # shape, so a top-level import would cycle.
            from .production_grading import grade_attempt_in_image
            record = grade_attempt_in_image(
                store, tasks[attempt["task_id"]], attempt,
                docker_runner=docker_runner)
        else:
            record = grade_attempt(store, tasks[attempt["task_id"]], attempt)
        if record is not None:
            results.append(record)
    return results
