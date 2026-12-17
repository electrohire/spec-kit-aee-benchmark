"""Study L Wave L-0 campaign freeze (prospective, 2026-11-29).

The Wave L-0 campaign of the ninety-day Spec-Kit + AEE test program:
two fleet-repo tasks (L-11, L-17), four arms at repeats 1, the
assignment artifact's ordered schedule, Pair D serving at the local
endpoint, a 250,000-token per-attempt ceiling. Building the freeze
is offline — no model calls, no spend. Scored runs happen only in
the registered window (2026-11-30 to 2026-12-02) under the
coordinator's direction.

The serving gates that can only be proven in the window — the
fleet grader smoke on the staged copies, the staged-copy audit,
and a real adapter smoke — are recorded unverified in this freeze,
so validate_live refuses a run until the window procedure proves
them and supersedes this freeze with one that records the evidence.
The reservation bound is different: it is arithmetic over the
frozen Pair D recipe, so the builder verifies it here and fails
closed if the recipe ever stops summing to its context.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .experiment import (
    frozen_paths,
    ordered_schedule,
    source_hash,
    verifier_provenance_of,
)
from .fleet import validate_fleet_task
from .preflight import PAIR_D_RECIPE
from .serving import LOOPBACK_LOCAL_BASE_URL
from .store import canonical, sha, write_json

ROOT = Path(__file__).resolve().parents[2]

WAVE_L0_SEED = 13871159217557998682
TOKEN_CAP = 250000
WAVE_BUDGET_TOKENS = 1870000
COPY_ROOT = "/var/lib/runner/wave-l0-copies"
LOCAL_BASE_URL = LOOPBACK_LOCAL_BASE_URL

TASKS: list[dict[str, Any]] = [
    {
        "instance_id": "L-11",
        "task_kind": "fleet_repo",
        "repo": "electrohire/spec-kit-evaluator",
        "base_commit": "b5539b327f97d728a9c306cb7bfb3ae31eab23de",
        "problem_statement": (
            "Add the fallback primary check kind (Amendment 2 adopted basis): "
            "a per-deliverable all-in cost contrast between two arms with "
            "acceptance rate as a co-primary gate that must not fall; the "
            "per-accepted ratio is emitted as a descriptive statistic only "
            "and can carry no verdict."
        ),
        "language": "python",
        "copy_root": COPY_ROOT,
        "acceptance": {"kind": "test_suite",
                       "command": "python -m pytest tests -q"},
    },
    {
        "instance_id": "L-17",
        "task_kind": "fleet_repo",
        "repo": "electrohire/spec-kit-aee",
        "base_commit": "45ac46e7d67e083638bb01defbc3bcb5a21aad4e",
        "problem_statement": (
            "Add an extension self-provision floor test: when the invoking "
            "Python lacks the engine floor range, the extension provisions "
            ">=1.6.0,<2 into its runtime and reports the provisioned version."
        ),
        "language": "python",
        "copy_root": COPY_ROOT,
        "acceptance": {"kind": "test_suite",
                       "command": "python -m pytest tests -q"},
    },
]

# The assignment artifact's per-cluster arm orders (registration
# assignment artifact section 4, master seed above): L-11 runs
# C, B, D, A; L-17 runs A, C, D, B.
ARM_ORDERS = {
    "L-11": ("spec_kit_aee", "spec_kit", "spec_kit_aee_authored", "baseline"),
    "L-17": ("baseline", "spec_kit_aee", "spec_kit_aee_authored", "spec_kit"),
}


def wave_l0_tasks() -> list[dict[str, Any]]:
    return [validate_fleet_task(dict(task)) for task in TASKS]


def wave_l0_schedule_entries() -> list[dict[str, Any]]:
    entries = []
    for task in TASKS:
        for arm in ARM_ORDERS[task["instance_id"]]:
            entries.append({
                "task_id": task["instance_id"],
                "arm": arm,
                "repeat": 1,
                "attempt_id": f"{task['instance_id']}--{arm}--r1",
                "seed": WAVE_L0_SEED,
                "verifier_provenance": verifier_provenance_of(arm),
            })
    return entries


def wave_l0_config(entries: list[dict[str, Any]]) -> dict[str, Any]:
    # Historical as-run shape, deliberately not corrected here:
    # L-0 sent no chat_template_kwargs, so preserve_thinking was
    # not set request-side and its effective default is unproven
    # (Decision 64 deviation, docs/protocol.md).  Never reuse this
    # builder for production; L-A/L-B use decision_49_runner_config,
    # which requires the exact request-side key, and the pilot is
    # never pooled with the scored cohort.
    recipe = PAIR_D_RECIPE
    return {
        "schema_version": 1,
        "purpose": "scored_comparison",
        "seed": WAVE_L0_SEED,
        "repeats": 1,
        "schedule_mode": "ordered",
        "schedule_entries": entries,
        "provider_backend": "local",
        "model": recipe["alias"],
        "local_base_url": LOCAL_BASE_URL,
        "context": recipe["context_size"],
        "max_input_tokens": recipe["max_input_tokens"],
        "max_output_tokens": recipe["max_output_tokens"],
        "token_cap": TOKEN_CAP,
        "timeout_seconds": 7200,
        "max_calls": 120,
        "max_recovery_rounds": 2,
        "global_cap_usd": 100,
        "attempt_cap_usd": 25,
        "price_snapshot_id": "local-inference",
        "price_source": (
            "Local inference on the runner host (llama.cpp serving the "
            "Pair D recipe at http://127.0.0.1:8080/v1); zero marginal "
            "API cost; LocalProvider settles every call at $0 "
            "(cost_basis local_inference). Dollar caps are the harness "
            "Budget guard only; the binding caps are the native-token caps."
        ),
        "prices": {"input": 0.0, "cached_input": 0.0, "output": 0.0},
        "currency": "USD",
        "service_tier": "local",
        "budget_authorization": (
            "Study L Wave L-0 (registered window 2026-11-30 to "
            "2026-12-02, Days 15-17): wave budget 1,870,000 native "
            "tokens, all calls counted; per-deliverable ceiling "
            "250,000 native tokens, ceiling-censored at the cap. "
            "Local API spend $0."
        ),
        "transport": {
            "min_request_gap_seconds": 1.0,
            "max_http_attempts": 6,
            "base_backoff_seconds": 2.0,
            "max_backoff_seconds": 120.0,
            "max_total_backoff_seconds": 300.0,
        },
        # PC-3 setup sharing never crosses an arm boundary in this
        # campaign (the C/D distinction amendment): setup records are
        # namespaced by arm and construction is disabled.
        "setup_key_scope": "arm",
        "program_caps": {
            "per_attempt_native_tokens": TOKEN_CAP,
            "wave_native_tokens": WAVE_BUDGET_TOKENS,
        },
        "reservation_bound_verified": True,
        "grader_smoke_verified": False,
        "solver_image_audit_verified": False,
        "real_smoke_verified": False,
    }


def build_wave_l0_freeze(output, root=ROOT) -> dict[str, Any]:
    """Build and write the Wave L-0 freeze manifest (exclusive).

    Offline and fail-closed: the Pair D reservation bound is checked
    against the recipe's context before the verified flag is set,
    the fleet tasks are shape-validated, and the schedule is built
    through ordered_schedule, so the frozen order is the assignment
    artifact's order by construction.
    """
    root = Path(root).resolve()
    recipe = PAIR_D_RECIPE
    if recipe["max_input_tokens"] + recipe["max_output_tokens"] != recipe["context_size"]:
        raise ValueError(
            "Pair D reservation bound does not sum to the recipe context: "
            f"{recipe['max_input_tokens']} + {recipe['max_output_tokens']} "
            f"!= {recipe['context_size']}")
    tasks = wave_l0_tasks()
    entries = wave_l0_schedule_entries()
    schedule = ordered_schedule(entries, tasks)
    manifest: dict[str, Any] = {
        "schema_version": 1,
        "files": {name: source_hash(root / name) for name in frozen_paths(root)},
        "config": wave_l0_config(entries),
        "tasks": {
            "schema_version": 1,
            "seed": WAVE_L0_SEED,
            "selection": ("Study L task bank v2 (2026-11-12): clusters "
                          "L-11 and L-17, the Wave L-0 pilot set"),
            "tasks": tasks,
        },
        "schedule": schedule,
        "serving": {
            "standard": "Pair D, unchanged",
            "recipe": dict(recipe),
            "endpoint": LOCAL_BASE_URL,
            "gate": ("Fingerprint verified from the server itself before "
                     "the first scored call (preflight.verify_serving "
                     "against PAIR_D_RECIPE); a refusal is an equipment "
                     "halt at zero scored spend."),
        },
        "reservation_verification": {
            "context_size": recipe["context_size"],
            "max_input_tokens": recipe["max_input_tokens"],
            "max_output_tokens": recipe["max_output_tokens"],
            "bound": "max_input_tokens + max_output_tokens == context_size",
            "verified": True,
        },
        "notes": (
            "Wave L-0 freeze, built offline 2026-11-29: no production "
            "run and no model calls were made. Copies are staged per "
            "arm at /var/lib/runner/wave-l0-copies by the wave run "
            "procedure before the window opens. grader_smoke_verified, "
            "solver_image_audit_verified and real_smoke_verified are "
            "recorded false: the fleet grader smoke on the staged "
            "copies, the staged-copy audit and the real adapter smoke "
            "are window-time gates, proven in the registered window "
            "(2026-11-30 to 2026-12-02) under the coordinator's "
            "direction and recorded in a superseding freeze before "
            "any scored call. validate_live refuses a run on this "
            "freeze as it stands, by design."
        ),
    }
    manifest["freeze_id"] = sha(canonical(
        {k: v for k, v in manifest.items() if k != "freeze_id"}))
    write_json(output, manifest, exclusive=True)
    return manifest
