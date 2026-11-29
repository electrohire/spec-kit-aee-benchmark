"""Deterministic selection, immutable configuration and interleaved schedules."""
import random
import re
from pathlib import Path

import yaml

from .store import canonical, read_json, sha, write_json

ARMS = ("baseline", "spec_kit", "spec_kit_aee")
# Study L (prospective, 2026-11-29): Arm D — spec-kit + AEE with the
# specs, claims and task-specific tests authored for the task and
# priced to the deliverable — is a fourth arm identity, distinct
# from Arm C (``spec_kit_aee``: the same flow verifying against a
# genuinely pre-existing suite). ARMS stays the pilot/default set;
# ALL_ARMS is the full arm vocabulary a campaign may name.
AUTHORED_ARM = "spec_kit_aee_authored"
ALL_ARMS = ARMS + (AUTHORED_ARM,)
# Verifier provenance per arm (experiment spec K-2 made mechanical):
# recorded on every attempt identity, so C and D stay separate in
# the store, in metering and in every report. ``none`` is the
# recorded value for arms with no verifier rule; arms outside this
# vocabulary (for example the matched-repair arms) have no
# provenance and none is invented for them.
VERIFIER_PROVENANCE = {"baseline": "none", "spec_kit": "none",
                       "spec_kit_aee": "preexisting",
                       AUTHORED_ARM: "authored_for_task"}


def verifier_provenance_of(arm):
    return VERIFIER_PROVENANCE.get(arm)


SAFE_TASK_FIELDS = {"instance_id", "repo", "base_commit", "problem_statement", "image", "language"}


def source_hash(path):
    """Frozen inputs are text; normalize Git's platform line endings to LF."""
    return sha(Path(path).read_bytes().replace(b"\r\n", b"\n"))


def safe_task(task):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", task["instance_id"]):
        raise ValueError("unsafe task ID")
    for key in ("repo", "base_commit", "problem_statement"):
        if not isinstance(task.get(key), str) or not task[key]:
            raise ValueError(f"task missing {key}")
    return {k: task[k] for k in SAFE_TASK_FIELDS if k in task}


def select(tasks, count=20, seed=20260917, exclude=()):
    ids = [t["instance_id"] for t in tasks]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate task IDs")
    rng = random.Random(seed)
    buckets, excluded = {}, []
    for task in sorted(tasks, key=lambda t: t["instance_id"]):
        if task["instance_id"] in exclude or task.get("language", "python").lower() != "python":
            excluded.append(task["instance_id"])
        else:
            buckets.setdefault(task["repo"], []).append(safe_task(task))
    for bucket in buckets.values():
        rng.shuffle(bucket)
    repos = sorted(buckets)
    rng.shuffle(repos)
    chosen = []
    while len(chosen) < count and any(buckets.values()):
        for repo in repos:
            if buckets[repo] and len(chosen) < count:
                chosen.append(buckets[repo].pop())
    if len(chosen) != count:
        raise ValueError("insufficient eligible tasks")
    selected_ids = {t["instance_id"] for t in chosen}
    return dict(schema_version=1, seed=seed, selection="seeded repository round-robin",
                exclusions=sorted(excluded), unselected=sorted(set(ids)-selected_ids-set(excluded)),
                tasks=chosen)


def schedule(tasks, repeats, seed):
    rng = random.Random(seed)
    result = [dict(task_id=t["instance_id"], arm=arm, repeat=repeat,
                   attempt_id=f'{t["instance_id"]}--{arm}--r{repeat}')
              for t in tasks for repeat in range(1, repeats+1) for arm in ARMS]
    rng.shuffle(result)
    return result


def ordered_schedule(entries, tasks):
    """An explicit ordered schedule (Study L, prospective 2026-11-29).

    Where schedule() interleaves by seeded shuffle, a freeze may
    instead carry the exact entry list its assignment artifact
    prescribes — per-cluster arm orders fixed before any run. Entries
    are validated fail-closed (known task, arm in the full
    vocabulary, the attempt ID exactly the mint rule, no duplicate
    attempts) and returned in the given order, unshuffled. The list
    lives in the frozen config, so the freeze hash attests it: any
    later reordering or substitution breaks freeze verification.
    """
    if not isinstance(entries, list) or not entries:
        raise ValueError("ordered schedule requires a non-empty entry list")
    known = {t["instance_id"] for t in tasks}
    seen = set()
    result = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("ordered schedule entries must be mappings")
        task_id, arm, repeat = entry.get("task_id"), entry.get("arm"), entry.get("repeat")
        if task_id not in known:
            raise ValueError(f"ordered schedule names unknown task {task_id!r}")
        if arm not in ALL_ARMS:
            raise ValueError(f"ordered schedule names unknown arm {arm!r}")
        if not isinstance(repeat, int) or isinstance(repeat, bool) or repeat < 1:
            raise ValueError("ordered schedule repeat must be a positive integer")
        attempt_id = f"{task_id}--{arm}--r{repeat}"
        if entry.get("attempt_id") != attempt_id:
            raise ValueError(
                f"ordered schedule attempt_id must follow the mint rule: {attempt_id}")
        if attempt_id in seen:
            raise ValueError(f"ordered schedule duplicates attempt {attempt_id}")
        seen.add(attempt_id)
        result.append(dict(entry))
    return result


def frozen_paths(root):
    paths = ["configs/experiment.yaml", "manifests/tasks.json", "manifests/versions.json",
             "docs/protocol.md", "uv.lock"]
    for directory in ("configs/arms", "prompts", "scripts", "src/benchmark_runner", ".specify/scripts/python", ".specify/templates", ".specify/extensions/aee", ".specify/extensions/evaluator"):
        paths += [p.relative_to(root).as_posix() for p in (root/directory).rglob("*")
                  if p.is_file() and not any(x in p.parts for x in ("__pycache__", "assessments", "results", "reports", "ledger", ".pytest_cache"))]
    return sorted(paths)


def freeze(root, output):
    root = Path(root).resolve()
    files = {name: source_hash(root/name) for name in frozen_paths(root)}
    config = yaml.safe_load((root/"configs/experiment.yaml").read_text())
    tasks = read_json(root/"manifests/tasks.json")
    if config.get("schedule_mode") == "ordered":
        entries = ordered_schedule(config.get("schedule_entries"), tasks["tasks"])
    else:
        entries = schedule(tasks["tasks"], config["repeats"], config["seed"])
    result = dict(schema_version=1, files=files, config=config, tasks=tasks,
                  schedule=entries)
    result["freeze_id"] = sha(canonical(result))
    write_json(output, result, exclusive=True)
    return result


def verify_freeze(root, manifest):
    digest = manifest["freeze_id"]
    if sha(canonical({k: v for k, v in manifest.items() if k != "freeze_id"})) != digest:
        raise ValueError("freeze manifest was modified")
    for name, expected in manifest["files"].items():
        path = (Path(root)/name).resolve()
        if not path.is_relative_to(Path(root).resolve()) or source_hash(path) != expected:
            raise ValueError(f"frozen file changed: {name}")
    # Addition-aware (FR-7.5): a new file under a frozen path is drift
    # exactly like a modified one; the freeze-time file set is the allowlist.
    added = sorted(set(frozen_paths(root)) - set(manifest["files"]))
    if added:
        raise ValueError(f"files added under frozen paths since freeze: {added}")
    return manifest
