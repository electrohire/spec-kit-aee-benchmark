"""Offline tests for the SWE venue gate's pure joins (no network/Docker)."""
import hashlib
import importlib.util
import json
import os
import subprocess
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "swe_venue_gate", Path(__file__).parents[1] / "tools/swe_venue_gate.py")
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)

DIGEST = "a" * 64
TAG = "swebench/sweb.eval.x86_64.django_1776_django-16642:latest"
IMAGE = f"swebench/sweb.eval.x86_64.django_1776_django-16642@sha256:{DIGEST}"
L24 = gate.WAVE_LA_SWE_CLUSTERS[0]


def record(**over):
    row = {"instance_id": L24["instance_id"], "repo": L24["repo"],
           "base_commit": L24["base_commit"],
           "problem_statement": "Issue text.\n", "image": TAG}
    row.update(over)
    return row


def test_pin_by_digest_strips_latest_and_requires_same_repo():
    assert gate.pin_by_digest(TAG, [IMAGE]) == IMAGE
    for bad in ([], [f"other/repo@sha256:{DIGEST}"], [IMAGE, IMAGE]):
        with pytest.raises(ValueError):
            gate.pin_by_digest(TAG, bad)


def test_reconcile_hashes_text_and_takes_image_from_tasks_record():
    rows, images = gate.reconcile([record()], [record()], [L24])
    assert images == {L24["instance_id"]: TAG}
    assert rows[0]["problem_statement_sha256"] == hashlib.sha256(
        b"Issue text.\n").hexdigest()
    assert "problem_statement" not in rows[0]


@pytest.mark.parametrize("over", [
    {"base_commit": "e" * 40}, {"repo": "other/repo"},
    {"problem_statement": "different"}, {"image": ""}])
def test_reconcile_refuses_disagreement(over):
    with pytest.raises(ValueError):
        gate.reconcile([record()], [record(**over)], [L24])


def test_reconcile_refuses_missing_instance():
    with pytest.raises(ValueError):
        gate.reconcile([], [record()], [L24])


def probe_text(**sections):
    base = {"HEAD": L24["base_commit"], "SYMBOLIC": "", "STATUS": "",
            "REFS": "", "REMOTES": "", "REFLOGS": "", "LEFTOVERS": "",
            "CONFIG": "core.logallrefupdates=false", "NONANCESTOR": "",
            "COUNTS": "commit_objects 10\nancestor_commits 10\ntag_objects 0",
            "ARTIFACTS": "", "END": ""}
    base.update(sections)
    return "\n".join(f"@@{k}\n{v}" for k, v in base.items())


def test_clean_probe_passes_harness_audit():
    task = gate.rehydrate_swe_tasks(
        [record()], revision=gate.SWE_VERIFIED_REVISION, expectations=[L24],
        images={L24["instance_id"]: IMAGE})["tasks"][0]
    probe = gate.parse_probe(probe_text(), IMAGE)
    assert gate.validate_swe_image_audit(task, probe)["ok"]
    assert "problem_statement" not in gate.public_task(task)


def test_future_history_probe_fails_with_exact_counts():
    refs = "\n".join(f"refs/heads/b{i} {'b' * 40}" for i in range(30))
    probe = gate.parse_probe(probe_text(
        REFS=refs, REMOTES="origin", NONANCESTOR="c" * 40,
        COUNTS="commit_objects 11\nancestor_commits 10"), IMAGE)
    assert probe["refs_count"] == 30 and len(probe["refs"]) == 20
    assert probe["non_ancestor_count"] == 1 and probe["remotes"] == ["origin"]


def test_dirty_or_artifact_probe_is_not_proven_absent():
    assert gate.parse_probe(probe_text(STATUS=" M x.py"),
                            IMAGE)["hidden_tests_present"]
    probe = gate.parse_probe(probe_text(ARTIFACTS="/tmp/test_patch.diff"), IMAGE)
    assert probe["test_patch_present"] and probe["hidden_tests_present"]


