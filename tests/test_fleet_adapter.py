"""Study L fleet-repo task adapter (Amendment 1 B-3.1).

A fleet task carries a repository, a base commit and a task statement
and is executed in a per-arm directory copy of that repository at the
base commit; the repository's own test suite at the base commit is
the acceptance grading input. These tests pin the task shape, the
directory sandbox, the runner's sandbox selection, the live
validation branch, and the fleet grading fold end to end on real
temporary git repositories — no Docker, no model calls.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from benchmark_runner import cli, runner
from benchmark_runner.experiment import ALL_ARMS
from benchmark_runner.fleet import (
    copy_path,
    grade_store,
    is_fleet_task,
    validate_fleet_task,
)
from benchmark_runner.isolation import DirectorySandbox, DockerSandbox
from benchmark_runner.runner import validate_live
from benchmark_runner.store import Store, write_json

ROOT = Path(__file__).resolve().parents[1]


BASE = "b5539b327f97d728a9c306cb7bfb3ae31eab23de"


def fleet_task(**overrides):
    task = {
        "instance_id": "L-11",
        "task_kind": "fleet_repo",
        "repo": "electrohire/spec-kit-evaluator",
        "base_commit": BASE,
        "problem_statement": "Add the fallback primary check kind.",
        "language": "python",
        "copy_root": "/var/lib/runner/wave-l0-copies",
        "acceptance": {
            "kind": "test_suite",
            "command": "python -m pytest tests -q",
        },
    }
    task.update(overrides)
    return task


def git(directory: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=directory, capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


def make_repo(directory: Path, *, broken: bool = True) -> str:
    directory.mkdir(parents=True)
    git(directory, "init", "-q")
    git(directory, "config", "user.email", "fleet@test.invalid")
    git(directory, "config", "user.name", "Fleet Test")
    (directory / "calc.py").write_text(
        "def add(a, b):\n    return 3\n" if broken else "def add(a, b):\n    return a + b\n"
    )
    tests = directory / "tests"
    tests.mkdir()
    (tests / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add():\n    assert add(1, 1) == 2\n"
    )
    git(directory, "add", "-A")
    git(directory, "commit", "-q", "-m", "base")
    return git(directory, "rev-parse", "HEAD")


# --- task shape ----------------------------------------------------------


def test_fleet_task_shape_validates():
    task = validate_fleet_task(fleet_task())
    assert task["task_kind"] == "fleet_repo"
    assert task["base_commit"] == BASE
    assert task["acceptance"]["kind"] == "test_suite"


@pytest.mark.parametrize(
    "patch",
    [
        {"repo": ""},
        {"repo": "no-slash"},
        {"base_commit": "b5539b3"},  # short hashes are not a base pin
        {"problem_statement": " "},
        {"copy_root": ""},
        {"acceptance": {"kind": "manual", "command": "true"}},
        {"acceptance": {"kind": "test_suite", "command": ""}},
        {"task_kind": "swebench"},
    ],
)
def test_fleet_task_shape_rejects(patch):
    with pytest.raises(ValueError):
        validate_fleet_task(fleet_task(**patch))


def test_is_fleet_task():
    assert is_fleet_task(fleet_task())
    assert not is_fleet_task({"instance_id": "x", "image": "img@sha256:0"})


def test_copy_path_uses_the_assignment_arm_letters(tmp_path):
    task = fleet_task(copy_root=str(tmp_path))
    letters = {"baseline": "A", "spec_kit": "B", "spec_kit_aee": "C",
               "spec_kit_aee_authored": "D"}
    for arm in ALL_ARMS:
        assert copy_path(task, arm) == tmp_path / f"L-11-{letters[arm]}"
    with pytest.raises(ValueError):
        copy_path(task, "matched_repair")


# --- directory sandbox ----------------------------------------------------


def test_directory_sandbox_executes_and_stages_in_a_sibling_tree(tmp_path):
    copy = tmp_path / "L-11-C"
    base = make_repo(copy)
    assets = tmp_path / "assets"
    (assets / ".specify" / "scripts" / "python").mkdir(parents=True)
    (assets / ".specify" / "templates").mkdir(parents=True)
    (assets / ".specify" / "templates" / "constitution-template.md").write_text(
        "# Constitution\n")
    sandbox = DirectorySandbox(copy, base)
    with sandbox:
        result = sandbox.execute("cat calc.py")
        assert result["exit_code"] == 0
        assert "return 3" in result["stdout"]
        sandbox.stage_workflow(assets)
        workflow = tmp_path / "L-11-C.workflow"
        assert (workflow / ".specify" / "memory" / "constitution.md").is_file()
        assert (workflow / "specs").is_dir()
        # The workflow tree never pollutes the copy's git state.
        assert git(copy, "status", "--porcelain") == ""
    assert sandbox.details["sandbox"] == "directory"
    assert sandbox.details["base_commit"] == base
    assert not (tmp_path / "L-11-C.workflow").exists()  # torn down on exit


def test_directory_sandbox_refuses_a_dirty_or_missing_copy(tmp_path):
    copy = tmp_path / "L-11-A"
    base = make_repo(copy)
    (copy / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    with pytest.raises(RuntimeError, match="not a clean base checkout"):
        DirectorySandbox(copy, base).__enter__()
    with pytest.raises(RuntimeError, match="does not exist"):
        DirectorySandbox(tmp_path / "nope", base).__enter__()


# --- runner integration ----------------------------------------------------


def test_make_sandbox_selects_by_task_kind(tmp_path):
    task = fleet_task(copy_root=str(tmp_path))
    sandbox = runner.make_sandbox(task, {"arm": "spec_kit_aee"})
    assert isinstance(sandbox, DirectorySandbox)
    assert sandbox.directory == tmp_path / "L-11-C"
    image_task = {"instance_id": "x", "image": "img@sha256:" + "0" * 64}
    assert isinstance(runner.make_sandbox(image_task, {"arm": "baseline"}),
                      DockerSandbox)


class RecordingProvider:
    """The amendment-1 runner-test provider shape: records its own
    calls in the store and answers done for the scripted phase."""

    def __init__(self, store, identity, script):
        self.store, self.identity, self.script = store, identity, script

    def query(self, messages, phase, timeout):
        self.store.append("calls", {**self.identity, "phase": phase,
                                    "call_id": f"{self.identity['attempt_id']}-{phase}-0",
                                    "input_tokens": 100, "output_tokens": 50,
                                    "usage_status": "reported"})
        return json.dumps({"action": "done", "summary": "fixture",
                           "claims": {"schema_version": "1.0", "claims": []}})


def test_run_executes_a_fleet_attempt_in_its_directory_copy(tmp_path, monkeypatch):
    copy_root = tmp_path / "copies"
    copy = copy_root / "L-11-A"
    base = make_repo(copy)
    task = fleet_task(base_commit=base, copy_root=str(copy_root))
    cfg = {"timeout_seconds": 600, "max_input_tokens": 57344,
           "max_output_tokens": 8192, "token_cap": 250000, "max_calls": 120,
           "max_recovery_rounds": 0, "global_cap_usd": 100,
           "attempt_cap_usd": 25, "purpose": "scored_comparison"}
    manifest = {
        "freeze_id": "f" * 64,
        "config": cfg,
        "tasks": {"tasks": [task]},
        "schedule": [{
            "task_id": "L-11", "arm": "baseline", "repeat": 1,
            "attempt_id": "L-11--baseline--r1", "seed": 7,
        }],
    }
    monkeypatch.setattr(runner, "verify_freeze", lambda root, m: m["freeze_id"])
    monkeypatch.setattr(runner, "validate_live", lambda m, smoke=False: None)

    def factory(cfg_, store, budget, identity):
        return RecordingProvider(store, identity, None)

    monkeypatch.setattr(runner, "make_provider", factory)
    out = tmp_path / "store"
    runner.run(ROOT, manifest, out)
    store = Store(out)
    attempts = list(store.events("attempts"))
    assert attempts[-1]["status"] == "completed"
    assert attempts[-1]["arm"] == "baseline"
    images = list(store.events("images"))
    assert images[-1]["sandbox"] == "directory"
    assert images[-1]["base_commit"] == base


def live_cfg():
    return {
        "purpose": "scored_comparison",
        "provider_backend": "local",
        "experiment_id": "study-l",
        "model": "qwen3.8-27b-q5",
        "price_snapshot_id": "local-inference",
        "price_source": "local inference; no per-token price",
        "budget_authorization": "Study L wave budget (tokens, local serving)",
        "timeout_seconds": 7200,
        "max_input_tokens": 57344,
        "max_output_tokens": 8192,
        "max_calls": 120,
        "max_recovery_rounds": 2,
        "token_cap": 250000,
        "global_cap_usd": 100,
        "attempt_cap_usd": 25,
        "input_price_per_million": 0.0,
        "output_price_per_million": 0.0,
        "cached_input_price_per_million": 0.0,
        "transport": {"min_request_gap_seconds": 1.0, "max_http_attempts": 6,
                      "base_backoff_seconds": 2.0, "max_backoff_seconds": 120.0,
                      "max_total_backoff_seconds": 300.0},
        "reservation_bound_verified": True,
        "grader_smoke_verified": True,
        "solver_image_audit_verified": True,
        "real_smoke_verified": True,
    }


def live_manifest(tasks, schedule):
    return {"config": live_cfg(), "tasks": {"tasks": tasks},
            "schedule": schedule}


def test_validate_live_accepts_fleet_tasks_with_staged_copies(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "check_local_server", lambda: None)
    copy = tmp_path / "L-11-C"
    copy.mkdir()
    task = fleet_task(copy_root=str(tmp_path))
    schedule = [{"task_id": "L-11", "arm": "spec_kit_aee"}]
    assert validate_live(live_manifest([task], schedule)) is None
    with pytest.raises(RuntimeError, match="does not exist"):
        validate_live(live_manifest(
            [task], [{"task_id": "L-11", "arm": "spec_kit_aee_authored"}]))


def test_validate_live_refuses_a_missing_arm_copy(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "check_local_server", lambda: None)
    task = fleet_task(copy_root=str(tmp_path))
    schedule = [{"task_id": "L-11", "arm": "spec_kit_aee_authored"}]
    with pytest.raises(RuntimeError, match="copy .* does not exist"):
        validate_live(live_manifest([task], schedule))


def test_validate_live_still_fails_closed_on_a_bad_image_task(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "check_local_server", lambda: None)
    copy = tmp_path / "L-11-A"
    copy.mkdir()
    image_task = {"instance_id": "needle", "image": "not-pinned"}
    schedule = [{"task_id": "L-11", "arm": "baseline"},
                {"task_id": "needle", "arm": "baseline"}]
    with pytest.raises(ValueError, match="pinned by registry digest"):
        validate_live(live_manifest([fleet_task(copy_root=str(tmp_path)),
                                     image_task], schedule))


# --- fleet grading ----------------------------------------------------------


def graded_store(tmp_path: Path):
    """A store holding one fleet task and three attempts: fixed,
    unfixed, and a patch that does not apply."""
    copy_root = tmp_path / "copies"
    copy = copy_root / "L-11-C"
    base = make_repo(copy)
    task = fleet_task(
        base_commit=base,
        copy_root=str(copy_root),
        acceptance={"kind": "test_suite",
                    "command": f"{sys.executable} -m pytest tests -q"},
    )
    store = Store(tmp_path / "store")
    write_json(store.root / "freeze.json", {
        "config": {"experiment_id": "study-l"},
        "tasks": {"tasks": [task]},
    })

    def attempt(attempt_id: str, patch_text: str) -> None:
        patch = store.artifact(patch_text.encode())
        store.append("attempts", {
            "attempt_id": attempt_id, "task_id": "L-11", "arm": "spec_kit_aee",
            "status": "completed",
            "patch": patch,
        })

    (copy / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    # The diff must be captured byte-exact: stripping the trailing
    # newline corrupts the patch for git apply.
    fixed_patch = subprocess.run(
        ["git", "diff", "HEAD"], cwd=copy, capture_output=True, check=True
    ).stdout.decode()
    git(copy, "checkout", "--", "calc.py")
    attempt("L-11--spec_kit_aee--r1", fixed_patch)
    attempt("L-11--spec_kit_aee--r2", "")
    attempt("L-11--spec_kit_aee--r3", "this is not a diff\n")
    return store


def test_grade_store_scores_the_base_suite(tmp_path):
    store = graded_store(tmp_path)
    graded = grade_store(store)
    by_id = {row["attempt_id"]: row for row in graded}
    fixed = by_id["L-11--spec_kit_aee--r1"]
    assert fixed["resolved"] is True
    assert fixed["suite_exit_code"] == 0
    assert fixed["grader_exit_code"] == 0
    unfixed = by_id["L-11--spec_kit_aee--r2"]
    assert unfixed["resolved"] is False
    assert unfixed["suite_exit_code"] == 1
    assert unfixed["grader_exit_code"] == 0  # the grader completed its work
    broken = by_id["L-11--spec_kit_aee--r3"]
    assert broken["resolved"] is None
    assert broken["grader_exit_code"] != 0
    events = list(store.events("grades"))
    assert {event["attempt_id"] for event in events} == set(by_id)
    assert all(event["log"] for event in events)
    # Re-running grades nothing twice.
    assert grade_store(store) == []


def test_grade_fleet_cli(tmp_path, capsys):
    store = graded_store(tmp_path)
    assert cli.main(["grade-fleet", str(store.root)]) == 0
    assert "fleet_grading_finished" in capsys.readouterr().out
    assert len(list(store.events("grades"))) == 3
