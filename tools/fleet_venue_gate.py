#!/usr/bin/env python3
"""Wave L-A/L-B fleet images + venue proof (Owner Decisions 30/31/38).

Venue-side, CPU/Docker only, zero model calls. Builds one image per
fleet cluster of the selected wave from
tools/fleet_images/manifest.json (L-A) or manifest-lb.json (L-B):
pin files extracted with ``git show``
at the exact base commit and hash-checked, dependencies baked in a
builder stage, final image = toolchain + venv only (no target tree,
git objects, secrets, hidden tests, or harness).

Locally built images have no registry RepoDigest, and the sandbox
requires ``name@sha256:<64>``. Nothing is published externally: a
loopback-only registry on the venue mints the digest, its container is
removed after the pushes, and every proof then runs the recorded
digest reference from the venue Docker image store (registry data is
retained under the gate root). Whether a bare local image-ID reference
would have resolved is tested empirically and recorded, never assumed.

Per cluster the proof is: pruned copy passing ``audit_git_copy`` (no
remotes/refs/reflogs/future objects), ``FleetContainerSandbox`` by
digest, sibling/source/harness host paths absent inside, mounts empty,
network none, cap-drop ALL, no-new-privileges (from docker inspect),
empty-patch oracle smoke (the repo's pinned acceptance command, base
exit recorded exactly; a red base is a named blocker), patch
extraction, and teardown with no container left. Build-time network
only; proofs are network-none.
"""
from __future__ import annotations

import argparse
import hashlib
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

from benchmark_runner.isolation import (  # noqa: E402
    FLEET_CONTAINER_TREE, FleetContainerSandbox)
from benchmark_runner.production_isolation import (  # noqa: E402
    audit_git_copy, grading_environment, prune_git_copy)

MANIFEST = ROOT / "tools" / "fleet_images" / "manifest.json"
MANIFESTS = {"la": MANIFEST,
             "lb": ROOT / "tools" / "fleet_images" / "manifest-lb.json"}
# Assignment order per wave; a manifest naming any other set or order
# refuses. L-B fleet positions 13-15, 17-22, 24 (gate-LB 2026-12-13);
# L-19/L-20 are SWE and gate through tools/swe_venue_gate.py.
EXPECTED_CLUSTERS = {
    "la": ["L-09", "L-16", "L-03", "L-05", "L-12", "L-06"],
    "lb": ["L-13", "L-02", "L-07", "L-08", "L-10", "L-14", "L-04",
           "L-18", "L-15", "L-01"],
}
# The one cluster whose base carries no pinned environment. Its
# environment and operator-generated hash-pinned lock (owner
# Decision 38) live in the L-B manifest, in tools/ outside the frozen
# paths; no other cluster may carry either field.
OPERATOR_LOCK_CLUSTER = ("L-10", "AXIOVEX/glossa-lab")
# Owner Decision 40 (2026-12-13): the sole measured L-10 base-red
# test (1 failed, 1028 passed, 12 skipped without -x, run
# 49171604073) is deselected exactly, identical for every arm. No
# other cluster may deselect anything, and L-10 may deselect nothing
# else.
L10_BASE_RED_DESELECT = "tests/test_aee_core.py::test_score_dict_shape"
MIN_FREE_BYTES = 30 * 1024 ** 3
_step = 0
_total = 0


def stamp():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def progress(message):
    global _step
    _step += 1
    print(f"[{stamp()}] fleet-venue-gate step {_step}/{_total}: {message}",
          flush=True)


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
            print(f"[{stamp()}] fleet-venue-gate step {_step}/{_total} "
                  f"still running ({waited}s): {label}", flush=True)
    if "error" in box:
        raise box["error"]
    return box.get("value")


def run(argv, cwd=None, timeout=3600):
    return subprocess.run([str(a) for a in argv], cwd=cwd,
                          capture_output=True, text=True, timeout=timeout)


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def cluster_spec(c):
    """Pinned grading spec: production_isolation for every fleet repo,
    except the manifest-carried Decision 38 environment for L-10,
    whose base has no lock for production_isolation to pin."""
    if c.get("environment"):
        if (c["cluster"], c["repo"]) != OPERATOR_LOCK_CLUSTER:
            raise ValueError(f"{c['cluster']}: manifest environment only "
                             "for L-10 (Decision 38)")
        return c["environment"]
    return grading_environment(c["repo"])  # refuses unknown repos


