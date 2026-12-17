"""Production isolation gates: offline, fakes and temp git repos only.

No test here downloads anything, contacts a model or a server, or
runs a grading command for real: grading and smoke execution goes
through injected fake runners, and git work stays in tmp_path.
"""
import hashlib
import json
import subprocess

import pytest

from benchmark_runner.preflight import PAIR_D_RECIPE
from benchmark_runner.production_isolation import (
    FLEET_GRADING_ENVIRONMENTS,
    SWE_VERIFIED_REVISION,
    WAVE_LA_SWE_CLUSTERS,
    IsolationError,
    audit_git_copy,
    execute_plan,
    fold_swe_grade,
    grading_env_build_plan,
    grading_environment,
    hash_pin_files,
    oracle_smoke_fleet,
    oracle_smoke_swe,
    parse_swe_records,
    production_sandbox_gate,
    prune_git_copy,
    rehydrate_swe_tasks,
    require_isolated_copy,
    require_production_sandbox,
    task_instance_map,
    validate_pair_d_fingerprint,
    validate_swe_image_audit,
)

DIGEST = "a" * 64
IMAGE = f"swebench/sweb.eval.x86_64.django_1776_django-16642@sha256:{DIGEST}"
L24 = WAVE_LA_SWE_CLUSTERS[0]


def swe_record(**over):
    record = {
        "instance_id": L24["instance_id"], "repo": L24["repo"],
        "base_commit": L24["base_commit"],
        "problem_statement": "QuerySet.bulk_create drops the thing.\n\nDetails.",
        "patch": "GOLD", "test_patch": "HIDDEN TESTS",
        "FAIL_TO_PASS": ["test_secret"], "PASS_TO_PASS": ["test_other"],
        "hints_text": "a hint", "environment_setup_commit": "b" * 40,
        "version": "5.0", "created_at": "2023-01-01",
        "some_future_upstream_field": "also stripped",
    }
    record.update(over)
    return record


def rehydrate(records=None, **over):
    kwargs = {"revision": SWE_VERIFIED_REVISION, "expectations": [L24],
              "images": {L24["instance_id"]: IMAGE}}
    kwargs.update(over)
    return rehydrate_swe_tasks(records if records is not None else [swe_record()],
                               **kwargs)


# ------------------------------------------------------------------ SWE

def test_rehydration_strips_hidden_and_hashes_problem():
    result = rehydrate()
    task = result["tasks"][0]
    assert task["instance_id"] == "django__django-16642"  # grading.py identity
    assert task["cluster_id"] == "L-24"
    assert task["problem_statement_sha256"] == hashlib.sha256(
        task["problem_statement"].encode()).hexdigest()
    blob = json.dumps(result)
    for leaked in ("GOLD", "HIDDEN TESTS", "test_secret", "a hint",
                   "also stripped"):
        assert leaked not in blob
    assert {"patch", "test_patch", "FAIL_TO_PASS"} <= set(
        result["hidden_fields_stripped"])
    assert result["task_instance_map"] == {"L-24": "django__django-16642"}
    assert task_instance_map(result["tasks"]) == result["task_instance_map"]
    assert task["swe_grading"]["swebench"] == "5.0.2"


def test_rehydration_accepts_jsonl_and_ignores_extra_records():
    extra = swe_record(instance_id="sympy__sympy-1")
    text = "\n".join(json.dumps(r) for r in (extra, swe_record()))
    assert rehydrate(text)["tasks"][0]["cluster_id"] == "L-24"
    assert len(parse_swe_records({"records": [swe_record()]})) == 1


@pytest.mark.parametrize("over,records", [
    ({"revision": "c" * 40}, None),                       # wrong revision
    ({"revision": "main"}, None),                         # unpinned
    ({"images": {}}, None),                               # no image
    ({"images": {L24["instance_id"]: "swebench/x:latest"}}, None),
    ({"images": {L24["instance_id"]: f"swebench/x:latest@sha256:{DIGEST}"}}, None),
    ({"images": {L24["instance_id"]: "swebench/x@sha256:short"}}, None),
    ({}, [swe_record(base_commit="d" * 40)]),             # base mismatch
    ({}, [swe_record(repo="other/repo")]),
    ({}, [swe_record(problem_statement="Benchmark-grade instance x")]),
    ({}, [swe_record(problem_statement="REHYDRATE_FROM_PINNED_UPSTREAM")]),
    ({}, [swe_record(problem_statement="  ")]),
    ({}, [swe_record(), swe_record()]),                   # duplicate
    ({}, [swe_record(instance_id="django__django-999")]),  # missing
])
def test_rehydration_fails_closed(over, records):
    with pytest.raises(ValueError):
        rehydrate(records, **over)


