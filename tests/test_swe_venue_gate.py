"""Offline tests for the SWE venue gate's pure joins (no network/Docker)."""
import hashlib
import importlib.util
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
    base = {"HEAD": L24["base_commit"], "STATUS": "", "REFS": "",
            "REMOTES": "", "REFLOGS": "", "NONANCESTOR": "",
            "COUNTS": "commit_objects 10\nancestor_commits 10",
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
    assert "--network=none" in source and "oracle_smoke_swe" in source


def test_resolve_uv_prefers_explicit_then_durable_and_fails_loudly(tmp_path):
    durable=tmp_path/"uv"; durable.write_text("x"); durable.chmod(0o755)
    assert gate.resolve_uv({"PATH":"/nope"}, durable=durable, which=lambda *a,**k: None)==durable
    with pytest.raises(RuntimeError, match="UV_NOT_FOUND.*PATH"):
        gate.resolve_uv({"PATH":"/nope"}, durable=tmp_path/"missing", which=lambda *a,**k: None)
