"""Production isolation, SWE rehydration, oracle smoke, and Pair D gates.

Built for the Wave L-A pre-spend blockers recorded 2026-12-12. This
module is deliberately offline: it never downloads a dataset, image,
or package, never contacts a model or a serving endpoint, and never
reads a credential. Dataset records, image digests, serving metadata,
and serving argv are supplied by the caller. Grading-environment and
oracle-smoke commands run only through an injected runner, so tests
use fakes and the production driver decides when a real command is
allowed to execute. The one thing executed directly is local ``git``
against a copy the caller names (audit is read-only; pruning is the
explicit mutating operation).

Fail closed throughout: a missing field, an unrecognised argv
spelling, a red base suite, or a copy that still holds a future
object is a refusal, never an assumption.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import uuid
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from .isolation import docker_args
from .preflight import PAIR_D_RECIPE, preserve_thinking_provenance
from .serving import LOOPBACK_LOCAL_BASE_URL
from .store import canonical, sha

__all__ = [
    "IsolationError",
    "SWE_DATASET",
    "SWE_VERIFIED_REVISION",
    "SWE_GRADING_PINS",
    "WAVE_LA_SWE_CLUSTERS",
    "HIDDEN_SWE_FIELDS",
    "FLEET_GRADING_ENVIRONMENTS",
    "PAIR_D_FINGERPRINT_FIELDS",
    "parse_swe_records",
    "rehydrate_swe_tasks",
    "task_instance_map",
    "fold_swe_grade",
    "audit_git_copy",
    "prune_git_copy",
    "require_isolated_copy",
    "validate_swe_image_audit",
    "production_sandbox_gate",
    "require_production_sandbox",
    "grading_environment",
    "grading_env_build_plan",
    "execute_plan",
    "hash_pin_files",
    "task_environment",
    "oracle_smoke_fleet",
    "oracle_smoke_swe",
    "validate_pair_d_fingerprint",
]


class IsolationError(RuntimeError):
    """A production isolation gate refused. Zero spend is the remedy."""


_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_INSTANCE = re.compile(r"^[A-Za-z0-9_.-]+$")

# ------------------------------------------------------------------ SWE

SWE_DATASET = "princeton-nlp/SWE-bench_Verified"
# The bank's pinned Verified revision (leg 1 / leg 2, 2026-12-12).
SWE_VERIFIED_REVISION = "c104f840cc67f8b6eec6f759ebc8b2693d585d4a"
# manifests/versions.json grading pins, restated so a freeze built
# from this module carries them without re-typing at the call site.
SWE_GRADING_PINS = {
    "swebench": "5.0.2",
    "swebench_commit": "02e7a74ffd0b707aab73d203fe87bdc7c76afc8e",
    "tasks_commit": "3d07b464b7b311a0cbfb5ed5b2d8a3b96f84a33d",
}

# Wave L-A remainder SWE clusters (assignment positions 3, 6, 7, 9).
# A convenience expectation list, not a restriction: the parser
# accepts any expectations a later wave registers.
WAVE_LA_SWE_CLUSTERS = (
    {"cluster_id": "L-24", "instance_id": "django__django-16642",
     "repo": "django/django",
     "base_commit": "fbe850106b2e4b85f838219cb9e1df95fba6c164"},
    {"cluster_id": "L-22", "instance_id": "pydata__xarray-3305",
     "repo": "pydata/xarray",
     "base_commit": "69c7e01e5167a3137c285cb50d1978252bb8bcbf"},
    {"cluster_id": "L-21", "instance_id": "pytest-dev__pytest-5809",
     "repo": "pytest-dev/pytest",
     "base_commit": "8aba863a634f40560e25055d179220f0eefabe9a"},
    {"cluster_id": "L-23", "instance_id": "django__django-16661",
     "repo": "django/django",
     "base_commit": "d687febce5868545f99974d2499a91f81a32fef5"},
)

# Named so a record can state what was present and stripped. The
# parser is allowlist-based, so a hidden field nobody named here is
# stripped too; this set is for the audit record, not the mechanism.
HIDDEN_SWE_FIELDS = frozenset({
    "patch", "gold_patch", "test_patch", "FAIL_TO_PASS", "PASS_TO_PASS",
    "fail_to_pass", "pass_to_pass", "hints_text", "test_directives",
    "environment_setup_commit",
})

_PLACEHOLDER_PREFIXES = ("REHYDRATE_", "Benchmark-grade instance")


def parse_swe_records(payload: Any) -> list[dict[str, Any]]:
    """Parse supplied pinned-dataset records: a list of mappings, a
    ``{"records": [...]}`` mapping, or JSON / JSONL text or bytes.
    Nothing is fetched; the caller supplies bytes it already holds
    at the pinned revision."""
    if isinstance(payload, (bytes, bytearray)):
        payload = bytes(payload).decode("utf-8")
    if isinstance(payload, str):
        text = payload.strip()
        if not text:
            raise ValueError("no SWE records supplied")
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            payload = [json.loads(line) for line in text.splitlines()
                       if line.strip()]
    if isinstance(payload, Mapping):
        if "records" not in payload:
            raise ValueError("SWE record mapping must carry a 'records' list")
        payload = payload["records"]
    if not isinstance(payload, (list, tuple)) or not payload:
        raise ValueError("SWE records must be a non-empty list")
    records = []
    for record in payload:
        if not isinstance(record, Mapping):
            raise ValueError("every SWE record must be a mapping")
        records.append(dict(record))
    return records


def _validate_digest_image(image: Any, instance_id: str) -> str:
    if not isinstance(image, str) or not image.strip():
        raise ValueError(f"no solver image supplied for {instance_id}")
    image = image.strip()
    # docker_args is the harness's own digest rule; reuse it so the
    # freeze-time and run-time checks can never drift apart.
    docker_args(image, "preflight")
    name = image.split("@sha256:")[0]
    if name.endswith(":latest") or name == "latest":
        raise ValueError(
            f"solver image for {instance_id} must not be the :latest tag, "
            "even with a digest: pin the versioned name by digest")
    return image


def rehydrate_swe_tasks(
    records: Any,
    *,
    revision: str,
    expectations: Iterable[Mapping[str, Any]],
    images: Mapping[str, str],
    expected_revision: str = SWE_VERIFIED_REVISION,
) -> dict[str, Any]:
    """Rehydrate solver-visible SWE tasks from supplied pinned records.

    ``revision`` is the dataset revision the supplied records were
    read at; it must equal ``expected_revision`` exactly (the bank
    pin by default, so a different revision needs an explicit,
    recorded override at the call site). ``expectations`` names each
    cluster's instance and full base commit (and repo, checked when
    given); ``images`` maps instance_id to a digest-pinned image.

    Output tasks are allowlist-built: test patch, gold patch,
    FAIL_TO_PASS / PASS_TO_PASS, hints, and every other upstream
    field are absent by construction. ``instance_id`` is the SWE
    instance (``grading.py`` sends ``attempt.task_id`` as the SWE
    ``instance_id``), with the cluster carried separately, so attempt
    IDs mint from the instance and the mapping stays in the manifest.
    Extra supplied records (a whole dataset dump) are ignored;
    a missing, duplicated, or mismatched expected instance refuses.
    """
    if revision != expected_revision or not _COMMIT.match(str(revision)):
        raise ValueError(
            f"SWE records must be supplied at the pinned revision "
            f"{expected_revision}, not {revision!r}")
    expectations = [dict(e) for e in expectations]
    if not expectations:
        raise ValueError("rehydration requires at least one cluster expectation")
    clusters = [e.get("cluster_id") for e in expectations]
    instances = [e.get("instance_id") for e in expectations]
    if len(set(clusters)) != len(clusters) or None in clusters:
        raise ValueError("cluster expectations must name unique cluster_id values")
    if len(set(instances)) != len(instances) or None in instances:
        raise ValueError("cluster expectations must name unique instance_id values")

    by_instance: dict[str, dict[str, Any]] = {}
    wanted = set(instances)
    for record in parse_swe_records(records):
        instance = record.get("instance_id")
        if instance not in wanted:
            continue
        if instance in by_instance:
            raise ValueError(f"duplicate supplied record for {instance}")
        by_instance[instance] = record

    tasks, stripped = [], set()
    for expectation in expectations:
        cluster = expectation["cluster_id"]
        instance = expectation["instance_id"]
        base = expectation.get("base_commit")
        if not isinstance(instance, str) or not _INSTANCE.match(instance):
            raise ValueError(f"unsafe SWE instance_id {instance!r}")
        if not _COMMIT.match(str(base)):
            raise ValueError(f"{cluster} base_commit must be a full commit hash")
        record = by_instance.get(instance)
        if record is None:
            raise ValueError(
                f"no supplied record for {cluster} ({instance}) at {revision}")
        stripped |= HIDDEN_SWE_FIELDS & set(record)
        if record.get("base_commit") != base:
            raise ValueError(
                f"{cluster} ({instance}) base_commit mismatch: bank {base}, "
                f"pinned record {record.get('base_commit')!r}")
        repo = record.get("repo")
        if not isinstance(repo, str) or not _REPO.match(repo):
            raise ValueError(f"{instance} repo must be an owner/name slug")
        if expectation.get("repo") not in (None, repo):
            raise ValueError(
                f"{cluster} repo mismatch: bank {expectation['repo']}, "
                f"pinned record {repo}")
        problem = record.get("problem_statement")
        if not isinstance(problem, str) or not problem.strip():
            raise ValueError(f"{instance} has no problem statement at {revision}")
        if problem.strip().startswith(_PLACEHOLDER_PREFIXES):
            raise ValueError(
                f"{instance} problem statement is still a placeholder, "
                "not rehydrated issue text")
        tasks.append({
            "instance_id": instance,
            "cluster_id": cluster,
            "task_kind": "swebench",
            "repo": repo,
            "base_commit": base,
            "problem_statement": problem,
            "problem_statement_sha256": sha(problem.encode("utf-8")),
            "image": _validate_digest_image(images.get(instance), instance),
            "language": "python",
            "dataset": SWE_DATASET,
            "dataset_revision": revision,
            "swe_grading": dict(SWE_GRADING_PINS),
        })
    return {
        "tasks": tasks,
        "dataset": SWE_DATASET,
        "dataset_revision": revision,
        "task_instance_map": {t["cluster_id"]: t["instance_id"] for t in tasks},
        "instance_cluster_map": {t["instance_id"]: t["cluster_id"] for t in tasks},
        "hidden_fields_stripped": sorted(stripped),
    }


def task_instance_map(tasks: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """Cluster -> SWE instance for rehydrated tasks, fail-closed on
    a task missing either side or on a collision."""
    mapping: dict[str, str] = {}
    for task in tasks:
        cluster, instance = task.get("cluster_id"), task.get("instance_id")
        if not cluster or not instance:
            raise ValueError("every SWE task must carry cluster_id and instance_id")
        if cluster in mapping or instance in mapping.values():
            raise ValueError(f"SWE cluster/instance mapping collides at {cluster}")
        mapping[cluster] = instance
    return mapping


def fold_swe_grade(grade: Mapping[str, Any],
                   instance_cluster: Mapping[str, str]) -> dict[str, Any]:
    """Fold one hidden-test grade, consuming ``resolved`` directly.

    The SWE grader's verdict is its boolean. No suite exit code is
    invented, carried, or consulted: a record whose exit codes say
    one thing and whose ``resolved`` says another folds to
    ``resolved``. A non-boolean ``resolved`` or a non-zero grader
    exit refuses rather than folding an unknown as a result.
    """
    instance = grade.get("task_id") or grade.get("instance_id")
    if instance not in instance_cluster:
        raise ValueError(f"grade names unmapped SWE instance {instance!r}")
    if grade.get("grader_exit_code") not in (0, None):
        raise ValueError(
            f"grader exited {grade.get('grader_exit_code')} for {instance}; "
            "its report is not bound to a successful run")
    resolved = grade.get("resolved")
    if type(resolved) is not bool:
        raise ValueError(
            f"SWE grade for {instance} has no boolean resolved field "
            f"({resolved!r}); refusing to invent one")
    return {
        "attempt_id": grade.get("attempt_id"),
        "cluster_id": instance_cluster[instance],
        "instance_id": instance,
        "task_id": instance,
        "resolved": resolved,
        "accepted": resolved,
        "acceptance": "swe_bench_hidden_tests",
        "grader": "swebench",
        "run_id": grade.get("run_id"),
    }


# ------------------------------------------------------- git copy audit

_GIT_LEFTOVERS = ("FETCH_HEAD", "ORIG_HEAD", "MERGE_HEAD",
                  "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG",
                  "rebase-merge", "rebase-apply", "sequencer")


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env.update({"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_TERMINAL_PROMPT": "0"})
    return env


def _git(path: Path, *args: str, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-c", f"safe.directory={path}", "-C", str(path), *args],
        capture_output=True, text=True, timeout=300, env=_git_env(),
        check=check)


def _lines(result: subprocess.CompletedProcess) -> list[str]:
    return [line for line in result.stdout.splitlines() if line.strip()]


def _seal(record: dict[str, Any]) -> dict[str, Any]:
    record["record_sha256"] = sha(canonical(
        {k: v for k, v in record.items() if k != "record_sha256"}))
    return record


def audit_git_copy(path: str | Path, base_commit: str, *,
                   write_probe: bool = False) -> dict[str, Any]:
    """Audit one staged fleet copy for future-history leakage.

    HEAD-plus-clean is not isolation: a full clone detached at the
    base still holds later branches, tags, reflogs, and unreachable
    objects a solver can read. This audit fails on any remote, any
    ref at all, any reflog, leftover HEAD files, shared object
    alternates, submodule git dirs, annotated-tag objects, and --
    the load-bearing check -- any commit object in the object store
    that is not an ancestor of the base, reachable or not.

    Read-only unless ``write_probe`` is set (create and remove one
    probe file, then re-check cleanliness). Returns a sealed record;
    ``ok`` is False with named failures rather than raising, so a
    driver can record all 24 copies in one pass.
    """
    path = Path(path)
    failures: list[str] = []
    details: dict[str, Any] = {"path": str(path), "base_commit": base_commit}
    if not _COMMIT.match(str(base_commit)):
        raise ValueError("base_commit must be a full commit hash")
    git_dir = path / ".git"
    if not path.is_dir() or not git_dir.is_dir():
        # A .git file is a linked worktree: its objects and refs live
        # in another repository the solver could walk to.
        return _seal({**details, "ok": False, "failures": [
            "copy is missing or is not a standalone git directory"]})

    head = _git(path, "rev-parse", "HEAD")
    details["head"] = head.stdout.strip() or None
    if head.returncode or details["head"] != base_commit:
        failures.append(f"HEAD is {details['head']!r}, not the base commit")
    if _git(path, "symbolic-ref", "-q", "HEAD").returncode == 0:
        failures.append("HEAD is on a branch, not detached at the base")
    status = _git(path, "status", "--porcelain=v1", "--untracked-files=all")
    details["status_porcelain"] = status.stdout
    if status.returncode or status.stdout.strip():
        failures.append("working tree is not clean")

    details["remotes"] = _lines(_git(path, "remote"))
    if details["remotes"]:
        failures.append(f"remotes present: {details['remotes']}")
    details["refs"] = _lines(_git(
        path, "for-each-ref", "--format=%(refname) %(objectname)"))
    if details["refs"]:
        failures.append(f"refs present: {details['refs']}")
    logs = git_dir / "logs"
    details["reflogs"] = sorted(
        p.relative_to(git_dir).as_posix() for p in logs.rglob("*")
        if p.is_file()) if logs.is_dir() else []
    if details["reflogs"]:
        failures.append(f"reflogs present: {details['reflogs']}")
    details["leftovers"] = [n for n in _GIT_LEFTOVERS if (git_dir / n).exists()]
    if details["leftovers"]:
        failures.append(f"git leftover state present: {details['leftovers']}")
    if (git_dir / "objects" / "info" / "alternates").exists():
        failures.append("object alternates share another repository's store")
    if (git_dir / "modules").exists():
        failures.append("submodule git directories present (unaudited history)")
    config = _lines(_git(path, "config", "--local", "--list"))
    forbidden = [c for c in config
                 if c.split("=", 1)[0].startswith(("remote.", "branch.",
                                                    "submodule."))]
    details["forbidden_config"] = forbidden
    if forbidden:
        failures.append(f"remote/branch/submodule config present: {forbidden}")
    sibling = path.parent / (path.name + ".workflow")
    details["workflow_sibling_present"] = sibling.exists()
    if sibling.exists():
        failures.append("stale workflow sibling tree already staged")

    ancestors = set(_lines(_git(path, "rev-list", base_commit)))
    commits, tags = [], []
    batch = _git(path, "cat-file", "--batch-all-objects",
                 "--batch-check=%(objectname) %(objecttype)")
    if batch.returncode:
        failures.append("object store could not be enumerated")
    for line in _lines(batch):
        oid, _, kind = line.partition(" ")
        if kind.strip() == "commit":
            commits.append(oid)
        elif kind.strip() == "tag":
            tags.append(oid)
    details["commit_objects"] = len(commits)
    details["ancestor_commits"] = len(ancestors)
    details["non_ancestor_commits"] = sorted(set(commits) - ancestors)
    details["tag_objects"] = sorted(tags)
    details["shallow"] = (git_dir / "shallow").exists()
    if base_commit not in ancestors:
        failures.append("base commit is not in the copy's history")
    if details["non_ancestor_commits"]:
        failures.append(
            "commit objects not ancestral to the base (future or "
            f"side history): {details['non_ancestor_commits']}")
    if tags:
        failures.append(f"annotated-tag objects present: {sorted(tags)}")

    if write_probe and not failures:
        probe = path / ".isolation-write-probe"
        try:
            probe.write_text("probe\n")
            probe.unlink()
            details["write_probe"] = "ok"
        except OSError as exc:
            details["write_probe"] = f"failed: {exc}"
            failures.append("copy is not writable by the attempt")
        if _git(path, "status", "--porcelain").stdout.strip():
            failures.append("working tree not clean after the write probe")
    return _seal({**details, "ok": not failures, "failures": failures})


def prune_git_copy(path: str | Path, base_commit: str) -> dict[str, Any]:
    """Prune a staged copy to the base history, then audit it.

    Refuses a dirty copy (pruning must never destroy attempt work).
    Detaches at the base with reflogs off, removes remotes, every
    ref, reflogs, and leftover state, expires and garbage-collects
    unreachable objects now, and raises unless the result passes
    :func:`audit_git_copy` -- a prune that leaves a future object
    behind is a failure, not a staged copy.
    """
    path = Path(path)
    if not _COMMIT.match(str(base_commit)):
        raise ValueError("base_commit must be a full commit hash")
    if not (path / ".git").is_dir():
        raise IsolationError(f"{path} is not a standalone git directory")
    if _git(path, "status", "--porcelain=v1",
            "--untracked-files=all").stdout.strip():
        raise IsolationError(f"refusing to prune dirty copy {path}")
    if _git(path, "cat-file", "-e", f"{base_commit}^{{commit}}").returncode:
        raise IsolationError(f"base commit {base_commit} is not in {path}")
    _git(path, "config", "core.logAllRefUpdates", "false", check=True)
    _git(path, "checkout", "-q", "--detach", base_commit, check=True)
    for remote in _lines(_git(path, "remote")):
        _git(path, "remote", "remove", remote, check=True)
    for line in _lines(_git(path, "for-each-ref", "--format=%(refname)")):
        _git(path, "update-ref", "-d", line.strip(), check=True)
    for entry in _lines(_git(path, "config", "--local", "--list")):
        key = entry.split("=", 1)[0]
        if key.startswith(("branch.", "submodule.")) and key.count(".") >= 2:
            _git(path, "config", "--remove-section", key.rsplit(".", 1)[0])
    git_dir = path / ".git"
    shutil.rmtree(git_dir / "logs", ignore_errors=True)
    for name in _GIT_LEFTOVERS:
        target = git_dir / name
        shutil.rmtree(target, ignore_errors=True) if target.is_dir() \
            else target.unlink(missing_ok=True)
    _git(path, "reflog", "expire", "--expire=now", "--all")
    _git(path, "gc", "--prune=now", "-q", check=True)
    _git(path, "prune", "--expire=now")
    shutil.rmtree(git_dir / "logs", ignore_errors=True)
    (git_dir / "ORIG_HEAD").unlink(missing_ok=True)
    record = audit_git_copy(path, base_commit)
    if not record["ok"]:
        raise IsolationError(
            f"pruned copy {path} still fails isolation: {record['failures']}")
    return record


def require_isolated_copy(path: str | Path, base_commit: str, **kw: Any) -> dict[str, Any]:
    record = audit_git_copy(path, base_commit, **kw)
    if not record["ok"]:
        raise IsolationError(
            f"copy {path} is not isolated: {record['failures']}")
    return record


def validate_swe_image_audit(task: Mapping[str, Any],
                             probe: Mapping[str, Any]) -> dict[str, Any]:
    """Gate a supplied in-image probe record for one SWE task.

    ``validate_live`` only inspects image existence; this is the
    hidden-material audit shape. The driver runs the probe inside
    the digest-pinned image (HEAD, status, refs, remotes, reflogs,
    non-ancestor commits, test/gold patch presence) and supplies
    the record; every field must be present and clean here.
    """
    failures = []
    image = task.get("image", "")
    try:
        _validate_digest_image(image, str(task.get("instance_id")))
    except ValueError as exc:
        failures.append(str(exc))
    if probe.get("image") != image:
        failures.append("probe was not taken in the task's pinned image")
    if probe.get("head") != task.get("base_commit"):
        failures.append("image HEAD is not the task base commit")
    if probe.get("status_porcelain") != "":
        failures.append("image checkout is not clean")
    for field in ("refs", "remotes", "reflogs", "non_ancestor_commits"):
        if probe.get(field) != []:
            failures.append(f"image {field} not proven empty: {probe.get(field)!r}")
    for field in ("test_patch_present", "gold_patch_present",
                  "hidden_tests_present"):
        if probe.get(field) is not False:
            failures.append(f"image {field} not proven absent")
    return _seal({"instance_id": task.get("instance_id"), "image": image,
                  "ok": not failures, "failures": failures})


# ------------------------------------------------- production sandbox

_ALLOWED_MOUNTS = {"/testbed", "/workflow"}


def _evidence_failures(evidence: Any) -> list[str]:
    """Real container / mount-namespace evidence, not self-asserted
    booleans. This checks the record's shape and consistency;
    producing it from ``docker inspect`` or the namespace itself is
    the driver's job, and a record it cannot produce is a refusal."""
    if not isinstance(evidence, Mapping):
        return ["no container/namespace evidence record supplied"]
    failures = []
    mounts = evidence.get("mounts")
    if not isinstance(mounts, list):
        failures.append("evidence must list mounts")
        mounts = []
    for mount in mounts:
        if isinstance(mount, Mapping) and mount.get("type") == "tmpfs" \
                and mount.get("destination") == "/tmp":
            continue  # Decision 72 capped tmpfs; no host filesystem
        if not isinstance(mount, Mapping) \
                or mount.get("destination") not in _ALLOWED_MOUNTS:
            failures.append(f"mount outside the attempt trees: {mount!r}")
        elif str(mount.get("source", "")) in ("", "/", str(Path.home())):
            failures.append(f"mount exposes the host filesystem: {mount!r}")
    kind = evidence.get("kind")
    if kind == "container":
        if not re.fullmatch(r"[0-9a-f]{12,64}", str(evidence.get("container_id", ""))):
            failures.append("container evidence has no container_id")
        try:
            _validate_digest_image(evidence.get("image"), "sandbox")
        except ValueError as exc:
            failures.append(str(exc))
        if evidence.get("network_mode") != "none":
            failures.append("container network_mode is not none")
        if "ALL" not in (evidence.get("cap_drop") or []):
            failures.append("container does not drop ALL capabilities")
        if "no-new-privileges" not in " ".join(
                str(s) for s in (evidence.get("security_opt") or [])):
            failures.append("container lacks no-new-privileges")
    elif kind == "mount_namespace":
        for field in ("mount_namespace_id", "host_mount_namespace_id"):
            if not str(evidence.get(field, "")).strip():
                failures.append(f"namespace evidence has no {field}")
        if evidence.get("mount_namespace_id") == \
                evidence.get("host_mount_namespace_id"):
            failures.append("attempt shares the host mount namespace")
        if evidence.get("private_propagation") is not True:
            failures.append("mount propagation is not private")
        if evidence.get("network") != "none":
            failures.append("namespace network is not none")
        visible = evidence.get("visible_roots")
        if not isinstance(visible, list) or not set(visible) <= _ALLOWED_MOUNTS:
            failures.append(f"namespace visible_roots not confined: {visible!r}")
    else:
        failures.append(f"unrecognised isolation evidence kind {kind!r}")
    return failures


