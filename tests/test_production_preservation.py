"""Preservation/blinding wiring: campaign capture, close, refusals.

Offline throughout: sandboxes and providers are fakes, the store,
ledger, captures and bundles are real on a temporary root.  Nothing
here contacts a model, Docker, or the venue, and no fixture root is
a production root.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from benchmark_runner import runner
from benchmark_runner.production_ledger import delete_bundle
from benchmark_runner.production_preservation import (
    PreservationError, acceptance_counts, capture_repository, close_wave,
    preservation_roots, validate_preservation_roots, verify_capture,
    verify_closed_wave, write_capture_manifest)
from benchmark_runner.store import Store, write_json

BASE = "a" * 40
FREEZE = "f" * 64
DIFF = (b"diff --git a/src/widget.py b/src/widget.py\n"
        b"index 1111111..2222222 100644\n--- a/src/widget.py\n"
        b"+++ b/src/widget.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n")


def roots(tmp_path):
    return validate_preservation_roots({
        "raw_root": str(tmp_path / "raw"),
        "blinded_root": str(tmp_path / "blinded"),
        "arm_key_root": str(tmp_path / "arm-key")})


def manifest(tmp_path):
    tasks = [
        {"instance_id": "L-09", "cluster_id": "L-09", "base_commit": BASE,
         "task_kind": "fleet_repo", "repo": "example/repo",
         "problem_statement": "Fix the widget.",
         "copy_root": str(tmp_path / "copies"),
         "acceptance": {"kind": "test_suite", "command": "pytest -q"}},
        {"instance_id": "example__upstream-1", "cluster_id": "L-24",
         "base_commit": BASE, "problem_statement": "Fix the gadget."}]
    schedule = [
        {"task_id": "L-09", "cluster_id": "L-09", "arm": "baseline",
         "repeat": 1, "attempt_id": "L-09--baseline--r1"},
        {"task_id": "example__upstream-1", "cluster_id": "L-24",
         "arm": "spec_kit", "repeat": 1,
         "attempt_id": "example__upstream-1--spec_kit--r1"}]
    return {"freeze_id": FREEZE, "harness_commit": "c" * 40,
            "config": {"production": True, "wave_id": "L-A",
                       "chat_template_kwargs": {"preserve_thinking": True},
                       "production_preservation_roots": {
                           k: str(v) for k, v in roots(tmp_path).items()}},
            "tasks": {"tasks": tasks}, "schedule": schedule}


class FakeSandbox:
    def __init__(self, *, tar_exit=0):
        self.calls, self.tar_exit = [], tar_exit
        self.details = {"image_id": "sha256:" + "e" * 64,
                        "image": f"x/y@sha256:{'d' * 64}",
                        "mounts": [], "network": "none"}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.calls.append("teardown")
        return False

    def execute(self, command, timeout=60):
        self.calls.append(command)
        if "rev-parse" in command:
            return {"exit_code": 0, "stdout": BASE + "\n", "stderr": ""}
        if command.startswith("tar -cf "):
            return {"exit_code": self.tar_exit, "stdout": "", "stderr": "no tar"}
        return {"exit_code": 1, "stdout": "", "stderr": ""}

    def copy_out(self, source, destination):
        self.calls.append(f"copy_out {source}")
        destination = Path(destination)
        assert not destination.exists()
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(b"exact attempt tree tar")


def captured_wave(tmp_path, *, grade=True):
    """Two terminal, captured attempts; grades unless withheld."""
    m, store, r = manifest(tmp_path), Store(tmp_path / "store"), roots(tmp_path)
    tasks = {t["instance_id"]: t for t in m["tasks"]["tasks"]}
    for entry in m["schedule"]:
        attempt = entry["attempt_id"]
        store.append("attempts", {**entry, "status": "started"})
        store.append("calls", {"attempt_id": attempt, "input_tokens": 10,
                               "output_tokens": 5})
        terminal = {**entry, "status": "completed", "reason": None,
                    "patch": store.artifact(DIFF), "duration_seconds": 3.0}
        store.append("attempts", terminal)
        capture_repository(FakeSandbox(), tasks[entry["task_id"]], r, attempt)
        write_capture_manifest(store, m, entry, tasks[entry["task_id"]],
                               terminal, r,
                               ledger_entry={"id": attempt, "tokens": 15})
    if grade:
        store.append("grades", {
            "attempt_id": "L-09--baseline--r1", "task_id": "L-09",
            "resolved": False, "suite_exit_code": 1, "grader_exit_code": 0,
            "reason": "repo test suite fails in the cluster image",
            "log": store.artifact(
                b"1 passed in 0.1s\n7 passed, 2 failed, 1 error, "
                b"3 skipped in 9s\n"), "reports": []})
        report = {"example__upstream-1": {"resolved": True, "tests_status": {
            "FAIL_TO_PASS": {"success": ["t1", "t2"], "failure": []},
            "PASS_TO_PASS": {"success": ["t3"], "failure": ["t4"]}}}}
        store.append("grades", {
            "attempt_id": "example__upstream-1--spec_kit--r1",
            "task_id": "example__upstream-1", "resolved": True,
            "grader_exit_code": 0, "log": store.artifact(b"swe log"),
            "reports": [store.artifact(json.dumps(report).encode())]})
    return m, store, r


def test_registered_roots_separate_and_shape_refusals(tmp_path):
    for wave in ("L-A", "L-B"):
        registered = preservation_roots(wave)
        assert len(set(registered.values())) == 3
        assert all(v.startswith(
            "/var/lib/runner/spec-kit-aee-benchmark-production/")
            for v in registered.values())
        validate_preservation_roots(registered)
    assert preservation_roots("L-A") != preservation_roots("L-B")
    good = {k: str(v) for k, v in roots(tmp_path).items()}
    for bad in (None, {}, {**good, "extra": "/x"},
                {**good, "raw_root": "relative"},
                {**good, "arm_key_root": good["blinded_root"] + "/key"},
                {**good, "blinded_root": good["raw_root"]}):
        with pytest.raises(PreservationError):
            validate_preservation_roots(bad)
    with pytest.raises(Exception, match="Decision 24"):
        delete_bundle(tmp_path, "a1")


def test_runner_captures_tree_before_teardown_and_manifests_it(
        tmp_path, monkeypatch):
    from test_production_runner_wiring import allocation
    m = manifest(tmp_path)
    m["schedule"], m["tasks"]["tasks"] = m["schedule"][1:], m["tasks"]["tasks"][1:]
    m["config"].update(
        purpose="scored_comparison", token_cap=250_000, global_cap_usd=100,
        attempt_cap_usd=25, production_ledger_allocation=allocation(),
        production_ledger_root=str(tmp_path / "ledger"))
    sandbox = FakeSandbox()
    monkeypatch.setattr(runner, "verify_freeze", lambda root, x: x)
    monkeypatch.setattr(runner, "validate_live", lambda x, smoke=False: None)
    monkeypatch.setattr(runner, "make_sandbox", lambda *a, **k: sandbox)
    monkeypatch.setattr(runner, "make_provider", lambda *a: object())

    def execute(root, task, arm, provider, box, store, identity, cfg, x=None):
        store.append("calls", {"attempt_id": identity["attempt_id"],
                               "input_tokens": 10, "output_tokens": 5})
        store.append("tools", {"attempt_id": identity["attempt_id"],
                               "command": "edit widget"})
        return {"patch": store.artifact(DIFF)}

    monkeypatch.setattr(runner, "execute_attempt", execute)
    attempts = runner.run(tmp_path, m, tmp_path / "store")
    assert attempts[-1]["status"] == "completed"
    assert sandbox.calls.index(
        "copy_out /tmp/attempt-repository.tar") < \
        sandbox.calls.index("teardown")
    record = verify_capture(roots(tmp_path), m["schedule"][0]["attempt_id"],
                            freeze_id=FREEZE)
    assert record["missing"] == [] and record["arm"] == "spec_kit"
    assert record["harness_commit"] == "c" * 40
    directory = tmp_path / "raw/captures" / m["schedule"][0]["attempt_id"]
    assert b"edit widget" in (directory / "transcripts.json").read_bytes()
    assert b'"tokens": 15' in (directory / "metering.json").read_bytes()
    with pytest.raises(PreservationError, match="overwrite"):
        capture_repository(FakeSandbox(), m["tasks"]["tasks"][0],
                           roots(tmp_path), m["schedule"][0]["attempt_id"])


def test_snapshot_failure_is_manifested_then_halts(tmp_path, monkeypatch):
    from test_production_runner_wiring import allocation
    m = manifest(tmp_path)
    m["schedule"], m["tasks"]["tasks"] = m["schedule"][1:], m["tasks"]["tasks"][1:]
    m["config"].update(
        purpose="scored_comparison", token_cap=250_000, global_cap_usd=100,
        attempt_cap_usd=25, production_ledger_allocation=allocation(),
        production_ledger_root=str(tmp_path / "ledger"))
    monkeypatch.setattr(runner, "verify_freeze", lambda root, x: x)
    monkeypatch.setattr(runner, "validate_live", lambda x, smoke=False: None)
    monkeypatch.setattr(runner, "make_sandbox",
                        lambda *a, **k: FakeSandbox(tar_exit=2))
    monkeypatch.setattr(runner, "make_provider", lambda *a: object())
    monkeypatch.setattr(runner, "execute_attempt", lambda *a, **k: {})
    with pytest.raises(PreservationError, match="snapshot failed"):
        runner.run(tmp_path, m, tmp_path / "store")
    record = verify_capture(roots(tmp_path), m["schedule"][0]["attempt_id"])
    assert "repository_copy" in record["missing"] and record["snapshot_error"]


def test_close_seals_raw_and_blinded_and_both_ends_verify(tmp_path):
    m, store, r = captured_wave(tmp_path)
    seen = []
    record = close_wave(m, store, progress=lambda *a: seen.append(a[:2]))
    assert seen == [(1, 2), (2, 2)] and record["ok"]
    assert record["archive"]["moved"] is False
    assert record["archive"]["owed_before_move"] == [
        "checker amendment", "restore test"]
    assert [row["acceptance_counts"] for row in record["attempts"]] == [
        {"passed": 7, "failed": 3}, {"passed": 3, "failed": 1}]
    for row in record["attempts"]:
        blinded = (r["blinded_root"] / row["blinded_id"] /
                   "bundle.json").read_text()
        for absent in ("baseline", "spec_kit", row["attempt_id"]):
            assert absent not in blinded
        key = json.loads((r["arm_key_root"] /
                          f"{row['blinded_id']}.json").read_text())
        assert key[row["blinded_id"]]["attempt_id"] == row["attempt_id"]
        assert (r["raw_root"] / "bundles" / row["attempt_id"] /
                "oracle_output/oracle_output").is_file()
    assert verify_closed_wave(m, store)["record_sha256"] == \
        record["record_sha256"]
    with pytest.raises(PreservationError, match="already closed"):
        close_wave(m, store)
    # Tampering at either end is a finding, never absorbed.
    target = r["raw_root"] / "captures/L-09--baseline--r1/diff"
    target.write_bytes(b"other")
    with pytest.raises(PreservationError, match="does not match"):
        verify_closed_wave(m, store)


def test_close_refuses_ungraded_incomplete_and_unreadable_counts(tmp_path):
    m, store, r = captured_wave(tmp_path / "a", grade=False)
    with pytest.raises(PreservationError, match="ungraded"):
        close_wave(m, store)
    m, store, r = captured_wave(tmp_path / "b")
    (r["raw_root"] / "captures/L-09--baseline--r1/planted").write_text("x")
    with pytest.raises(PreservationError, match="drift"):
        close_wave(m, store)
    store = Store(tmp_path / "c")
    with pytest.raises(PreservationError, match="invent"):
        acceptance_counts(store, {"attempt_id": "a1", "suite_exit_code": 1,
                                  "log": store.artifact(b"no summary"),
                                  "reports": []})
    assert acceptance_counts(store, {
        "attempt_id": "a1", "suite_exit_code": None,
        "reason": "patch does not apply to a clean base checkout",
        "log": store.artifact(b"error"), "reports": []}) == \
        {"passed": 0, "failed": 0}


def test_interrupted_close_resumes_without_rewriting(tmp_path, monkeypatch):
    m, store, r = captured_wave(tmp_path)
    import benchmark_runner.production_preservation as module
    real = module.build_blinded_bundle
    calls = []

    def fail_second(*args, **kwargs):
        calls.append(kwargs["attempt_id"])
        if len(calls) == 2:
            raise PreservationError("interrupted")
        return real(*args, **kwargs)

    monkeypatch.setattr(module, "build_blinded_bundle", fail_second)
    with pytest.raises(PreservationError, match="interrupted"):
        close_wave(m, store)
    monkeypatch.setattr(module, "build_blinded_bundle", real)
    record = close_wave(m, store)
    assert record["ok"] and verify_closed_wave(m, store)["ok"]
    assert len(list(r["arm_key_root"].glob("*.json"))) == 2


def test_cli_close_and_verify(tmp_path, capsys):
    m, store, _ = captured_wave(tmp_path)
    freeze = tmp_path / "freeze.json"
    write_json(freeze, m)
    spec = importlib.util.spec_from_file_location(
        "production_preservation_cli",
        Path(__file__).parents[1] / "tools/production_preservation.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    for command in ("close", "verify"):
        assert cli.main([command, "--freeze", str(freeze),
                         "--store", str(store.root)]) == 0
        assert json.loads(capsys.readouterr().out)["payload_exit_code"] == 0
    assert cli.main(["close", "--freeze", str(freeze),
                     "--store", str(store.root)]) == 2