def test_fold_consumes_resolved_bool_directly():
    mapping = {"django__django-16642": "L-24"}
    # Exit codes disagreeing with the boolean never win, and no suite
    # exit code is invented or carried.
    folded = fold_swe_grade(
        {"attempt_id": "a1", "task_id": "django__django-16642",
         "resolved": False, "grader_exit_code": 0, "suite_exit_code": 0},
        mapping)
    assert folded["resolved"] is False and folded["cluster_id"] == "L-24"
    assert "suite_exit_code" not in folded
    assert fold_swe_grade({"task_id": "django__django-16642", "resolved": True,
                           "grader_exit_code": 0, "suite_exit_code": 1},
                          mapping)["accepted"] is True
    for bad in ({"resolved": None}, {"resolved": 1},
                {"resolved": True, "grader_exit_code": 2}):
        with pytest.raises(ValueError):
            fold_swe_grade({"task_id": "django__django-16642", **bad}, mapping)
    with pytest.raises(ValueError):
        fold_swe_grade({"task_id": "L-24", "resolved": True}, mapping)


def test_swe_image_audit_gate():
    task = rehydrate()["tasks"][0]
    probe = {"image": IMAGE, "head": L24["base_commit"], "status_porcelain": "",
             "refs": [], "remotes": [], "reflogs": [], "non_ancestor_commits": [],
             "test_patch_present": False, "gold_patch_present": False,
             "hidden_tests_present": False}
    assert validate_swe_image_audit(task, probe)["ok"]
    for key, value in (("refs", ["refs/heads/main"]), ("status_porcelain", " M x"),
                       ("test_patch_present", True), ("head", "e" * 40)):
        assert not validate_swe_image_audit(task, {**probe, key: value})["ok"]
    assert not validate_swe_image_audit(task, {})["ok"]  # absent != clean


# ------------------------------------------------------------- git copy

def git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture()
def staged(tmp_path):
    """A full clone detached at the base, future history and all:
    exactly what Wave L-0 staging produced."""
    source = tmp_path / "source"
    source.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(source)], check=True)
    git(source, "config", "user.email", "t@example.invalid")
    git(source, "config", "user.name", "T")
    (source / "a.txt").write_text("base\n")
    git(source, "add", "."); git(source, "commit", "-qm", "base")
    base = git(source, "rev-parse", "HEAD")
    (source / "a.txt").write_text("the later fix\n")
    git(source, "commit", "-qam", "future fix")
    future = git(source, "rev-parse", "HEAD")
    git(source, "tag", "-a", "v9", "-m", "later")
    git(source, "branch", "side")
    copy = tmp_path / "L-09-A"
    subprocess.run(["git", "clone", "-q", "--no-hardlinks", str(source),
                    str(copy)], check=True)
    git(copy, "checkout", "-q", "--detach", base)
    return copy, base, future


def test_full_clone_at_base_fails_audit(staged):
    copy, base, future = staged
    record = audit_git_copy(copy, base)
    assert not record["ok"]
    assert record["head"] == base and record["status_porcelain"] == ""
    assert future in record["non_ancestor_commits"]
    assert record["remotes"] and record["refs"] and record["reflogs"]
    with pytest.raises(IsolationError):
        require_isolated_copy(copy, base)


def test_prune_removes_future_history_and_passes(staged):
    copy, base, future = staged
    record = prune_git_copy(copy, base)
    assert record["ok"] and record["non_ancestor_commits"] == []
    assert record["refs"] == record["remotes"] == record["reflogs"] == []
    # The future object itself is gone, not merely unreferenced.
    assert subprocess.run(["git", "-C", str(copy), "cat-file", "-e", future],
                          capture_output=True).returncode != 0
    assert require_isolated_copy(copy, base, write_probe=True)["ok"]
    assert len(record["record_sha256"]) == 64


def test_prune_refuses_dirty_and_audit_refuses_worktree(staged, tmp_path):
    copy, base, _ = staged
    (copy / "a.txt").write_text("attempt work\n")
    with pytest.raises(IsolationError):
        prune_git_copy(copy, base)
    linked = tmp_path / "linked"
    git(copy, "worktree", "add", "-q", "--detach", str(linked), base)
    assert not audit_git_copy(linked, base)["ok"]
    assert not audit_git_copy(tmp_path / "absent", base)["ok"]