def production_sandbox_gate(details: Mapping[str, Any] | str,
                            evidence: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Refuse DirectorySandbox for production without real isolation.

    A directory copy is an unisolated host process: sibling copies,
    source clones, the harness, and the records are all reachable
    (Wave L-0 saw a filesystem-wide ``find /``), which does not
    satisfy "no copy visible to another" -- least of all where the
    target repo is the benchmark itself at an old base. Prompt
    wording and transcript audit are detection, not isolation, and
    no amendment bypass lives in this code. The digest-pinned,
    network-none, mount-free Docker sandbox passes on its details.
    """
    if isinstance(details, str):
        details = {"sandbox": details}
    kind = details.get("sandbox")
    unisolated = kind == "directory" or str(
        details.get("network", "")).startswith("unisolated")
    if unisolated:
        failures = _evidence_failures(evidence)
        return _seal({
            "sandbox": kind or "directory", "ok": not failures,
            "failures": failures or [],
            "basis": "container/namespace evidence" if not failures else
                     "DirectorySandbox is an unisolated host process"})
    failures = []
    if details.get("network") != "none":
        failures.append("sandbox network is not none")
    mounts = details.get("mounts")
    if not isinstance(mounts, list) or any(
            not isinstance(m, Mapping) or m.get("type") != "tmpfs"
            or m.get("destination") != "/tmp" for m in mounts):
        failures.append("docker sandbox host mounts are not proven empty "
                        "(only the capped /tmp tmpfs is allowed)")
    try:
        _validate_digest_image(details.get("image"), "sandbox")
    except ValueError as exc:
        failures.append(str(exc))
    return _seal({"sandbox": kind or "docker", "ok": not failures,
                  "failures": failures, "basis": "digest-pinned docker sandbox"})


def require_production_sandbox(details: Mapping[str, Any] | str,
                               evidence: Mapping[str, Any] | None = None) -> dict[str, Any]:
    record = production_sandbox_gate(details, evidence)
    if not record["ok"]:
        raise IsolationError(
            f"production sandbox refused ({record['basis']}): {record['failures']}")
    return record


# ------------------------------------------- grading envs / oracle smoke

# Leg 2 table, 2026-12-12. Acceptance commands are pinned here so a
# freeze states the choice (notably the evaluator: pytest for L-0
# continuity where its CI uses unittest, and the benchmark's
# maintained suite rather than raw pytest over archival opt-ins).
FLEET_GRADING_ENVIRONMENTS: dict[str, dict[str, Any]] = {
    "electrohire/spec-kit-evaluator": {
        "python": "3.12",
        "pin_files": ["requirements/ci.txt"],
        "requirements": "requirements/ci.txt",
        "require_hashes": True,
        "system_probes": ["bash", "jq", "pwsh"],
        "acceptance_command": "python -m pytest tests -q",
        "notes": "L-0 continuity; repo CI itself uses unittest",
    },
    "electrohire/spec-kit-aee": {
        "python": "3.12",
        "pin_files": ["requirements/dev.txt"],
        "requirements": "requirements/dev.txt",
        "require_hashes": True,
        "system_probes": [],
        "acceptance_command": "python -m pytest tests -q",
        "notes": "",
    },
    "electrohire/spec-kit-aee-benchmark": {
        "python": "3.12",
        "pin_files": ["pyproject.toml", "uv.lock"],
        "requirements": None,
        "require_hashes": False,
        "uv_sync_locked": True,
        "system_probes": [],
        "acceptance_command": "python scripts/check_active_harness.py",
        "notes": "maintained CI suite; raw pytest tests includes archival opt-ins",
    },
    "electrohire/applied-epistemic-engineering": {
        "python": "3.12",
        "pin_files": ["requirements/ci.txt"],
        "requirements": "requirements/ci.txt",
        "require_hashes": True,
        "system_probes": [],
        "pythonpath": "src",
        "acceptance_command": "python -m pytest -q",
        "notes": "PYTHONPATH=src",
    },
}

# Injected command runner: (argv, cwd=, env=, timeout=) -> a mapping
# with exit_code/stdout/stderr or a CompletedProcess-like object.
Runner = Callable[..., Any]


# L-10 is the one fleet cluster whose base carries no pinned
# environment.  Its acceptance definition is not restated here:
# tools/fleet_images/manifest-lb.json is the sole definition (owner
# Decisions 38 lock, 39 image stub, 40 exact base-red deselect), and
# this module consumes and hash-checks that manifest, failing closed
# on any drift.  The stub stays image-only; nothing here copies it
# into a host environment or reads credential machinery.
L10_REPO = "AXIOVEX/glossa-lab"
L10_BASE_RED_DESELECT = "tests/test_aee_core.py::test_score_dict_shape"
_DEFAULT_FLEET_MANIFEST = (Path(__file__).resolve().parents[2]
                           / "tools" / "fleet_images" / "manifest-lb.json")


def _l10_environment(manifest_path: str | Path | None) -> dict[str, Any]:
    path = Path(manifest_path) if manifest_path else _DEFAULT_FLEET_MANIFEST
    if not path.is_file():
        raise ValueError(
            f"L-10 fleet manifest missing at {path}; refusing to grade "
            f"{L10_REPO} without its sole acceptance definition")
    raw = path.read_bytes()
    try:
        manifest = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"L-10 fleet manifest is not JSON: {exc}") from exc
    rows = [c for c in manifest.get("clusters", [])
            if isinstance(c, Mapping) and c.get("cluster") == "L-10"]
    if manifest.get("wave") != "lb" or len(rows) != 1:
        raise ValueError("L-10 manifest must be the L-B manifest with "
                         "exactly one L-10 cluster")
    row = rows[0]
    if row.get("repo") != L10_REPO or not _COMMIT.match(
            str(row.get("base_commit"))):
        raise ValueError("L-10 manifest row must name AXIOVEX/glossa-lab "
                         "at a full base commit")
    env = row.get("environment")
    if not isinstance(env, Mapping) or not str(
            env.get("acceptance_command", "")).strip():
        raise ValueError("L-10 manifest row carries no acceptance command")
    if sorted(row.get("pin_files", {})) != sorted(env.get("pin_files", [])) \
            or not all(_SHA256.match(str(h))
                       for h in row.get("pin_files", {}).values()):
        raise ValueError("L-10 pin files drift from the manifest environment")
    lock, stub, deselect = (row.get("operator_lock"), row.get("image_stub"),
                            row.get("base_red_deselect"))
    if not all(isinstance(x, Mapping) for x in (lock, stub, deselect)):
        raise ValueError("L-10 requires its Decision 38 lock, Decision 39 "
                         "image stub, and Decision 40 deselect declaration")
    for label, name, digest in (
            ("operator lock", lock.get("file"), lock.get("sha256")),
            ("lock inputs", lock.get("inputs_file"), lock.get("inputs_sha256")),
            ("image stub", stub.get("file"), stub.get("sha256"))):
        target = path.parent / str(name)
        if not name or Path(str(name)).name != name or not target.is_file() \
                or sha(target.read_bytes()) != digest:
            raise ValueError(f"L-10 {label} missing or hash drift")
    if b"--hash=sha256:" not in (path.parent / lock["file"]).read_bytes() \
            or env.get("require_hashes") is not True \
            or env.get("requirements") is not None:
        raise ValueError("L-10 Decision 38 lock must be the hash-pinned "
                         "requirements source, deps only")
    if stub.get("module") != "dynamic_credentials":
        raise ValueError("L-10 Decision 39 stub must be dynamic_credentials")
    if deselect.get("nodeid") != L10_BASE_RED_DESELECT or re.findall(
            r"--deselect[= ](\S+)", env["acceptance_command"]) != [
            L10_BASE_RED_DESELECT]:
        raise ValueError("L-10 acceptance must deselect exactly "
                         f"{L10_BASE_RED_DESELECT} and nothing else "
                         "(Decision 40, identical for every arm)")
    deviations = [d for d in manifest.get("known_deviations", [])
                  if isinstance(d, str) and d.startswith("L-10 (Decision ")]
    if sorted(d.split(")")[0] for d in deviations) != [
            "L-10 (Decision 38", "L-10 (Decision 39", "L-10 (Decision 40"]:
        raise ValueError("L-10 manifest must record exactly the Decision "
                         "38/39/40 deviations")
    result = deepcopy(dict(env))
    result.update({
        "cluster_id": "L-10", "repo": L10_REPO,
        "base_commit": row["base_commit"],
        "pin_file_sha256": deepcopy(row["pin_files"]),
        "operator_lock": deepcopy(dict(lock)),
        "image_stub": deepcopy(dict(stub)),
        "base_red_deselect": deepcopy(dict(deselect)),
        "known_deviations": deviations,
        "manifest": "tools/fleet_images/manifest-lb.json",
        "manifest_sha256": sha(raw),
        "same_all_arms": True,
    })
    return result


def grading_environment(repo: str, *,
                        fleet_manifest: str | Path | None = None) -> dict[str, Any]:
    if repo == L10_REPO:
        return _l10_environment(fleet_manifest)
    if repo not in FLEET_GRADING_ENVIRONMENTS:
        raise ValueError(
            f"no pinned grading environment for {repo!r}; refusing to "
            "grade it under another repo's PATH")
    return deepcopy(FLEET_GRADING_ENVIRONMENTS[repo])


def _run_injected(runner: Runner, argv: Sequence[str], *, cwd: str,
                  env: Mapping[str, str] | None = None,
                  timeout: int = 1800) -> dict[str, Any]:
    try:
        # Step envs are overrides; a runner must never receive a
        # bare PATH-only environment missing HOME and friends.
        result = runner(list(argv), cwd=cwd,
                        env={**os.environ, **env} if env else None,
                        timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"argv": list(argv), "exit_code": None, "stdout": "",
                "stderr": "", "timed_out": True}
    if isinstance(result, Mapping):
        code = result.get("exit_code", result.get("returncode"))
        out, err = result.get("stdout", ""), result.get("stderr", "")
    else:
        code, out, err = result.returncode, result.stdout, result.stderr
    decode = lambda v: v.decode("utf-8", "replace") if isinstance(v, bytes) else str(v or "")
    return {"argv": list(argv), "exit_code": code, "stdout": decode(out),
            "stderr": decode(err), "timed_out": False}


def grading_env_build_plan(repo: str, base_commit: str, checkout: str | Path,
                           env_dir: str | Path) -> dict[str, Any]:
    """Per-repo environment build as data. The environment lives
    outside every arm copy and outside the grading checkout; the
    checkout must prove itself clean at the base before anything is
    installed from its pins. Never one store-wide PATH: Wave L-0
    stamped non-definitive rows that way, and ``grade_store`` skips
    already-graded attempts."""
    spec = grading_environment(repo)
    if spec.get("operator_lock"):
        raise ValueError(
            "L-10 has no host grading environment: its Decision 39 stub "
            "is image-only, so grading runs in the digest-pinned "
            "per-cluster image, never a host venv")
    if not _COMMIT.match(str(base_commit)):
        raise ValueError("base_commit must be a full commit hash")
    checkout, env_dir = Path(checkout), Path(env_dir)
    if not checkout.is_absolute() or not env_dir.is_absolute():
        raise ValueError("grading checkout and env_dir must be absolute paths")
    if env_dir == checkout or checkout in env_dir.parents:
        raise ValueError("grading environment must live outside the checkout/copy")
    steps: list[dict[str, Any]] = [
        {"argv": ["git", "-C", str(checkout), "rev-parse", "HEAD"],
         "cwd": str(checkout), "expect_stdout": base_commit},
        {"argv": ["git", "-C", str(checkout), "status", "--porcelain"],
         "cwd": str(checkout), "expect_stdout": ""},
    ]
    for probe in spec["system_probes"]:
        # Recorded, not fatal: the oracle smoke is what proves the
        # suite can actually run here.
        steps.append({"argv": [probe, "--version"], "cwd": str(checkout),
                      "required": False})
    if spec.get("uv_sync_locked"):
        steps.append({
            "argv": ["uv", "sync", "--locked", "--group", "dev"],
            "cwd": str(checkout),
            "env": {"UV_PROJECT_ENVIRONMENT": str(env_dir),
                    "UV_PYTHON": spec["python"]}})
    else:
        steps.append({"argv": [f"python{spec['python']}", "-m", "venv",
                               str(env_dir)], "cwd": str(checkout)})
        install = [str(env_dir / "bin" / "python"), "-m", "pip", "install"]
        if spec["require_hashes"]:
            install.append("--require-hashes")
        install += ["-r", str(checkout / spec["requirements"])]
        steps.append({"argv": install, "cwd": str(checkout)})
    steps.append({"argv": [str(env_dir / "bin" / "python"), "--version"],
                  "cwd": str(checkout)})
    steps.append({"argv": [str(env_dir / "bin" / "python"), "-m", "pip",
                           "list", "--format=freeze"], "cwd": str(checkout),
                  "required": False})
    return {"repo": repo, "base_commit": base_commit,
            "checkout": str(checkout), "env_dir": str(env_dir),
            "environment": spec, "steps": steps, "model_calls": 0}


def execute_plan(plan: Mapping[str, Any], *, runner: Runner,
                 timeout: int = 1800) -> dict[str, Any]:
    """Run a build plan through the injected runner, stopping at the
    first required failure or unmet stdout expectation."""
    results, failures = [], []
    for step in plan["steps"]:
        result = _run_injected(runner, step["argv"], cwd=step["cwd"],
                               env=step.get("env"), timeout=timeout)
        results.append(result)
        if step.get("required", True) is False:
            continue
        if result["exit_code"] != 0:
            failures.append(f"step failed ({result['exit_code']}): {step['argv']}")
            break
        if "expect_stdout" in step \
                and result["stdout"].strip() != step["expect_stdout"]:
            failures.append(
                f"step {step['argv']} printed {result['stdout'].strip()!r}, "
                f"expected {step['expect_stdout']!r}")
            break
    return _seal({"repo": plan.get("repo"), "base_commit": plan.get("base_commit"),
                  "env_dir": plan.get("env_dir"), "ok": not failures,
                  "failures": failures, "steps_run": len(results),
                  "steps_total": len(plan["steps"]), "results": results,
                  "model_calls": 0})


def hash_pin_files(checkout: str | Path, repo: str) -> dict[str, str]:
    """SHA-256 of the pin files the environment was built from."""
    hashes = {}
    for name in grading_environment(repo)["pin_files"]:
        path = Path(checkout) / name
        if not path.is_file():
            raise ValueError(f"pin file {name} missing from {checkout}")
        hashes[name] = sha(path.read_bytes())
    return hashes


def task_environment(repo: str, checkout: str | Path,
                     env_dir: str | Path) -> dict[str, str]:
    """Per-task environment overrides: that repo's own environment
    first on PATH. Grading uses it, and the solver should too --
    Wave L-0's global harness PATH left Arm C unable to collect its
    own verifier on L-17."""
    spec = grading_environment(repo)
    checkout, env_dir = Path(checkout), Path(env_dir)
    env = {"PATH": f"{env_dir / 'bin'}:{os.environ.get('PATH', '')}",
           "VIRTUAL_ENV": str(env_dir)}
    if spec.get("pythonpath"):
        env["PYTHONPATH"] = str(checkout / spec["pythonpath"])
    return env


def oracle_smoke_fleet(repo: str, checkout: str | Path, env_dir: str | Path,
                       *, runner: Runner, base_commit: str,
                       timeout: int = 1800) -> dict[str, Any]:
    """Zero-model test-oracle smoke for one fleet cluster.

    The empty patch on a clean base checkout, under that repo's own
    environment first on PATH. The gate is base exit 0: a red base
    is a broken acceptance oracle even when its verdict is
    definitive, and a suite that does not complete (exit other than
    0/1, or a timeout) leaves ``resolved`` unknown.
    """
    spec = grading_environment(repo)
    if spec.get("operator_lock"):
        raise ValueError(
            "L-10 oracle runs in its digest-pinned per-cluster image "
            "(Decision 39 stub is image-only), not a host environment")
    checkout, env_dir = Path(checkout), Path(env_dir)
    record: dict[str, Any] = {
        "kind": "fleet_oracle_smoke", "repo": repo, "base_commit": base_commit,
        "checkout": str(checkout), "env_dir": str(env_dir),
        "acceptance_command": spec["acceptance_command"],
        "patch": "empty", "model_calls": 0, "resolved": None,
        "suite_exit_code": None, "failures": []}
    head = _run_injected(runner, ["git", "-C", str(checkout), "rev-parse", "HEAD"],
                         cwd=str(checkout), timeout=60)
    status = _run_injected(runner, ["git", "-C", str(checkout), "status",
                                    "--porcelain"], cwd=str(checkout), timeout=60)
    if head["stdout"].strip() != base_commit or status["stdout"].strip():
        record["failures"].append("smoke checkout is not a clean base checkout")
        return _seal({**record, "ok": False})
    suite = _run_injected(runner, shlex.split(spec["acceptance_command"]),
                          cwd=str(checkout),
                          env=task_environment(repo, checkout, env_dir),
                          timeout=timeout)
    record["suite"] = suite
    record["suite_exit_code"] = suite["exit_code"]
    if suite["timed_out"]:
        record["failures"].append(f"base suite timed out at {timeout}s")
    elif suite["exit_code"] == 0:
        record["resolved"] = True
    elif suite["exit_code"] == 1:
        record["resolved"] = False
        record["failures"].append(
            "base suite is red: a broken acceptance oracle, not a gate pass")
    else:
        record["failures"].append(
            f"base suite did not complete (exit {suite['exit_code']})")
    return _seal({**record, "ok": not record["failures"]})


def oracle_smoke_swe(task: Mapping[str, Any], working_dir: str | Path,
                     task_repo: str | Path, *, runner: Runner,
                     run_id: str | None = None,
                     timeout: int = 7200) -> dict[str, Any]:
    """Zero-model SWE oracle smoke: an empty prediction through the
    upstream hidden grader, expecting a bound ``resolved=false``.

    Mirrors ``grading.py``'s command exactly. The working directory
    must be fresh, so no stale report can bind; conflicting reports
    refuse; no gold patch appears anywhere in this path.
    """
    instance = task["instance_id"]
    _validate_digest_image(task.get("image"), instance)
    working = Path(working_dir)
    if working.exists() and any(working.iterdir()):
        raise ValueError(f"SWE smoke directory {working} is not fresh")
    working.mkdir(parents=True, exist_ok=True)
    run_id = run_id or "smoke-" + uuid.uuid4().hex
    prediction = working / "predictions.jsonl"
    prediction.write_bytes(canonical({
        "instance_id": instance, "model_name_or_path": "benchmark-agent",
        "model_patch": ""}) + b"\n")
    command = ["swebench", "eval", "verified", "-p", str(prediction.resolve()),
               "--run-id", run_id, "--task-repo", str(Path(task_repo).resolve()),
               "-i", instance, "-j", "1"]
    result = _run_injected(runner, command, cwd=str(working), timeout=timeout)
    values, reports = set(), []
    for path in sorted(working.rglob("report.json")):
        data = json.loads(path.read_text())
        reports.append(str(path))
        value = data.get(instance, {}).get("resolved")
        if type(value) is bool:
            values.add(value)
    failures = []
    if result["timed_out"] or result["exit_code"] != 0:
        failures.append(f"grader did not exit 0 ({result['exit_code']})")
    if len(values) > 1:
        failures.append("conflicting grader reports for the instance")
    resolved = values.pop() if len(values) == 1 else None
    if resolved is None and not failures:
        failures.append("no bound resolved field in the grader report")
    if resolved is True:
        failures.append("empty prediction resolved: the hidden oracle is broken")
    return _seal({
        "kind": "swe_oracle_smoke", "instance_id": instance,
        "cluster_id": task.get("cluster_id"), "run_id": run_id,
        "command": command, "grader_exit_code": result["exit_code"],
        "resolved": resolved, "reports": reports, "patch": "empty",
        "model_calls": 0, "ok": not failures, "failures": failures})


# -------------------------------------------------------- Pair D gate

# The ten PAIR_D_RECIPE fields plus parallel: Wave L-0's gate checked
# ten and not parallel, so a multi-slot server would have been
# admitted. 11/11 is the bar; the endpoint is checked alongside.
PAIR_D_FINGERPRINT_FIELDS = tuple(PAIR_D_RECIPE) + ("parallel",)

_ARGV_FLAGS = {
    "--alias": "alias",
    "-m": "model_path", "--model": "model_path",
    "-c": "context_size", "--ctx-size": "context_size",
    "-np": "parallel", "--parallel": "parallel",
    "--host": "host", "--port": "port",
    "--max-input-tokens": "max_input_tokens",
    "--max-output-tokens": "max_output_tokens",
    "--chat-template-kwargs": "chat_template_kwargs",
}
_INT_FIELDS = {"context_size", "parallel", "port",
               "max_input_tokens", "max_output_tokens"}


def _parse_argv(argv: Sequence[str]) -> dict[str, Any]:
    """Extract the fingerprint fields an argv spells explicitly.

    Only the spellings above are recognised; an unrecognised spelling
    leaves the field absent and the gate refuses, which is the safe
    direction. A repeated flag with a different value is recorded
    as a conflict, never last-wins.
    """
    found: dict[str, Any] = {}
    tokens = [str(t) for t in argv]
    i = 0
    while i < len(tokens):
        token = tokens[i]
        flag, eq, inline = token.partition("=")
        if flag in ("--grammar", "--grammar-file", "--json-schema",
                    "--json-schema-file"):
            found["grammar"] = True
            i += 1 if eq else 2
            continue
        if flag in ("--preserve-thinking", "--reasoning-preserve"):
            found["preserve_thinking"] = \
                inline.lower() not in ("false", "0", "no") if eq else True
            i += 1
            continue
        if flag == "--no-preserve-thinking":
            found["preserve_thinking"] = False
            i += 1
            continue
        field = _ARGV_FLAGS.get(flag)
        if field is None:
            i += 1
            continue
        value = inline if eq else (tokens[i + 1] if i + 1 < len(tokens) else "")
        i += 1 if eq else 2
        if field in _INT_FIELDS:
            try:
                value = int(value)
            except ValueError:
                value = f"unparseable:{value}"
        if field in found and found[field] != value:
            found.setdefault("conflicts", []).append(field)
        else:
            found[field] = value
    kwargs = found.pop("chat_template_kwargs", None)
    if kwargs:
        try:
            parsed = json.loads(kwargs)
        except json.JSONDecodeError:
            parsed = {}
        if isinstance(parsed, dict) and "preserve_thinking" in parsed:
            found.setdefault("preserve_thinking", parsed["preserve_thinking"])
    if "model_path" in found:
        found["weights_file"] = Path(str(found["model_path"])).name
    return found


def validate_pair_d_fingerprint(
    metadata: Mapping[str, Any] | None,
    argv: Sequence[str] = (),
    *,
    endpoint: str = LOOPBACK_LOCAL_BASE_URL,
    request_config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Pure 11/11 Pair D validator over supplied metadata and argv.

    ``metadata`` is what the driver read from the server itself
    (``/v1/models``, ``/props``, the hash of the server-loaded model
    path) in PAIR_D_RECIPE field names, plus ``endpoint`` and, when
    the server exposes it, ``server_slots``. ``argv`` is the argv of
    the process listening on the serving port, bound to that PID by
    the driver. Parallel must be explicit in argv and equal 1; any
    argv field that contradicts the metadata fails that check.
    ``preserve_thinking`` is derived only from ``request_config``
    (the freeze config LocalProvider sends, Decision 64): a bare
    metadata/serve true, or its absence in argv, is not proof, while
    an argv contradiction still fails.
    Exit codes follow leg 2: 0 admitted, 2 refused, 3 unreachable
    (no metadata at all). Metadata only; nothing is contacted here.
    """
    if metadata is None:
        return _seal({"admitted": False, "status": "unreachable",
                      "exit_code": 3, "checks": {}, "passed": 0,
                      "total": len(PAIR_D_FINGERPRINT_FIELDS),
                      "failures": ["no serving metadata supplied"]})
    from_argv = _parse_argv(argv)
    provenance = preserve_thinking_provenance(
        dict(request_config) if isinstance(request_config, Mapping) else None)
    want = {**PAIR_D_RECIPE, "parallel": 1}
    checks, failures = {}, []
    for field in PAIR_D_FINGERPRINT_FIELDS:
        expected = want[field]
        supplied = metadata.get(field)
        if field == "preserve_thinking":
            supplied = True if provenance else None
            if metadata.get(field) not in (None, True):
                supplied = None
        if field == "parallel":
            # Parallel comes from the serving argv, never assumed and
            # never taken from the driver's own configuration alone.
            supplied = from_argv.get("parallel")
            if "parallel" in metadata and metadata["parallel"] != supplied:
                failures.append("metadata parallel contradicts argv parallel")
                supplied = None
            if metadata.get("server_slots", 1) != 1:
                failures.append(
                    f"server exposes {metadata.get('server_slots')} slots, not 1")
                supplied = None
        ok = type(supplied) is type(expected) and supplied == expected
        if field in from_argv and field != "parallel" \
                and from_argv[field] != expected:
            ok = False
            failures.append(f"argv {field}={from_argv[field]!r} is not Pair D")
        if field in from_argv.get("conflicts", []):
            ok = False
            failures.append(f"argv spells {field} with conflicting values")
        checks[field] = bool(ok)
        if not ok and not any(field in f for f in failures):
            failures.append(f"{field} is {supplied!r}, expected {expected!r}")
    endpoint_ok = metadata.get("endpoint") == endpoint
    if not endpoint_ok:
        failures.append(
            f"endpoint is {metadata.get('endpoint')!r}, expected {endpoint}")
    endpoint_port = int(endpoint.rsplit(":", 1)[1].split("/")[0]) \
        if endpoint.count(":") >= 2 else None
    if endpoint_port is not None and from_argv.get("port", endpoint_port) != endpoint_port:
        endpoint_ok = False
        failures.append("argv port does not bind the fingerprint endpoint")
    admitted = all(checks.values()) and endpoint_ok
    return _seal({
        "admitted": admitted,
        "status": "admitted" if admitted else "refused",
        "exit_code": 0 if admitted else 2,
        "checks": checks,
        "passed": sum(checks.values()),
        "total": len(PAIR_D_FINGERPRINT_FIELDS),
        "endpoint_ok": endpoint_ok,
        "failures": failures,
        "fingerprint": {f: (from_argv.get("parallel") if f == "parallel"
                            else True if f == "preserve_thinking" and provenance
                            else None if f == "preserve_thinking"
                            else metadata.get(f))
                        for f in PAIR_D_FINGERPRINT_FIELDS},
        "preserve_thinking_provenance": provenance,
        "argv_extracted": from_argv,
    })
