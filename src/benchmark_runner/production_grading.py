"""Production fleet grading inside the digest-pinned cluster image.

``fleet.grade_attempt`` runs the acceptance suite as a host process
under the host's global environment.  That is the non-production
route and stays exactly as recorded; it cannot grade production,
where each cluster's environment is the image gated for that cluster
(L-10's Decision 39 stub exists only inside its image, and a host
PATH is how Wave L-0 stamped non-definitive rows).

Here the audited arm copy and the attempt's patch -- and nothing
else -- enter a fresh ``FleetContainerSandbox`` by ``docker cp``:
network none, cap-drop ALL, no-new-privileges, no mounts, isolation
re-read from ``docker inspect`` by the sandbox itself.  The fleet
oracle is the repository's own pre-existing suite already in the
copy; no hidden or grader material exists in this path, and none is
baked into an image or copied in.

Fail closed, with no host fallback anywhere: the freeze task must
match the sealed staging record in its copy root field for field
(cluster, repo, base, digest-pinned image), its acceptance command
must be the pinned ``grading_environment`` command for the repo
(for L-10, the tools L-B manifest as sole definition, Decisions
38/39/40), the copy must re-audit clean, and the patch must be a
contained store artifact whose checksum recomputes.  Infrastructure
failure raises and stamps no grade, so a later run can still grade
the attempt; only a completed in-image verdict (or a patch that does
not apply) is recorded.
"""
from __future__ import annotations

import tempfile
import uuid
from pathlib import Path
from typing import Any

from .arms import ARM_LETTERS
from .fleet import copy_path, validate_fleet_task
from .isolation import FleetContainerSandbox
from .production_isolation import audit_git_copy, grading_environment
from .production_staging import StagingError, load_staging_record
from .store import Store, sha, utc

PATCH_IN_CONTAINER = "/tmp/attempt.patch"


class GradingError(ValueError):
    """Production grading refused; no grade was stamped."""


