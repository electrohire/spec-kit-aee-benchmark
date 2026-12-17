"""Production preservation and blinding, wired in two honest phases.

The bundle functions in ``production_ledger`` (``preserve_attempt``,
``verify_preserved``, ``build_blinded_bundle``) existed unwired, with
no roots.  They also cannot run whole inside the campaign: the
repository copy exists only inside the attempt container before
teardown, while the oracle output exists only after separate
grading.  Sealing a bundle in the campaign would have to invent the
oracle, and sealing it only at close would have lost the repository.

So, per attempt, the campaign writes a *capture* under the wave's
registered raw root: a tar snapshot of the attempt tree taken inside
the container before teardown (a tar, so symlinks and modes survive
exactly and nothing is followed), the patch bytes the store
artifact hashes to, the attempt's store transcripts (every
hash-chained stream, filtered to the attempt) and its metering
(calls plus the ledger entry), all hashed into a sealed per-attempt
manifest.  An attempt that never entered a gated sandbox, or has no
patch, gets a manifest naming exactly that absence -- never a
substituted tree or an empty diff passed off as its work.

Close of wave, after grading, is the only place the final bundles
are sealed: ``preserve_attempt`` over the capture plus the oracle
record and its artifacts, and one B-7.1 blinded bundle per attempt
under the blinded root with a random blinded id, its arm-key entry a
separate create-only file under the arm-key root.  Acceptance counts
come from the grade's own artifacts (the pytest summary in a fleet
log, the SWE report's test status, or an explicit
``acceptance_counts`` the grader recorded); a grade whose counts
cannot be read refuses the close rather than minting numbers.
Both ends are then re-hashed: capture/store artifacts against the
capture manifest, and the preserved and blinded bundles against
their manifests and the arm key.

Append-only throughout: captures, bundles, key entries and the
close record are create-only, an existing one is verified or
refused, never overwritten, merged into, or deleted.  Decision 24
names GitHub release attachments as the archive destination, but
gate-consumed evidence moves only after the checker amendment and
a restore test; this module moves and deletes nothing, and records
that status in the close record.  The three roots are separate
registered paths; a different custodian or account for the arm key
is an owner ruling this code does not invent.
"""
from __future__ import annotations

import base64
import json
import re
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping

from .disk_caps import CAPTURE_ITEM_BYTES, CAPTURE_TAR_BYTES, DiskCapError, check_bytes
from .fleet import is_fleet_task
from .isolation import FLEET_CONTAINER_TREE
from .production_ledger import (LedgerError, build_blinded_bundle,
                                preserve_attempt, verify_preserved)
from .production_staging import registered_roots
from .store import Store, canonical, read_json, sha, utc, write_json
from .verified_write import write_bytes_verified

__all__ = [
    "PreservationError", "ROOT_KEYS", "ARCHIVE_STATUS",
    "preservation_roots", "validate_preservation_roots",
    "capture_repository", "write_capture_manifest", "verify_capture",
    "verify_campaign_captures", "acceptance_counts", "close_wave",
    "verify_closed_wave",
]

ROOT_KEYS = ("raw_root", "blinded_root", "arm_key_root")
ARCHIVE_STATUS = {
    "destination": "GitHub release attachments (Decision 24)",
    "moved": False,
    "deleted": False,
    "owed_before_move": ["checker amendment", "restore test"],
}
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
SNAPSHOT_IN_CONTAINER = "/tmp/attempt-repository.tar"
_CAPTURE_FILES = {"repository_copy": "repository.tar", "diff": "diff",
                  "transcripts": "transcripts.json",
                  "metering": "metering.json"}


class PreservationError(ValueError):
    """Preservation or blinding refused; nothing was defaulted."""


def preservation_roots(wave: str) -> dict[str, str]:
    roots = registered_roots(wave)
    return {key: roots[key] for key in ROOT_KEYS}


