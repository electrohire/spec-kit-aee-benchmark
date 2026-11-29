"""Wave L-0 campaign freeze (Study L, prospective 2026-11-29).

The freeze builder is offline and deterministic: two fleet tasks,
four arms at repeats 1, the assignment artifact's ordered schedule,
the Pair D recipe named at the local endpoint, a 250,000-token
per-attempt ceiling, and the window-time serving gates recorded
unverified. The committed freeze at manifests/freeze-study-l-wave-l0.json
must rebuild byte-identically (same freeze_id) from this tree and
pass verify_freeze against it.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from benchmark_runner import cli
from benchmark_runner.experiment import verify_freeze
from benchmark_runner.preflight import PAIR_D_RECIPE
from benchmark_runner.store import canonical, read_json, sha
from benchmark_runner.study_l import build_wave_l0_freeze

ROOT = Path(__file__).resolve().parents[1]
COMMITTED = ROOT / "manifests" / "freeze-study-l-wave-l0.json"

EXPECTED_ORDER = [
    "L-11--spec_kit_aee--r1", "L-11--spec_kit--r1",
    "L-11--spec_kit_aee_authored--r1", "L-11--baseline--r1",
    "L-17--baseline--r1", "L-17--spec_kit_aee--r1",
    "L-17--spec_kit_aee_authored--r1", "L-17--spec_kit--r1",
]


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    output = tmp_path_factory.mktemp("wave-l0") / "freeze.json"
    return build_wave_l0_freeze(output, root=ROOT)


def test_schedule_is_the_assignment_order_with_provenance(built):
    assert [row["attempt_id"] for row in built["schedule"]] == EXPECTED_ORDER
    provenance = {row["attempt_id"]: row["verifier_provenance"]
                  for row in built["schedule"]}
    assert provenance["L-11--spec_kit_aee--r1"] == "preexisting"
    assert provenance["L-11--spec_kit_aee_authored--r1"] == "authored_for_task"
    assert provenance["L-17--spec_kit_aee_authored--r1"] == "authored_for_task"
    assert provenance["L-17--baseline--r1"] == "none"
    assert all(row["seed"] == 13871159217557998682 for row in built["schedule"])


def test_config_names_pair_d_and_the_registered_caps(built):
    cfg = built["config"]
    assert cfg["purpose"] == "scored_comparison"
    assert cfg["provider_backend"] == "local"
    assert cfg["model"] == PAIR_D_RECIPE["alias"] == "qwen3.8-27b-q5"
    assert cfg["local_base_url"] == "http://127.0.0.1:8080/v1"
    assert cfg["max_input_tokens"] == PAIR_D_RECIPE["max_input_tokens"]
    assert cfg["max_output_tokens"] == PAIR_D_RECIPE["max_output_tokens"]
    assert cfg["token_cap"] == 250000
    assert cfg["repeats"] == 1
    assert cfg["schedule_mode"] == "ordered"
    assert cfg["setup_key_scope"] == "arm"
    assert "share_campaign_setup" not in cfg
    assert cfg["prices"] == {"input": 0.0, "cached_input": 0.0, "output": 0.0}
    assert cfg["program_caps"] == {"per_attempt_native_tokens": 250000,
                                    "wave_native_tokens": 1870000}
    # The reservation bound is verified arithmetic; the serving
    # gates are honestly unverified until the window proves them.
    assert cfg["reservation_bound_verified"] is True
    assert built["reservation_verification"]["verified"] is True
    assert (PAIR_D_RECIPE["max_input_tokens"] + PAIR_D_RECIPE["max_output_tokens"]
            == PAIR_D_RECIPE["context_size"])
    assert cfg["grader_smoke_verified"] is False
    assert cfg["solver_image_audit_verified"] is False
    assert cfg["real_smoke_verified"] is False


def test_tasks_are_the_two_bank_clusters(built):
    tasks = {task["instance_id"]: task for task in built["tasks"]["tasks"]}
    assert set(tasks) == {"L-11", "L-17"}
    l11, l17 = tasks["L-11"], tasks["L-17"]
    assert l11["repo"] == "electrohire/spec-kit-evaluator"
    assert l11["base_commit"] == "b5539b327f97d728a9c306cb7bfb3ae31eab23de"
    assert l11["problem_statement"].startswith(
        "Add the fallback primary check kind (Amendment 2 adopted basis):")
    assert l11["problem_statement"].endswith("can carry no verdict.")
    assert l17["repo"] == "electrohire/spec-kit-aee"
    assert l17["base_commit"] == "45ac46e7d67e083638bb01defbc3bcb5a21aad4e"
    assert l17["problem_statement"].startswith(
        "Add an extension self-provision floor test:")
    for task in tasks.values():
        assert task["task_kind"] == "fleet_repo"
        assert task["copy_root"] == "/var/lib/runner/wave-l0-copies"
        assert task["acceptance"] == {"kind": "test_suite",
                                       "command": "python -m pytest tests -q"}


def test_built_freeze_verifies(built):
    assert verify_freeze(ROOT, built)["freeze_id"] == built["freeze_id"]


def test_committed_freeze_is_this_build(built):
    committed = read_json(COMMITTED)
    # Internal consistency: the recorded hash is the hash of the rest.
    assert committed["freeze_id"] == sha(canonical(
        {k: v for k, v in committed.items() if k != "freeze_id"}))
    assert [row["attempt_id"] for row in committed["schedule"]] == EXPECTED_ORDER
    assert verify_freeze(ROOT, committed)["freeze_id"] == committed["freeze_id"]
    # A rebuild from this tree is the same freeze, byte for byte in
    # everything the hash covers.
    assert built["freeze_id"] == committed["freeze_id"]
    assert built == committed


def test_freeze_is_exclusive_and_cli_reachable(tmp_path):
    output = tmp_path / "freeze.json"
    assert cli.main(["--root", str(ROOT), "freeze-wave-l0", str(output)]) == 0
    manifest = read_json(output)
    assert manifest["config"]["token_cap"] == 250000
    with pytest.raises((FileExistsError, OSError)):
        build_wave_l0_freeze(output, root=ROOT)
