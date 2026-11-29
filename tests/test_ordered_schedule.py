"""Ordered-schedule mode (Study L, prospective 2026-11-29).

A freeze may carry an explicit ordered entry list — the assignment
artifact's per-cluster arm orders — in place of the seeded shuffle.
The list is validated fail-closed and attested by the freeze hash:
reordering it after the freeze breaks verification. The default
seeded schedule is unchanged.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from benchmark_runner.experiment import (
    freeze,
    ordered_schedule,
    schedule,
    verify_freeze,
)
from benchmark_runner.store import read_json

TASKS = [{"instance_id": "L-11"}, {"instance_id": "L-17"}]
SEED = 13871159217557998682

# The assignment artifact's per-cluster arm orders, Wave L-0:
# L-11 runs C, B, D, A; L-17 runs A, C, D, B.
ORDERS = {
    "L-11": ["spec_kit_aee", "spec_kit", "spec_kit_aee_authored", "baseline"],
    "L-17": ["baseline", "spec_kit_aee", "spec_kit_aee_authored", "spec_kit"],
}


def entries():
    result = []
    for task_id in ("L-11", "L-17"):
        for arm in ORDERS[task_id]:
            result.append({
                "task_id": task_id, "arm": arm, "repeat": 1,
                "attempt_id": f"{task_id}--{arm}--r1", "seed": SEED,
            })
    return result


def test_ordered_schedule_preserves_the_assignment_order_exactly():
    result = ordered_schedule(entries(), TASKS)
    assert [row["attempt_id"] for row in result] == [
        "L-11--spec_kit_aee--r1", "L-11--spec_kit--r1",
        "L-11--spec_kit_aee_authored--r1", "L-11--baseline--r1",
        "L-17--baseline--r1", "L-17--spec_kit_aee--r1",
        "L-17--spec_kit_aee_authored--r1", "L-17--spec_kit--r1",
    ]
    # Extra entry fields (the campaign seed, provenance) ride through.
    assert all(row["seed"] == SEED for row in result)


@pytest.mark.parametrize("mutate", [
    lambda rows: rows[0].update(attempt_id="L-11--spec_kit_aee--r9"),
    lambda rows: rows[0].update(arm="matched_repair"),
    lambda rows: rows[0].update(task_id="L-99"),
    lambda rows: rows[0].update(repeat=0),
    lambda rows: rows[0].pop("attempt_id"),
    lambda rows: rows.append(dict(rows[0])),
    lambda rows: rows.clear(),
])
def test_ordered_schedule_rejects_invalid_lists(mutate):
    rows = entries()
    mutate(rows)
    with pytest.raises(ValueError):
        ordered_schedule(rows, TASKS)


def test_default_schedule_is_unchanged():
    result = schedule(TASKS, 1, SEED)
    assert {row["attempt_id"] for row in result} == {
        f"{task}--{arm}--r1" for task in ("L-11", "L-17")
        for arm in ("baseline", "spec_kit", "spec_kit_aee")
    }


def make_root(tmp_path: Path, config: dict) -> Path:
    root = tmp_path / "repo"
    (root / "configs" / "arms").mkdir(parents=True)
    (root / "manifests").mkdir()
    (root / "docs").mkdir()
    for directory in ("prompts", "scripts", "src/benchmark_runner",
                      ".specify/scripts/python", ".specify/templates",
                      ".specify/extensions/aee", ".specify/extensions/evaluator"):
        (root / directory).mkdir(parents=True)
    (root / "configs" / "experiment.yaml").write_text(yaml.safe_dump(config))
    (root / "manifests" / "tasks.json").write_text(json.dumps({"tasks": TASKS}))
    (root / "manifests" / "versions.json").write_text("{}")
    (root / "docs" / "protocol.md").write_text("# protocol\n")
    (root / "uv.lock").write_text("")
    return root


def test_freeze_with_an_ordered_config_attests_the_order(tmp_path):
    config = {"repeats": 1, "seed": SEED, "schedule_mode": "ordered",
              "schedule_entries": entries()}
    root = make_root(tmp_path, config)
    manifest = freeze(root, tmp_path / "freeze.json")
    assert [row["attempt_id"] for row in manifest["schedule"]] == [
        row["attempt_id"] for row in entries()
    ]
    assert verify_freeze(root, read_json(tmp_path / "freeze.json"))["freeze_id"] \
        == manifest["freeze_id"]
    # Reordering the frozen list breaks the freeze hash.
    tampered = json.loads(json.dumps(manifest))
    tampered["schedule"] = list(reversed(tampered["schedule"]))
    with pytest.raises(ValueError, match="freeze manifest was modified"):
        verify_freeze(root, tampered)


def test_freeze_without_the_mode_keeps_the_seeded_schedule(tmp_path):
    root = make_root(tmp_path, {"repeats": 1, "seed": SEED})
    manifest = freeze(root, tmp_path / "freeze.json")
    assert manifest["schedule"] == schedule(TASKS, 1, SEED)