def validate_preservation_roots(roots: Any) -> dict[str, Path]:
    """Exactly the three roots, absolute, distinct and non-nested.

    The freeze builder binds the registered roots; the runner accepts
    the shape so offline tests can prove the same code under a
    temporary directory, exactly as the ledger root already works.
    Nested roots refuse: an arm key inside the blinded store, or a
    blinded store inside the raw evidence, is not separation.
    """
    if not isinstance(roots, Mapping) or set(roots) != set(ROOT_KEYS):
        raise PreservationError(
            f"production_preservation_roots must name exactly {list(ROOT_KEYS)}")
    paths = {}
    for key in ROOT_KEYS:
        value = roots[key]
        if not isinstance(value, str) or not Path(value).is_absolute() \
                or ".." in Path(value).parts:
            raise PreservationError(f"{key} must be an absolute path without '..'")
        paths[key] = Path(value)
    for key, path in paths.items():
        for other, parent in paths.items():
            if key != other and (path == parent or path.is_relative_to(parent)):
                raise PreservationError(
                    f"{key} {path} is inside {other} {parent}; the raw, "
                    "blinded and arm-key roots must be separate")
        if path.is_symlink():
            raise PreservationError(f"{key} {path} is a symlink")
    return paths


def _seal(record: dict[str, Any]) -> dict[str, Any]:
    record["record_sha256"] = sha(canonical(
        {k: v for k, v in record.items() if k != "record_sha256"}))
    return record


def _verify_sealed(record: Mapping[str, Any], where: str) -> dict[str, Any]:
    record = dict(record)
    digest = record.get("record_sha256")
    if not _SHA256.match(str(digest)) or sha(canonical(
            {k: v for k, v in record.items()
             if k != "record_sha256"})) != digest:
        raise PreservationError(f"{where}: record seal does not recompute")
    return record


def _attempt_dir(root: Path, kind: str, attempt_id: str) -> Path:
    if not isinstance(attempt_id, str) or not _ID.fullmatch(attempt_id):
        raise PreservationError(f"invalid attempt id {attempt_id!r}")
    return root / kind / attempt_id


def _write_bytes(path: Path, data: bytes) -> None:
    if path.exists() or path.is_symlink():
        raise PreservationError(f"refusing to overwrite {path}")
    try:
        check_bytes(f"capture item {path.name}", len(data), CAPTURE_ITEM_BYTES)
    except DiskCapError as exc:
        raise PreservationError(str(exc)) from exc
    path.parent.mkdir(parents=True, exist_ok=True)
    if data:
        write_bytes_verified(path, data)
    else:
        path.write_bytes(b"")  # an empty diff is a fact, recorded as one


def _item(data: bytes | None) -> dict[str, Any] | None:
    return None if data is None else {"sha256": sha(data), "bytes": len(data)}


# ------------------------------------------------------------ campaign

def capture_repository(sandbox: Any, task: Mapping[str, Any],
                       roots: Mapping[str, Path], attempt_id: str) -> Path:
    """Tar the attempt tree inside its container and copy it out.

    Called before teardown, the only moment the exact tree exists.
    The tar is made in the container so symlinks, modes and binary
    files survive without anything on the host following a link out
    of the tree.  A sandbox with no ``copy_out``, a failed tar, or an
    existing capture refuses; the caller records the failure in the
    attempt manifest and halts rather than scoring an unpreserved
    attempt as if it were preserved.
    """
    target = _attempt_dir(roots["raw_root"], "captures", attempt_id) \
        / _CAPTURE_FILES["repository_copy"]
    if target.exists() or target.is_symlink() \
            or (target.parent / "capture-manifest.json").exists():
        raise PreservationError(
            f"refusing to overwrite capture for {attempt_id}: {target.parent}")
    copy_out = getattr(sandbox, "copy_out", None)
    if copy_out is None:
        raise PreservationError(
            "production sandbox cannot copy the attempt tree out; "
            "preservation cannot be claimed for it")
    tree = FLEET_CONTAINER_TREE if is_fleet_task(dict(task)) else "/testbed"
    result = sandbox.execute(
        f"tar -cf {SNAPSHOT_IN_CONTAINER} -C {tree} .", timeout=600)
    if result.get("exit_code") != 0:
        raise PreservationError(
            f"repository snapshot tar exited {result.get('exit_code')}: "
            f"{' '.join(str(result.get('stderr') or '').split())[:200]}")
    copy_out(SNAPSHOT_IN_CONTAINER, target)
    if target.is_symlink() or not target.is_file() or not target.stat().st_size:
        raise PreservationError(f"repository snapshot did not land: {target}")
    try:
        check_bytes("capture repository tar", target.stat().st_size,
                    CAPTURE_TAR_BYTES)
    except DiskCapError as exc:
        raise PreservationError(str(exc)) from exc
    return target


