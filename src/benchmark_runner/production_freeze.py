"""Generalized, pure production freeze builder for Waves L-A/L-B and Study P.

This module performs no I/O.  It does not read repositories or banks, contact
a model or serving endpoint, submit jobs, or execute a generated script.
Every production fact is an explicit caller input: clusters and their full
base commits, seeded arm orders, verbatim task text and hashes, environments
and oracles, harness/serving identities, token caps, a ruled ledger
allocation, and gate evidence.  In particular, it never invents a ledger
allocation and never rehydrates a SWE-bench task itself.

Study L uses the existing arm vocabulary and ordered-schedule validator.
Study P's registered P1/P2 identities are represented distinctly below.
They are *not* mapped to Study L arms: the current workflow and telemetry
schema do not implement P1/P2, so a Study P freeze is always production
ineligible here, with that gap named in the freeze.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import shlex
from typing import Any

from .arms import ALL_ARMS, LETTER_ARMS, verifier_provenance_of
from .disk_caps import RUNTIME_DISK_CAPS
from .experiment import ordered_schedule
from .fleet import validate_fleet_task
from .preflight import (PAIR_D_CHAT_TEMPLATE_KWARGS, PAIR_D_RECIPE,
                        preserve_thinking_provenance)
from .production_ledger import (PROGRAM_ONLY, LedgerError,
                                decision_26_allocation,
                                validate_allocation_config)
from .production_staging import registered_roots
from .serving import LOOPBACK_LOCAL_BASE_URL
from .store import canonical, sha


class ProductionFreezeError(ValueError):
    """An explicit production input is missing, inconsistent, or unsafe."""


WAVE_IDS = ("L-A", "L-B", "P")
STUDY_P_ARMS = ("P1", "P2")
STUDY_P_GAP = (
    "study_p_harness_identity_unimplemented: P1/P2 have no workflow or "
    "telemetry identity in the current harness and must not be mapped to "
    "Study L arms"
)

# Registration draft v2, section 2.3.  These are identities, not aliases.
# ``mapped_to_study_l_arm`` is deliberately None for both.
STUDY_P_ARM_IDENTITIES: dict[str, dict[str, Any]] = {
    "P1": {
        "arm_id": "P1",
        "label": "executable-only",
        "definition": (
            "one-paragraph task statement, the repository, and the "
            "executable layer (engine-format claims authored directly "
            "against the task, the repo's pre-existing tests, the "
            "evaluator, the verification gate); no constitution, spec, "
            "plan, or task-list document"
        ),
        "standing_line": (
            "a constructed configuration, not a product anyone runs; a "
            "verdict favoring P1 licenses building it deliberately, with "
            "its adoption cost unmeasured here"
        ),
        "mapped_to_study_l_arm": None,
        "harness_status": "not_implemented",
    },
    "P2": {
        "arm_id": "P2",
        "label": "full prose ceremony + the same executable layer",
        "definition": (
            "the incumbent spec-kit + AEE flow as enveloped in the P2 Run "
            "Protocol (Amendment 1 B-10.1: phase list and order, review "
            "checkpoints, drafting sub-caps and force-advance defaults, "
            "claim practice as documented before the study; departures "
            "logged as protocol deviations; deviations above 10% of P2 "
            "deliverables flag every P2 endpoint)"
        ),
        "standing_line": None,
        "mapped_to_study_l_arm": None,
        "harness_status": "not_implemented",
    },
}

REQUIRED_GATES = (
    "isolation",
    "grader_smoke",
    "solver_image_audit",
    "real_smoke",
    "tranche_cap_hard_stops",
    "preservation_blinding",
    "capture_denominator",
    "fingerprint_parallel_1",
)

# The two required gates that can only be proven against the served
# model inside a granted window.  A pre-GPU candidate carries them
# unverified by construction and can therefore never be eligible.
GPU_GATES = ("real_smoke", "fingerprint_parallel_1")
SMOKE_TOKEN_CAP = 150_000
SMOKE_WAVE_TOKENS = 300_000

_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SAFE_ID = re.compile(r"^[A-Za-z0-9_.-]+$")
_IMAGE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./:-]*@sha256:[0-9a-f]{64}$")
_HIDDEN_FIELDS = {
    "test_patch", "gold_patch", "patch", "fail_to_pass", "pass_to_pass",
    "FAIL_TO_PASS", "PASS_TO_PASS", "hidden_tests", "hidden_test_patch",
}
_FORBIDDEN_KEY_PARTS = ("password", "secret", "api_key", "apikey", "credential", "private_key")

# Decision 39: the minimal L-10 dynamic_credentials stub, image only,
# identical for every arm, no credential machinery.  Its filename is
# credential-like, so pinning the harness tools/ tree in a freeze
# false-positived the key guard above (candidate assembly run
# 49288109554).  The sole allowance is this exact path, in a harness
# file-hash map named by the caller, carrying exactly this pinned
# SHA-256 -- the digest tools/fleet_images/manifest-lb.json records
# for the stub.  This module is pure (no I/O), so the pin is a
# constant here and a test holds it equal to the manifest and the
# file.  Any other value, path, or location still refuses.
_L10_STUB_PATH = "tools/fleet_images/l10-dynamic-credentials-stub.py"
_L10_STUB_SHA256 = "afec14fd4812bfc725d5744cf77b6e674807af62724e78bbc9fd5df1e5ae8318"


def _fail(message: str) -> None:
    raise ProductionFreezeError(message)


def _check_json(value: Any, where: str = "spec", *,
                _stub_file_maps: frozenset = frozenset(),
                _path: tuple | None = None) -> None:
    # ``_path`` is the exact key/index tuple, never the dotted display
    # string: a key containing dots must not spoof a file-hash map.
    if _path is None:
        _path = (where,)
    if value is None or isinstance(value, (str, bool)):
        return
    if isinstance(value, int):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            _fail(f"{where} contains a non-finite number")
        return
    if isinstance(value, list):
        for i, item in enumerate(value):
            _check_json(item, f"{where}[{i}]", _stub_file_maps=_stub_file_maps,
                        _path=_path + (i,))
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                _fail(f"{where} has a non-string key")
            lowered = key.lower()
            if key in _HIDDEN_FIELDS:
                _fail(f"{where}.{key}: hidden grader material must not enter a freeze")
            if any(part in lowered for part in _FORBIDDEN_KEY_PARTS) and not (
                    _path in _stub_file_maps and key == _L10_STUB_PATH
                    and item == _L10_STUB_SHA256):
                _fail(f"{where}.{key}: credential-like fields must not enter a freeze")
            _check_json(item, f"{where}.{key}", _stub_file_maps=_stub_file_maps,
                        _path=_path + (key,))
        return
    _fail(f"{where} is not JSON data ({type(value).__name__})")


def _mapping(value: Any, where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        _fail(f"{where} must be a mapping")
    return value


def _required(mapping: dict[str, Any], keys: tuple[str, ...], where: str) -> None:
    missing = [key for key in keys if key not in mapping]
    if missing:
        _fail(f"{where} is missing required field(s): {', '.join(missing)}")


def _text(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        _fail(f"{where} must be a non-empty string")
    return value


def _positive_int(value: Any, where: str, *, allow_zero: bool = False) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < (0 if allow_zero else 1):
        _fail(f"{where} must be a {'non-negative' if allow_zero else 'positive'} integer")
    return value


def _full_sha(value: Any, where: str) -> str:
    if not isinstance(value, str) or not _FULL_SHA.fullmatch(value):
        _fail(f"{where} must be a full 40-character lowercase commit SHA, not an abbreviation")
    return value


def _sha256(value: Any, where: str) -> str:
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        _fail(f"{where} must be a 64-character lowercase SHA-256")
    return value


def deterministic_json(value: Any) -> str:
    """Pretty JSON with sorted keys and a trailing newline; no I/O."""
    # Only a freeze (or a pre-GPU candidate carrying one) names the
    # harness file-hash map the Decision 39 stub pin may sit in; any
    # other value keeps the unqualified credential-key refusal.
    kind = value.get("kind") if isinstance(value, dict) else None
    kind = kind if isinstance(kind, str) else None
    stub_maps = {"production_freeze": frozenset({("value", "files")}),
                 "pre_gpu_freeze_candidate":
                     frozenset({("value", "freeze", "files")})}.get(
                         kind, frozenset())
    _check_json(value, "value", _stub_file_maps=stub_maps)
    return json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False,
                      allow_nan=False) + "\n"


def _validate_environment(cluster: dict[str, Any], where: str) -> dict[str, Any]:
    env = _mapping(cluster.get("environment"), f"{where}.environment")
    _required(env, ("id", "description", "definition_sha256"), f"{where}.environment")
    _text(env["id"], f"{where}.environment.id")
    _text(env["description"], f"{where}.environment.description")
    _sha256(env["definition_sha256"], f"{where}.environment.definition_sha256")
    return copy.deepcopy(env)


def _validate_cluster(raw: Any, wave_id: str) -> dict[str, Any]:
    cluster = _mapping(raw, "cluster")
    _required(cluster, ("cluster_id", "position", "task_kind", "repo", "base_commit",
                        "task_text", "task_text_sha256", "environment", "oracle"),
              "cluster")
    cluster_id = _text(cluster["cluster_id"], "cluster.cluster_id")
    where = f"cluster {cluster_id}"
    prefix = "P" if wave_id == "P" else "L"
    if not re.fullmatch(rf"{prefix}-[0-9]+", cluster_id):
        _fail(f"{where}: cluster_id must look like {prefix}-<number> for wave {wave_id}")
    _positive_int(cluster["position"], f"{where}.position")
    if not _REPO.fullmatch(str(cluster["repo"])):
        _fail(f"{where}.repo must be an owner/name slug")
    _full_sha(cluster["base_commit"], f"{where}.base_commit")
    task_text = _text(cluster["task_text"], f"{where}.task_text")
    expected = hashlib.sha256(task_text.encode("utf-8")).hexdigest()
    if _sha256(cluster["task_text_sha256"], f"{where}.task_text_sha256") != expected:
        _fail(f"{where}.task_text_sha256 does not match the verbatim task text")
    _validate_environment(cluster, where)
    oracle = _mapping(cluster["oracle"], f"{where}.oracle")
    kind = cluster["task_kind"]

    if kind == "fleet_repo":
        _required(cluster, ("copy_root",), where)
        _text(cluster["copy_root"], f"{where}.copy_root")
        _required(oracle, ("kind", "command", "timeout_seconds"), f"{where}.oracle")
        if oracle["kind"] != "test_suite":
            _fail(f"{where}.oracle.kind must be 'test_suite' for a fleet task")
        _text(oracle["command"], f"{where}.oracle.command")
        _positive_int(oracle["timeout_seconds"], f"{where}.oracle.timeout_seconds")
        if "image" in cluster or "hydration" in cluster:
            _fail(f"{where}: fleet tasks must not carry a SWE image/hydration record")
        if cluster.get("sandbox_image") is not None:
            image = _text(cluster["sandbox_image"], f"{where}.sandbox_image")
            if not _IMAGE.fullmatch(image) or ":latest@" in image:
                _fail(f"{where}.sandbox_image must be digest-pinned as "
                      "name@sha256:<64 hex>, never :latest")
    elif kind == "swe_bench":
        # The bank placeholder is not a task.  Require the completed,
        # pinned hydration record rather than fetching or guessing it.
        if task_text.lstrip().startswith(("Benchmark-grade instance", "REHYDRATE_")):
            _fail(f"{where}: SWE task text is an unhydrated bank placeholder")
        _required(cluster, ("instance_id", "image", "hydration"), where)
        instance_id = _text(cluster["instance_id"], f"{where}.instance_id")
        if not _SAFE_ID.fullmatch(instance_id) or instance_id == cluster_id:
            _fail(f"{where}.instance_id must be the upstream SWE instance ID, "
                  "not the cluster ID (grading sends task_id as instance_id)")
        image = _text(cluster["image"], f"{where}.image")
        if not _IMAGE.fullmatch(image) or ":latest@" in image:
            _fail(f"{where}.image must be digest-pinned as name@sha256:<64 hex>, never :latest")
        hydration = _mapping(cluster["hydration"], f"{where}.hydration")
        _required(hydration, ("source", "source_revision", "problem_statement_sha256",
                              "hidden_fields_stripped", "gold_patch_excluded",
                              "test_patch_excluded"), f"{where}.hydration")
        _text(hydration["source"], f"{where}.hydration.source")
        _full_sha(hydration["source_revision"], f"{where}.hydration.source_revision")
        if _sha256(hydration["problem_statement_sha256"],
                   f"{where}.hydration.problem_statement_sha256") != expected:
            _fail(f"{where}.hydration hash does not match the task text")
        for flag in ("hidden_fields_stripped", "gold_patch_excluded", "test_patch_excluded"):
            if hydration[flag] is not True:
                _fail(f"{where}.hydration.{flag} must be true")
        _required(oracle, ("kind", "harness_commit", "tasks_commit", "timeout_seconds"),
                  f"{where}.oracle")
        if oracle["kind"] != "swe_bench_verified":
            _fail(f"{where}.oracle.kind must be 'swe_bench_verified'")
        _full_sha(oracle["harness_commit"], f"{where}.oracle.harness_commit")
        _full_sha(oracle["tasks_commit"], f"{where}.oracle.tasks_commit")
        _positive_int(oracle["timeout_seconds"], f"{where}.oracle.timeout_seconds")
    else:
        _fail(f"{where}.task_kind must be 'fleet_repo' or 'swe_bench', got {kind!r}")
    return copy.deepcopy(cluster)


def _task_for(cluster: dict[str, Any]) -> dict[str, Any]:
    task: dict[str, Any] = {
        "instance_id": cluster.get("instance_id", cluster["cluster_id"]),
        "cluster_id": cluster["cluster_id"],
        "position": cluster["position"],
        "task_kind": cluster["task_kind"],
        "repo": cluster["repo"],
        "base_commit": cluster["base_commit"],
        "problem_statement": cluster["task_text"],
        "problem_statement_sha256": cluster["task_text_sha256"],
        "language": cluster.get("language", "python"),
        "environment": copy.deepcopy(cluster["environment"]),
        "oracle": copy.deepcopy(cluster["oracle"]),
    }
    if cluster["task_kind"] == "fleet_repo":
        task["copy_root"] = cluster["copy_root"]
        if cluster.get("sandbox_image"):
            task["sandbox_image"] = cluster["sandbox_image"]
        task["acceptance"] = {"kind": "test_suite", "command": cluster["oracle"]["command"]}
        validate_fleet_task(dict(task))
    else:
        task["image"] = cluster["image"]
        task["hydration"] = copy.deepcopy(cluster["hydration"])
    return task


def _orders(spec: dict[str, Any], clusters: list[dict[str, Any]],
            wave_id: str) -> dict[str, list[str]]:
    raw = _mapping(spec.get("arm_orders"), "spec.arm_orders")
    ids = [c["cluster_id"] for c in clusters]
    if set(raw) != set(ids):
        _fail("spec.arm_orders must name exactly the supplied clusters, no more, no fewer")
    expected = list(STUDY_P_ARMS if wave_id == "P" else ALL_ARMS)
    result: dict[str, list[str]] = {}
    for cluster_id in ids:
        order = raw[cluster_id]
        if not isinstance(order, list) or not all(isinstance(a, str) for a in order):
            _fail(f"arm order for {cluster_id} must be a list of arm identities")
        # Study L assignment letters are a defined notation (arms.py);
        # Study P has no letter notation and accepts only P1/P2.
        if wave_id != "P":
            order = [LETTER_ARMS.get(a, a) for a in order]
        unknown = [a for a in order if a not in expected]
        if unknown:
            _fail(f"arm order for {cluster_id} names unknown arm(s) {unknown}; "
                  f"expected identities are {expected}")
        if sorted(order) != sorted(expected):
            _fail(f"arm order for {cluster_id} must be a permutation of {expected}")
        result[cluster_id] = list(order)
    return result


def decision_47_smoke_plan(clusters: list[dict[str, Any]], *,
                           throwaways: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Decision 47 dual smoke descriptors for one Study L wave.

    A caller may supply a shape-identical throwaway descriptor for
    ``fleet_repo`` and/or ``swe_bench`` (target_id, task_text_sha256,
    digest-pinned image).  Without one, the first scored cluster of
    that kind by position is named as disclosed scored reuse; reuse
    is never disguised as a throwaway.  Descriptors only: separately
    frozen smoke manifests/stores are venue assembly, and no task
    text or hidden material is copied here.
    """
    throwaways = throwaways or {}
    plan = []
    for kind in ("fleet_repo", "swe_bench"):
        if kind in throwaways:
            target = {"basis": "throwaway", **copy.deepcopy(
                _mapping(throwaways[kind], f"throwaways.{kind}"))}
        else:
            choices = sorted((c for c in clusters if c.get("task_kind") == kind),
                             key=lambda c: c["position"])
            if not choices:
                _fail(f"Decision 47 smoke plan needs a {kind} target")
            cluster = choices[0]
            target = {
                "basis": "scored_reuse", "cluster_id": cluster["cluster_id"],
                "task_text_sha256": cluster["task_text_sha256"],
                "disclosure": ("no shape-identical throwaway was supplied as "
                               "freezable; this scored task is reused for the "
                               "development smoke and disclosed as such")}
        plan.append({"task_kind": kind, "arm": "spec_kit_aee",
                     "purpose": "development_smoke",
                     "token_cap": SMOKE_TOKEN_CAP, "timeout_seconds": 4500,
                     "target": target})
    return plan


