"""Fail-closed production staging: per-arm fleet copies and the ledger.

Gate roots hold one audited copy per cluster; production needs one
pruned copy per cluster *and arm* (``<copy_root>/<cluster>-<A|B|C|D>``,
the shape ``fleet.copy_path`` reads) plus the one persistent
Decision 26 ledger both waves draw against.  This module stages
exactly that, and nothing else: no clone from a network (sources are
the gate roots' already-cloned repositories, named explicitly), no
model, no token, no deletion.

Roots are registered, not chosen at run time.  The venue parent the
gate records establish is ``/var/lib/runner``; production lives under
one program root there, and ``tools/production_staging.py`` exposes no
root argument at all.  The library takes ``allowed_parent`` so local
tests can prove the same code under a temporary directory; that
parameter is not a production route.

Fail closed throughout: a root that exists (even empty), escapes the
allowed parent, or sits under a symlink refuses; cluster, repo, base
and pin facts come from the wave's fleet manifest, never the caller;
the caller supplies only the digest-pinned image per cluster and the
source per repo, each exact-set checked; every copy is pruned to its
base and audited before the sealed staging record is written.  A
failure mid-staging leaves the partial root standing and unusable
(the root now exists, so it can never be restaged over) rather than
deleting evidence.
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any, Callable, Mapping

from .arms import ARM_LETTERS
from .production_isolation import audit_git_copy, prune_git_copy
from .production_ledger import ProductionLedger, decision_26_allocation
from .store import canonical, read_json, sha, utc, write_json

VENUE_PARENT = Path("/var/lib/runner")
PROGRAM_ROOT = VENUE_PARENT / "spec-kit-aee-benchmark-production"
REGISTERED_ROOTS = {
    wave: {"copy_root": str(PROGRAM_ROOT / f"wave-{slug}-copies"),
           "ledger_root": str(PROGRAM_ROOT / "ledger"),
           # Preservation is three separate roots per wave, never one
           # store with labels: arm-labeled raw evidence, blinded
           # scoring bundles, and the arm key that joins them.  Path
           # separation is what code can establish; a different
           # custodian/account for the arm key is an owner ruling,
           # not something a directory name proves.
           "raw_root": str(PROGRAM_ROOT / f"wave-{slug}-raw"),
           "blinded_root": str(PROGRAM_ROOT / f"wave-{slug}-blinded"),
           "arm_key_root": str(PROGRAM_ROOT / f"wave-{slug}-arm-key")}
    for wave, slug in (("L-A", "la"), ("L-B", "lb"))
}
MANIFESTS = {"L-A": "manifest.json", "L-B": "manifest-lb.json"}
RECORD_NAME = "staging-record.json"
_REPO_ROOT = Path(__file__).resolve().parents[2]
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_IMAGE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./:-]*@sha256:[0-9a-f]{64}$")
_CLUSTER = re.compile(r"^L-[0-9]+$")


class StagingError(ValueError):
    """Production staging refused; nothing was defaulted or repaired."""


def registered_roots(wave: str) -> dict[str, str]:
    if wave not in REGISTERED_ROOTS:
        raise StagingError(f"no registered production roots for {wave!r}")
    return dict(REGISTERED_ROOTS[wave])


def _seal(record: dict[str, Any]) -> dict[str, Any]:
    record["record_sha256"] = sha(canonical(
        {k: v for k, v in record.items() if k != "record_sha256"}))
    return record


def verify_sealed(record: Mapping[str, Any], where: str) -> dict[str, Any]:
    record = dict(record)
    digest = record.get("record_sha256")
    if not _SHA256.match(str(digest)) or sha(canonical(
            {k: v for k, v in record.items()
             if k != "record_sha256"})) != digest:
        raise StagingError(f"{where}: record seal does not recompute")
    return record


def _contained(path: Path, allowed: Path, what: str) -> Path:
    """Absolute, strictly under ``allowed``, no ``..``, no symlink in
    any existing component from the allowed parent down.  Resolving
    first would hide exactly the escape this refuses."""
    allowed = Path(allowed)
    if not allowed.is_absolute() or not path.is_absolute():
        raise StagingError(f"{what} and its allowed parent must be absolute")
    if ".." in path.parts or ".." in allowed.parts:
        raise StagingError(f"{what} must not contain '..'")
    try:
        relative = path.relative_to(allowed)
    except ValueError:
        raise StagingError(
            f"{what} {path} escapes the allowed parent {allowed}") from None
    if not relative.parts:
        raise StagingError(f"{what} must be under {allowed}, not it")
    current = allowed
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise StagingError(f"{what} crosses a symlink at {current}")
    return path


def _fresh_root(root: str | Path, allowed: Path, what: str) -> Path:
    root = _contained(Path(root), allowed, what)
    if root.exists() or root.is_symlink():
        raise StagingError(
            f"refusing existing {what} {root}: staging is create-only, "
            "an empty or partial root is never adopted")
    for parent in reversed(root.parents):
        if parent.exists() and not parent.is_dir():
            raise StagingError(f"{what} parent {parent} is not a directory")
    root.mkdir(parents=True)
    return root


def _image(image: Any, cluster: str) -> str:
    if not isinstance(image, str) or not _IMAGE.fullmatch(image) \
            or ":latest@" in image:
        raise StagingError(
            f"{cluster}: sandbox image must be digest-pinned as "
            "name@sha256:<64 hex>, never :latest")
    # Gate images name their cluster (wave-lb-fleet-l-10); a name that
    # names a different cluster is the wrong image, not a spelling.
    named = re.search(r"-fleet-(l-[0-9]+)(?:[:@]|$)",
                      image.split("@sha256:")[0] + "@")
    if named and named.group(1).upper() != cluster:
        raise StagingError(
            f"{cluster}: image names cluster {named.group(1).upper()}")
    return image


def _clusters(wave: str, manifest_path: str | Path | None):
    if wave not in MANIFESTS:
        raise StagingError(f"fleet staging is Study L only, not {wave!r}")
    path = Path(manifest_path) if manifest_path else (
        _REPO_ROOT / "tools" / "fleet_images" / MANIFESTS[wave])
    if not path.is_file():
        raise StagingError(f"fleet manifest missing at {path}")
    raw = path.read_bytes()
    clusters = json.loads(raw).get("clusters")
    if not isinstance(clusters, list) or not clusters:
        raise StagingError(f"{path} names no fleet clusters")
    seen = set()
    for c in clusters:
        cluster = str(c.get("cluster", ""))
        if not _CLUSTER.fullmatch(cluster) or cluster in seen:
            raise StagingError(f"manifest cluster {cluster!r} invalid/duplicate")
        seen.add(cluster)
        if not _COMMIT.match(str(c.get("base_commit", ""))) \
                or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+",
                                    str(c.get("repo", ""))):
            raise StagingError(f"{cluster}: manifest repo/base malformed")
        pins = c.get("pin_files")
        if not isinstance(pins, dict) or not all(
                _SHA256.match(str(h)) and ".." not in Path(p).parts
                and not Path(p).is_absolute() for p, h in pins.items()):
            raise StagingError(f"{cluster}: manifest pin files malformed")
    return clusters, path, sha(raw)


def _pin_hashes(copy: Path, pins: Mapping[str, str], cluster: str) -> None:
    for name, expected in sorted(pins.items()):
        target = copy / name
        if target.is_symlink() or not target.is_file() \
                or sha(target.read_bytes()) != expected:
            raise StagingError(f"{cluster}: pin file {name} hash drift in {copy}")


def stage_fleet_copies(wave: str, images: Mapping[str, str],
                       sources: Mapping[str, str], *,
                       copy_root: str | Path | None = None,
                       allowed_parent: str | Path = VENUE_PARENT,
                       manifest_path: str | Path | None = None,
                       progress: Callable[[int, int, str], None] | None = None,
                       ) -> dict[str, Any]:
    """Stage four pruned, audited arm copies per manifest cluster.

    ``images`` maps every cluster to its gated digest-pinned image and
    ``sources`` every manifest repo to an already-cloned local
    repository under the allowed parent; extra or missing keys refuse
    before anything is created.  Returns (and writes, create-only,
    into the root) the sealed staging record the freeze and the
    grading-in-image driver bind.
    """
    allowed = Path(allowed_parent)
    clusters, manifest, manifest_sha = _clusters(wave, manifest_path)
    if set(images) != {c["cluster"] for c in clusters}:
        raise StagingError("images must name exactly the manifest clusters")
    if set(sources) != {c["repo"] for c in clusters}:
        raise StagingError("sources must name exactly the manifest repos")
    images = {c["cluster"]: _image(images[c["cluster"]], c["cluster"])
              for c in clusters}
    resolved_sources = {}
    for repo, name in sources.items():
        source = _contained(Path(name), allowed, f"source for {repo}")
        if not (source / ".git").is_dir():
            raise StagingError(f"source for {repo} is not a standalone "
                               f"git directory: {source}")
        resolved_sources[repo] = source
    root = _fresh_root(copy_root or registered_roots(wave)["copy_root"],
                       allowed, "copy root")
    letters = sorted(ARM_LETTERS.values())
    total, done, rows = len(clusters) * len(letters), 0, []
    for c in clusters:
        row = {"cluster_id": c["cluster"], "repo": c["repo"],
               "base_commit": c["base_commit"],
               "sandbox_image": images[c["cluster"]],
               "pin_files": dict(c["pin_files"]), "copies": {}}
        for letter in letters:
            copy = root / f"{c['cluster']}-{letter}"
            cloned = subprocess.run(
                ["git", "clone", "--quiet", "--no-hardlinks",
                 str(resolved_sources[c["repo"]]), str(copy)],
                capture_output=True, text=True, timeout=1800)
            if cloned.returncode:
                raise StagingError(
                    f"{copy.name}: clone exited {cloned.returncode}: "
                    f"{cloned.stderr[-300:]}")
            # Prune raises unless the copy audits clean at the exact
            # base (no refs/reflogs/remotes/future objects); the write
            # probe then proves the attempt can write its own copy.
            prune_git_copy(copy, c["base_commit"])
            audit = audit_git_copy(copy, c["base_commit"], write_probe=True)
            if not audit["ok"]:
                raise StagingError(f"{copy.name}: copy audit failed: "
                                   f"{audit['failures']}")
            _pin_hashes(copy, c["pin_files"], c["cluster"])
            row["copies"][letter] = {
                "path": str(copy), "head": audit["head"],
                "commit_objects": audit["commit_objects"],
                "audit_record_sha256": audit["record_sha256"]}
            done += 1
            if progress:
                progress(done, total, copy.name)
        rows.append(row)
    record = _seal({
        "schema_version": 1, "kind": "production_fleet_staging",
        "wave_id": wave, "copy_root": str(root),
        "manifest": str(manifest), "manifest_sha256": manifest_sha,
        "sources": {r: str(p) for r, p in sorted(resolved_sources.items())},
        "arm_letters": letters, "clusters": rows,
        "copies": total, "model_calls": 0, "staged_at": utc()})
    write_json(root / RECORD_NAME, record, exclusive=True)
    return record


def load_staging_record(copy_root: str | Path) -> dict[str, Any]:
    root = Path(copy_root)
    if root.is_symlink() or not (root / RECORD_NAME).is_file() \
            or (root / RECORD_NAME).is_symlink():
        raise StagingError(
            f"no staging record in {root}; production copies are only "
            "what stage_fleet_copies sealed")
    record = verify_sealed(read_json(root / RECORD_NAME), str(root))
    if record.get("kind") != "production_fleet_staging" \
            or record.get("copy_root") != str(root):
        raise StagingError(f"{root}: staging record names another root/kind")
    return record


def verify_staged_copies(copy_root: str | Path, *,
                         progress: Callable[[int, int, str], None] | None = None,
                         ) -> dict[str, Any]:
    """Re-audit a staged root against its sealed record: exact entry
    set, no symlinks, every copy clean at its base with its pins."""
    root = Path(copy_root)
    record = load_staging_record(root)
    expected = {RECORD_NAME} | {
        Path(copy["path"]).name for row in record["clusters"]
        for copy in row["copies"].values()}
    present = {p.name for p in root.iterdir()}
    if present != expected:
        raise StagingError(
            f"{root}: entries drift from the staging record "
            f"(extra {sorted(present - expected)}, "
            f"missing {sorted(expected - present)})")
    done = 0
    for row in record["clusters"]:
        _image(row["sandbox_image"], row["cluster_id"])
        for letter, copy in sorted(row["copies"].items()):
            path = Path(copy["path"])
            if path.parent != root or path.name != f"{row['cluster_id']}-{letter}" \
                    or path.is_symlink():
                raise StagingError(f"{row['cluster_id']}-{letter}: copy "
                                   "path escapes or is a symlink")
            audit = audit_git_copy(path, row["base_commit"])
            if not audit["ok"] or audit["commit_objects"] != copy["commit_objects"]:
                raise StagingError(
                    f"{path.name}: re-audit failed: {audit['failures']}")
            _pin_hashes(path, row["pin_files"], row["cluster_id"])
            done += 1
            if progress:
                progress(done, record["copies"], path.name)
    return _seal({"kind": "production_fleet_staging_verification",
                  "wave_id": record["wave_id"], "copy_root": str(root),
                  "staging_record_sha256": record["record_sha256"],
                  "copies_verified": done, "model_calls": 0, "ok": True})


def establish_production_ledger(*, ledger_root: str | Path | None = None,
                                allowed_parent: str | Path = VENUE_PARENT,
                                allocation: Mapping[str, Any] | None = None,
                                ) -> dict[str, Any]:
    """Create the one persistent ledger, Decision 26 exactly.

    Create-only: an existing root is a ledger with history (or a
    partial one), never reseeded.  The opening balance is read back
    from the opened ledger, not restated: recorded program spend
    4,610,173, overhead U UNMEASURED.
    """
    if allocation is not None and dict(allocation) != decision_26_allocation():
        raise StagingError("production ledger must bind the Decision 26 "
                           "allocation exactly")
    root = _fresh_root(ledger_root or REGISTERED_ROOTS["L-A"]["ledger_root"],
                       Path(allowed_parent), "ledger root")
    ledger = ProductionLedger(decision_26_allocation(), root=str(root))
    totals = ledger.totals()
    if totals["program"]["committed"] != 4_610_173:
        raise StagingError("Decision 26 opening did not read back as "
                           f"4,610,173: {totals['program']}")
    record = _seal({
        "schema_version": 1, "kind": "production_ledger_staging",
        "ledger_root": str(root), "config_sha256": ledger.config_sha256,
        "ruling_id": ledger.config["ruling_id"],
        "opening_recorded_tokens": totals["program"]["committed"],
        "overhead_measurement": ledger.config["overhead"]["measurement"],
        "totals": totals, "model_calls": 0, "staged_at": utc()})
    write_json(root / RECORD_NAME, record, exclusive=True)
    return record