def _store_artifact(store: Store, info: Any, what: str) -> bytes:
    if not isinstance(info, Mapping):
        raise PreservationError(f"{what} names no store artifact")
    relative = Path(str(info.get("path", "")))
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        raise PreservationError(f"{what} artifact path escapes the store")
    path = store.root / relative
    if path.is_symlink() or not path.is_file():
        raise PreservationError(f"{what} artifact missing or a symlink: {relative}")
    data = path.read_bytes()
    if sha(data) != info.get("sha256"):
        raise PreservationError(f"{what} artifact checksum mismatch")
    return data


def write_capture_manifest(store: Store, manifest: Mapping[str, Any],
                           entry: Mapping[str, Any], task: Mapping[str, Any],
                           terminal: Mapping[str, Any],
                           roots: Mapping[str, Path], *,
                           ledger_entry: Mapping[str, Any] | None = None,
                           snapshot_error: str | None = None) -> dict[str, Any]:
    """The per-attempt campaign manifest, create-only and sealed.

    Transcripts are every hash-chained store stream filtered to the
    attempt (``Store.events`` verifies each chain on read), metering
    is its calls plus the ledger entry as settled, and the diff is
    the exact patch artifact bytes when the terminal event names
    one.  Absences are named in ``missing``; nothing is substituted.
    """
    attempt_id = entry["attempt_id"]
    directory = _attempt_dir(roots["raw_root"], "captures", attempt_id)
    manifest_path = directory / "capture-manifest.json"
    if manifest_path.exists() or manifest_path.is_symlink():
        raise PreservationError(
            f"refusing to overwrite capture manifest for {attempt_id}")
    directory.mkdir(parents=True, exist_ok=True)
    repository = directory / _CAPTURE_FILES["repository_copy"]
    repository_bytes = repository.read_bytes() if repository.is_file() \
        and not repository.is_symlink() else None
    diff = _store_artifact(store, terminal["patch"], "patch") \
        if terminal.get("patch") else None
    streams = {}
    for path in sorted(store.root.glob("*.jsonl")):
        rows = [row for row in store.events(path.stem)
                if row.get("attempt_id") == attempt_id]
        if rows:
            streams[path.stem] = rows
    transcripts = canonical({"attempt_id": attempt_id, "streams": streams}) + b"\n"
    metering = canonical({
        "attempt_id": attempt_id,
        "calls": streams.get("calls", []),
        "ledger_entry": dict(ledger_entry) if ledger_entry else None,
        "duration_seconds": terminal.get("duration_seconds"),
    }) + b"\n"
    contents = {"repository_copy": repository_bytes, "diff": diff,
                "transcripts": transcripts, "metering": metering}
    for item in ("diff", "transcripts", "metering"):
        if contents[item] is not None:
            _write_bytes(directory / _CAPTURE_FILES[item], contents[item])
    record = _seal({
        "schema_version": 1, "kind": "production_attempt_capture",
        "attempt_id": attempt_id, "task_id": entry.get("task_id"),
        "cluster_id": entry.get("cluster_id") or task.get("cluster_id"),
        "arm": entry.get("arm"), "status": terminal.get("status"),
        "reason": terminal.get("reason"),
        "base_commit": task.get("base_commit"),
        "freeze_id": manifest.get("freeze_id"),
        "harness_commit": manifest.get("harness_commit"),
        "wave_id": (manifest.get("config") or {}).get("wave_id"),
        "patch_artifact": terminal.get("patch"),
        "snapshot_error": snapshot_error,
        "items": {item: _item(data) for item, data in contents.items()},
        "missing": sorted(item for item, data in contents.items()
                          if data is None),
        "oracle": "owed at close of wave, after separate grading",
        "captured_at": utc(),
    })
    write_json(manifest_path, record, exclusive=True)
    return record