def decision_49_runner_config(wave_id: str) -> dict[str, Any]:
    """L-0 runner config for L-A/L-B (Decision 49, amended 64).

    Decision 64 breaks "unchanged" in one named key: request-side
    ``chat_template_kwargs {preserve_thinking: true}``, which L-0
    never sent.  Per-wave budget text only besides; it grants no
    window and passes no G3.
    """
    if wave_id not in ("L-A", "L-B"):
        _fail("Decision 49 runner config is Study L L-A/L-B only")
    scored = {"L-A": 10_000_000, "L-B": 12_000_000}[wave_id]
    recipe = PAIR_D_RECIPE
    return {
        "provider_backend": "local", "model": recipe["alias"],
        "local_base_url": LOOPBACK_LOCAL_BASE_URL,
        "context": recipe["context_size"],
        "max_input_tokens": recipe["max_input_tokens"],
        "max_output_tokens": recipe["max_output_tokens"],
        "chat_template_kwargs": dict(PAIR_D_CHAT_TEMPLATE_KWARGS),
        "timeout_seconds": 7200, "max_calls": 120,
        "max_recovery_rounds": 2, "global_cap_usd": 100,
        "attempt_cap_usd": 25, "price_snapshot_id": "local-inference",
        "price_source": (
            "Local inference on the runner host (llama.cpp serving the "
            "Pair D recipe at http://127.0.0.1:8080/v1); zero marginal "
            "API cost; LocalProvider settles every call at $0 "
            "(cost_basis local_inference). Dollar caps are the harness "
            "Budget guard only; the binding caps are the native-token caps."),
        "prices": {"input": 0.0, "cached_input": 0.0, "output": 0.0},
        "currency": "USD", "service_tier": "local",
        "budget_authorization": (
            f"Study L Wave {wave_id}: scored all-ceiling {scored:,} native "
            "tokens in Tranche 2 (22,000,000, Decision 4), per-deliverable "
            "ceiling 250,000, dual development smokes 300,000 program-only "
            "(Decision 47), Decision 26 ledger with overhead U UNMEASURED, "
            "automated endpoints now (Decision 19), production only with "
            "every pre-spend gate first (Decision 22). This text grants no "
            "window and passes no G3. Local API spend $0."),
        "transport": {"min_request_gap_seconds": 1.0, "max_http_attempts": 6,
                      "base_backoff_seconds": 2.0, "max_backoff_seconds": 120.0,
                      "max_total_backoff_seconds": 300.0},
        "production_ledger_allocation": decision_26_allocation(),
        "production_ledger_root": registered_roots(wave_id)["ledger_root"],
        "runtime_disk_caps": dict(RUNTIME_DISK_CAPS),
    }


