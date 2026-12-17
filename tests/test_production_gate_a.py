"""Gate A: fleet container sandbox, Pair D long job, smoke driver.

Offline throughout: Docker, the fingerprint source, and every runner
are fakes; the ledger and the gates are real.  Nothing here serves a
model, spends a token, contacts a machine, or starts a container.
Fixture allocations are test rulings, not a program allocation.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
from pathlib import Path

import pytest

from benchmark_runner import runner
from benchmark_runner.isolation import (
    FLEET_CONTAINER_TREE, DirectorySandbox, FleetContainerSandbox)
from benchmark_runner.preflight import PAIR_D_RECIPE
from benchmark_runner.production_drivers import (
    DriverError, FingerprintHalt, collect_pair_d_fingerprint,
    listener_argv, run_campaign, run_smoke, run_smoke_manifest,
    schedule_clusters)
from benchmark_runner.production_isolation import production_sandbox_gate
from benchmark_runner.production_ledger import HardStop, ProductionLedger
from benchmark_runner.store import Store

BASE = "a" * 40
IMAGE = f"registry.example/fleet/python312@sha256:{'d' * 64}"
DIRECTORY = {"sandbox": "directory", "network": "unisolated (host process)",
             "mounts": [], "image": None}
ARGV = ["llama-server", "-m", "/models/Qwen3.8-27B-UD-Q5_K_XL.gguf",
        "--alias", "qwen3.8-27b-q5", "-c", "65536", "--parallel", "1",
        "--host", "127.0.0.1", "--port", "8080",
        "--chat-template-kwargs", '{"preserve_thinking": true}']
CLOCK = lambda: 1797000000.0  # noqa: E731 - one fixed stamp


def allocation():
    return {
        "ruling_id": "test-fixture-ruling (not a program ruling)",
        "program_cap": 41_000_000,
        "tranche_caps": {"tranche1": 19_000_000, "tranche2": 22_000_000},
        "wave_caps": {"L-A": 10_000_000},
        "wave_tranche": {"L-A": "tranche2"},
        "extras_allocation": "program_only",
        "seed": {"tokens": 0, "allocation": "tranche1", "basis": "fixture"},
        "overhead": {"tokens": 0, "allocation": "program_only", "basis": "fixture"},
        "probe": {"tokens": 0, "allocation": "program_only", "basis": "fixture"},
    }


def fleet_task(tmp_path, **over):
    task = {"instance_id": "L-09", "cluster_id": "L-09", "base_commit": BASE,
            "task_kind": "fleet_repo", "repo": "example/repo",
            "problem_statement": "Do the task.",
            "copy_root": str(tmp_path / "copies"),
            "acceptance": {"kind": "test_suite", "command": "pytest -q"}}
    task.update(over)
    return task


# ------------------------------------------------------- fleet container

class FakeDocker:
    """Records argv; answers inspect/exec like a clean container."""

    def __init__(self, *, inspect=None, head=BASE):
        self.calls, self.head = [], head
        self.inspect = inspect or {
            "Id": "b" * 64, "Image": "sha256:" + "e" * 64, "Mounts": [{"Type": "tmpfs", "Destination": "/tmp", "Source": "", "RW": True}],
            "HostConfig": {"StorageOpt": {"size": "2147483648"},
                           "Tmpfs": {"/tmp": "rw,noexec,nosuid,nodev,size=1073741824"},
                           "Ulimits": [{"Name": "fsize", "Soft": 1073741824, "Hard": 1073741824}],
                           "LogConfig": {"Type": "json-file", "Config": {"max-size": "16m", "max-file": "1"}}, "NetworkMode": "none", "CapDrop": ["ALL"],
                           "SecurityOpt": ["no-new-privileges:true"]}}

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        out = b""
        if argv[1] == "inspect":
            out = json.dumps([self.inspect]).encode()
        elif "rev-parse" in " ".join(argv):
            out = (self.head + "\n").encode()
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr=b"")

    def of(self, verb):
        return [c for c in self.calls if c[1] == verb]


def staged(tmp_path):
    copy = tmp_path / "copies" / "L-09-A"
    (copy / ".git").mkdir(parents=True)
    (copy / "calc.py").write_text("x = 1\n")
    sibling = tmp_path / "copies" / "L-09-B"
    sibling.mkdir(parents=True)
    (sibling / "secret.py").write_text("another arm\n")
    return copy, sibling


def test_fleet_container_is_cp_only_and_gate_admitted(tmp_path):
    copy, sibling = staged(tmp_path)
    docker = FakeDocker()
    assets = tmp_path / "assets"
    (assets / ".specify/scripts/python").mkdir(parents=True)
    (assets / ".specify/templates").mkdir(parents=True)
    (assets / ".specify/templates/constitution-template.md").write_text("# C\n")
    sandbox = FleetContainerSandbox(copy, BASE, IMAGE, runner=docker)
    with sandbox:
        sandbox.stage_workflow(assets)
        assert sandbox.execute("git rev-parse HEAD")["stdout"].strip() == BASE
    run = docker.of("run")[0]
    for flag in ("--network=none", "--cap-drop=ALL",
                 "--security-opt=no-new-privileges", IMAGE,
                 f"{os.getuid()}:{os.getgid()}"):
        assert flag in run
    assert not [a for a in run if a in ("-v", "--volume", "--mount")
                or a.startswith(("--volume=", "--mount="))]
    copies = docker.of("cp")
    assert copies[0][2] == str(copy)
    assert copies[0][3].endswith(":" + FLEET_CONTAINER_TREE)
    assert copies[1][3].endswith(":/workflow")
    # /testbed stays the logical name, as a symlink to the deeper
    # generic tree: a suite's Path(__file__).resolve().parents[3]
    # exists (L-05 collection) and names no host layout.
    shells = [" ".join(c) for c in docker.of("exec")]
    assert any(f"ln -s {FLEET_CONTAINER_TREE} /testbed" in s for s in shells)
    suite = Path(FLEET_CONTAINER_TREE) / "tests/test_draft_claims.py"
    assert suite.parents[3] == Path("/sandbox")
    assert not any(part in FLEET_CONTAINER_TREE for part in
                   ("electrohire", "workspace", "runner", "home", "var"))
    assert sandbox.details["container_tree"] == FLEET_CONTAINER_TREE
    # No argv ever names the sibling, the copy root, or the harness.
    flat = " ".join(a for c in docker.calls for a in c)
    assert str(sibling) not in flat and "secret" not in flat
    assert docker.of("rm"), "teardown removes the container"
    evidence = sandbox.isolation_evidence
    assert [m["type"] for m in evidence["mounts"]] == ["tmpfs"] and evidence["cap_drop"] == ["ALL"]
    assert production_sandbox_gate(sandbox.details, evidence)["ok"]
    # The evidence itself, not just the details shape, passes the gate.
    assert production_sandbox_gate(DIRECTORY, evidence)["ok"]
    assert "capped /tmp tmpfs" in sandbox.details["transfer"]


@pytest.mark.parametrize("mutate", [
    lambda i: i.update(Mounts=[{"Source": "/copies", "Destination": "/copies",
                                "Type": "bind", "RW": True}]),
    lambda i: i["HostConfig"].update(NetworkMode="host"),
    lambda i: i["HostConfig"].update(CapDrop=[]),
    lambda i: i["HostConfig"].update(SecurityOpt=[]),
    lambda i: i.update(Id=""),
])
def test_fleet_container_refuses_bad_inspect_and_tears_down(tmp_path, mutate):
    copy, _ = staged(tmp_path)
    docker = FakeDocker()
    mutate(docker.inspect)
    with pytest.raises(RuntimeError, match="isolation verification failed"):
        FleetContainerSandbox(copy, BASE, IMAGE, runner=docker).__enter__()
    assert docker.of("rm") and not docker.of("cp")


def test_fleet_container_refuses_wrong_base_and_bad_images(tmp_path):
    copy, _ = staged(tmp_path)
    docker = FakeDocker(head="c" * 40)
    with pytest.raises(RuntimeError, match="clean base checkout"):
        FleetContainerSandbox(copy, BASE, IMAGE, runner=docker).__enter__()
    assert docker.of("rm")
    for image in (None, "", "python:3.12", "python@sha256:abc",
                  f"python:latest@sha256:{'d' * 64}"):
        with pytest.raises(ValueError):
            FleetContainerSandbox(copy, BASE, image, runner=FakeDocker())
    with pytest.raises(RuntimeError, match="standalone"):
        FleetContainerSandbox(tmp_path / "absent", BASE, IMAGE,
                              runner=FakeDocker()).__enter__()


def test_runner_production_path_uses_container_nonproduction_unchanged(tmp_path):
    task, entry = fleet_task(tmp_path), {"arm": "baseline"}
    assert isinstance(runner.make_sandbox(task, entry), DirectorySandbox)
    cfg = {"production_fleet_sandbox_image": IMAGE}
    box = runner.make_sandbox(task, entry, cfg=cfg, production=True)
    assert isinstance(box, FleetContainerSandbox)
    assert box.directory == tmp_path / "copies/L-09-A" and box.image == IMAGE
    task_image = runner.make_sandbox(
        fleet_task(tmp_path, sandbox_image=IMAGE), entry, production=True)
    assert task_image.image == IMAGE
    with pytest.raises(ValueError, match="requires a digest-pinned"):
        runner.make_sandbox(task, entry, cfg={}, production=True)
    own = f"x/y@sha256:{'f' * 64}"   # a task image overrides the config one
    assert runner.make_sandbox(fleet_task(tmp_path, sandbox_image=own),
                               entry, cfg=cfg, production=True).image == own


def test_validate_live_production_fleet_image_fails_closed(tmp_path, monkeypatch):
    staged(tmp_path)
    cfg = {"provider_backend": "local", "model": "m", "price_snapshot_id": "p",
           "price_source": "p", "budget_authorization": "p",
           "global_cap_usd": 1, "attempt_cap_usd": 1, "max_input_tokens": 1,
           "max_output_tokens": 1, "token_cap": 1,
           "transport": {"max_http_attempts": 6},
           "reservation_bound_verified": True, "grader_smoke_verified": True,
           "solver_image_audit_verified": True, "real_smoke_verified": True,
           "production": True, "wave_id": "L-A"}
    manifest = {"config": cfg, "tasks": {"tasks": [fleet_task(tmp_path)]},
                "schedule": [{"task_id": "L-09", "arm": "baseline",
                              "attempt_id": "L-09--baseline--r1"}]}
    monkeypatch.setattr(runner, "check_local_server", lambda: None)
    with pytest.raises(ValueError, match="digest-pinned"):
        runner.validate_live(manifest)
    cfg["production_fleet_sandbox_image"] = IMAGE
    calls = []
    monkeypatch.setattr(runner.subprocess, "run",
                        lambda argv, **kw: calls.append(argv) or
                        subprocess.CompletedProcess(argv, 0))
    runner.validate_live(manifest)
    assert ["docker", "image", "inspect", IMAGE] in calls


# ---------------------------------------------------------- long job

def campaign_manifest():
    tasks = [{"instance_id": t, "cluster_id": c, "base_commit": BASE}
             for t, c in (("T-1", "L-24"), ("T-2", "L-09"))]
    schedule = [{"task_id": t, "cluster_id": c, "arm": arm, "repeat": 1,
                 "attempt_id": f"{t}--{arm}--r1"}
                for t, c in (("T-1", "L-24"), ("T-2", "L-09"))
                for arm in ("baseline", "spec_kit")]
    return {"freeze_id": "f" * 64, "harness_commit": "c" * 40,
            "config": {"production": True, "wave_id": "L-A", "chat_template_kwargs": {"preserve_thinking": True},
                       "production_preservation_roots": {
                           "raw_root": "/var/lib/runner/spec-kit-aee-benchmark-production/wave-la-raw",
                           "blinded_root": "/var/lib/runner/spec-kit-aee-benchmark-production/wave-la-blinded",
                           "arm_key_root": "/var/lib/runner/spec-kit-aee-benchmark-production/wave-la-arm-key"}},
            "tasks": {"tasks": tasks}, "schedule": schedule}


def metadata(**over):
    record = {**PAIR_D_RECIPE, "endpoint": "http://127.0.0.1:8080/v1"}
    record.update(over)
    return record


def fake_runner_run(started):
    def run_fn(root, manifest, output, before_attempt=None):
        events = []
        for entry in manifest["schedule"]:
            before_attempt(entry)          # gate, then "reservation"
            started.append(entry["attempt_id"])
            events += [{**entry, "status": "started"},
                       {**entry, "status": "completed"}]
        return events
    return run_fn


def fake_captures(manifest, attempts, roots):
    # The real verifier is proven in test_production_preservation;
    # the driver tests fake the runner, so they fake its captures.
    return [{"attempt_id": e["attempt_id"], "status": "completed",
             "missing": [], "record_sha256": "a" * 64}
            for e in manifest["schedule"]
            if any(a["attempt_id"] == e["attempt_id"]
                   and a["status"] != "started" for a in attempts)]


def test_campaign_fingerprints_each_cluster_in_order_with_progress():
    seen, started, lines = [], [], []

    def source(cluster):
        seen.append((cluster, list(started)))
        return metadata(), ARGV

    record = run_campaign(".", campaign_manifest(), "out",
                          fingerprint_source=source,
                          run_fn=fake_runner_run(started),
                          emit=lines.append, clock=CLOCK,
                          heartbeat_seconds=None,
                          preservation_verifier=fake_captures)
    assert [c for c, _ in seen] == ["L-24", "L-09"]
    assert seen[0][1] == [] and len(seen[1][1]) == 2  # before each cluster
    assert record["complete"] and record["clusters_done"] == 2
    assert record["attempts_done"] == record["attempts_total"] == 4
    assert all(f["admitted"] and f["passed"] == 11
               for f in record["fingerprints"])
    assert all(line.startswith("[2026-") and "clusters " in line
               and "/2 attempts " in line and "/4:" in line for line in lines)
    assert any("clusters 1/2 attempts 2/4" in line for line in lines)
    assert "clusters 2/2 attempts 4/4" in lines[-1]


def test_campaign_mismatch_halts_before_cluster_spend():
    started = []
    sources = {"L-24": (metadata(), ARGV),
               "L-09": (metadata(), [a if a != "1" else "4" for a in ARGV])}
    with pytest.raises(FingerprintHalt) as halt:
        run_campaign(".", campaign_manifest(), "out",
                     fingerprint_source=sources.__getitem__,
                     run_fn=fake_runner_run(started), emit=lambda s: None,
                     clock=CLOCK, heartbeat_seconds=None,
                          preservation_verifier=fake_captures)
    assert halt.value.cluster_id == "L-09"
    assert halt.value.record["checks"]["parallel"] is False
    assert started == ["T-1--baseline--r1", "T-1--spec_kit--r1"]
    with pytest.raises(FingerprintHalt) as down:
        run_campaign(".", campaign_manifest(), "out",
                     fingerprint_source=lambda c: (None, []),
                     run_fn=fake_runner_run([]), emit=lambda s: None,
                     heartbeat_seconds=None,
                          preservation_verifier=fake_captures)
    assert down.value.record["exit_code"] == 3


def test_campaign_refuses_interleaved_and_nonproduction():
    manifest = campaign_manifest()
    manifest["schedule"] = [manifest["schedule"][i] for i in (0, 2, 1, 3)]
    with pytest.raises(DriverError, match="contiguous"):
        schedule_clusters(manifest)
    manifest = campaign_manifest()
    manifest["config"] = {}
    with pytest.raises(DriverError, match="production"):
        run_campaign(".", manifest, "out", run_fn=fake_runner_run([]),
                     heartbeat_seconds=None,
                          preservation_verifier=fake_captures)


def test_runner_hook_halts_before_reservation(tmp_path, monkeypatch):
    manifest = campaign_manifest()
    manifest["schedule"] = manifest["schedule"][:1]
    manifest["config"].update(
        purpose="scored_comparison", token_cap=250_000, global_cap_usd=100,
        attempt_cap_usd=25, production_ledger_allocation=allocation(),
        production_ledger_root=str(tmp_path / "ledger"))
    monkeypatch.setattr(runner, "verify_freeze", lambda root, m: m)
    monkeypatch.setattr(runner, "validate_live", lambda m, smoke=False: None)

    def refuse(entry):
        raise DriverError("fingerprint refused")

    with pytest.raises(DriverError):
        runner.run(tmp_path, manifest, tmp_path / "store",
                   before_attempt=refuse)
    assert list(Store(tmp_path / "store").events("attempts")) == []
    ledger = ProductionLedger(allocation(), root=str(tmp_path / "ledger"))
    assert not [e for e in ledger.entries() if e["status"] == "reserved"]


def test_fingerprint_collector_reads_server_and_serve_record(tmp_path):
    weights = tmp_path / PAIR_D_RECIPE["weights_file"]
    weights.write_bytes(b"weights")
    pages = {"/v1/models": {"data": [{"id": PAIR_D_RECIPE["alias"]}]},
             "/props": {"n_ctx": 65536, "model_path": str(weights),
                        "total_slots": 1}}
    serve = {"preserve_thinking": True, "grammar": False,
             "max_input_tokens": 57344, "max_output_tokens": 8192}
    got, argv = collect_pair_d_fingerprint(
        serve_record=serve,
        http_get=lambda url: pages[url.removeprefix("http://127.0.0.1:8080")],
        argv_source=lambda port: ARGV if port == 8080 else [])
    assert argv == ARGV and got["server_slots"] == 1
    assert got["weights_sha256"] == hashlib.sha256(b"weights").hexdigest()
    assert got["model_card"] == PAIR_D_RECIPE["model_card"]
    assert got["grammar"] is False and got["context_size"] == 65536
    # Absent serve record stays absent; an unanswered server is None.
    got, _ = collect_pair_d_fingerprint(
        http_get=lambda url: pages[url.removeprefix("http://127.0.0.1:8080")],
        argv_source=lambda port: [])
    assert got["grammar"] is None
    assert collect_pair_d_fingerprint(
        http_get=lambda url: (_ for _ in ()).throw(OSError("down"))) == (None, [])


def test_listener_argv_binds_the_listening_pid(tmp_path):
    (tmp_path / "4242").mkdir()
    (tmp_path / "4242/cmdline").write_bytes(b"llama-server\0--parallel\0" b"1\0")
    text = ("LISTEN 0 512 127.0.0.1:8080 0.0.0.0:* "
            'users:(("llama-server",pid=4242,fd=3))\n'
            "LISTEN 0 512 127.0.0.1:9999 0.0.0.0:* "
            'users:(("other",pid=7,fd=3))\n')
    run = lambda *a, **k: subprocess.CompletedProcess(a[0], 0, stdout=text)  # noqa: E731
    assert listener_argv(8080, run=run, proc=tmp_path) == \
        ["llama-server", "--parallel", "1"]
    assert listener_argv(1234, run=run, proc=tmp_path) == []


# -------------------------------------------------------------- smoke

def smoke_result(**over):
    result = {"status": "completed", "actual_tokens": 175,
              "censored": False, "passed": True}
    result.update(over)
    return result


def test_smoke_reserves_first_and_settles_measured():
    ledger, lines, order = ProductionLedger(allocation()), [], []

    def fake():
        order.append([e["status"] for e in ledger.entries()
                      if e["id"] == "smoke-1"])
        return smoke_result()

    record = run_smoke(ledger, "smoke-1", 150_000, fake,
                       emit=lines.append, clock=CLOCK)
    assert order == [["reserved"]]           # reservation preceded the run
    assert record["ok"] and record["payload_exit_code"] == 0
    entry = record["ledger_entry"]
    assert entry["status"] == "charged" and entry["tokens"] == 175
    assert entry["wave"] is None and entry["allocation"] == "program_only"
    assert all("step " in line and "/3:" in line for line in lines)


def test_smoke_hard_cap_never_calls_the_runner():
    ledger, called = ProductionLedger(allocation()), []
    with pytest.raises(HardStop, match="campaign budget"):
        run_smoke(ledger, "huge", 41_000_001,
                  lambda: called.append(1), emit=lambda s: None)
    assert called == []


@pytest.mark.parametrize("result,entry_status,tokens", [
    (smoke_result(status="limit", censored=True), "charged", 150_000),
    (smoke_result(actual_tokens=None, passed=False), "reserved", 150_000),
    (smoke_result(status="error", passed=False), "reserved", 150_000),
    (smoke_result(actual_tokens=150_001), "reserved", 150_000),
])
def test_smoke_settlement_is_honest(result, entry_status, tokens):
    ledger = ProductionLedger(allocation())
    record = run_smoke(ledger, "s", 150_000, lambda: result,
                       emit=lambda s: None)
    assert record["ledger_entry"]["status"] == entry_status
    assert record["ledger_entry"]["tokens"] == tokens
    assert record["ok"] is (entry_status == "charged")


def test_smoke_runner_error_keeps_reservation():
    ledger = ProductionLedger(allocation())

    def boom():
        raise RuntimeError("transport died")

    record = run_smoke(ledger, "s", 150_000, boom, emit=lambda s: None)
    assert not record["ok"] and record["payload_exit_code"] == 2
    assert record["ledger_entry"]["status"] == "reserved"
    assert "transport died" in record["result"]["reason"]


def test_smoke_manifest_reads_the_store(tmp_path):
    manifest = {"config": {"purpose": "development_smoke",
                           "token_cap": 150_000},
                "tasks": {"tasks": [{"instance_id": "T"}]},
                "schedule": [{"task_id": "T", "arm": "spec_kit_aee",
                              "attempt_id": "T--spec_kit_aee--r1"}]}

    def run_fn(root, m, output, smoke=False):
        assert smoke is True
        store = Store(output)
        store.append("attempts", {"attempt_id": "T--spec_kit_aee--r1",
                                  "status": "completed",
                                  "patch": {"path": "p", "sha256": "x"}})
        store.append("calls", {"attempt_id": "T--spec_kit_aee--r1",
                               "input_tokens": 100, "output_tokens": 50})

    ledger = ProductionLedger(allocation())
    record = run_smoke_manifest(tmp_path, manifest, tmp_path / "store",
                                ledger, "smoke-fleet", run_fn=run_fn,
                                emit=lambda s: None)
    assert record["ok"] and record["ledger_entry"]["tokens"] == 150
    with pytest.raises(DriverError, match="does not cover"):
        run_smoke_manifest(tmp_path, manifest, tmp_path / "s2", ledger,
                           "x", max_tokens=149_999, run_fn=run_fn)
    manifest["config"]["purpose"] = "scored_comparison"
    with pytest.raises(DriverError, match="development_smoke"):
        run_smoke_manifest(tmp_path, manifest, tmp_path / "s3", ledger,
                           "y", run_fn=run_fn)


def test_campaign_cli_exit_codes(tmp_path, capsys):
    spec = importlib.util.spec_from_file_location(
        "production_campaign",
        Path(__file__).parents[1] / "tools/production_campaign.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    manifest = tmp_path / "freeze.json"
    manifest.write_text(json.dumps(campaign_manifest()))
    args = ["campaign", str(manifest), str(tmp_path / "out"),
            "--serve-record", str(tmp_path / "serve.json")]
    done = lambda *a, **k: {"complete": True, "attempts": [1]}  # noqa: E731
    assert cli.main(args, campaign_fn=done) == 0
    assert "PRODUCTION_DRIVER_RESULT" in capsys.readouterr().out

    def halt(*a, **k):
        raise FingerprintHalt("L-24", {"status": "unreachable", "passed": 0,
                                       "total": 11, "failures": [],
                                       "exit_code": 3})

    assert cli.main(args, campaign_fn=halt) == 3