def verify_capture(roots: Mapping[str, Path], attempt_id: str, *,
                   freeze_id: str | None = None) -> dict[str, Any]:
    """Re-hash one capture against its sealed manifest, both ways."""
    directory = _attempt_dir(roots["raw_root"], "captures", attempt_id)
    path = directory / "capture-manifest.json"
    if path.is_symlink() or not path.is_file():
        raise PreservationError(f"no capture manifest for {attempt_id}")
    record = _verify_sealed(read_json(path), str(path))
    if record.get("kind") != "production_attempt_capture" \
            or record.get("attempt_id") != attempt_id \
            or (freeze_id is not None and record.get("freeze_id") != freeze_id):
        raise PreservationError(f"{attempt_id}: capture names another attempt/freeze")
    expected = {"capture-manifest.json"} | {
        _CAPTURE_FILES[item] for item, info in record["items"].items() if info}
    present = {p.name for p in directory.iterdir()}
    if present != expected:
        raise PreservationError(
            f"{attempt_id}: capture entries drift (extra "
            f"{sorted(present - expected)}, missing {sorted(expected - present)})")
    for item, info in record["items"].items():
        if info is None:
            continue
        target = directory / _CAPTURE_FILES[item]
        if target.is_symlink() or _item(target.read_bytes()) != info:
            raise PreservationError(
                f"{attempt_id}: capture {item} does not match its manifest")
    return record


def verify_campaign_captures(manifest: Mapping[str, Any],
                             attempts: list[Mapping[str, Any]],
                             roots: Mapping[str, Path]) -> list[dict[str, Any]]:
    """Every terminal scheduled attempt has a verified capture.

    The campaign summary carries these manifest hashes, so a run
    that scored an attempt it did not preserve cannot report itself
    complete.  Attempts that never reached a terminal event are the
    capture denominator's to name, not silently captured here.
    """
    terminal = {}
    for row in attempts:
        if row.get("status") not in (None, "started"):
            terminal[row["attempt_id"]] = row
    rows = []
    for entry in manifest.get("schedule") or []:
        if entry["attempt_id"] not in terminal:
            continue
        record = verify_capture(roots, entry["attempt_id"],
                                freeze_id=manifest.get("freeze_id"))
        rows.append({"attempt_id": entry["attempt_id"],
                     "status": record["status"], "missing": record["missing"],
                     "record_sha256": record["record_sha256"]})
    return rows


# ------------------------------------------------------------ close

def _counts(passed: Any, failed: Any, what: str) -> dict[str, int]:
    if type(passed) is not int or type(failed) is not int \
            or passed < 0 or failed < 0:
        raise PreservationError(f"{what}: acceptance counts are not counts")
    return {"passed": passed, "failed": failed}