def _validate_smokes(allocation, clusters):
    smokes = allocation.get("smokes")
    if smokes is None:
        return
    if not isinstance(smokes, list) or len(smokes) != 2:
        _fail("spec.allocation.smokes must be the dual fleet+SWE smoke plan")
    if [s.get("task_kind") if isinstance(s, dict) else None for s in smokes] != [
            "fleet_repo", "swe_bench"]:
        _fail("spec.allocation.smokes must name fleet_repo then swe_bench")
    by_id = {c["cluster_id"]: c for c in clusters}
    for smoke in smokes:
        where = f"spec.allocation.smokes.{smoke['task_kind']}"
        if smoke.get("arm") != "spec_kit_aee" or smoke.get("purpose") != "development_smoke" \
                or smoke.get("token_cap") != SMOKE_TOKEN_CAP \
                or smoke.get("timeout_seconds") != 4500:
            _fail(f"{where} must be spec_kit_aee development_smoke, "
                  "150,000 tokens, 4,500-second backstop")
        target = _mapping(smoke.get("target"), f"{where}.target")
        if target.get("basis") == "scored_reuse":
            cluster = by_id.get(target.get("cluster_id"))
            if cluster is None or cluster["task_kind"] != smoke["task_kind"] \
                    or target.get("task_text_sha256") != cluster["task_text_sha256"]:
                _fail(f"{where}.target scored reuse does not match a scored cluster")
            _text(target.get("disclosure"), f"{where}.target.disclosure")
        elif target.get("basis") == "throwaway":
            _text(target.get("target_id"), f"{where}.target.target_id")
            if target["target_id"] in by_id:
                _fail(f"{where}.target throwaway is in the scored bank")
            _sha256(target.get("task_text_sha256"), f"{where}.target.task_text_sha256")
            image = _text(target.get("image"), f"{where}.target.image")
            if not _IMAGE.fullmatch(image) or ":latest@" in image:
                _fail(f"{where}.target.image must be digest-pinned")
            if target.get("shape_identical") is not True:
                _fail(f"{where}.target throwaway must state shape_identical")
        else:
            _fail(f"{where}.target.basis must be throwaway or scored_reuse")
    if allocation["extras_allocation_tokens"] != SMOKE_WAVE_TOKENS:
        _fail("dual smoke extras must be exactly 300,000 program tokens")