def _staged_row(task: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    cluster = task.get("cluster_id") or task.get("instance_id")
    try:
        record = load_staging_record(task["copy_root"])
    except StagingError as exc:
        raise GradingError(str(exc)) from exc
    rows = [r for r in record["clusters"] if r["cluster_id"] == cluster]
    if len(rows) != 1:
        raise GradingError(
            f"staging record names no single cluster {cluster!r}")
    row = rows[0]
    for field, staged in (("repo", row["repo"]),
                          ("base_commit", row["base_commit"]),
                          ("sandbox_image", row["sandbox_image"])):
        if task.get(field) != staged:
            raise GradingError(
                f"{cluster}: freeze {field} {task.get(field)!r} drifts "
                f"from the sealed staging record {staged!r}; refusing "
                "to grade under an unstaged identity")
    return record, row


def _patch_bytes(store: Store, attempt: dict[str, Any]) -> bytes:
    info = attempt["patch"]
    relative = Path(str(info.get("path", "")))
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        raise GradingError("patch artifact path escapes the store")
    path = store.root / relative
    if path.is_symlink() or not path.is_file():
        raise GradingError(f"patch artifact missing or a symlink: {relative}")
    data = path.read_bytes()
    if sha(data) != info.get("sha256"):
        raise GradingError(
            f"patch checksum mismatch for {attempt['attempt_id']}")
    return data


def grade_attempt_in_image(store: Store, task: dict[str, Any],
                           attempt: dict[str, Any], *,
                           timeout: int | None = None,
                           docker_runner=None) -> dict[str, Any] | None:
    """Grade one production fleet attempt in its cluster image.

    Returns the grades record (the host grader's shape, plus the image
    and isolation evidence), or None when the attempt has no patch.
    ``docker_runner`` is injected only by offline tests.
    """
    if not attempt.get("patch"):
        return None
    validate_fleet_task(task)
    if attempt.get("arm") not in ARM_LETTERS:
        raise GradingError(f"no fleet copy letter for arm {attempt.get('arm')!r}")
    record, row = _staged_row(task)
    environment = grading_environment(task["repo"])  # refuses unknown/L-10 drift
    if environment.get("cluster_id") not in (None, row["cluster_id"]):
        raise GradingError(
            f"{row['cluster_id']}: grading environment is "
            f"{environment['cluster_id']}'s")
    if environment.get("base_commit") not in (None, task["base_commit"]):
        raise GradingError(f"{row['cluster_id']}: environment base drifts")
    command = environment["acceptance_command"]
    if task["acceptance"]["command"] != command:
        raise GradingError(
            f"{row['cluster_id']}: freeze acceptance command drifts from "
            "the pinned grading environment; the pinned definition is "
            "the sole acceptance")
    copy = copy_path(task, attempt["arm"])
    staged = row["copies"].get(ARM_LETTERS[attempt["arm"]], {})
    if staged.get("path") != str(copy) or copy.is_symlink():
        raise GradingError(f"{copy} is not the sealed staged arm copy")
    audit = audit_git_copy(copy, task["base_commit"])
    if not audit["ok"] or audit["commit_objects"] != staged["commit_objects"]:
        raise GradingError(
            f"{copy.name}: copy no longer audits as staged: "
            f"{audit['failures']}")
    patch = _patch_bytes(store, attempt)
    if timeout is None:
        timeout = int((task.get("oracle") or {}).get("timeout_seconds", 1800))

    # Construction is the digest/:latest check; __enter__ re-reads
    # mounts/network/capabilities from docker inspect and proves a
    # clean base checkout inside before the patch exists there.
    sandbox = FleetContainerSandbox(copy, task["base_commit"],
                                    row["sandbox_image"], runner=docker_runner)
    log_parts: list[str] = []
    resolved: bool | None = None
    suite_exit: int | None = None
    grader_exit = 0
    with sandbox:
        evidence = sandbox.isolation_evidence
        applied_ok = True
        if patch.strip():
            with tempfile.TemporaryDirectory(prefix="fleet-patch-") as tmp:
                patch_file = Path(tmp) / "attempt.patch"
                patch_file.write_bytes(patch)
                sandbox.copy_in(patch_file, PATCH_IN_CONTAINER)
            applied = sandbox.execute(
                f"git apply --whitespace=nowarn {PATCH_IN_CONTAINER}",
                timeout=300)
            log_parts.append(applied["stdout"] + applied["stderr"])
            applied_ok = applied["exit_code"] == 0
            if not applied_ok:
                grader_exit = applied["exit_code"] or 1
                reason = "patch does not apply to a clean base checkout"
        if applied_ok:
            suite = sandbox.execute(command, timeout=timeout)
            log_parts.append(suite["stdout"] + suite["stderr"])
            suite_exit = suite["exit_code"]
            if suite_exit == 0:
                resolved = True
                reason = "repo test suite passes in the cluster image"
            elif suite_exit == 1:
                resolved = False
                reason = "repo test suite fails in the cluster image"
            else:
                grader_exit = suite_exit or 1
                reason = f"repo test suite did not complete (exit {suite_exit})"
    grade = {
        "attempt_id": attempt["attempt_id"],
        "task_id": attempt["task_id"],
        "run_id": "bench-" + uuid.uuid4().hex,
        "resolved": resolved,
        "reason": reason,
        "timestamp": utc(),
        "grader_exit_code": grader_exit,
        "suite_exit_code": suite_exit,
        "acceptance_command": command,
        "grader": "fleet_repo_suite_in_image",
        "cluster_id": row["cluster_id"],
        "sandbox_image": row["sandbox_image"],
        "staging_record_sha256": record["record_sha256"],
        "isolation_evidence": evidence,
        "transfer": "docker cp (no mounts)",
        "log": store.artifact("\n".join(log_parts).encode()),
        "reports": [],
    }
    if environment.get("manifest_sha256"):
        grade["environment_manifest_sha256"] = environment["manifest_sha256"]
    store.append("grades", grade)
    return grade