def acceptance_counts(store: Store, grade: Mapping[str, Any]) -> dict[str, int]:
    """Pass/fail counts from the grade's own artifacts, or a refusal.

    An explicit ``acceptance_counts`` wins.  A SWE report's
    ``tests_status`` successes/failures are counted whole.  A fleet
    log's last pytest summary line supplies passed and
    failed-plus-errors.  A patch that never applied ran no tests and
    counts 0/0, named as such by its grade record in the raw bundle.
    Anything else refuses: blinded bundles never carry invented
    numbers.
    """
    explicit = grade.get("acceptance_counts")
    if isinstance(explicit, Mapping) and set(explicit) == {"passed", "failed"}:
        return _counts(explicit["passed"], explicit["failed"], "grade")
    for info in grade.get("reports") or []:
        try:
            report = json.loads(_store_artifact(store, info, "grade report"))
        except (ValueError, PreservationError):
            continue
        for row in report.values() if isinstance(report, Mapping) else []:
            status = (row or {}).get("tests_status") \
                if isinstance(row, Mapping) else None
            if isinstance(status, Mapping) and status:
                passed = sum(len((v or {}).get("success") or [])
                             for v in status.values() if isinstance(v, Mapping))
                failed = sum(len((v or {}).get("failure") or [])
                             for v in status.values() if isinstance(v, Mapping))
                return _counts(passed, failed, "SWE report")
    if grade.get("suite_exit_code") is None and grade.get("log") \
            and "does not apply" in str(grade.get("reason") or ""):
        return {"passed": 0, "failed": 0}
    if grade.get("log"):
        text = _store_artifact(store, grade["log"], "grade log") \
            .decode("utf-8", "replace")
        for line in reversed(text.splitlines()):
            found = {name: int(count) for count, name in re.findall(
                r"(\d+) (passed|failed|errors?|skipped|deselected)\b", line)}
            if "passed" in found or "failed" in found:
                return _counts(found.get("passed", 0),
                               found.get("failed", 0) + found.get("error", 0)
                               + found.get("errors", 0), "fleet log")
    raise PreservationError(
        f"grade for {grade.get('attempt_id')} carries no readable "
        "acceptance counts (no acceptance_counts, SWE tests_status, or "
        "pytest summary); refusing to invent them")


def _oracle_bytes(store: Store, grade: Mapping[str, Any]) -> bytes:
    artifacts = {}
    if grade.get("log"):
        artifacts["log"] = base64.b64encode(
            _store_artifact(store, grade["log"], "grade log")).decode()
    artifacts["reports"] = [
        base64.b64encode(_store_artifact(store, info, "grade report")).decode()
        for info in grade.get("reports") or []]
    return canonical({"grade": dict(grade), "artifacts_base64": artifacts}) + b"\n"


def _arm_key_entries(roots: Mapping[str, Path]) -> dict[str, dict[str, Any]]:
    """Attempt id -> {blinded_id, entry, path}, refusing duplicates."""
    entries: dict[str, dict[str, Any]] = {}
    root = roots["arm_key_root"]
    for path in sorted(root.glob("*.json")) if root.is_dir() else []:
        if path.is_symlink():
            raise PreservationError(f"arm key entry is a symlink: {path}")
        key = read_json(path)
        if not isinstance(key, Mapping) or len(key) != 1:
            raise PreservationError(f"{path}: one create-only entry per key file")
        (blinded_id, entry), = key.items()
        if path.name != f"{blinded_id}.json" \
                or entry.get("attempt_id") in entries:
            raise PreservationError(f"{path}: arm key names another/duplicate attempt")
        entries[entry["attempt_id"]] = {
            "blinded_id": blinded_id, "entry": entry, "path": str(path)}
    return entries


def _verify_blinded(roots: Mapping[str, Path], attempt_id: str,
                    key: Mapping[str, Any]) -> dict[str, Any]:
    blinded_id, entry = key["blinded_id"], key["entry"]
    path = roots["blinded_root"] / blinded_id / "bundle.json"
    if path.is_symlink() or not path.is_file():
        raise PreservationError(f"{attempt_id}: blinded bundle missing")
    bundle = read_json(path)
    digest = bundle.get("content_sha256")
    if sha(canonical({k: v for k, v in bundle.items()
                      if k != "content_sha256"})) != digest \
            or digest != entry.get("content_sha256") \
            or bundle.get("blinded_id") != blinded_id:
        raise PreservationError(
            f"{attempt_id}: blinded bundle does not match its arm key")
    return bundle


