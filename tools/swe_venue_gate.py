#!/usr/bin/env python3
"""Wave L-A/L-B SWE venue gate: pinned records, image digests, audits, smokes.

Venue-side driver (CPU/Docker only, zero model calls). It fetches the
bank-pinned SWE-bench Verified revision from Hugging Face, reconciles
the selected wave instances against the pinned swe-bench-tasks record
(which also supplies each upstream image name -- no name is invented
here), pulls those images, pins them by registry digest, probes each
image in a network-none container, builds the upstream grader
environment from the pinned SWE-bench checkout, and runs one
pruned solver image per instance (owner Decision 34, 2026-12-12),
audits that image, and runs a non-empty innocuous-patch oracle smoke
through the upstream grader (the empty prediction in
``production_isolation.oracle_smoke_swe`` is skipped upstream and
binds no resolved field, rerun2 run 49030918892).

Dataset text stays on the venue: the hydrated solver-visible tasks are
written under the gate root, hidden fields are stripped by
``rehydrate_swe_tasks`` (allowlist), and the result record printed to
the job log carries hashes, digests, and verdicts only -- never a
problem statement, patch, or hidden test name. The upstream eval
images carry a later HEAD, refs, and reflogs (rerun2), so each solver
image is built from the digest-pinned upstream image with a fresh git
object store fetched from the exact base commit only, then flattened
to a single layer so no upstream layer still carries the future
history; environment and dependencies are the upstream image's, and
its config (env, cmd, entrypoint, workdir, user, labels) is restored
from inspect. Digests are minted by a loopback-only registry (fleet
gate precedent, PR #112); nothing is published externally. Hidden
tests stay grader-side: grading uses the original upstream eval
image and task record, never the solver image. It lives in tools/, outside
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
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from benchmark_runner.production_isolation import (  # noqa: E402
    SWE_DATASET, SWE_GRADING_PINS, SWE_VERIFIED_REVISION,
    WAVE_LA_SWE_CLUSTERS, rehydrate_swe_tasks,
    validate_swe_image_audit)

SWEBENCH_URL = "https://github.com/SWE-bench/SWE-bench"
TASKS_URL = "https://github.com/SWE-bench/swe-bench-tasks"
TASKS_DATASET = "SWE-bench/SWE-bench_Verified"  # scripts/select_upstream.py
# Upstream + flattened solver + loopback registry copy per instance.
MIN_FREE_BYTES = 120 * 1024 ** 3
# L-0 venue record: uv is absent from the runner PATH; the durable
# tools venv built for the frozen harness is the venue route.
DURABLE_UV = Path("/var/lib/runner/wave-l0-tools/uv-venv/bin/uv")
# Wave L-B SWE clusters (assignment positions 16 and 23, gate-LB
# 2026-12-13). Kept in tools/, outside the frozen paths, for the same
# reason this driver is: gating a later wave never rewrites an L-0
# freeze. Reconciliation still fails closed if repo, base, or problem
# statement disagrees with either pinned record.
WAVE_LB_SWE_CLUSTERS = (
    {"cluster_id": "L-19", "instance_id": "django__django-11099",
     "repo": "django/django",
     "base_commit": "d26b2424437dabeeca94d7900b37d2df4410da0c"},
    {"cluster_id": "L-20", "instance_id": "django__django-11740",
     "repo": "django/django",
     "base_commit": "003bb34b218adb23d1a7e67932a6ba9b3c4dcc81"},
)
WAVES = {"la": WAVE_LA_SWE_CLUSTERS, "lb": WAVE_LB_SWE_CLUSTERS}
# preflight, dataset, upstreams, grader env, reconcile,
# n x pull, n x build, registry, n x audit, n x smoke, record.
# Rebound in main() for the selected wave.
TOTAL_STEPS = 7 + 4 * len(WAVE_LA_SWE_CLUSTERS)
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


def heartbeat(label, fn):
    """Run fn(), printing a timestamped line every 60s while it runs."""
    box = {}
    def work():
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - re-raised below
            box["error"] = exc
    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    waited = 0
    while thread.is_alive():
        thread.join(60)
        waited += 60
        if thread.is_alive():
            stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            print(f"[{stamp}] swe-venue-gate step {_step}/{TOTAL_STEPS} "
                  f"still running ({waited}s): {label}", flush=True)
    if "error" in box:
        raise box["error"]
    return box.get("value")


def free_port(candidates=(5511, 5512, 5513, 5514)):
    for port in candidates:
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise RuntimeError(f"no free loopback registry port in {candidates}")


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
# against the BASE ancestry (not HEAD, so a wrong HEAD can never make
# future objects look ancestral), not just reachable refs. Lists are
# capped in the record; counts are exact, so a cap can never turn a
# failure into a pass (a non-empty capped list still fails the validator).
def probe_sh(base: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{40}", base):
        raise ValueError("base must be a full commit hash")
    return r"""