def load_manifest(path=MANIFEST, wave="la"):
    manifest = json.loads(Path(path).read_text())
    clusters = manifest["clusters"]
    if [c["cluster"] for c in clusters] != EXPECTED_CLUSTERS[wave]:
        raise ValueError(f"manifest must name the {wave} fleet clusters "
                         f"{EXPECTED_CLUSTERS[wave]} in assignment order")
    for c in clusters:
        spec = cluster_spec(c)
        if sorted(c["pin_files"]) != sorted(spec["pin_files"]):
            raise ValueError(f"{c['cluster']}: pin files drift from "
                             "the pinned spec")
        if not re.fullmatch(r"[0-9a-f]{40}", c["base_commit"]):
            raise ValueError(f"{c['cluster']}: base is not a full commit")
        if not all(re.fullmatch(r"[0-9a-f]{64}", h)
                   for h in c["pin_files"].values()):
            raise ValueError(f"{c['cluster']}: pin hash is not sha256")
        if c["kind"] != ("uv" if spec.get("uv_sync_locked") else "pip"):
            raise ValueError(f"{c['cluster']}: kind drift")
        if not str(spec.get("acceptance_command", "")).strip():
            raise ValueError(f"{c['cluster']}: no acceptance command")
        extra = c.get("extra_requirements")
        if extra:
            if c["kind"] != "pip" or c["cluster"] not in ("L-16", "L-06"):
                raise ValueError(f"{c['cluster']}: extra pins only for "
                                 "evaluator clusters (Decision 33)")
            path_ = Path(path).parent / extra["file"]
            if sha256_bytes(path_.read_bytes()) != extra["sha256"]:
                raise ValueError(f"{c['cluster']}: extra pins hash drift")
        lock = c.get("operator_lock")
        if (c["cluster"], c["repo"]) == OPERATOR_LOCK_CLUSTER:
            if not lock or c["kind"] != "pip" or extra:
                raise ValueError("L-10 requires its Decision 38 operator "
                                 "lock, pip kind, and no extra pins")
            data = (Path(path).parent / lock["file"]).read_bytes()
            if sha256_bytes(data) != lock["sha256"]:
                raise ValueError("L-10: operator lock hash drift")
            if b"--hash=sha256:" not in data:
                raise ValueError("L-10: operator lock carries no hashes; "
                                 "--require-hashes could not pin it")
        elif lock:
            raise ValueError(f"{c['cluster']}: operator lock only for "
                             "L-10 (Decision 38)")
        stub = c.get("image_stub")
        if (c["cluster"], c["repo"]) == OPERATOR_LOCK_CLUSTER:
            if not stub or stub.get("module") != "dynamic_credentials":
                raise ValueError("L-10 requires its Decision 39 "
                                 "dynamic_credentials stub")
            data = (Path(path).parent / stub["file"]).read_bytes()
            if sha256_bytes(data) != stub["sha256"]:
                raise ValueError("L-10: image stub hash drift")
        elif stub:
            raise ValueError(f"{c['cluster']}: image stub only for "
                             "L-10 (Decision 39)")
        deselects = re.findall(r"--deselect[= ](\S+)",
                               spec["acceptance_command"])
        declared = c.get("base_red_deselect")
        if (c["cluster"], c["repo"]) == OPERATOR_LOCK_CLUSTER:
            if not declared or \
                    declared.get("nodeid") != L10_BASE_RED_DESELECT:
                raise ValueError("L-10 requires its Decision 40 exact "
                                 "base-red deselect declaration")
            if deselects != [L10_BASE_RED_DESELECT]:
                raise ValueError("L-10 acceptance must deselect exactly "
                                 f"{L10_BASE_RED_DESELECT} and nothing "
                                 "else (Decision 40)")
        elif declared or deselects:
            raise ValueError(f"{c['cluster']}: base-red deselect only "
                             "for L-10 (Decision 40)")
    for key in ("base_image", "uv_image", "local_registry_image"):
        if not re.fullmatch(r"[^\s:]+:[^\s@]+@sha256:[0-9a-f]{64}",
                            manifest[key]) or ":latest@" in manifest[key]:
            raise ValueError(f"{key} must be a versioned digest pin")
    return manifest


def image_repo(port, cluster, wave="la"):
    return f"127.0.0.1:{port}/wave-{wave}-fleet-{cluster.lower()}"