def test_incomplete_probe_refuses():
    with pytest.raises(ValueError):
        gate.parse_probe("@@HEAD\nabc\n", IMAGE)


def test_probe_and_driver_are_cpu_only_and_zero_model():
    source = (Path(__file__).parents[1] / "tools/swe_venue_gate.py").read_text()
    assert "--gpus" not in source and '"model_calls": 0' in source
    assert "--network=none" in source and "oracle_smoke_innocuous" in source


def test_resolve_uv_prefers_explicit_then_durable_and_fails_loudly(tmp_path):
    durable=tmp_path/"uv"; durable.write_text("x"); durable.chmod(0o755)
    assert gate.resolve_uv({"PATH":"/nope"}, durable=durable, which=lambda *a,**k: None)==durable
    with pytest.raises(RuntimeError, match="UV_NOT_FOUND.*PATH"):
        gate.resolve_uv({"PATH":"/nope"}, durable=tmp_path/"missing", which=lambda *a,**k: None)


def _git(repo, *args, **kw):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True, **kw)


def test_prune_script_fresh_store_is_exactly_the_base(tmp_path):
    repo = tmp_path / "testbed"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "pkg.py").write_text("x = 1\n")
    (repo / ".gitignore").write_text("__pycache__/\n*.egg-info/\n")
    _git(repo, "add", "-A"); _git(repo, "commit", "-qm", "base")
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "pkg.py").write_text("x = 2  # future\n")
    (repo / "future.py").write_text("secret = True\n")
    _git(repo, "add", "-A"); _git(repo, "commit", "-qm", "future")
    _git(repo, "tag", "-a", "v9", "-m", "future tag")
    _git(repo, "remote", "add", "origin", "https://example.com/x.git")
    cache = repo / "__pycache__"; cache.mkdir()
    (cache / "pkg.pyc").write_bytes(b"future bytecode")
    env = {**os.environ, "SWE_TESTBED": str(repo)}
    out = subprocess.run(["/bin/sh", "-c", gate.prune_script(base, "o/r")],
                         check=True, capture_output=True, text=True, env=env)
    assert "SWE_PRUNE_BASE_SOURCE=upstream-image" in out.stdout
    probe = gate.parse_probe(subprocess.run(
        ["/bin/sh", "-c", gate.probe_sh(base)], check=True,
        capture_output=True, text=True, env=env).stdout, IMAGE)
    assert probe["head"] == base and probe["status_porcelain"] == ""
    assert gate.pruned_probe_failures(probe) == []
    assert not (repo / "future.py").exists() and not cache.exists()
    assert (repo / "pkg.py").read_text() == "x = 1\n"
    # The comment patch derives from the pruned base alone.
    path = gate.choose_innocuous_path(
        _git(repo, "ls-files").stdout.splitlines())
    patch = subprocess.run(
        ["/bin/sh", "-c", gate.innocuous_patch_sh()], check=True,
        capture_output=True, text=True,
        env={**env, "SMOKE_PATH": path}).stdout
    assert path == "pkg.py" and gate.SMOKE_MARKER in patch
    assert "future" not in patch


def test_pruned_probe_failures_are_fail_closed():
    clean = gate.parse_probe(probe_text(), IMAGE)
    assert gate.pruned_probe_failures(clean) == []
    for over in ({"symbolic_head": "refs/heads/main"}, {"tag_objects": 1},
                 {"leftovers": ["FETCH_HEAD"]}, {"config": []},
                 {"config": ["remote.origin.url=x"]}, {"refs_count": 21},
                 {"commit_objects": 11}, {"ancestor_commits": 0,
                                           "commit_objects": 0}):
        assert gate.pruned_probe_failures({**clean, **over}), over