cd "${SWE_TESTBED:-/testbed}" || exit 3
echo '@@HEAD'; git rev-parse HEAD
echo '@@SYMBOLIC'; git symbolic-ref -q HEAD || true
echo '@@STATUS'; git status --porcelain=v1 --untracked-files=all
echo '@@REFS'; git for-each-ref --format='%(refname) %(objectname)'
echo '@@REMOTES'; git remote
echo '@@REFLOGS'; find .git/logs -type f 2>/dev/null
echo '@@LEFTOVERS'
for n in FETCH_HEAD ORIG_HEAD MERGE_HEAD CHERRY_PICK_HEAD REVERT_HEAD \
  BISECT_LOG rebase-merge rebase-apply sequencer shallow modules \
  objects/info/alternates objects/info/commit-graph \
  objects/info/commit-graphs; do
  [ -e ".git/$n" ] && echo "$n"; done
echo '@@CONFIG'; git config --local --list
echo '@@NONANCESTOR'
git rev-list BASE_PLACEHOLDER | sort > /tmp/.ancestors
git cat-file --batch-all-objects --batch-check='%(objectname) %(objecttype)' \
  > /tmp/.objects
awk '$2=="commit"{print $1}' /tmp/.objects | sort > /tmp/.commits
comm -13 /tmp/.ancestors /tmp/.commits
echo '@@COUNTS'
echo "commit_objects $(wc -l < /tmp/.commits)"
echo "ancestor_commits $(wc -l < /tmp/.ancestors)"
echo "tag_objects $(awk '$2=="tag"' /tmp/.objects | wc -l)"
echo '@@ARTIFACTS'
find /tmp /root "${SWE_TESTBED:-/testbed}" -maxdepth 3 \( -name '*test_patch*' -o \
  -name '*gold*patch*' -o -name 'FAIL_TO_PASS*' -o -name 'PASS_TO_PASS*' \
  -o -name '*eval_script*' \) 2>/dev/null | grep -v '^/tmp/\.' || true
