"""Production staging + fleet grading-in-image (Decision 41 code leg).

Local and offline: real git copies under a temporary allowed parent,
the real Decision 26 ledger, fake Docker answering inspect/exec.
Nothing here contacts a machine, serves a model, or spends a token;
the venue roots and images themselves are not proven by these tests.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from benchmark_runner.fleet import grade_store
from benchmark_runner.production_grading import (
    GradingError, grade_attempt_in_image)
from benchmark_runner.production_isolation import grading_environment
from benchmark_runner.production_staging import (
    REGISTERED_ROOTS, StagingError, establish_production_ledger,
    load_staging_record, registered_roots, stage_fleet_copies,
    verify_staged_copies)
from benchmark_runner.store import Store, write_json

REPO = "electrohire/spec-kit-aee"
IMAGE = f"127.0.0.1:5000/wave-la-fleet-l-05@sha256:{'d' * 64}"
COMMAND = grading_environment(REPO)["acceptance_command"]


def git(path, *args):
    return subprocess.run(["git", *args], cwd=path, capture_output=True,
                          text=True, check=True).stdout.strip()


def make_source(parent: Path, name="source"):
    source = parent / name
    (source / "requirements").mkdir(parents=True)
    (source / "tests").mkdir()
    git(source, "init", "-q")
    git(source, "config", "user.email", "t@test.invalid")
    git(source, "config", "user.name", "T")
    (source / "requirements/dev.txt").write_text("pytest==8.0.0\n")
    (source / "calc.py").write_text("x = 1\n")
    (source / "tests/test_calc.py").write_text("def test_x():\n    assert True\n")
    git(source, "add", "-A"); git(source, "commit", "-q", "-m", "base")
    base = git(source, "rev-parse", "HEAD")
    (source / "future.py").write_text("later\n")  # must never stage
    git(source, "add", "-A"); git(source, "commit", "-q", "-m", "future")
    return source, base


def manifest(parent, base, *, cluster="L-05", repo=REPO, pin=None):
    path = parent / f"manifest-{cluster}.json"
    path.write_text(json.dumps({"clusters": [{
        "cluster": cluster, "repo": repo, "base_commit": base,
        "pin_files": {"requirements/dev.txt": pin or hashlib.sha256(
            b"pytest==8.0.0\n").hexdigest()}}]}))
    return path


def stage(parent, **over):
    source, base = make_source(parent)
    args = dict(wave="L-A", images={"L-05": IMAGE}, sources={REPO: str(source)},
                copy_root=parent / "copies", allowed_parent=parent,
                manifest_path=manifest(parent, base))
    args.update(over)
    return stage_fleet_copies(**args), base


@pytest.fixture(scope="module")
def staged(tmp_path_factory):
    parent = tmp_path_factory.mktemp("staging")
    record, base = stage(parent)
    return parent, record, base


def task(staged, **over):
    parent, _, base = staged
    row = {"instance_id": "L-05", "cluster_id": "L-05", "task_kind": "fleet_repo",
           "repo": REPO, "base_commit": base, "problem_statement": "Do it.",
           "copy_root": str(parent / "copies"), "sandbox_image": IMAGE,
           "acceptance": {"kind": "test_suite", "command": COMMAND},
           "oracle": {"timeout_seconds": 60}}
    row.update(over)
    return row


class FakeDocker:
    def __init__(self, base, *, suite=0, apply=0, inspect=None):
        self.calls, self.base, self.suite, self.apply = [], base, suite, apply
        self.inspect = inspect or {
            "Id": "b" * 64, "Image": "sha256:" + "e" * 64, "Mounts": [{"Type": "tmpfs", "Destination": "/tmp", "Source": "", "RW": True}],
            "HostConfig": {"StorageOpt": {"size": "2147483648"},
                           "Tmpfs": {"/tmp": "rw,noexec,nosuid,nodev,size=1073741824"},
                           "Ulimits": [{"Name": "fsize", "Soft": 1073741824, "Hard": 1073741824}],
                           "LogConfig": {"Type": "json-file", "Config": {"max-size": "16m", "max-file": "1"}}, "NetworkMode": "none", "CapDrop": ["ALL"],
                           "SecurityOpt": ["no-new-privileges:true"]}}

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        out, code = b"", 0
        shell = argv[-1] if argv[1] == "exec" else ""
        if argv[1] == "inspect":
            out = json.dumps([self.inspect]).encode()
        elif "rev-parse" in shell:
            out = (self.base + "\n").encode()
        elif shell.startswith("git apply"):
            code = self.apply
        elif shell == COMMAND:
            code, out = self.suite, b"suite output\n"
        return subprocess.CompletedProcess(argv, code, stdout=out, stderr=b"")

    def of(self, verb):
        return [c for c in self.calls if c[1] == verb]


def attempt(store, patch=b"diff --git a/calc.py b/calc.py\n", **over):
    row = {"attempt_id": "L-05--baseline--r1", "task_id": "L-05",
           "arm": "baseline", "patch": store.artifact(patch)}
    row.update(over)
    return row


# ------------------------------------------------------------------ staging

def test_registered_roots_are_venue_program_roots_with_one_ledger():
    assert registered_roots("L-A")["ledger_root"] == \
        registered_roots("L-B")["ledger_root"]
    assert registered_roots("L-A")["copy_root"] != \
        registered_roots("L-B")["copy_root"]
    assert all(p.startswith("/var/lib/runner/spec-kit-aee-benchmark-production/")
               for roots in REGISTERED_ROOTS.values() for p in roots.values())
    with pytest.raises(StagingError):
        registered_roots("P")


def test_stage_four_pruned_arm_copies_and_verify(staged):
    parent, record, base = staged
    assert record["copies"] == 4 and record["model_calls"] == 0
    for letter in "ABCD":
        copy = parent / "copies" / f"L-05-{letter}"
        assert git(copy, "rev-parse", "HEAD") == base
        assert not (copy / "future.py").exists()
        assert git(copy, "remote") == git(copy, "for-each-ref") == ""
    seen = []
    checked = verify_staged_copies(parent / "copies",
                                   progress=lambda *a: seen.append(a))
    assert checked["ok"] and checked["copies_verified"] == 4
    assert [s[:2] for s in seen] == [(i, 4) for i in (1, 2, 3, 4)]
    assert load_staging_record(parent / "copies")["record_sha256"] == \
        record["record_sha256"]


def test_staging_refuses_existing_escaping_and_symlink_roots(tmp_path):
    (tmp_path / "copies").mkdir()  # even empty
    with pytest.raises(StagingError, match="existing"):
        stage(tmp_path)
    other = tmp_path / "other"; other.mkdir()
    with pytest.raises(StagingError, match="escapes"):
        stage(other, copy_root=tmp_path / "elsewhere")
    linked = tmp_path / "linked"; linked.mkdir()
    (linked / "link").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(StagingError, match="symlink"):
        stage(linked, copy_root=linked / "link/copies")


@pytest.mark.parametrize("over,match", [
    ({"images": {}}, "exactly"),
    ({"images": {"L-05": IMAGE, "L-06": IMAGE}}, "exactly"),
    ({"sources": {}}, "exactly"),
    ({"images": {"L-05": "python:3.12"}}, "digest-pinned"),
    ({"images": {"L-05": f"x:latest@sha256:{'d' * 64}"}}, "digest-pinned"),
    ({"images": {"L-05": f"127.0.0.1:5000/wave-la-fleet-l-06@sha256:{'d' * 64}"}},
     "names cluster L-06"),
])
def test_staging_refuses_wrong_sets_and_images(tmp_path, over, match):
    with pytest.raises(StagingError, match=match):
        stage(tmp_path, **over)
    assert not (tmp_path / "copies").exists()  # refused before creating


def test_staging_refuses_pin_drift_and_wrong_base(tmp_path):
    source, base = make_source(tmp_path)
    with pytest.raises(StagingError, match="pin file"):
        stage_fleet_copies(
            "L-A", {"L-05": IMAGE}, {REPO: str(source)},
            copy_root=tmp_path / "copies", allowed_parent=tmp_path,
            manifest_path=manifest(tmp_path, base, pin="0" * 64))
    assert (tmp_path / "copies").exists()  # partial root kept, never reused
    with pytest.raises(Exception, match="not in|base"):
        stage_fleet_copies(
            "L-A", {"L-05": IMAGE}, {REPO: str(source)},
            copy_root=tmp_path / "copies2", allowed_parent=tmp_path,
            manifest_path=manifest(tmp_path, "a" * 40))


def test_verify_refuses_extra_entries_and_tampered_record(tmp_path):
    stage(tmp_path)
    (tmp_path / "copies/extra").mkdir()
    with pytest.raises(StagingError, match="entries drift"):
        verify_staged_copies(tmp_path / "copies")
    (tmp_path / "copies/extra").rmdir()
    path = tmp_path / "copies/staging-record.json"
    record = json.loads(path.read_text())
    record["clusters"][0]["sandbox_image"] = IMAGE.replace("d", "f")
    path.write_text(json.dumps(record))
    with pytest.raises(StagingError, match="seal"):
        verify_staged_copies(tmp_path / "copies")


def test_ledger_is_decision_26_create_only(tmp_path):
    record = establish_production_ledger(
        ledger_root=tmp_path / "ledger", allowed_parent=tmp_path)
    assert record["opening_recorded_tokens"] == 4_610_173
    assert record["overhead_measurement"] == "UNMEASURED"
    with pytest.raises(StagingError, match="existing"):
        establish_production_ledger(ledger_root=tmp_path / "ledger",
                                    allowed_parent=tmp_path)
    with pytest.raises(StagingError, match="Decision 26"):
        establish_production_ledger(ledger_root=tmp_path / "l2",
                                    allowed_parent=tmp_path,
                                    allocation={"ruling_id": "invented"})


# ------------------------------------------------------------------ grading

def test_grade_in_image_cp_only_isolated_exact_command(staged, tmp_path):
    store = Store(tmp_path / "store")
    docker = FakeDocker(staged[2])
    grade = grade_attempt_in_image(store, task(staged), attempt(store),
                                   docker_runner=docker)
    assert grade["resolved"] is True and grade["suite_exit_code"] == 0
    assert grade["grader"] == "fleet_repo_suite_in_image"
    assert grade["sandbox_image"] == IMAGE
    assert [m["type"] for m in grade["isolation_evidence"]["mounts"]] == ["tmpfs"]
    assert grade["isolation_evidence"]["network_mode"] == "none"
    run = docker.of("run")[0]
    for flag in ("--network=none", "--cap-drop=ALL",
                 "--security-opt=no-new-privileges", IMAGE):
        assert flag in run
    assert not [a for a in run if a in ("-v", "--volume", "--mount")
                or a.startswith(("--volume=", "--mount="))]
    copies = docker.of("cp")
    assert len(copies) == 2  # the arm copy and the patch, nothing else
    assert copies[0][2].endswith("/copies/L-05-A")
    assert copies[1][3].endswith(":/tmp/attempt.patch")
    shells = [c[-1] for c in docker.of("exec")]
    assert COMMAND in shells and any(s.startswith("git apply") for s in shells)
    assert docker.of("rm")
    assert len(store.events("grades")) == 1


@pytest.mark.parametrize("suite,apply,resolved,grader", [
    (1, 0, False, 0), (2, 0, None, 2), (0, 1, None, 1)])
def test_grade_verdicts(staged, tmp_path, suite, apply, resolved, grader):
    store = Store(tmp_path / "store")
    grade = grade_attempt_in_image(
        store, task(staged), attempt(store),
        docker_runner=FakeDocker(staged[2], suite=suite, apply=apply))
    assert grade["resolved"] is resolved
    assert grade["grader_exit_code"] == grader


@pytest.mark.parametrize("over,match", [
    ({"sandbox_image": IMAGE.replace("d", "f")}, "drifts"),
    ({"sandbox_image": "python:3.12"}, "drifts"),
    ({"sandbox_image": None}, "drifts"),
    ({"cluster_id": "L-06", "instance_id": "L-06"}, "no single cluster"),
    ({"base_commit": "a" * 40}, "drifts"),
    ({"acceptance": {"kind": "test_suite", "command": "true"}},
     "sole acceptance"),
])
def test_grading_refuses_drift_and_stamps_nothing(staged, tmp_path, over, match):
    store = Store(tmp_path / "store")
    docker = FakeDocker(staged[2])
    with pytest.raises(GradingError, match=match):
        grade_attempt_in_image(store, task(staged, **over), attempt(store),
                               docker_runner=docker)
    assert store.events("grades") == [] and docker.calls == []


def test_grading_refuses_bad_patch_and_bad_inspect(staged, tmp_path):
    store = Store(tmp_path / "store")
    row = attempt(store)
    row["patch"] = {"path": "../escape.patch", "sha256": "0" * 64}
    with pytest.raises(GradingError, match="escapes"):
        grade_attempt_in_image(store, task(staged), row,
                               docker_runner=FakeDocker(staged[2]))
    row = attempt(store); row["patch"]["sha256"] = "0" * 64
    with pytest.raises(GradingError, match="checksum"):
        grade_attempt_in_image(store, task(staged), row,
                               docker_runner=FakeDocker(staged[2]))
    docker = FakeDocker(staged[2])
    docker.inspect["Mounts"] = [{"Source": "/host", "Destination": "/host",
                                 "Type": "bind", "RW": True}]
    with pytest.raises(RuntimeError, match="isolation verification"):
        grade_attempt_in_image(store, task(staged), attempt(store),
                               docker_runner=docker)
    assert store.events("grades") == []  # infra failure stamps no grade


def test_fake_l10_cannot_grade_and_manifest_is_sole_acceptance(tmp_path):
    env = grading_environment("AXIOVEX/glossa-lab")
    assert "--deselect=tests/test_aee_core.py::test_score_dict_shape" \
        in env["acceptance_command"]
    source, base = make_source(tmp_path)
    image = f"127.0.0.1:5000/wave-lb-fleet-l-10@sha256:{'d' * 64}"
    stage_fleet_copies(
        "L-B", {"L-10": image}, {"AXIOVEX/glossa-lab": str(source)},
        copy_root=tmp_path / "copies", allowed_parent=tmp_path,
        manifest_path=manifest(tmp_path, base, cluster="L-10",
                               repo="AXIOVEX/glossa-lab"))
    store = Store(tmp_path / "store")
    row = {"instance_id": "L-10", "cluster_id": "L-10",
           "task_kind": "fleet_repo", "repo": "AXIOVEX/glossa-lab",
           "base_commit": base, "problem_statement": "x",
           "copy_root": str(tmp_path / "copies"), "sandbox_image": image,
           "acceptance": {"kind": "test_suite",
                          "command": env["acceptance_command"]}}
    with pytest.raises(GradingError, match="environment base drifts"):
        grade_attempt_in_image(store, row, attempt(store),
                               docker_runner=FakeDocker(base))


def test_production_grade_store_has_no_host_fallback(staged, tmp_path):
    def build(name, row):
        store = Store(tmp_path / name)
        write_json(store.root / "freeze.json", {
            "config": {"production": True, "wave_id": "L-A"},
            "tasks": {"tasks": [row]}})
        store.append("attempts", attempt(store))
        return store

    store = build("ok", task(staged))
    graded = grade_store(store, docker_runner=FakeDocker(staged[2]))
    assert [g["grader"] for g in graded] == ["fleet_repo_suite_in_image"]
    assert grade_store(store, docker_runner=FakeDocker(staged[2])) == []

    unstaged = tmp_path / "unstaged"; unstaged.mkdir()
    store = build("bad", task(staged, copy_root=str(unstaged)))
    with pytest.raises(GradingError, match="no staging record"):
        grade_store(store, docker_runner=FakeDocker(staged[2]))
    assert store.events("grades") == []