def _caps_and_allocation(spec: dict[str, Any], attempts: int, wave_id: str,
                         clusters: list[dict[str, Any]]) -> tuple[dict, dict, int]:
    caps = _mapping(spec.get("caps"), "spec.caps")
    _required(caps, ("per_attempt_tokens", "wave_planning_tokens",
                     "tranche_tokens", "program_tokens"), "spec.caps")
    for key in caps:
        if key.endswith("_tokens"):
            _positive_int(caps[key], f"spec.caps.{key}")
    if "allocation" not in spec:
        _fail("spec.allocation is required: a ruled ledger allocation must be "
              "supplied explicitly; none is invented here")
    allocation = _mapping(spec["allocation"], "spec.allocation")
    _required(allocation, ("ruling_record", "tranche_id", "tranche_prior_charged_tokens",
                           "program_prior_charged_tokens", "scored_allocation_tokens",
                           "extras_allocation_tokens", "overhead_allocation_tokens",
                           "extras_allocation", "overhead_allocation",
                           "overhead_measurement"), "spec.allocation")
    _text(allocation["ruling_record"], "spec.allocation.ruling_record")
    tranche = _text(allocation["tranche_id"], "spec.allocation.tranche_id")
    for key, value in allocation.items():
        if key.endswith("_tokens"):
            _positive_int(value, f"spec.allocation.{key}", allow_zero=True)
    for key in ("extras_allocation", "overhead_allocation"):
        if allocation[key] not in (tranche, PROGRAM_ONLY):
            _fail(f"spec.allocation.{key} must be this tranche or program_only; "
                  "the summary carries no other tranche's priors")
    if allocation["overhead_measurement"] not in ("UNMEASURED", "recorded"):
        _fail("spec.allocation.overhead_measurement must be UNMEASURED or recorded")
    if allocation["overhead_measurement"] == "UNMEASURED" and \
            allocation["overhead_allocation_tokens"] != 0:
        _fail("UNMEASURED overhead carries zero recorded tokens, never a reserve estimate")
    _validate_smokes(allocation, clusters)
    ledger = _mapping(spec.get("runner_config"), "spec.runner_config").get(
        "production_ledger_allocation")
    if ledger is not None:
        try:
            validate_allocation_config(ledger)
        except LedgerError as exc:
            _fail(f"spec.runner_config.production_ledger_allocation: {exc}")
        if wave_id not in ledger["wave_caps"]:
            _fail("production_ledger_allocation.wave_caps must name this "
                  f"freeze's wave {wave_id!r} exactly")
        expected = {
            "tranche_id": ledger["wave_tranche"][wave_id],
            "extras_allocation": ledger["extras_allocation"],
            "overhead_allocation": ledger["overhead"]["allocation"],
            "overhead_measurement": ledger["overhead"].get("measurement", "recorded")}
        for key, value in expected.items():
            if allocation[key] != value:
                _fail(f"spec.allocation.{key} drifts from the ledger allocation {value!r}")
        if caps["tranche_tokens"] != ledger["tranche_caps"][tranche] or \
                caps["program_tokens"] != ledger["program_cap"]:
            _fail("spec.caps tranche/program drift from the ledger allocation")
        opening = [(ledger[line]["tokens"], ledger[line]["allocation"])
                   for line in ("seed", "overhead", "probe")] + [
                   (c["tokens"], c["allocation"]) for c in ledger.get("opening_charges", [])]
        priors = {"tranche_prior_charged_tokens":
                  sum(t for t, a in opening if a == tranche),
                  "program_prior_charged_tokens":
                  sum(t for t, a in opening if a != "outside_program")}
        for key, floor in priors.items():
            if allocation[key] < floor:
                _fail(f"spec.allocation.{key} is below the ledger opening {floor}; "
                      "priors are charges that have happened, charged at freeze")
    worst_case = attempts * caps["per_attempt_tokens"]
    if allocation["scored_allocation_tokens"] < worst_case:
        _fail(f"scored allocation {allocation['scored_allocation_tokens']} does not cover "
              f"the all-ceiling worst case {worst_case} ({attempts} attempts); "
              "enrollment must not silently shrink")
    if caps["wave_planning_tokens"] > allocation["scored_allocation_tokens"]:
        _fail("wave planning tokens exceed the scored allocation")
    # Decision 47 scope: scored draws tranche + program; program-only
    # extras/overhead draw the program check only.
    tranche_new = allocation["scored_allocation_tokens"] + sum(
        allocation[f"{k}_allocation_tokens"] for k in ("extras", "overhead")
        if allocation[f"{k}_allocation"] == tranche)
    program_new = sum(allocation[f"{k}_allocation_tokens"]
                      for k in ("scored", "extras", "overhead"))
    if allocation["tranche_prior_charged_tokens"] + tranche_new > caps["tranche_tokens"]:
        _fail("prior charges plus this allocation exceed the tranche cap")
    if allocation["program_prior_charged_tokens"] + program_new > caps["program_tokens"]:
        _fail("prior charges plus this allocation exceed the program cap")
    return copy.deepcopy(caps), copy.deepcopy(allocation), worst_case