def test_audit_catches_stale_workflow_sibling(staged):
    copy, base, _ = staged
    prune_git_copy(copy, base)
    (copy.parent / (copy.name + ".workflow")).mkdir()
    assert not audit_git_copy(copy, base)["ok"]


# ----------------------------------------------------- production sandbox

DIRECTORY = {"sandbox": "directory", "directory": "/x/L-09-A",
             "network": "unisolated (host process)", "mounts": [], "image": None}
CONTAINER = {"kind": "container", "container_id": "b" * 64, "image": IMAGE,
             "network_mode": "none", "cap_drop": ["ALL"],
             "security_opt": ["no-new-privileges:true"],
             "mounts": [{"source": "/x/L-09-A", "destination": "/testbed"}]}
NAMESPACE = {"kind": "mount_namespace", "mount_namespace_id": "mnt:[1]",
             "host_mount_namespace_id": "mnt:[2]", "private_propagation": True,
             "network": "none", "visible_roots": ["/testbed", "/workflow"],
             "mounts": [{"source": "/x/L-09-A", "destination": "/testbed"}]}


def test_directory_sandbox_refused_for_production():
    assert not production_sandbox_gate(DIRECTORY)["ok"]
    with pytest.raises(IsolationError):
        require_production_sandbox(DIRECTORY)
    # Self-asserted booleans are not evidence.
    assert not production_sandbox_gate(
        DIRECTORY, {"isolated": True, "siblings_visible": False})["ok"]
    assert not production_sandbox_gate(
        DIRECTORY, {**CONTAINER, "network_mode": "host"})["ok"]
    assert not production_sandbox_gate(DIRECTORY, {
        **CONTAINER, "mounts": [{"source": "/", "destination": "/testbed"}]})["ok"]
    assert not production_sandbox_gate(DIRECTORY, {
        **NAMESPACE, "mount_namespace_id": "mnt:[2]"})["ok"]


def test_real_isolation_evidence_and_docker_pass():
    assert require_production_sandbox(DIRECTORY, CONTAINER)["ok"]
    assert require_production_sandbox(DIRECTORY, NAMESPACE)["ok"]
    assert production_sandbox_gate(
        {"image": IMAGE, "mounts": [], "network": "none"})["ok"]
    assert not production_sandbox_gate(
        {"image": "swebench/x:latest", "mounts": [], "network": "none"})["ok"]


# ------------------------------------------- grading envs / oracle smoke

class FakeRunner:
    def __init__(self, script=None):
        self.calls, self.script = [], script or (lambda argv: (0, ""))

    def __call__(self, argv, cwd=None, env=None, timeout=None):
        self.calls.append({"argv": argv, "cwd": cwd, "env": env,
                           "timeout": timeout})
        code, out = self.script(argv)
        return {"exit_code": code, "stdout": out, "stderr": ""}


BASE = "f" * 40


def test_grading_environments_are_per_repo():
    assert set(FLEET_GRADING_ENVIRONMENTS) == {
        "electrohire/spec-kit-evaluator", "electrohire/spec-kit-aee",
        "electrohire/spec-kit-aee-benchmark",
        "electrohire/applied-epistemic-engineering"}
    bench = grading_environment("electrohire/spec-kit-aee-benchmark")
    assert bench["acceptance_command"] == "python scripts/check_active_harness.py"
    assert grading_environment("electrohire/applied-epistemic-engineering")[
        "pythonpath"] == "src"
    with pytest.raises(ValueError):
        grading_environment("electrohire/unknown")


def test_env_build_plan_and_execution_via_fake(tmp_path):
    checkout, env = tmp_path / "grade", tmp_path / "envs" / "evaluator"
    plan = grading_env_build_plan("electrohire/spec-kit-evaluator", BASE,
                                  checkout, env)
    argvs = [s["argv"] for s in plan["steps"]]
    assert any("--require-hashes" in a and a[-1].endswith("requirements/ci.txt")
               for a in argvs)
    assert [a[0] for a in argvs if a[0] in ("bash", "jq", "pwsh")] == \
        ["bash", "jq", "pwsh"]
    runner = FakeRunner(lambda a: (0, BASE + "\n") if a[-1] == "HEAD" else (0, ""))
    record = execute_plan(plan, runner=runner)
    assert record["ok"] and record["model_calls"] == 0
    assert record["steps_run"] == record["steps_total"]
    # A checkout at the wrong commit stops the plan before any install.
    wrong = FakeRunner(lambda a: (0, "0" * 40))
    stopped = execute_plan(plan, runner=wrong)
    assert not stopped["ok"] and stopped["steps_run"] == 1
    with pytest.raises(ValueError):
        grading_env_build_plan("electrohire/spec-kit-aee", BASE, checkout,
                               checkout / ".venv")


