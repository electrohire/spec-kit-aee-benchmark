#!/usr/bin/env python3
"""Wave L-A SWE venue gate: pinned records, image digests, audits, smokes.

Venue-side driver (CPU/Docker only, zero model calls). It fetches the
bank-pinned SWE-bench Verified revision from Hugging Face, reconciles
the four Wave L-A instances against the pinned swe-bench-tasks record
(which also supplies each upstream image name -- no name is invented
here), pulls those images, pins them by registry digest, probes each
image in a network-none container, builds the upstream grader
environment from the pinned SWE-bench checkout, and runs one
empty-prediction oracle smoke per instance through
``production_isolation.oracle_smoke_swe``.

Dataset text stays on the venue: the hydrated solver-visible tasks are
written under the gate root, hidden fields are stripped by
``rehydrate_swe_tasks`` (allowlist), and the result record printed to
the job log carries hashes, digests, and verdicts only -- never a
problem statement, patch, or hidden test name. Upstream images are
reused as published, never rebuilt or pruned here; an image that still
carries refs, remotes, reflogs, or non-ancestor commits fails the
audit and is reported, not repaired. It lives in tools/, outside
the frozen paths, so adding a venue gate never rewrites an L-0 freeze.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from benchmark_runner.production_isolation import (  # noqa: E402
    SWE_DATASET, SWE_GRADING_PINS, SWE_VERIFIED_REVISION,
    WAVE_LA_SWE_CLUSTERS, oracle_smoke_swe, rehydrate_swe_tasks,
    validate_swe_image_audit)

SWEBENCH_URL = "https://github.com/SWE-bench/SWE-bench"
TASKS_URL = "https://github.com/SWE-bench/swe-bench-tasks"
TASKS_DATASET = "SWE-bench/SWE-bench_Verified"  # scripts/select_upstream.py
MIN_FREE_BYTES = 30 * 1024 ** 3
# L-0 venue record: uv is absent from the runner PATH; the durable
# tools venv built for the frozen harness is the venue route.
DURABLE_UV = Path("/var/lib/runner/wave-l0-tools/uv-venv/bin/uv")
# preflight, dataset, upstreams, grader env, reconcile,
# 4 x (pull, audit, smoke), record
TOTAL_STEPS = 5 + 3 * len(WAVE_LA_SWE_CLUSTERS) + 1
_step = 0


def progress(message: str) -> None:
    global _step
    _step += 1
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    print(f"[{stamp}] swe-venue-gate step {_step}/{TOTAL_STEPS}: {message}",
          flush=True)


def run(argv, cwd=None, env=None, timeout=1800):
    return subprocess.run([str(a) for a in argv], cwd=cwd, env=env,
                          capture_output=True, text=True, timeout=timeout)


def checked(argv, **kw) -> str:
    result = run(argv, **kw)
    if result.returncode != 0:
        raise RuntimeError(f"{argv[:3]}... exited {result.returncode}: "
                           f"{(result.stderr or result.stdout)[-600:]}")
    return result.stdout


def resolve_uv(env=None, durable=DURABLE_UV, which=shutil.which):
    env = os.environ if env is None else env
    candidates = [env.get("SWE_UV"), str(durable), which("uv", path=env.get("PATH"))]
    for c in candidates:
        if c and Path(c).is_file() and os.access(c, os.X_OK):
            return Path(c)
    raise RuntimeError("UV_NOT_FOUND: checked SWE_UV=%r durable=%s PATH=%r" % (env.get("SWE_UV"), durable, env.get("PATH")))

def tool_census(uv):
    tools={}
    for name,path,argv in (("uv",uv,["--version"]),("git",shutil.which("git"),["--version"]),("docker",shutil.which("docker"),["--version"]),("python3",shutil.which("python3"),["--version"])):
        if not path: raise RuntimeError(f"TOOL_NOT_FOUND {name}: PATH={os.environ.get('PATH')!r}")
        r=run([path,*argv],timeout=60)
        tools[name]={"path":str(path),"version":(r.stdout or r.stderr).strip(),"exit":r.returncode}
        if name=="uv": tools[name]["sha256"]=hashlib.sha256(Path(path).read_bytes()).hexdigest()
        if r.returncode: raise RuntimeError(f"TOOL_FAILED {name}: {tools[name]}")
    return {"path_env":os.environ.get("PATH"),"tools":tools}

# ------------------------------------------------------------- pure bits

def pin_by_digest(tag: str, repo_digests: list[str]) -> str:
    """Registry-digest pin for a pulled tag, tag stripped.

    The digest must come from ``docker image inspect`` RepoDigests for
    the same repository; a digest for another repository, or none,
    refuses rather than guessing."""
    repo = tag.rsplit(":", 1)[0] if ":" in tag.rsplit("/", 1)[-1] else tag
    matches = [d for d in repo_digests
               if re.fullmatch(re.escape(repo) + r"@sha256:[0-9a-f]{64}", d)]
    if len(matches) != 1:
        raise ValueError(f"expected exactly one registry digest for {repo}, "
                         f"got {repo_digests!r}")
    return matches[0]


def reconcile(hf_records, task_records, expectations=WAVE_LA_SWE_CLUSTERS):
    """HF bank pin vs pinned tasks record, per expected instance.

    Returns (rows, images): hash-only rows and instance -> upstream
    image tag as the tasks record spells it. Any missing instance or
    disagreement on repo, base commit, or problem statement refuses."""
    hf = {r["instance_id"]: r for r in hf_records}
    tasks = {r["instance_id"]: r for r in task_records}
    rows, images = [], {}
    for want in expectations:
        instance = want["instance_id"]
        for name, source in (("huggingface", hf), ("swe-bench-tasks", tasks)):
            if instance not in source:
                raise ValueError(f"{instance} absent from the {name} record")
        a, b = hf[instance], tasks[instance]
        digest = lambda r: hashlib.sha256(  # noqa: E731
            str(r.get("problem_statement", "")).encode()).hexdigest()
        for field in ("repo", "base_commit"):
            if a.get(field) != b.get(field) or a.get(field) != want[field]:
                raise ValueError(
                    f"{instance} {field} disagrees: bank {want[field]}, "
                    f"huggingface {a.get(field)!r}, tasks {b.get(field)!r}")
        if digest(a) != digest(b) or not str(a.get("problem_statement", "")).strip():
            raise ValueError(f"{instance} problem statement disagrees between "
                             "the bank-pinned and tasks records (or is empty)")
        image = b.get("image")
        if not isinstance(image, str) or not image.strip():
            raise ValueError(f"{instance} has no image in the tasks record")
        images[instance] = image.strip()
        rows.append({"cluster_id": want["cluster_id"], "instance_id": instance,
                     "repo": want["repo"], "base_commit": want["base_commit"],
                     "problem_statement_sha256": digest(a),
                     "upstream_image_tag": images[instance]})
    return rows, images


# In-image probe, run with --network=none and no mounts. Mirrors
# audit_git_copy's object-store check: every commit object in the store
# against the base ancestry, not just reachable refs. Lists are capped
# in the record; counts are exact, so a cap can never turn a failure
# into a pass (a non-empty capped list still fails the validator).
PROBE_SH = r"""
cd /testbed || exit 3
echo '@@HEAD'; git rev-parse HEAD
echo '@@STATUS'; git status --porcelain=v1 --untracked-files=all
echo '@@REFS'; git for-each-ref --format='%(refname) %(objectname)'
echo '@@REMOTES'; git remote
echo '@@REFLOGS'; find .git/logs -type f 2>/dev/null
echo '@@NONANCESTOR'
git rev-list HEAD | sort > /tmp/.ancestors
git cat-file --batch-all-objects --batch-check='%(objectname) %(objecttype)' \
  | awk '$2=="commit"{print $1}' | sort > /tmp/.commits