echo '@@END'
""".replace("BASE_PLACEHOLDER", base)


def parse_probe(text: str, image: str, cap: int = 20) -> dict:
    sections: dict[str, list[str]] = {}
    current = None
    for line in text.splitlines():
        if line.startswith("@@"):
            current = line[2:].strip()
            sections[current] = []
        elif current:
            sections[current].append(line)
    missing = {"HEAD", "SYMBOLIC", "STATUS", "REFS", "REMOTES", "REFLOGS",
               "LEFTOVERS", "CONFIG", "NONANCESTOR", "COUNTS",
               "ARTIFACTS", "END"} - set(sections)
    if missing:
        raise ValueError(f"in-image probe incomplete, missing {sorted(missing)}")
    lines = lambda name: [l for l in sections[name] if l.strip()]  # noqa: E731
    artifacts = lines("ARTIFACTS")
    counts = dict(l.split(None, 1) for l in lines("COUNTS"))
    probe = {
        "image": image,
        "head": (lines("HEAD") or [None])[0],
        "symbolic_head": (lines("SYMBOLIC") or [None])[0],
        "status_porcelain": "\n".join(sections["STATUS"]).strip("\n"),
        "refs": lines("REFS")[:cap], "refs_count": len(lines("REFS")),
        "remotes": lines("REMOTES"),
        "reflogs": lines("REFLOGS")[:cap],
        "reflogs_count": len(lines("REFLOGS")),
        "leftovers": lines("LEFTOVERS"),
        "config": lines("CONFIG"),
        "non_ancestor_commits": lines("NONANCESTOR")[:cap],
        "non_ancestor_count": len(lines("NONANCESTOR")),
        "commit_objects": int(counts.get("commit_objects", 0)),
        "ancestor_commits": int(counts.get("ancestor_commits", 0)),
        "tag_objects": int(counts.get("tag_objects", 0)),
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


def pruned_probe_failures(probe: dict) -> list[str]:
    """Fail-closed extras beyond validate_swe_image_audit: detached
    HEAD, no tag objects or git leftovers, no remote/branch/submodule
    config, exact counts empty, and the object store is exactly the
    base ancestry (absent base or empty store can never pass)."""
    failures = []
    if probe.get("symbolic_head") is not None:
        failures.append(f"HEAD is on a branch: {probe['symbolic_head']!r}")
    if probe.get("tag_objects") != 0:
        failures.append(f"annotated-tag objects present: {probe.get('tag_objects')}")
    if probe.get("leftovers") != []:
        failures.append(f"git leftover state present: {probe.get('leftovers')}")
    forbidden = [c for c in probe.get("config") or []
                 if c.split("=", 1)[0].startswith(
                     ("remote.", "branch.", "submodule."))]
    if forbidden or not probe.get("config"):
        failures.append(f"git config not proven clean: {forbidden or 'absent'}")
    for field in ("refs_count", "reflogs_count", "non_ancestor_count"):
        if probe.get(field) != 0:
            failures.append(f"{field} is {probe.get(field)}, not 0")
    if not probe.get("ancestor_commits") or \
            probe.get("commit_objects") != probe.get("ancestor_commits"):
        failures.append(
            f"object store is not exactly the base ancestry: "
            f"{probe.get('commit_objects')} commit objects vs "
            f"{probe.get('ancestor_commits')} base ancestors")
    return failures


def prune_script(base: str, repo: str) -> str:
    """Shell run inside the upstream image: exact base, fresh store.

    The old object store is moved aside and a new repository fetches
    one temporary ref naming the base, so only base-reachable objects
    transfer -- no refs, tags, reflogs, remotes, or future objects can
    survive a repack that kept a cruft pack. Bytecode and test caches
    built from the later upstream HEAD are purged; the rest of the
    image (conda env, dependencies, ignored install metadata the
    editable install needs) is untouched. If the base object is not
    in the upstream image at all it is fetched by exact SHA from the
    task's own GitHub repo at build time, and the source is recorded.
    """
    if not re.fullmatch(r"[0-9a-f]{40}", base):
        raise ValueError("base must be a full commit hash")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise ValueError(f"repo is not owner/name: {repo!r}")
    return f"""#!/bin/sh
set -eu
BASE={base}
cd "${{SWE_TESTBED:-/testbed}}"
test -d .git
if [ -n "$(git status --porcelain=v1 --untracked-files=all)" ]; then
  echo "SWE_PRUNE_REFUSED dirty upstream checkout" >&2; exit 4
fi
if git cat-file -e "$BASE^{{commit}}" 2>/dev/null; then
  SOURCE=upstream-image
else
  git fetch -q --no-tags https://github.com/{repo}.git "$BASE"
  SOURCE=github-exact-sha
fi
git checkout -q --detach "$BASE"
find . -type d \\( -name __pycache__ -o -name .pytest_cache \\
  -o -name .mypy_cache -o -name .hypothesis -o -name htmlcov \\) \\
  -prune -exec rm -rf {{}} + 2>/dev/null || true
find . -type f \\( -name '*.pyc' -o -name '*.pyo' -o -name .coverage \\) \\
  -delete 2>/dev/null || true
git update-ref refs/prune/base "$BASE"
OLD_DIR=$(mktemp -d)
mv .git "$OLD_DIR/old.git"
git init -q
git config core.logAllRefUpdates false
git config gc.auto 0
git fetch -q --no-tags "$OLD_DIR/old.git" refs/prune/base
git update-ref --no-deref HEAD "$BASE"
rm -f .git/FETCH_HEAD
rm -rf .git/logs "$OLD_DIR"
git read-tree HEAD
test "$(git rev-parse HEAD)" = "$BASE"
if [ -n "$(git status --porcelain=v1 --untracked-files=all)" ]; then
  echo "SWE_PRUNE_REFUSED tree not clean at base" >&2
  git status --porcelain=v1 --untracked-files=all >&2; exit 5