def test_benchmark_env_plan_is_locked_uv_outside_copy(tmp_path):
    plan = grading_env_build_plan("electrohire/spec-kit-aee-benchmark", BASE,
                                  tmp_path / "grade", tmp_path / "env")
    uv = next(s for s in plan["steps"] if s["argv"][0] == "uv")
    assert uv["argv"] == ["uv", "sync", "--locked", "--group", "dev"]
    assert uv["env"]["UV_PROJECT_ENVIRONMENT"] == str(tmp_path / "env")
    (tmp_path / "grade").mkdir()
    (tmp_path / "grade" / "pyproject.toml").write_text("x")
    with pytest.raises(ValueError):        # uv.lock missing
        hash_pin_files(tmp_path / "grade", "electrohire/spec-kit-aee-benchmark")


def fleet_runner(suite_code):
    def script(argv):
        if argv[-1] == "HEAD":
            return 0, BASE
        if argv[:2] == ["git", "-C"]:
            return 0, ""
        return suite_code, "suite output"
    return FakeRunner(script)


def test_fleet_oracle_smoke_gate(tmp_path):
    runner = fleet_runner(0)
    record = oracle_smoke_fleet("electrohire/applied-epistemic-engineering",
                                tmp_path / "c", tmp_path / "e", runner=runner,
                                base_commit=BASE)
    assert record["ok"] and record["resolved"] is True
    assert record["model_calls"] == 0 and record["patch"] == "empty"
    suite = runner.calls[-1]
    assert suite["argv"] == ["python", "-m", "pytest", "-q"]
    assert suite["env"]["PATH"].startswith(str(tmp_path / "e" / "bin"))
    assert suite["env"]["PYTHONPATH"] == str(tmp_path / "c" / "src")
    red = oracle_smoke_fleet("electrohire/spec-kit-aee", tmp_path / "c",
                             tmp_path / "e", runner=fleet_runner(1),
                             base_commit=BASE)
    assert not red["ok"] and red["resolved"] is False   # definitive, still no pass
    broken = oracle_smoke_fleet("electrohire/spec-kit-aee", tmp_path / "c",
                                tmp_path / "e", runner=fleet_runner(4),
                                base_commit=BASE)
    assert not broken["ok"] and broken["resolved"] is None


def test_swe_oracle_smoke_empty_prediction(tmp_path):
    task = rehydrate()["tasks"][0]

    def grader(resolved):
        def run(argv, cwd=None, env=None, timeout=None):
            report = tmp_path / "work" / "logs" / "report.json"
            report.parent.mkdir(parents=True, exist_ok=True)
            report.write_text(json.dumps(
                {task["instance_id"]: {"resolved": resolved}}))
            return {"exit_code": 0, "stdout": "", "stderr": ""}
        return run

    record = oracle_smoke_swe(task, tmp_path / "work", tmp_path / "tasks",
                              runner=grader(False), run_id="smoke-test")
    assert record["ok"] and record["resolved"] is False
    assert record["command"][:3] == ["swebench", "eval", "verified"]
    assert record["model_calls"] == 0
    prediction = json.loads((tmp_path / "work" / "predictions.jsonl").read_text())
    assert prediction["model_patch"] == ""
    assert prediction["instance_id"] == "django__django-16642"
    with pytest.raises(ValueError):        # stale reports can never bind
        oracle_smoke_swe(task, tmp_path / "work", tmp_path / "tasks",
                         runner=grader(False))
    bad = oracle_smoke_swe(task, tmp_path / "w2", tmp_path / "tasks",
                           runner=lambda *a, **k: {"exit_code": 0, "stdout": "",
                                                   "stderr": ""})
    assert not bad["ok"] and bad["resolved"] is None


# ------------------------------------------------------------ Pair D

def metadata(**over):
    record = {**PAIR_D_RECIPE, "endpoint": "http://127.0.0.1:8080/v1"}
    record.update(over)
    return record


REQUEST = {"chat_template_kwargs": {"preserve_thinking": True}}
def _pair_d(metadata_, argv=(), **kw):
    return validate_pair_d_fingerprint(metadata_, argv, request_config=REQUEST, **kw)