comm -13 /tmp/.ancestors /tmp/.commits
echo '@@COUNTS'
echo "commit_objects $(wc -l < /tmp/.commits)"
echo "ancestor_commits $(wc -l < /tmp/.ancestors)"
echo '@@ARTIFACTS'
find /tmp /root /testbed -maxdepth 3 \( -name '*test_patch*' -o \
  -name '*gold*patch*' -o -name 'FAIL_TO_PASS*' -o -name 'PASS_TO_PASS*' \
  -o -name '*eval_script*' \) 2>/dev/null | grep -v '^/tmp/\.' || true
echo '@@END'
"""


def parse_probe(text: str, image: str, cap: int = 20) -> dict:
    sections: dict[str, list[str]] = {}
    current = None
    for line in text.splitlines():
        if line.startswith("@@"):
            current = line[2:].strip()
            sections[current] = []
        elif current:
            sections[current].append(line)
    missing = {"HEAD", "STATUS", "REFS", "REMOTES", "REFLOGS",
               "NONANCESTOR", "COUNTS", "ARTIFACTS", "END"} - set(sections)
    if missing:
        raise ValueError(f"in-image probe incomplete, missing {sorted(missing)}")
    lines = lambda name: [l for l in sections[name] if l.strip()]  # noqa: E731
    artifacts = lines("ARTIFACTS")
    counts = dict(l.split(None, 1) for l in lines("COUNTS"))
    probe = {
        "image": image,
        "head": (lines("HEAD") or [None])[0],
        "status_porcelain": "\n".join(sections["STATUS"]).strip("\n"),
        "refs": lines("REFS")[:cap], "refs_count": len(lines("REFS")),
        "remotes": lines("REMOTES"),
        "reflogs": lines("REFLOGS")[:cap],
        "reflogs_count": len(lines("REFLOGS")),
        "non_ancestor_commits": lines("NONANCESTOR")[:cap],
        "non_ancestor_count": len(lines("NONANCESTOR")),
        "commit_objects": int(counts.get("commit_objects", 0)),
        "ancestor_commits": int(counts.get("ancestor_commits", 0)),
        "grader_artifacts": artifacts,
        # Named-artifact probe plus a clean base checkout: the hidden
        # patch is neither present under its grader names nor applied.
        "test_patch_present": any("test_patch" in a for a in artifacts),
        "gold_patch_present": any("gold" in a for a in artifacts),
        "hidden_tests_present": bool(artifacts),
        "lists_capped_at": cap,
    }
    if probe["status_porcelain"].strip():
        probe["hidden_tests_present"] = True  # dirty tree: not proven absent
    return probe


def public_task(task: dict) -> dict:
    """Hash-only task row for the job log; dataset text stays on venue."""
    return {k: v for k, v in task.items() if k != "problem_statement"}


# ------------------------------------------------------------ venue work

def fetch_dataset(root: Path) -> tuple[list[dict], list[dict]]:
    """Bank-pinned HF revision: file list from the API at that exact
    revision, every data file downloaded at that revision and hashed."""
    api = (f"https://huggingface.co/api/datasets/{SWE_DATASET}"
           f"/revision/{SWE_VERIFIED_REVISION}")
    with urllib.request.urlopen(api, timeout=120) as response:
        meta = json.load(response)
    if meta.get("sha") != SWE_VERIFIED_REVISION:
        raise RuntimeError(f"HF revision resolved to {meta.get('sha')!r}, "
                           f"not the bank pin {SWE_VERIFIED_REVISION}")
    names = [s["rfilename"] for s in meta.get("siblings", [])
             if s["rfilename"].endswith(".parquet")]
    if not names:
        raise RuntimeError("no parquet data files at the pinned revision: "
                           f"{[s.get('rfilename') for s in meta.get('siblings', [])]}")
    import pyarrow.parquet as parquet
    records, files = [], []
    for name in sorted(names):
        url = (f"https://huggingface.co/datasets/{SWE_DATASET}/resolve/"
               f"{SWE_VERIFIED_REVISION}/{name}")
        target = root / "dataset" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        urllib.request.urlretrieve(url, target)
        files.append({"file": name, "bytes": target.stat().st_size,
                      "sha256": hashlib.sha256(target.read_bytes()).hexdigest()})
        records.extend(parquet.read_table(target).to_pylist())
    return records, files


def clone_pinned(url: str, target: Path, commit: str) -> None:
    checked(["git", "clone", "--quiet", url, target], timeout=1200)
    checked(["git", "-C", target, "checkout", "--quiet", commit])
    head = checked(["git", "-C", target, "rev-parse", "HEAD"]).strip()
    dirty = checked(["git", "-C", target, "status", "--porcelain"])
    if head != commit or dirty.strip():
        raise RuntimeError(f"{target} is not clean at {commit}: {head} {dirty!r}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    root: Path = args.root
    result = {"record": "wave_la_swe_venue_gate", "model_calls": 0,
              "dataset": SWE_DATASET, "dataset_revision": SWE_VERIFIED_REVISION,
              "grading_pins": dict(SWE_GRADING_PINS), "root": str(root),
              "started_unix": time.time(), "failures": []}

    def finish(code: int) -> int:
        result["payload_exit_code"] = code
        result["ok"] = code == 0
        root.mkdir(parents=True, exist_ok=True)
        canonical = json.dumps(result, sort_keys=True).encode()
        result["record_sha256"] = hashlib.sha256(canonical).hexdigest()
        (root / "swe-venue-gate-result.json").write_text(
            json.dumps(result, indent=2) + "\n", encoding="utf-8")
        print(f"SWE_VENUE_GATE_RESULT {json.dumps(result, sort_keys=True)}",
              flush=True)
        return code

    try:
        progress("preflight: docker, disk, fresh root (CPU/Docker only)")
        if root.exists() and any(root.iterdir()):
            raise RuntimeError(f"gate root {root} is not fresh; refusing reuse")
        root.mkdir(parents=True, exist_ok=True)
        result["docker_version"] = checked(
            ["docker", "version", "--format", "{{.Server.Version}}"],
            timeout=60).strip()
        free = shutil.disk_usage(root).free
        result["free_bytes_before"] = free
        if free < MIN_FREE_BYTES:
            raise RuntimeError(f"only {free} bytes free, need {MIN_FREE_BYTES}")
        result["harness_head"] = checked(
            ["git", "-C", ROOT, "rev-parse", "HEAD"]).strip()
        result["harness_python"] = sys.version.split()[0]
        uv = resolve_uv()
        result["tool_census"] = tool_census(uv)
        print(f"SWE_VENUE_TOOL_CENSUS {json.dumps(result['tool_census'], sort_keys=True)}", flush=True)

        progress(f"fetching {SWE_DATASET} at {SWE_VERIFIED_REVISION[:12]}")
        hf_records, result["dataset_files"] = fetch_dataset(root)
        result["dataset_records"] = len(hf_records)

        progress("cloning pinned SWE-bench + swe-bench-tasks checkouts")
        harness_repo, task_repo = root / "SWE-bench", root / "swe-bench-tasks"
        clone_pinned(SWEBENCH_URL, harness_repo, SWE_GRADING_PINS["swebench_commit"])
        clone_pinned(TASKS_URL, task_repo, SWE_GRADING_PINS["tasks_commit"])
        spec = importlib.util.spec_from_file_location(
            "upstream_task_repo", harness_repo / "swebench/task/repo.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        task_records = module.published_tasks(
            task_repo, [TASKS_DATASET])[TASKS_DATASET]["test"]
        result["tasks_records"] = len(task_records)

        progress("building the upstream grader environment (pinned checkout)")
        venv = root / "grader-venv"
        checked([uv, "venv", venv, "--python", "3.12"], timeout=600)
        checked([uv, "pip", "install", "--python", venv / "bin/python",
                 "-e", harness_repo], timeout=1800)
        result["grader_python"] = checked(
            [venv / "bin/python", "--version"]).strip()
        result["grader_packages"] = sorted(checked(
            [uv, "pip", "list", "--python", venv / "bin/python",
             "--format=freeze"], timeout=120).splitlines())
        checked([venv / "bin/swebench", "dataset", "check", task_repo],
                timeout=900)

        progress("reconciling bank pin, HF records, and tasks record")
        rows, tags = reconcile(hf_records, task_records)
        result["instances"] = rows

        pinned, audits, smokes = {}, {}, {}
        for row in rows:
            instance, tag = row["instance_id"], tags[row["instance_id"]]
            progress(f"pulling upstream image for {instance}")
            checked(["docker", "pull", tag], timeout=1800)
            inspect = json.loads(checked(
                ["docker", "image", "inspect", tag], timeout=120))[0]
            pinned[instance] = pin_by_digest(tag, inspect.get("RepoDigests") or [])
            row["image"] = pinned[instance]
            row["image_id"] = inspect.get("Id")
            row["image_bytes"] = inspect.get("Size")

        hydrated = rehydrate_swe_tasks(
            hf_records, revision=SWE_VERIFIED_REVISION,
            expectations=WAVE_LA_SWE_CLUSTERS, images=pinned)
        # Solver-visible text lives only here, on the venue.
        (root / "hydrated-tasks.json").write_text(
            json.dumps(hydrated, indent=2) + "\n", encoding="utf-8")
        result["hidden_fields_stripped"] = hydrated["hidden_fields_stripped"]
        result["tasks"] = [public_task(t) for t in hydrated["tasks"]]
        by_instance = {t["instance_id"]: t for t in hydrated["tasks"]}

        for row in rows:
            instance = row["instance_id"]
            progress(f"in-image audit for {instance} (network-none)")
            probe_text = checked(
                ["docker", "run", "--rm", "--network=none", "--cap-drop=ALL",
                 "--security-opt=no-new-privileges", "--pids-limit=256",
                 "--memory=8g", "--cpus=4", "--entrypoint=/bin/sh",
                 pinned[instance], "-c", PROBE_SH], timeout=900)
            probe = parse_probe(probe_text, pinned[instance])
            audit = validate_swe_image_audit(by_instance[instance], probe)
            audits[instance] = {**probe, "audit": audit}
            if not audit["ok"]:
                result["failures"].append(
                    f"{instance} image audit: {audit['failures']}")
        result["image_audits"] = audits

        env = {**os.environ, "PATH": f"{venv}/bin:{os.environ.get('PATH', '')}"}
        runner = lambda argv, cwd=None, env=None, timeout=1800: run(  # noqa: E731
            argv, cwd=cwd, env={**(env or {}), "PATH": env_path} if env else
            {**os.environ, "PATH": env_path}, timeout=timeout)
        env_path = env["PATH"]
        for row in rows:
            instance = row["instance_id"]
            progress(f"empty-prediction oracle smoke for {instance}")
            try:
                smoke = oracle_smoke_swe(
                    by_instance[instance], root / "smokes" / instance,
                    task_repo, runner=runner, timeout=1800)
            except Exception as exc:  # record every instance, then fail
                smoke = {"instance_id": instance, "ok": False,
                         "failures": [f"{type(exc).__name__}: {exc}"]}
            smokes[instance] = smoke
            if not smoke.get("ok"):
                result["failures"].append(
                    f"{instance} oracle smoke: {smoke.get('failures')}")
        result["oracle_smokes"] = smokes
        result["free_bytes_after"] = shutil.disk_usage(root).free
    except Exception as exc:
        result["failures"].append(f"{type(exc).__name__}: {exc}")
        progress("writing the gate record (failed)")
        return finish(2)
    progress("writing the gate record")
    return finish(0 if not result["failures"] else 2)


if __name__ == "__main__":
    raise SystemExit(main())