def _wave_rows(manifest: Mapping[str, Any], store: Store):
    schedule = manifest.get("schedule") or []
    if not schedule:
        raise PreservationError("freeze schedule is empty")
    tasks = {t["instance_id"]: t
             for t in (manifest.get("tasks") or {}).get("tasks") or []}
    terminal: dict[str, Any] = {}
    for row in store.events("attempts"):
        if row.get("status") not in (None, "started"):
            terminal[row["attempt_id"]] = row
    grades: dict[str, list] = {}
    for row in store.events("grades"):
        grades.setdefault(row["attempt_id"], []).append(row)
    scheduled = [e["attempt_id"] for e in schedule]
    problems = {
        "unterminal": sorted(set(scheduled) - set(terminal)),
        "unexpected_attempts": sorted(set(terminal) - set(scheduled)),
        "ungraded": sorted(a for a in scheduled if not grades.get(a)),
        "duplicate_grades": sorted(a for a in scheduled
                                   if len(grades.get(a) or []) > 1),
        "unknown_tasks": sorted({e["task_id"] for e in schedule
                                 if e["task_id"] not in tasks}),
    }
    if any(problems.values()):
        raise PreservationError(
            f"wave is not closable whole: { {k: v for k, v in problems.items() if v} }")
    return schedule, tasks, terminal, {a: grades[a][0] for a in scheduled}


def close_wave(manifest: Mapping[str, Any], store: Store, *,
               roots: Mapping[str, Path] | None = None,
               progress: Callable[[int, int, str], None] | None = None,
               ) -> dict[str, Any]:
    """Seal raw and blinded bundles for the whole wave, then verify.

    Whole-wave or refusal: every scheduled attempt terminal, graded
    exactly once, captured with nothing missing.  Existing bundles
    from an interrupted close are verified and kept, never rewritten,
    so a rerun finishes the wave instead of forking it.  The close
    record is create-only; ``verify_closed_wave`` re-proves it.
    """
    roots = dict(roots or validate_preservation_roots(
        (manifest.get("config") or {}).get("production_preservation_roots")))
    schedule, tasks, terminal, grades = _wave_rows(manifest, store)
    captures = {}
    for entry in schedule:
        record = verify_capture(roots, entry["attempt_id"],
                                freeze_id=manifest.get("freeze_id"))
        if record["missing"] or record["snapshot_error"]:
            raise PreservationError(
                f"{entry['attempt_id']}: capture is incomplete "
                f"(missing {record['missing']}, snapshot_error "
                f"{record['snapshot_error']!r}); the wave does not close "
                "over an unpreserved attempt")
        captures[entry["attempt_id"]] = record
    close_path = roots["raw_root"] / f"close-{manifest['freeze_id']}.json"
    if close_path.exists() or close_path.is_symlink():
        raise PreservationError(
            f"wave already closed: {close_path}; verify it, never rewrite it")
    keys = _arm_key_entries(roots)
    rows = []
    for index, entry in enumerate(schedule, 1):
        attempt_id, task, grade = entry["attempt_id"], tasks[entry["task_id"]], \
            grades[entry["attempt_id"]]
        directory = _attempt_dir(roots["raw_root"], "captures", attempt_id)
        oracle = _oracle_bytes(store, grade)
        counts = acceptance_counts(store, grade)
        bundle_root = roots["raw_root"] / "bundles"
        if (bundle_root / attempt_id).exists():
            preserved = verify_preserved(bundle_root, attempt_id)
        else:
            preserved = preserve_attempt(
                bundle_root, attempt_id,
                files={"repository_copy": directory / "repository.tar",
                       "diff": directory / "diff",
                       "transcripts": directory / "transcripts.json",
                       "metering": directory / "metering.json",
                       "oracle_output": oracle},
                base_commit=task["base_commit"],
                freeze_id=manifest["freeze_id"],
                harness_identity=str(manifest.get("harness_commit")))
        # Both ends, raw: the sealed bundle must hash to the capture
        # the campaign wrote and the oracle grading produced.
        for item, info in captures[attempt_id]["items"].items():
            if preserved["items"][item]["files"] != {item: info}:
                raise PreservationError(
                    f"{attempt_id}: preserved {item} drifts from its capture")
        if preserved["items"]["oracle_output"]["files"] != \
                {"oracle_output": _item(oracle)}:
            raise PreservationError(f"{attempt_id}: preserved oracle drifts")
        if attempt_id in keys:
            blinded = _verify_blinded(roots, attempt_id, keys[attempt_id])
            blinded_id = keys[attempt_id]["blinded_id"]
        else:
            blinded_id = f"item-{uuid.uuid4().hex}"
            roots["arm_key_root"].mkdir(parents=True, exist_ok=True)
            try:
                blinded = build_blinded_bundle(
                    roots["blinded_root"],
                    roots["arm_key_root"] / f"{blinded_id}.json",
                    blinded_id=blinded_id, attempt_id=attempt_id,
                    arm=entry["arm"],
                    task_statement=task["problem_statement"],
                    diff_text=(directory / "diff").read_bytes()
                    .decode("utf-8", "replace"),
                    acceptance=counts)
            except LedgerError as exc:
                raise PreservationError(f"{attempt_id}: {exc}") from exc
            keys = _arm_key_entries(roots)
            blinded = _verify_blinded(roots, attempt_id, keys[attempt_id])
        rows.append({
            "attempt_id": attempt_id, "status": terminal[attempt_id]["status"],
            "capture_record_sha256": captures[attempt_id]["record_sha256"],
            "preserved_manifest_sha256": preserved["manifest_sha256"],
            "blinded_id": blinded_id,
            "blinded_content_sha256": blinded["content_sha256"],
            "acceptance_counts": counts})
        if progress:
            progress(index, len(schedule), attempt_id)
    record = _seal({
        "schema_version": 1, "kind": "production_wave_close",
        "wave_id": (manifest.get("config") or {}).get("wave_id"),
        "freeze_id": manifest["freeze_id"],
        "harness_commit": manifest.get("harness_commit"),
        "roots": {k: str(v) for k, v in roots.items()},
        "attempts": rows, "attempts_total": len(schedule),
        "both_end_hash_verification": (
            "capture/store artifacts re-hashed against capture manifests; "
            "preserved bundles re-hashed against captures and oracle; "
            "blinded bundles re-hashed against separate arm-key entries"),
        "archive": ARCHIVE_STATUS,
        "custody": ("separate registered roots on one venue filesystem; a "
                    "different arm-key custodian/account is an owner ruling"),
        "closed_at": utc(), "model_calls": 0, "ok": True})
    write_json(close_path, record, exclusive=True)
    return record