ARGV = ["llama-server", "-m", "/models/Qwen3.8-27B-UD-Q5_K_XL.gguf",
        "--alias", "qwen3.8-27b-q5", "-c", "65536", "--parallel", "1",
        "--host", "127.0.0.1", "--port", "8080",
        "--chat-template-kwargs", '{"preserve_thinking": true}']


def test_pair_d_eleven_of_eleven():
    record = _pair_d(metadata(), ARGV)
    assert record["admitted"] and record["exit_code"] == 0
    assert (record["passed"], record["total"]) == (11, 11)
    assert record["checks"]["parallel"] is True
    assert record["fingerprint"]["parallel"] == 1


def test_pair_d_parallel_is_load_bearing():
    for argv in ([a for a in ARGV if a not in ("--parallel", "1")],
                 [a if a != "1" else "4" for a in ARGV],
                 ARGV + ["--parallel", "2"]):
        record = _pair_d(metadata(), argv)
        assert not record["admitted"] and record["exit_code"] == 2
        assert record["checks"]["parallel"] is False
    # Metadata alone claiming parallel=1 does not admit.
    assert not _pair_d(metadata(parallel=1), [])["admitted"]
    assert not _pair_d(
        metadata(server_slots=4), ARGV)["admitted"]


def test_pair_d_refuses_drift_and_unreachable():
    for over in ({"weights_sha256": "0" * 64}, {"context_size": 32768},
                 {"grammar": True}, {"preserve_thinking": False},
                 {"max_output_tokens": 8192.0}, {"alias": "other"},
                 {"endpoint": "http://127.0.0.1:9999/v1"}):
        assert not _pair_d(metadata(**over), ARGV)["admitted"]
    # Argv contradicting clean metadata fails that field.
    assert not _pair_d(
        metadata(), ARGV + ["--grammar-file", "g.gbnf"])["checks"]["grammar"]
    assert not _pair_d(
        metadata(), [a.replace("65536", "32768") for a in ARGV])["admitted"]
    unreachable = _pair_d(None, ARGV)
    assert unreachable["exit_code"] == 3 and not unreachable["admitted"]


def test_l10_grading_environment_consumes_tools_manifest(tmp_path):
    from pathlib import Path
    import shutil
    env = grading_environment("AXIOVEX/glossa-lab")
    assert env["cluster_id"] == "L-10" and env["same_all_arms"] is True
    assert env["base_commit"] == "643e68d2665030c6f5d0d2272e90c980dd46cfb6"
    assert env["acceptance_command"].count(
        "--deselect=tests/test_aee_core.py::test_score_dict_shape") == 1
    assert env["operator_lock"]["sha256"] == \
        "f121942a66d519ce2681e069a7682c4297f7788bfc1cff686c83da03676e5b1d"
    assert env["image_stub"]["sha256"] == \
        "afec14fd4812bfc725d5744cf77b6e674807af62724e78bbc9fd5df1e5ae8318"
    assert [d.split(")")[0] for d in env["known_deviations"]] == [
        "L-10 (Decision 38", "L-10 (Decision 39", "L-10 (Decision 40"]
    # The Decision 39 stub is image-only: no host env or host oracle.
    with pytest.raises(ValueError, match="image-only"):
        grading_env_build_plan("AXIOVEX/glossa-lab", env["base_commit"],
                               tmp_path / "c", tmp_path / "e")
    with pytest.raises(ValueError, match="image-only"):
        oracle_smoke_fleet("AXIOVEX/glossa-lab", tmp_path / "c",
                           tmp_path / "e", runner=fleet_runner(0),
                           base_commit=env["base_commit"])
    # Drift in a copied manifest refuses, never falls back to a default.
    source = Path(__file__).resolve().parents[1] / "tools" / "fleet_images"
    copied = tmp_path / "fleet_images"
    shutil.copytree(source, copied)
    manifest = json.loads((copied / "manifest-lb.json").read_text())
    row = next(c for c in manifest["clusters"] if c["cluster"] == "L-10")
    row["environment"]["acceptance_command"] += " --deselect=tests/other.py::x"
    (copied / "manifest-lb.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="exactly"):
        grading_environment("AXIOVEX/glossa-lab",
                            fleet_manifest=copied / "manifest-lb.json")
    with pytest.raises(ValueError, match="missing"):
        grading_environment("AXIOVEX/glossa-lab",
                            fleet_manifest=tmp_path / "absent.json")