def test_solver_dockerfile_flattens_and_restores_config():
    text = gate.solver_dockerfile(IMAGE, {
        "Env": ["PATH=/opt/bin:/usr/bin", "A=b $c"], "Cmd": ["/bin/bash"],
        "Entrypoint": None, "WorkingDir": "/testbed", "User": "",
        "Labels": {"k": "v"}, "ExposedPorts": {}, "Volumes": None})
    # Prune stage only: no scratch COPY or WORKDIR (rerun3 yielded
    # 2 layers); flattening is export/import, config is metadata.
    assert "FROM scratch" not in text and "WORKDIR" not in text
    config = {"Env": ["PATH=/opt/bin:/usr/bin", "A=b $c"],
              "Cmd": ["/bin/bash"], "Entrypoint": None,
              "WorkingDir": "/testbed", "User": "",
              "Labels": {"k": "v"}, "ExposedPorts": {}, "Volumes": None}
    argv = gate.import_argv("/tmp/x.tar", "img:tag", config)
    assert argv[:2] == ["docker", "import"] and argv[-2:] == ["/tmp/x.tar", "img:tag"]
    changes = argv[3::2][:len(gate.config_instructions(config))]
    assert 'ENV "PATH"="/opt/bin:/usr/bin"' in changes
    assert any("\\$c" in c for c in changes)
    assert 'CMD ["/bin/bash"]' in changes and "WORKDIR /testbed" in changes
    with pytest.raises(ValueError):
        gate.solver_dockerfile(TAG, {})
    with pytest.raises(ValueError):
        gate.prune_script("abc", "o/r")


def test_choose_innocuous_path_skips_tests_and_refuses_empty():
    assert gate.choose_innocuous_path([
        "tests/test_a.py", "docs/conf.py", "setup.py", "pkg/test_b.py",
        "pkg/__init__.py", "README.rst"]) == "pkg/__init__.py"
    with pytest.raises(ValueError):
        gate.choose_innocuous_path(["tests/test_a.py"])


def test_innocuous_smoke_binds_resolved_and_fails_empty_or_true(tmp_path):
    patch = f"diff --git a/pkg.py b/pkg.py\n+{gate.SMOKE_MARKER}\n"
    task = {"instance_id": L24["instance_id"], "cluster_id": "L-24"}

    def runner_for(value):
        def runner(argv, cwd=None, timeout=None):
            sent = json.loads((Path(cwd) / "predictions.jsonl").read_text())
            assert sent["model_patch"] == patch and "--task-repo" in argv
            if value is not None:
                report = Path(cwd) / "logs" / "report.json"
                report.parent.mkdir()
                report.write_text(json.dumps(
                    {L24["instance_id"]: {"resolved": value}}))
            return subprocess.CompletedProcess(argv, 0, "hidden", "")
        return runner

    ok = gate.oracle_smoke_innocuous(task, tmp_path / "a", tmp_path, patch,
                                     "pkg.py", runner=runner_for(False))
    assert ok["ok"] and ok["resolved"] is False and ok["reports"]
    assert "hidden" not in json.dumps(ok)
    for name, value in (("b", None), ("c", True)):
        bad = gate.oracle_smoke_innocuous(
            task, tmp_path / name, tmp_path, patch, "pkg.py",
            runner=runner_for(value))
        assert not bad["ok"] and bad["failures"]


def test_lb_wave_is_the_two_django_clusters():
    assert [(c["cluster_id"], c["instance_id"], c["base_commit"])
            for c in gate.WAVES["lb"]] == [
        ("L-19", "django__django-11099",
         "d26b2424437dabeeca94d7900b37d2df4410da0c"),
        ("L-20", "django__django-11740",
         "003bb34b218adb23d1a7e67932a6ba9b3c4dcc81")]
    assert gate.WAVES["la"] is gate.WAVE_LA_SWE_CLUSTERS
    rows, images = gate.reconcile(
        [dict(c, problem_statement="Issue.\n", image=TAG)
         for c in gate.WAVES["lb"]],
        [dict(c, problem_statement="Issue.\n", image=TAG)
         for c in gate.WAVES["lb"]],
        gate.WAVES["lb"])
    assert [r["cluster_id"] for r in rows] == ["L-19", "L-20"]
    assert set(images) == {"django__django-11099", "django__django-11740"}