def verify_closed_wave(manifest: Mapping[str, Any], store: Store, *,
                       roots: Mapping[str, Path] | None = None) -> dict[str, Any]:
    """Re-prove a closed wave from disk; writes nothing."""
    roots = dict(roots or validate_preservation_roots(
        (manifest.get("config") or {}).get("production_preservation_roots")))
    path = roots["raw_root"] / f"close-{manifest['freeze_id']}.json"
    if path.is_symlink() or not path.is_file():
        raise PreservationError(f"no close record: {path}")
    record = _verify_sealed(read_json(path), str(path))
    schedule, _, _, grades = _wave_rows(manifest, store)
    if record.get("freeze_id") != manifest["freeze_id"] \
            or [r["attempt_id"] for r in record["attempts"]] != \
            [e["attempt_id"] for e in schedule]:
        raise PreservationError("close record names another wave/schedule")
    keys = _arm_key_entries(roots)
    for row in record["attempts"]:
        attempt_id = row["attempt_id"]
        capture = verify_capture(roots, attempt_id,
                                 freeze_id=manifest["freeze_id"])
        preserved = verify_preserved(roots["raw_root"] / "bundles", attempt_id)
        blinded = _verify_blinded(roots, attempt_id, keys[attempt_id]) \
            if attempt_id in keys else None
        if capture["record_sha256"] != row["capture_record_sha256"] \
                or preserved["manifest_sha256"] != row["preserved_manifest_sha256"] \
                or blinded is None \
                or blinded["content_sha256"] != row["blinded_content_sha256"] \
                or keys[attempt_id]["blinded_id"] != row["blinded_id"] \
                or preserved["items"]["oracle_output"]["files"] != \
                {"oracle_output": _item(_oracle_bytes(store, grades[attempt_id]))}:
            raise PreservationError(f"{attempt_id}: closed wave drifts on disk")
    return record