fi
echo "SWE_PRUNE_BASE_SOURCE=$SOURCE"
"""


def _quote(value: str) -> str:
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') \
        .replace("$", "\\$").replace("\n", "\\n") + '"'


def config_instructions(config: dict) -> list[str]:
    """Metadata-only instructions restoring the upstream config.

    Applied with ``docker import --change``, never in a Dockerfile:
    rerun3 (run 49037534507) produced 2 layers from a Dockerfile
    ``COPY --from=pruned / /`` plus WORKDIR (which creates a layer), so the
    required single layer was not certified. Import --change supports
    exactly these metadata instructions and adds no layer."""
    lines = []
    for entry in config.get("Env") or []:
        key, _, value = entry.partition("=")
        lines.append(f"ENV {_quote(key)}={_quote(value)}")
    for key, value in sorted((config.get("Labels") or {}).items()):
        lines.append(f"LABEL {_quote(key)}={_quote(value)}")
    for port in sorted(config.get("ExposedPorts") or {}):
        if re.fullmatch(r"[0-9]+/(tcp|udp|sctp)", port):
            lines.append(f"EXPOSE {port}")
    if config.get("Volumes"):
        lines.append("VOLUME " + json.dumps(sorted(config["Volumes"])))
    if config.get("WorkingDir"):
        lines.append(f"WORKDIR {config['WorkingDir']}")
    if config.get("User"):
        lines.append(f"USER {config['User']}")
    if config.get("StopSignal"):
        lines.append(f"STOPSIGNAL {config['StopSignal']}")
    for name in ("Entrypoint", "Cmd"):
        if isinstance(config.get(name), list) and config[name]:
            lines.append(f"{name.upper()} {json.dumps(config[name])}")
    return lines


def solver_dockerfile(upstream: str, config: dict | None = None) -> str:
    """Prune stage only; flattening happens by export/import.

    Flattening is load-bearing: a plain RUN prune on top of the
    upstream image leaves the future history in the lower layers of
    the solver image itself, however clean the container filesystem
    looks. ``docker export`` of this pruned stage carries only what
    survived the prune, and ``docker import`` makes exactly one
    layer with no parent -- unlike the rerun3 Dockerfile route,
    which yielded two layers. Config is restored as import
    metadata (see config_instructions), so it is not used here."""
    if not re.fullmatch(r"[^\s]+@sha256:[0-9a-f]{64}", upstream):
        raise ValueError("upstream image must be digest-pinned")
    return "\n".join([f"FROM {upstream} AS pruned",
                      "COPY prune.sh /tmp/.swe-prune.sh",
                      "RUN /bin/sh /tmp/.swe-prune.sh && "
                      "rm -f /tmp/.swe-prune.sh"]) + "\n"


def import_argv(tar, tag: str, config: dict) -> list[str]:
    """One-layer, parentless solver image with upstream config."""
    argv = ["docker", "import"]
    for instruction in config_instructions(config):
        argv += ["--change", instruction]
    return argv + [str(tar), tag]


SMOKE_MARKER = "# benchmark-oracle-smoke: no functional change"
_EXCLUDED_PARTS = {"test", "tests", "testing", "doc", "docs", "examples",
                   "benchmarks", "asv_bench", "ci", ".github"}


def choose_innocuous_path(paths) -> str:
    """First sorted non-test Python file at the base, or refuse.

    Derived venue-side from the pruned image's own ls-files; no hidden
    material names or influences the choice."""
    for path in sorted(p.strip() for p in paths if p.strip()):
        parts = Path(path).parts
        if not path.endswith(".py") or Path(path).name in (
                "conftest.py", "setup.py") or any(
                part.lower() in _EXCLUDED_PARTS
                or part.lower().startswith(("test_", "test-"))
                for part in parts):
            continue
        return path
    raise ValueError("no non-test Python file at the base for the smoke")


def innocuous_patch_sh() -> str:
    return ('cd "${SWE_TESTBED:-/testbed}" && '
            f"printf '\\n{SMOKE_MARKER}\\n' >> \"$SMOKE_PATH\" && "
            'git diff --binary -- "$SMOKE_PATH"')


def oracle_smoke_innocuous(task, working_dir, task_repo, patch, path,
                           *, runner, timeout=1800) -> dict:
    """Non-empty comment-only patch through the upstream hidden grader.

    Mirrors oracle_smoke_swe's command and binding exactly, except the
    prediction is non-empty (upstream skips an empty patch and binds
    no resolved field). Grading uses the original eval image from the
    task record; grader output is never recorded (it can name hidden
    tests), only exit, report paths, and the bound resolved field.
    resolved=true on a comment would mean a broken oracle: a failure.
    """
    instance = task["instance_id"]
    if SMOKE_MARKER not in patch or not patch.startswith("diff --git "):
        raise ValueError("smoke patch is not the derived comment patch")
    working = Path(working_dir)
    if working.exists() and any(working.iterdir()):
        raise ValueError(f"SWE smoke directory {working} is not fresh")
    working.mkdir(parents=True, exist_ok=True)
    run_id = "smoke-" + uuid.uuid4().hex
    prediction = working / "predictions.jsonl"
    prediction.write_text(json.dumps(
        {"instance_id": instance, "model_name_or_path": "benchmark-agent",
         "model_patch": patch}, sort_keys=True) + "\n", encoding="utf-8")
    command = ["swebench", "eval", "verified", "-p", str(prediction.resolve()),
               "--run-id", run_id, "--task-repo", str(Path(task_repo).resolve()),
               "-i", instance, "-j", "1"]
    result = runner(command, cwd=str(working), timeout=timeout)
    values, reports = set(), []
    for report in sorted(working.rglob("report.json")):
        data = json.loads(report.read_text())
        reports.append(str(report))
        value = data.get(instance, {}).get("resolved")
        if type(value) is bool:
            values.add(value)
    failures = []
    if result.returncode != 0:
        failures.append(f"grader did not exit 0 ({result.returncode})")
    if not reports:
        failures.append("grader produced no report for a non-empty patch")
    if len(values) > 1:
        failures.append("conflicting grader reports for the instance")
    resolved = values.pop() if len(values) == 1 else None
    if resolved is None and not failures:
        failures.append("no bound resolved field in the grader report")
    if resolved is True:
        failures.append("comment-only patch resolved: the hidden oracle "
                        "is broken or the base already passes")
    return {"kind": "swe_oracle_smoke_innocuous", "instance_id": instance,
            "cluster_id": task.get("cluster_id"), "run_id": run_id,
            "command": command, "grader_exit_code": result.returncode,
            "resolved": resolved, "reports": reports,
            "patch": "comment-only", "patch_path": path,
            "patch_sha256": hashlib.sha256(patch.encode()).hexdigest(),
            "model_calls": 0, "ok": not failures, "failures": failures}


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
    parser.add_argument("--wave", choices=sorted(WAVES), default="la")
    args = parser.parse_args()
    root: Path = args.root
    clusters = WAVES[args.wave]
    global TOTAL_STEPS
    TOTAL_STEPS = 7 + 4 * len(clusters)
    result = {"record": f"wave_{args.wave}_swe_venue_gate", "model_calls": 0,
              "wave": args.wave,
              "clusters": [c["cluster_id"] for c in clusters],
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
        rows, tags = reconcile(hf_records, task_records, clusters)
        result["instances"] = rows

        pinned, audits, smokes, configs = {}, {}, {}, {}
        for row in rows:
            instance, tag = row["instance_id"], tags[row["instance_id"]]
            progress(f"pulling upstream image for {instance}")
            heartbeat(f"pull {instance}", lambda t=tag: checked(
                ["docker", "pull", t], timeout=1800))
            inspect = json.loads(checked(
                ["docker", "image", "inspect", tag], timeout=120))[0]
            pinned[instance] = pin_by_digest(tag, inspect.get("RepoDigests") or [])
            configs[instance] = inspect.get("Config") or {}
            row["upstream_image"] = pinned[instance]
            row["upstream_image_id"] = inspect.get("Id")
            row["upstream_image_bytes"] = inspect.get("Size")
            row["upstream_layers"] = len(
                (inspect.get("RootFS") or {}).get("Layers") or [])

        port = free_port()
        solver_tags = {}
        for row in rows:
            instance, base = row["instance_id"], row["base_commit"]
            progress(f"building pruned flattened solver image for {instance}")
            context = root / "contexts" / instance
            context.mkdir(parents=True)
            script = prune_script(base, row["repo"])
            dockerfile = solver_dockerfile(pinned[instance], configs[instance])
            (context / "prune.sh").write_text(script, encoding="utf-8")
            (context / "Dockerfile").write_text(dockerfile, encoding="utf-8")
            row["prune_script_sha256"] = hashlib.sha256(
                script.encode()).hexdigest()
            row["dockerfile_sha256"] = hashlib.sha256(
                dockerfile.encode()).hexdigest()
            repo_name = f"127.0.0.1:{port}/wave-{args.wave}-swe-{instance.lower()}"
            solver_tags[instance] = f"{repo_name}:pruned-{base[:12]}"
            stage = f"wave-{args.wave}-swe-stage-{instance.lower()}:pruned-{base[:12]}"
            built = heartbeat(f"docker build {instance}", lambda r=row: run(
                ["docker", "build", "--no-cache", "--progress=plain",
                 "-t", stage,
                 str(root / "contexts" / r["instance_id"])], timeout=3600))
            output = built.stdout + built.stderr
            if built.returncode:
                raise RuntimeError(f"docker build {instance} exited "
                                   f"{built.returncode}: {output[-1200:]}")
            found = re.findall(r"SWE_PRUNE_BASE_SOURCE=(\S+)", output)
            row["prune_base_source"] = found[-1] if found else None
            if not found:
                raise RuntimeError(f"{instance} build did not record the "
                                   "prune base source")
            # Export/import: exactly one layer, no parent, so no lower
            # layer can carry future history. Tar and stage are removed.
            container = checked(
                ["docker", "create", "--network=none",
                 "--entrypoint=/bin/true", stage], timeout=300).strip()
            tar = root / f"{instance}-pruned.tar"
            try:
                heartbeat(f"docker export {instance}", lambda: checked(
                    ["docker", "export", "-o", tar, container], timeout=3600))
            finally:
                run(["docker", "rm", "-f", container], timeout=300)
            try:
                heartbeat(f"docker import {instance}", lambda: checked(
                    import_argv(tar, solver_tags[instance],
                                configs[instance]), timeout=3600))
            finally:
                tar.unlink(missing_ok=True)
            run(["docker", "image", "rm", stage], timeout=600)
            row["flatten_route"] = "docker export/import --change"
            inspect = json.loads(checked(
                ["docker", "image", "inspect", solver_tags[instance]],
                timeout=120))[0]
            row["solver_tag"] = solver_tags[instance]
            row["solver_image_id"] = inspect.get("Id")
            row["solver_image_bytes"] = inspect.get("Size")
            row["solver_layer_digests"] = (
                (inspect.get("RootFS") or {}).get("Layers") or [])
            row["solver_layers"] = len(row["solver_layer_digests"])
            row["solver_parent"] = inspect.get("Parent") or None
            config = inspect.get("Config") or {}
            as_dict = lambda env: dict(  # noqa: E731
                e.split("=", 1) if "=" in e else (e, "")
                for e in env or [])
            row["config_preserved"] = {
                "env": as_dict(config.get("Env"))
                == as_dict(configs[instance].get("Env")),
                "cmd": config.get("Cmd") == configs[instance].get("Cmd"),
                "entrypoint": config.get("Entrypoint")
                == configs[instance].get("Entrypoint"),
                "workdir": (config.get("WorkingDir") or "").rstrip("/")
                == (configs[instance].get("WorkingDir") or "").rstrip("/"),
                "user": (config.get("User") or "")
                == (configs[instance].get("User") or "")}
            if row["solver_layers"] != 1 or row["solver_parent"] \
                    or not all(row["config_preserved"].values()):
                result["failures"].append(
                    f"{instance} solver image not a config-preserving "
                    f"single layer: layers={row['solver_layers']} "
                    f"parent={row['solver_parent']} "
                    f"config={row['config_preserved']}")

        progress("loopback registry: push solvers, mint digests, remove it")
        registry_image = json.loads(
            (ROOT / "tools/fleet_images/manifest.json").read_text(
                encoding="utf-8"))["local_registry_image"]
        registry = f"swe-registry-{uuid.uuid4().hex[:12]}"
        registry_data = root / "registry-data"
        registry_data.mkdir()
        result["local_registry"] = {
            "port": port, "data": str(registry_data),
            "image": registry_image, "external_publication": False,
            "container_removed": False}
        checked(["docker", "run", "-d", "--name", registry,
                 "-p", f"127.0.0.1:{port}:5000",
                 "-v", f"{registry_data}:/var/lib/registry",
                 registry_image], timeout=600)
        try:
            for _ in range(60):
                try:
                    urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/v2/", timeout=5)
                    break
                except OSError:
                    time.sleep(2)
            else:
                raise RuntimeError("loopback registry never answered")
            solvers = {}
            for row in rows:
                instance = row["instance_id"]
                heartbeat(f"loopback push {instance}", lambda r=row: checked(
                    ["docker", "push", solver_tags[r["instance_id"]]],
                    timeout=3600))
                inspect = json.loads(checked(
                    ["docker", "image", "inspect", solver_tags[instance]],
                    timeout=120))[0]
                solvers[instance] = pin_by_digest(
                    solver_tags[instance], inspect.get("RepoDigests") or [])
                row["image"] = solvers[instance]
        finally:
            removed = run(["docker", "rm", "-f", registry], timeout=120)
            result["local_registry"]["container_removed"] = \
                removed.returncode == 0

        hydrated = rehydrate_swe_tasks(
            hf_records, revision=SWE_VERIFIED_REVISION,
            expectations=clusters, images=solvers)
        # Solver-visible text lives only here, on the venue.
        (root / "hydrated-tasks.json").write_text(
            json.dumps(hydrated, indent=2) + "\n", encoding="utf-8")
        result["hidden_fields_stripped"] = hydrated["hidden_fields_stripped"]
        result["tasks"] = [public_task(t) for t in hydrated["tasks"]]
        by_instance = {t["instance_id"]: t for t in hydrated["tasks"]}

        def in_image(image, script, env=None):
            argv = ["docker", "run", "--rm", "--network=none",
                    "--cap-drop=ALL", "--security-opt=no-new-privileges",
                    "--pids-limit=256", "--memory=8g", "--cpus=4"]
            for key, value in (env or {}).items():
                argv += ["-e", f"{key}={value}"]
            return checked([*argv, "--entrypoint=/bin/sh", image,
                            "-c", script], timeout=900)

        for row in rows:
            instance = row["instance_id"]
            progress(f"in-image audit for {instance} (network-none)")
            probe = parse_probe(
                in_image(solvers[instance], probe_sh(row["base_commit"])),
                solvers[instance])
            audit = validate_swe_image_audit(by_instance[instance], probe)
            extra = pruned_probe_failures(probe)
            audits[instance] = {**probe, "audit": audit,
                                "pruned_failures": extra,
                                "ok": bool(audit["ok"] and not extra)}
            if not audits[instance]["ok"]:
                result["failures"].append(
                    f"{instance} image audit: {audit['failures'] + extra}")
        result["image_audits"] = audits

        env_path = f"{venv}/bin:{os.environ.get('PATH', '')}"
        runner = lambda argv, cwd=None, env=None, timeout=1800: run(  # noqa: E731
            argv, cwd=cwd, env={**(env or os.environ), "PATH": env_path},
            timeout=timeout)
        for row in rows:
            instance = row["instance_id"]
            progress(f"comment-patch oracle smoke for {instance} "
                     "(upstream grader, original eval image)")
            try:
                path = choose_innocuous_path(in_image(
                    solvers[instance],
                    "cd /testbed && git ls-files").splitlines())
                patch = in_image(solvers[instance], innocuous_patch_sh(),
                                 {"SMOKE_PATH": path})
                smoke = heartbeat(f"oracle smoke {instance}", lambda r=row,
                                  p=patch, f=path: oracle_smoke_innocuous(
                                      by_instance[r["instance_id"]],
                                      root / "smokes" / r["instance_id"],
                                      task_repo, p, f, runner=runner,
                                      timeout=1800))
            except Exception as exc:  # record every instance, then fail
                smoke = {"instance_id": instance, "ok": False,
                         "failures": [f"{type(exc).__name__}: {exc}"]}
            smokes[instance] = smoke
            if not smoke.get("ok"):
                result["failures"].append(
                    f"{instance} oracle smoke: {smoke.get('failures')}")
        result["oracle_smokes"] = smokes
        result["cleanup"] = {
            "registry_container": "removed",
            "registry_data": "retained under the gate root",
            "audit_and_patch_containers": "ephemeral --rm, network-none",
            "upstream_and_solver_images": "retained, digest-pinned above",
            "roots": "retained as gate evidence", "volumes": "none named"}
        result["free_bytes_after"] = shutil.disk_usage(root).free
    except Exception as exc:
        result["failures"].append(f"{type(exc).__name__}: {exc}")
        progress("writing the gate record (failed)")
        return finish(2)
    progress("writing the gate record")
    return finish(0 if not result["failures"] else 2)


if __name__ == "__main__":
    raise SystemExit(main())