def _gates(spec: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    raw = _mapping(spec.get("gates"), "spec.gates")
    if set(raw) != set(REQUIRED_GATES):
        _fail(f"spec.gates must state exactly these gates: {', '.join(REQUIRED_GATES)}")
    gates, gaps = {}, []
    for name in REQUIRED_GATES:
        gate = _mapping(raw[name], f"spec.gates.{name}")
        _required(gate, ("verified", "evidence_sha256"), f"spec.gates.{name}")
        if not isinstance(gate["verified"], bool):
            _fail(f"spec.gates.{name}.verified must be a boolean")
        if gate["verified"]:
            _sha256(gate["evidence_sha256"], f"spec.gates.{name}.evidence_sha256")
        elif gate["evidence_sha256"] is not None:
            _sha256(gate["evidence_sha256"], f"spec.gates.{name}.evidence_sha256")
        gates[name] = copy.deepcopy(gate)
        if not gate["verified"]:
            gaps.append(f"gate_not_verified:{name}")
    return gates, gaps


def build_production_freeze(spec: dict[str, Any]) -> dict[str, Any]:
    """Build a deterministic freeze dict from explicit inputs only.

    Raises ProductionFreezeError on missing allocation/hydration/digests,
    abbreviated SHAs, unknown or incomplete arm orders, hidden grader
    material, credential-like fields, and cap breaches.  Unverified gates
    (and Study P, always) yield ``production_eligible: False`` with named
    gaps rather than a silently runnable freeze.
    """
    spec = _mapping(copy.deepcopy(spec), "spec")
    _check_json(spec, _stub_file_maps=frozenset({("spec", "harness", "files")}))
    _required(spec, ("wave_id", "seed", "clusters", "arm_orders", "harness",
                     "serving", "runner_config", "caps", "allocation", "gates"), "spec")
    wave_id = spec["wave_id"]
    if wave_id not in WAVE_IDS:
        _fail(f"spec.wave_id must be one of {WAVE_IDS}")
    seed = _positive_int(spec["seed"], "spec.seed", allow_zero=True)
    if not isinstance(spec["clusters"], list) or not spec["clusters"]:
        _fail("spec.clusters must be a non-empty list")
    clusters = [_validate_cluster(c, wave_id) for c in spec["clusters"]]
    clusters.sort(key=lambda c: c["position"])
    for field in ("cluster_id", "position"):
        values = [c[field] for c in clusters]
        if len(values) != len(set(values)):
            _fail(f"duplicate cluster {field}")
    positions = [c["position"] for c in clusters]
    if positions != list(range(positions[0], positions[0] + len(positions))):
        _fail("cluster positions must be contiguous; a gap is a missing cluster")
    tasks = [_task_for(c) for c in clusters]
    task_ids = [t["instance_id"] for t in tasks]
    if len(task_ids) != len(set(task_ids)):
        _fail("duplicate task/instance ID across clusters")
    orders = _orders(spec, clusters, wave_id)

    harness = _mapping(spec["harness"], "spec.harness")
    _required(harness, ("commit", "files"), "spec.harness")
    _full_sha(harness["commit"], "spec.harness.commit")
    files = _mapping(harness["files"], "spec.harness.files")
    if not files:
        _fail("spec.harness.files must pin the frozen harness file hashes")
    for path, digest in files.items():
        if path.startswith(("/", "\\")) or ".." in path.split("/") or not path.strip():
            _fail(f"harness file path must be relative and contained: {path!r}")
        _sha256(digest, f"spec.harness.files[{path!r}]")

    serving = _mapping(spec["serving"], "spec.serving")
    _required(serving, ("alias", "endpoint", "recipe"), "spec.serving")
    _text(serving["alias"], "spec.serving.alias")
    _text(serving["endpoint"], "spec.serving.endpoint")
    if not _mapping(serving["recipe"], "spec.serving.recipe"):
        _fail("spec.serving.recipe must state the frozen serving recipe")

    entries = []
    for cluster, task in zip(clusters, tasks):
        for arm in orders[cluster["cluster_id"]]:
            entry = {
                "task_id": task["instance_id"],
                "cluster_id": cluster["cluster_id"],
                "position": cluster["position"],
                "arm": arm,
                "repeat": 1,
                "attempt_id": f"{task['instance_id']}--{arm}--r1",
                "seed": seed,
            }
            if wave_id != "P":
                entry["verifier_provenance"] = verifier_provenance_of(arm)
            entries.append(entry)
    # Study L goes through the harness's own validator; Study P cannot,
    # which is exactly the named ineligibility below.
    schedule = ordered_schedule(copy.deepcopy(entries), tasks) if wave_id != "P" else entries

    caps, allocation, worst_case = _caps_and_allocation(spec, len(schedule), wave_id, clusters)
    gates, gaps = _gates(spec)
    if wave_id == "P":
        gaps.append(STUDY_P_GAP)

    config = _mapping(spec["runner_config"], "spec.runner_config")
    _required(config, ("provider_backend", "model", "local_base_url", "context",
                       "max_input_tokens", "max_output_tokens", "timeout_seconds",
                       "max_calls", "max_recovery_rounds", "global_cap_usd", "attempt_cap_usd",
                       "price_snapshot_id", "price_source", "budget_authorization",
                       "prices", "transport"), "spec.runner_config")
    if config["provider_backend"] != "local":
        _fail("production freezes are local-serving only; a paid backend needs its own ruling")
    if wave_id in ("L-A", "L-B") and preserve_thinking_provenance(config) is None:
        _fail("spec.runner_config must carry request-side "
              "chat_template_kwargs exactly {'preserve_thinking': True} "
              "(Decision 64); missing, false, or extra keys refuse")
    if wave_id in ("L-A", "L-B") and config.get("runtime_disk_caps") != RUNTIME_DISK_CAPS:
        _fail("spec.runner_config must carry the exact Decision 72 "
              "runtime_disk_caps, same for every arm; missing or "
              "drifted caps refuse")
    if config["model"] != serving["alias"] or config["local_base_url"] != serving["endpoint"]:
        _fail("runner_config model/endpoint must match the serving identity")
    for key in ("context", "max_input_tokens", "max_output_tokens",
                "timeout_seconds", "max_calls"):
        _positive_int(config[key], f"spec.runner_config.{key}")
    _positive_int(config["max_recovery_rounds"],
                  "spec.runner_config.max_recovery_rounds", allow_zero=True)
    if config["max_input_tokens"] + config["max_output_tokens"] != config["context"]:
        _fail("reservation bound does not sum: max_input_tokens + max_output_tokens != context")
    if "token_cap" in config and config["token_cap"] != caps["per_attempt_tokens"]:
        _fail("runner_config.token_cap conflicts with caps.per_attempt_tokens")
    _required(_mapping(config["transport"], "spec.runner_config.transport"),
              ("min_request_gap_seconds", "max_http_attempts", "base_backoff_seconds",
               "max_backoff_seconds", "max_total_backoff_seconds"),
              "spec.runner_config.transport")
    # Runner alignment: the summary ``allocation`` above is not the
    # ledger's ruled config (it names no seed/overhead/probe lines and
    # no wave lines), and none is derived from it.  A runnable freeze
    # must carry the full config production_ledger validates, keyed by
    # this freeze's wave_id, plus the persistent ledger root whose
    # prior charges the caps are checked against.  Absence is a named
    # gap; a malformed config is a refusal, never a default.
    ledger_allocation = config.get("production_ledger_allocation")
    if ledger_allocation is None:
        gaps.append("production_ledger_allocation_missing")
    else:
        try:
            validate_allocation_config(ledger_allocation)
        except LedgerError as exc:
            _fail(f"spec.runner_config.production_ledger_allocation: {exc}")
        if wave_id not in ledger_allocation["wave_caps"]:
            _fail("production_ledger_allocation.wave_caps must name this "
                  f"freeze's wave {wave_id!r} exactly")
    if config.get("production_ledger_root") is None:
        gaps.append("production_ledger_root_missing")
    else:
        _absolute_path(config["production_ledger_root"],
                       "spec.runner_config.production_ledger_root")
    # Production fleet copies run in a fresh network-none container
    # (runner.FleetContainerSandbox), never as a host directory
    # process, so a freeze with fleet clusters and no digest-pinned
    # image is not runnable and must not call itself eligible.
    fleet_image = config.get("production_fleet_sandbox_image")
    if any(t["task_kind"] == "fleet_repo" and not t.get("sandbox_image")
           for t in tasks) and fleet_image is None:
        gaps.append("production_fleet_sandbox_image_missing")
    if fleet_image is not None and (
            not isinstance(fleet_image, str) or not _IMAGE.fullmatch(fleet_image)
            or ":latest@" in fleet_image):
        _fail("spec.runner_config.production_fleet_sandbox_image must be "
              "digest-pinned as name@sha256:<64 hex>, never :latest")
    # Preservation roots are registered, not chosen: a Study L freeze
    # binds its wave's raw/blinded/arm-key roots under the production
    # program root, and a caller naming different roots refuses
    # rather than quietly preserving somewhere else.  Study P has no
    # registered roots, which is a named gap beside its harness gap.
    if wave_id in ("L-A", "L-B"):
        registered = registered_roots(wave_id)
        roots = {key: registered[key]
                 for key in ("raw_root", "blinded_root", "arm_key_root")}
        if config.get("production_preservation_roots") not in (None, roots):
            _fail("spec.runner_config.production_preservation_roots drifts "
                  f"from the registered {wave_id} roots {roots}")
        config["production_preservation_roots"] = roots
    elif config.get("production_preservation_roots") is None:
        gaps.append("production_preservation_roots_missing")
    config.update({
        "production": True,
        "schema_version": 1,
        "purpose": "scored_comparison",
        "wave_id": wave_id,
        "seed": seed,
        "repeats": 1,
        "schedule_mode": "ordered",
        "schedule_entries": copy.deepcopy(schedule),
        "token_cap": caps["per_attempt_tokens"],
        "program_caps": copy.deepcopy(caps),
        "allocation": copy.deepcopy(allocation),
        "setup_key_scope": "arm",
        "reservation_bound_verified": True,
        "grader_smoke_verified": gates["grader_smoke"]["verified"],
        "solver_image_audit_verified": gates["solver_image_audit"]["verified"],
        "real_smoke_verified": gates["real_smoke"]["verified"],
    })

    freeze: dict[str, Any] = {
        "schema_version": 1,
        "kind": "production_freeze",
        "wave_id": wave_id,
        "production_eligible": not gaps,
        "production_gaps": gaps,
        "files": dict(sorted(files.items())),
        "harness_commit": harness["commit"],
        "config": config,
        "tasks": {"schema_version": 1, "seed": seed,
                  "selection": f"explicit production clusters for wave {wave_id}",
                  "tasks": tasks},
        "schedule": schedule,
        "arm_identities": (copy.deepcopy(STUDY_P_ARM_IDENTITIES) if wave_id == "P"
                           else {arm: {"arm_id": arm,
                                       "verifier_provenance": verifier_provenance_of(arm)}
                                 for arm in ALL_ARMS}),
        "caps": caps,
        "allocation": allocation,
        "all_ceiling_worst_case_tokens": worst_case,
        "gates": gates,
        "serving": copy.deepcopy(serving),
        "notes": (
            "Built purely from explicit inputs; no I/O, model call, serving, "
            "or job submission occurred. production_eligible is true only "
            "when every named gate carries verified evidence (and never "
            "for Study P until P1/P2 harness identities exist)."
        ),
    }
    freeze["freeze_id"] = sha(canonical(freeze))
    return freeze


def build_pre_gpu_freeze_candidate(spec: dict[str, Any]) -> dict[str, Any]:
    """Exact Study L freeze candidate before any GPU proof exists.

    ``spec`` is a :func:`build_production_freeze` spec for L-A or L-B
    plus a non-empty ``decisions`` list naming the owner decisions and
    deviations the candidate binds.  The ledger config must be the
    Decision 26 allocation exactly (recorded opening 4,610,173,
    overhead U UNMEASURED); the ledger root and every fleet sandbox
    image must be present, so the only gaps a candidate may carry are
    unverified gates.  GPU gates must be unverified with no evidence:
    claiming a served-model proof here is a refusal, not a shortcut.
    The result is always production-ineligible.  Completing it is one
    in-window step: prove the GPU gates (and any other named gate
    still unverified) against the served model, then rebuild the
    freeze from the same spec with that evidence -- never edit this
    candidate into eligibility.  No I/O, model call, or spend.
    """
    spec = _mapping(copy.deepcopy(spec), "spec")
    decisions = spec.pop("decisions", None)
    if not isinstance(decisions, list) or not decisions or not all(
            isinstance(d, str) and d.strip() for d in decisions):
        _fail("spec.decisions must name the owner decisions/deviations bound")
    if spec.get("wave_id") not in ("L-A", "L-B"):
        _fail("a pre-GPU candidate is Study L only (L-A or L-B)")
    gates = _mapping(spec.get("gates"), "spec.gates")
    for name in GPU_GATES:
        gate = _mapping(gates.get(name), f"spec.gates.{name}")
        if gate.get("verified") is not False or gate.get("evidence_sha256") is not None:
            _fail(f"pre-GPU candidate cannot carry {name} proof: it is "
                  "owed inside a granted window against the served model")
    config = _mapping(spec.get("runner_config"), "spec.runner_config")
    ledger = config.get("production_ledger_allocation")
    if ledger != decision_26_allocation():
        _fail("pre-GPU candidate must bind the Decision 26 ledger "
              "allocation exactly (opening 4,610,173, overhead UNMEASURED)")
    allocation = _mapping(spec.get("allocation"), "spec.allocation")
    if allocation.get("extras_allocation_tokens") != SMOKE_WAVE_TOKENS or \
            allocation.get("smokes") is None:
        _fail("pre-GPU candidate must bind Decision 47 dual smokes: "
              "300,000 program-only extras with fleet+SWE targets")
    freeze = build_production_freeze(spec)
    other = [g for g in freeze["production_gaps"]
             if not g.startswith("gate_not_verified:")]
    if other:
        _fail(f"pre-GPU candidate still lacks non-gate inputs: {other}")
    opening = (ledger["seed"]["tokens"] + ledger["overhead"]["tokens"]
               + ledger["probe"]["tokens"]
               + sum(c["tokens"] for c in ledger.get("opening_charges", [])))
    candidate = {
        "schema_version": 1,
        "kind": "pre_gpu_freeze_candidate",
        "wave_id": freeze["wave_id"],
        "production_eligible": False,
        "gpu_gates_owed": list(GPU_GATES),
        "production_gaps": copy.deepcopy(freeze["production_gaps"]),
        "decisions": decisions,
        "ledger_opening_recorded_tokens": opening,
        "overhead_measurement": ledger["overhead"]["measurement"],
        "freeze": freeze,
        "completion": (
            "inside a granted window, before scored spend: prove "
            "real_smoke and fingerprint_parallel_1 (real Pair D "
            "collector, multi-hour duration) and any other named "
            "unverified gate, then rebuild the production freeze "
            "from the same spec with that evidence"),
    }
    candidate["candidate_sha256"] = sha(canonical(candidate))
    return candidate


def verify_production_freeze(freeze: dict[str, Any]) -> dict[str, Any]:
    """Recompute the freeze hash; raise on any modification.  No I/O."""
    freeze = _mapping(freeze, "freeze")
    # The built freeze carries the same harness file-hash map at
    # freeze.files, so verification allows the same exact stub pin.
    _check_json(freeze, "freeze",
                _stub_file_maps=frozenset({("freeze", "files")}))
    freeze_id = _sha256(freeze.get("freeze_id"), "freeze.freeze_id")
    body = {k: v for k, v in freeze.items() if k != "freeze_id"}
    if sha(canonical(body)) != freeze_id:
        _fail("production freeze was modified: freeze_id does not recompute")
    if freeze.get("kind") != "production_freeze" or freeze.get("wave_id") not in WAVE_IDS:
        _fail("not a production freeze")
    if freeze.get("production_eligible") != (not freeze.get("production_gaps")):
        _fail("production_eligible disagrees with production_gaps")
    if freeze["wave_id"] in ("L-A", "L-B") and \
            preserve_thinking_provenance(freeze.get("config")) is None:
        _fail("Study L freeze config lacks exact request-side "
              "chat_template_kwargs {'preserve_thinking': True} (Decision 64)")
    if freeze["wave_id"] in ("L-A", "L-B") and \
            (freeze.get("config") or {}).get("runtime_disk_caps") != RUNTIME_DISK_CAPS:
        _fail("Study L freeze config lacks the exact Decision 72 "
              "runtime_disk_caps")
    return freeze


def build_cluster_manifests(freeze: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """One deterministic manifest per cluster, keyed by file name."""
    verify_production_freeze(freeze)
    manifests = {}
    for task in freeze["tasks"]["tasks"]:
        schedule = [e for e in freeze["schedule"] if e["cluster_id"] == task["cluster_id"]]
        manifest = {
            "schema_version": 1,
            "wave_id": freeze["wave_id"],
            "freeze_id": freeze["freeze_id"],
            "harness_commit": freeze["harness_commit"],
            "production_eligible": freeze["production_eligible"],
            "production_gaps": copy.deepcopy(freeze["production_gaps"]),
            "cluster_id": task["cluster_id"],
            "position": task["position"],
            "task": copy.deepcopy(task),
            "arm_order": [e["arm"] for e in schedule],
            "attempt_ids": [e["attempt_id"] for e in schedule],
            "per_attempt_tokens": freeze["caps"]["per_attempt_tokens"],
            "allocation_ruling_record": freeze["allocation"]["ruling_record"],
        }
        manifest["manifest_sha256"] = sha(canonical(manifest))
        manifests[f"manifest-{task['cluster_id']}.json"] = manifest
    return dict(sorted(manifests.items()))


def _absolute_path(value: str, where: str) -> str:
    if not isinstance(value, str) or not value.startswith("/") or any(c in value for c in "\n\r\x00"):
        _fail(f"{where} must be an absolute POSIX path without control characters")
    return value


def build_campaign_script(freeze: dict[str, Any], *, freeze_path: str, store_path: str,
                          harness_root: str, serve_record_path: str | None = None,
                          runner_executable: str = "python3",
                          max_clusters: int | None = None,
                          max_new_attempts: int | None = None) -> str:
    """Render (never run) a fail-closed campaign script.

    The script refuses an existing store, requires the freeze ID as its
    sole argument, prints UTC-timestamped countable progress, and exits 2
    without any runner invocation when the freeze is production ineligible.
    An eligible script runs the production long-job driver
    (``tools/production_campaign.py``), never the bare runner, so the
    per-cluster Pair D fingerprint cannot be bypassed by the generated
    route; it therefore requires the serve record the fingerprint
    reads its launch-side fields from.  ``runner_executable`` is the
    Python interpreter that carries the harness environment.
    """
    verify_production_freeze(freeze)
    freeze_path = _absolute_path(freeze_path, "freeze_path")
    store_path = _absolute_path(store_path, "store_path")
    harness_root = _absolute_path(harness_root, "harness_root")
    if not re.fullmatch(r"[A-Za-z0-9_./-]+", runner_executable):
        _fail("runner_executable must be a plain name or path")
    if freeze["production_eligible"]:
        if serve_record_path is None:
            _fail("an eligible campaign script requires serve_record_path: "
                  "the per-cluster Pair D fingerprint reads its "
                  "launch-side fields from the serve record")
        serve_record_path = _absolute_path(serve_record_path, "serve_record_path")
    for name, value in (("max_clusters", max_clusters),
                        ("max_new_attempts", max_new_attempts)):
        if value is not None and (type(value) is not int or value <= 0):
            _fail(f"{name} must be a positive integer")
    if max_clusters is not None and max_new_attempts is not None:
        _fail("name max_clusters or max_new_attempts, not both")
    segmented = max_clusters is not None or max_new_attempts is not None
    segment_flag = (f" --max-clusters {max_clusters}" if max_clusters
                    else f" --max-new-attempts {max_new_attempts}"
                    if max_new_attempts else "")
    attempts = len(freeze["schedule"])
    clusters = len(freeze["tasks"]["tasks"])
    lines = [
        "#!/usr/bin/env bash",
        "# Generated by production_freeze.build_campaign_script; not executed by the builder.",
        "set -euo pipefail",
        f"FREEZE_ID={shlex.quote(freeze['freeze_id'])}",
        f"FREEZE_PATH={shlex.quote(freeze_path)}",
        f"STORE_PATH={shlex.quote(store_path)}",
        f"HARNESS_ROOT={shlex.quote(harness_root)}",
        'progress() { printf "%s progress step %s/3 clusters=' + str(clusters)
        + ' attempts=' + str(attempts) + ' %s\\n" '
        '"$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$1" "$2"; }',
        'if [ "$#" -ne 1 ] || [ "$1" != "$FREEZE_ID" ]; then',
        '  echo "usage: $0 <exact freeze_id>" >&2; exit 2; fi',
        'progress 1 "checking freeze and store"',
        'if [ ! -f "$FREEZE_PATH" ]; then echo "freeze file missing: $FREEZE_PATH" >&2; exit 2; fi',
    ]
    if segmented:
        # Resume-safe: an existing store is admitted only with its
        # freeze.json; the runner refuses unless it equals this
        # manifest exactly, before any reservation.
        lines += [
            'if [ -L "$STORE_PATH" ]; then echo "refusing symlinked store" >&2; exit 2; fi',
            'if [ -e "$STORE_PATH" ] && [ ! -f "$STORE_PATH/freeze.json" ]; then',
            '  echo "refusing existing store without freeze.json" >&2; exit 2; fi',
        ]
    else:
        lines += [
            'if [ -e "$STORE_PATH" ] || [ -L "$STORE_PATH" ]; then',
            '  echo "refusing existing store: $STORE_PATH" >&2; exit 2; fi',
        ]
    if not freeze["production_eligible"]:
        lines += [
            'progress 2 "production ineligible; refusing to run"',
            *[f"echo {shlex.quote('gap: ' + gap)} >&2" for gap in freeze["production_gaps"]],
            "exit 2",
        ]
    else:
        lines += [
            f'progress 2 "running {attempts} scheduled attempts in frozen order, Pair D fingerprint before each cluster"',
            f'SERVE_RECORD_PATH={shlex.quote(serve_record_path)}',
            'if [ ! -f "$SERVE_RECORD_PATH" ]; then echo "serve record missing: $SERVE_RECORD_PATH" >&2; exit 2; fi',
            f'{shlex.quote(runner_executable)} "$HARNESS_ROOT/tools/production_campaign.py" --root "$HARNESS_ROOT" campaign "$FREEZE_PATH" "$STORE_PATH" --serve-record "$SERVE_RECORD_PATH"{segment_flag}',
            'progress 3 "runner returned; verdicts must be read from the store, not this wrapper"',
            'echo "CAMPAIGN_SCRIPT_DONE payload_exit_code=0"',
        ]
    return "\n".join(lines) + "\n"