def pin_by_digest(repo, repo_digests):
    matches = [d for d in repo_digests
               if re.fullmatch(re.escape(repo) + r"@sha256:[0-9a-f]{64}", d)]
    if len(matches) != 1:
        raise ValueError(f"expected exactly one digest for {repo}, "
                         f"got {repo_digests!r}")
    return matches[0]


def free_port(candidates=(5000, 5511, 5512, 5513)):
    for port in candidates:
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise RuntimeError(f"no free loopback registry port in {candidates}")


def inspect_image(ref):
    result = run(["docker", "image", "inspect", ref], timeout=120)
    if result.returncode:
        raise RuntimeError(f"docker image inspect {ref}: "
                           f"{result.stderr[-400:]}")
    return json.loads(result.stdout)[0]


def main():
    global _total
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True)
    parser.add_argument("--wave", choices=sorted(MANIFESTS), default="la")
    args = parser.parse_args()
    gate = Path(args.root)
    manifest_path = MANIFESTS[args.wave]
    manifest = load_manifest(manifest_path, args.wave)
    clusters = manifest["clusters"]
    repos = sorted({c["repo"] for c in clusters})
    # preflight, clones, 6 builds, registry+pushes, 6 proofs, record
    _total = 1 + len(repos) + len(clusters) + 1 + len(clusters) + 1
    failures, rows = [], {}

    progress("preflight: docker, fresh root, disk")
    if gate.exists():
        print(f"FLEET_VENUE_GATE_REFUSED existing root {gate}")
        return 2
    docker = run(["docker", "version", "--format", "{{.Server.Version}}"],
                 timeout=60)
    free = shutil.disk_usage(gate.parent).free
    if docker.returncode or free < MIN_FREE_BYTES:
        print(f"FLEET_VENUE_GATE_REFUSED docker={docker.stdout.strip()!r} "
              f"free={free}")
        return 2
    gate.mkdir(parents=True)
    preflight = {"docker_server": docker.stdout.strip(), "free_bytes": free,
                 "harness_root": str(ROOT),
                 "manifest_sha256": sha256_bytes(manifest_path.read_bytes()),
                 "wave": args.wave}

    sources = {}
    for repo in repos:
        progress(f"cloning source {repo} (build-time network only)")
        dest = gate / "sources" / repo.rsplit("/", 1)[1]
        dest.parent.mkdir(exist_ok=True)
        result = heartbeat(f"clone {repo}", lambda: run(
            ["git", "clone", "--quiet",
             f"https://github.com/{repo}.git", str(dest)], timeout=1800))
        if result.returncode:
            failures.append(f"clone {repo} exited {result.returncode}: "
                            f"{result.stderr[-300:]}")
        else:
            sources[repo] = dest

    port = free_port()
    local_id_probe = None
    for c in clusters:
        name, spec = c["cluster"], cluster_spec(c)
        row = rows[name] = {"cluster": name, "repo": c["repo"],
                            "base_commit": c["base_commit"],
                            "acceptance_command": spec["acceptance_command"],
                            "pin_files": c["pin_files"], "failures": []}
        progress(f"building {name} image ({c['kind']}, deps only)")
        if c["repo"] not in sources:
            row["failures"].append("source clone missing")
            continue
        context = gate / "contexts" / name
        (context / "pins").mkdir(parents=True)
        (context / "stubs").mkdir()
        if c.get("image_stub"):
            (context / "stubs"
             / f"{c['image_stub']['module']}.py").write_bytes(
                (manifest_path.parent
                 / c["image_stub"]["file"]).read_bytes())
            row["image_stub"] = c["image_stub"]
        if c.get("base_red_deselect"):
            row["base_red_deselect"] = c["base_red_deselect"]
        ok = True
        for pin, expected in c["pin_files"].items():
            shown = subprocess.run(
                ["git", "-C", str(sources[c["repo"]]), "show",
                 f"{c['base_commit']}:{pin}"], capture_output=True,
                timeout=300)
            if shown.returncode or sha256_bytes(shown.stdout) != expected:
                row["failures"].append(
                    f"pin {pin} hash mismatch or missing at base")
                ok = False
                continue
            if c.get("operator_lock"):
                continue  # base pin hash-checked above; lock installs
            out = "requirements.txt" if c["kind"] == "pip" else Path(pin).name
            (context / "pins" / out).write_bytes(shown.stdout)
        if not ok:
            continue
        if c.get("operator_lock"):
            (context / "pins" / "requirements.txt").write_bytes(
                (manifest_path.parent
                 / c["operator_lock"]["file"]).read_bytes())
            row["operator_lock"] = c["operator_lock"]
        if c.get("extra_requirements"):
            extra = (manifest_path.parent
                     / c["extra_requirements"]["file"]).read_bytes()
            req = context / "pins" / "requirements.txt"
            req.write_bytes(req.read_bytes().rstrip(b"\n") + b"\n" + extra)
            row["extra_requirements"] = c["extra_requirements"]
        dockerfile = ROOT / "tools" / "fleet_images" / f"Dockerfile.{c['kind']}"
        row["dockerfile_sha256"] = sha256_bytes(dockerfile.read_bytes())
        tag = f"{image_repo(port, name, args.wave)}:base-{c['base_commit'][:12]}"
        result = heartbeat(f"docker build {name}", lambda: run(
            ["docker", "build", "--pull", "-f", str(dockerfile),
             "--build-arg", f"CLUSTER={name}",
             "--build-arg", f"REPO={c['repo']}",
             "--build-arg", f"BASE_COMMIT={c['base_commit']}",
             "--build-arg", f"PYTHONPATH_VALUE={spec.get('pythonpath', '')}",
             "-t", tag, str(context)], timeout=3600))
        row["build_exit"] = result.returncode
        if result.returncode:
            row["failures"].append(
                f"docker build exited {result.returncode}: "
                f"{(result.stderr or result.stdout)[-800:]}")
            continue
        info = inspect_image(tag)
        row.update(tag=tag, image_id=info["Id"], image_bytes=info.get("Size"))
        if local_id_probe is None:
            probe = run(["docker", "image", "inspect",
                         f"{image_repo(port, name, args.wave)}@{info['Id']}"], timeout=60)
            local_id_probe = {
                "reference_shape": "name@sha256:<local image config id>",
                "exit": probe.returncode,
                "resolves": probe.returncode == 0,
                "stderr_tail": probe.stderr[-300:]}

    progress("loopback registry: push, mint digests, remove container")
    registry = f"fleet-registry-{uuid.uuid4().hex[:12]}"
    data = gate / "registry-data"
    data.mkdir()
    started = run(["docker", "run", "-d", "--name", registry,
                   "-p", f"127.0.0.1:{port}:5000",
                   "-v", f"{data}:/var/lib/registry",
                   manifest["local_registry_image"]], timeout=600)
    if started.returncode:
        failures.append(f"local registry start exited {started.returncode}: "
                        f"{started.stderr[-400:]}")
    else:
        try:
            for _ in range(60):
                try:
                    urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/v2/", timeout=5)
                    break
                except OSError:
                    time.sleep(2)
            for c in clusters:
                row = rows[c["cluster"]]
                if "tag" not in row:
                    continue
                pushed = heartbeat(f"push {c['cluster']}", lambda r=row: run(
                    ["docker", "push", r["tag"]], timeout=1800))
                row["push_exit"] = pushed.returncode
                if pushed.returncode:
                    row["failures"].append(
                        f"loopback push exited {pushed.returncode}: "
                        f"{pushed.stderr[-400:]}")
                    continue
                try:
                    row["sandbox_image"] = pin_by_digest(
                        image_repo(port, c["cluster"], args.wave),
                        inspect_image(row["tag"]).get("RepoDigests") or [])
                except ValueError as exc:
                    row["failures"].append(str(exc))
        finally:
            run(["docker", "rm", "-f", registry], timeout=120)

    for c in clusters:
        name, row = c["cluster"], rows[c["cluster"]]
        progress(f"proving {name}: pruned copy, sandbox, oracle, teardown")
        if "sandbox_image" not in row:
            row["failures"].append("no digest-pinned image to prove")
            continue
        copy = gate / "copies" / name
        copy.parent.mkdir(exist_ok=True)
        cloned = run(["git", "clone", "--quiet", "--no-hardlinks",
                      str(sources[c["repo"]]), str(copy)], timeout=1800)
        if cloned.returncode:
            row["failures"].append(f"copy clone exited {cloned.returncode}")
            continue
        try:
            prune_git_copy(copy, c["base_commit"])
        except Exception as exc:  # noqa: BLE001 - recorded, not hidden
            row["failures"].append(f"prune refused: {exc}")
            continue
        audit = audit_git_copy(copy, c["base_commit"], write_probe=True)
        row["copy_audit"] = {k: audit[k] for k in
                             ("ok", "failures", "head", "remotes", "refs",
                              "reflogs", "commit_objects", "ancestor_commits",
                              "non_ancestor_commits", "record_sha256")
                             if k in audit}
        if not audit["ok"]:
            row["failures"].append(f"copy audit failed: {audit['failures']}")
            continue
        sandbox = FleetContainerSandbox(copy, c["base_commit"],
                                        row["sandbox_image"])
        container = sandbox.name
        try:
            with sandbox:
                row["isolation_evidence"] = sandbox.isolation_evidence
                host_paths = [str(gate), str(ROOT), str(sources[c["repo"]]),
                              "/var/lib/runner"]
                probe = sandbox.execute(
                    "; ".join(
                        [f"test ! -e {p} && echo absent:{p}"
                         for p in host_paths]
                        + ["echo tools:$(command -v bash),$(command -v git),"
                           "$(command -v jq),$(command -v pwsh || echo pwsh-absent)",
                           "python --version",
                           "echo python:$(command -v python)",
                           "echo PATH=$PATH",
                           "python -m pytest --version",
                           "echo tree:$(pwd -P)",
                           "git remote; git for-each-ref; ls /"]), timeout=120)
                row["in_container_probe"] = probe
                if probe["stdout"].count("absent:") != len(host_paths):
                    row["failures"].append("host path visible in container")
                if "python:/opt/fleet-venv/bin/python" not in probe["stdout"]:
                    row["failures"].append(
                        "bash -lc python is not the venv python")
                if f"tree:{FLEET_CONTAINER_TREE}" not in probe["stdout"]:
                    row["failures"].append(
                        "resolved workdir is not the deeper container tree")
                command = row["acceptance_command"]
                suite = heartbeat(
                    f"oracle smoke {name}",
                    lambda: sandbox.execute(command, timeout=3600))
                full = (suite["stdout"] + suite["stderr"]).encode()
                row["oracle_smoke"] = {
                    "patch": "empty", "command": command,
                    "suite_exit_code": suite["exit_code"],
                    "resolved": suite["exit_code"] == 0 if
                    suite["exit_code"] in (0, 1) else None,
                    "output_sha256": sha256_bytes(full),
                    "output_tail": full.decode("utf-8", "replace")[-1500:]}
                if suite["exit_code"] != 0:
                    row["failures"].append(
                        f"BLOCKER red/incomplete base oracle: acceptance "
                        f"exited {suite['exit_code']} (see output_tail)")
                patch = sandbox.execute(
                    "f=$(git ls-files README.md); "
                    "[ -n \"$f\" ] || f=$(git ls-files '*.md' | head -1); "
                    "printf '\\nFLEET-PROOF-MARKER\\n' >> \"$f\" && "
                    "git diff --binary", timeout=120)
                row["patch_extraction"] = {
                    "exit": patch["exit_code"],
                    "marker_present": "FLEET-PROOF-MARKER" in patch["stdout"],
                    "patch_sha256": sha256_bytes(patch["stdout"].encode())}
                if not row["patch_extraction"]["marker_present"]:
                    row["failures"].append("patch extraction lost the marker")
        except Exception as exc:  # noqa: BLE001
            row["failures"].append(f"sandbox proof failed: {exc}")
        left = run(["docker", "ps", "-aq", "--filter",
                    f"name=^{container}$"], timeout=60)
        row["teardown_container_left"] = bool(left.stdout.strip())
        if row["teardown_container_left"]:
            row["failures"].append("container left after teardown")

    progress("sealing record")
    for row in rows.values():
        failures += [f"{row['cluster']}: {f}" for f in row["failures"]]
    record = {"kind": f"wave-{args.wave}-fleet-venue-gate",
              "wave": args.wave, "model_calls": 0,
              "preflight": preflight, "base_image": manifest["base_image"],
              "local_registry": {"port": port, "data": str(data),
                                 "image": manifest["local_registry_image"],
                                 "external_publication": False},
              "local_image_id_probe": local_id_probe,
              "clusters": [rows[c["cluster"]] for c in clusters],
              "failures": failures, "ok": not failures}
    record["record_sha256"] = sha256_bytes(json.dumps(
        record, sort_keys=True).encode())
    (gate / "fleet-venue-gate.json").write_text(
        json.dumps(record, indent=2, sort_keys=True))
    print("FLEET_VENUE_GATE_RESULT " + json.dumps(record, sort_keys=True))
    print(f"FLEET_VENUE_RECORD_SHA256:{record['record_sha256']}")
    return 0 if record["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
