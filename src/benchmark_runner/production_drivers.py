"""Production long-job and smoke drivers (Gate A, 2026-12-12).

Two drivers the pre-spend gates found absent, both built around the
machinery that already exists rather than beside it:

- :func:`run_campaign` runs one frozen production manifest as one
  long job, in frozen schedule order, through ``runner.run`` itself.
  Its ``before_attempt`` hook takes the Pair D fingerprint
  (``production_isolation.validate_pair_d_fingerprint``, 11/11
  including parallel 1) immediately before each cluster's first
  starting attempt -- before that attempt's ledger reservation,
  started event, or provider -- so a mismatch or an unreachable
  server halts the job with zero scored spend in the refused
  cluster.  Clusters must be contiguous in the schedule; an
  interleaved schedule has no "before each cluster" and refuses.
  Progress lines are UTC-timestamped and countable (clusters
  done/total, attempts done/total), with a heartbeat during long
  attempts, and the final counts are read from the attempt events
  the runner returned, never from the wrapper's hopes.

- :func:`run_smoke` reserves a smoke's full maximum through
  ``ProductionLedger.reserve_extra`` before anything runs -- extras
  draw the ruled allocation (Decision 23: hard-cap headroom, no
  wave line), and a cap refusal is the ledger's ``HardStop`` with
  the runner never called.  Settlement is honest in both
  directions: measured spend settles at the measured count, a
  ceiling-censored smoke charges its ceiling, and unknown spend
  (an error, unreported usage, a bound violation) keeps its full
  reservation standing.

The fingerprint source and the smoke/campaign runners are
injectable, so tests spend nothing and contact nothing.  The real
fingerprint collector reads metadata routes only (``/v1/models``,
``/props``), hashes the weights file the server loaded, binds the
listening PID to its argv, and takes the launch-side fields the
server does not report about itself from the serve record -- absent
fields stay absent and the validator refuses; nothing is assumed.
This module never serves a model, never issues a completion, and
holds no credential.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import urlparse

from .preflight import PAIR_D_RECIPE, preserve_thinking_provenance
from .production_isolation import validate_pair_d_fingerprint
from .production_ledger import LedgerError
from .production_preservation import (
    validate_preservation_roots, verify_campaign_captures)
from .serving import LOOPBACK_LOCAL_BASE_URL
from .store import Store, canonical, sha

__all__ = [
    "DriverError",
    "FingerprintHalt",
    "schedule_clusters",
    "collect_pair_d_fingerprint",
    "listener_argv",
    "run_campaign",
    "measured_smoke_result",
    "run_smoke",
    "run_smoke_manifest",
]

PRODUCTION_WAVES = ("L-A", "L-B", "P")
# Launch-side only.  preserve_thinking is request-side (Decision
# 64) and is never read from a serve record.
_SERVE_FIELDS = ("grammar", "max_input_tokens", "max_output_tokens")


class DriverError(RuntimeError):
    """A production driver refused before spend."""


class FingerprintHalt(DriverError):
    """The Pair D gate refused a cluster; ``record`` is its verdict."""

    def __init__(self, cluster_id: str, record: Mapping[str, Any]):
        self.cluster_id = cluster_id
        self.record = dict(record)
        super().__init__(
            f"Pair D fingerprint {record.get('status')} for cluster "
            f"{cluster_id} ({record.get('passed')}/{record.get('total')}): "
            f"{record.get('failures')}; no attempt in this cluster started")


def _stamp(clock: Callable[[], float] | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ",
                         time.gmtime((clock or time.time)()))


def _seal(record: dict[str, Any]) -> dict[str, Any]:
    record["record_sha256"] = sha(canonical(
        {k: v for k, v in record.items()
         if k not in ("record_sha256", "attempts")}))
    return record


# ------------------------------------------------------------ schedule

def schedule_clusters(manifest: Mapping[str, Any]) -> list[tuple[str, list[dict]]]:
    """``[(cluster_id, entries)]`` in frozen schedule order.

    The cluster is the entry's ``cluster_id``, else its task's, else
    the task id.  Fail closed on an empty schedule, a duplicated
    attempt, an unknown task, or a cluster that reappears after a
    later one started: per-cluster gating is only defined for
    contiguous clusters, and silently regrouping would reorder the
    frozen schedule."""
    tasks = {t["instance_id"]: t
             for t in (manifest.get("tasks") or {}).get("tasks") or []}
    schedule = manifest.get("schedule") or []
    if not schedule:
        raise DriverError("production campaign schedule is empty")
    clusters: list[tuple[str, list[dict]]] = []
    seen_attempts, finished = set(), set()
    for entry in schedule:
        entry = dict(entry)
        if entry.get("task_id") not in tasks:
            raise DriverError(f"schedule names unknown task {entry.get('task_id')!r}")
        if entry.get("attempt_id") in seen_attempts or not entry.get("attempt_id"):
            raise DriverError(f"schedule duplicates attempt {entry.get('attempt_id')!r}")
        seen_attempts.add(entry["attempt_id"])
        cluster = (entry.get("cluster_id")
                   or tasks[entry["task_id"]].get("cluster_id")
                   or entry["task_id"])
        if clusters and clusters[-1][0] == cluster:
            clusters[-1][1].append(entry)
            continue
        if cluster in finished:
            raise DriverError(
                f"cluster {cluster} reappears after a later cluster; "
                "per-cluster fingerprinting requires contiguous clusters")
        if clusters:
            finished.add(clusters[-1][0])
        clusters.append((cluster, [entry]))
    return clusters


# ------------------------------------------------- fingerprint source

def _get_json(url: str, timeout: float = 30.0) -> Any:
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())


def _listener_pids(ss_text: str, port: int) -> list[int]:
    """PIDs listening on ``port`` in ``ss -ltnpH`` output."""
    pids = []
    for line in ss_text.splitlines():
        fields = line.split()
        if len(fields) < 4 or not fields[3].rsplit(":", 1)[-1].isdigit():
            continue
        if int(fields[3].rsplit(":", 1)[-1]) != port:
            continue
        pids += [int(pid) for pid in re.findall(r"pid=(\d+)", line)]
    return sorted(set(pids))


def listener_argv(port: int, *, run: Callable[..., Any] = subprocess.run,
                  proc: str | Path = "/proc") -> list[str]:
    """Argv of the one process listening on ``port``, or ``[]``.

    Bound by the listening socket, never by process name (Wave L-0
    mis-sourced another tenant's PID that way).  Zero or several
    listeners, no ``ss``, or an unreadable cmdline all return ``[]``,
    which the validator refuses -- parallel is never assumed."""
    try:
        result = run(["ss", "-ltnpH"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return []
    pids = _listener_pids(result.stdout or "", port) if result.returncode == 0 else []
    if len(pids) != 1:
        return []
    try:
        raw = (Path(proc) / str(pids[0]) / "cmdline").read_bytes()
    except OSError:
        return []
    return [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]


def collect_pair_d_fingerprint(
    endpoint: str = LOOPBACK_LOCAL_BASE_URL,
    serve_record: Mapping[str, Any] | str | Path | None = None,
    *,
    http_get: Callable[[str], Any] | None = None,
    argv_source: Callable[[int], Sequence[str]] | None = None,
    request_config: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, list[str]]:
    """``(metadata, argv)`` for ``validate_pair_d_fingerprint``.

    Metadata only: ``/v1/models`` and ``/props`` from the server
    itself, the size and SHA-256 of the weights file ``/props``
    says it loaded, the serve record's launch-side fields, and the
    argv of the process listening on the endpoint's port.  An
    unanswered server is ``(None, [])`` -- the validator's
    unreachable verdict -- and every other absence is a ``None``
    field it refuses, never a default."""
    root = endpoint.rstrip("/")
    root = root[:-3] if root.endswith("/v1") else root
    get = http_get or _get_json
    try:
        models = get(f"{root}/v1/models")
        props = get(f"{root}/props")
    except Exception:  # noqa: BLE001 - unreachable is a verdict, not a crash
        return None, []
    ids = [m.get("id") for m in (models or {}).get("data") or []
           if isinstance(m, Mapping)]
    metadata: dict[str, Any] = {
        "endpoint": endpoint,
        "alias": PAIR_D_RECIPE["alias"] if PAIR_D_RECIPE["alias"] in ids
                 else (ids[0] if ids else None),
        "context_size": (props or {}).get("n_ctx")
                        or ((props or {}).get("default_generation_settings")
                            or {}).get("n_ctx"),
        "model_card": None, "weights_file": None,
        "weights_bytes": None, "weights_sha256": None,
    }
    if isinstance((props or {}).get("total_slots"), int):
        metadata["server_slots"] = props["total_slots"]
    weights = Path(str((props or {}).get("model_path") or ""))
    if str(weights) and weights.is_file():
        digest = hashlib.sha256()
        with weights.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 23), b""):
                digest.update(chunk)
        metadata.update(
            weights_file=weights.name,
            weights_bytes=weights.stat().st_size,
            weights_sha256=digest.hexdigest(),
            model_card=PAIR_D_RECIPE["model_card"]
            if weights.name.startswith(PAIR_D_RECIPE["model_card"] + "-")
            else weights.name)
    serve: Mapping[str, Any] = {}
    if isinstance(serve_record, Mapping):
        serve = serve_record
    elif serve_record:
        try:
            serve = json.loads(Path(serve_record).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            serve = {}
    for field in _SERVE_FIELDS:
        metadata[field] = serve.get(field)
    provenance = preserve_thinking_provenance(
        dict(request_config) if isinstance(request_config, Mapping) else None)
    metadata["preserve_thinking"] = True if provenance else None
    metadata["preserve_thinking_provenance"] = provenance
    port = urlparse(endpoint).port
    argv = list((argv_source or listener_argv)(port)) if port else []
    return metadata, argv


# -------------------------------------------------------- long job

def run_campaign(
    root: Any,
    manifest: Mapping[str, Any],
    output: Any,
    *,
    fingerprint_source: Callable[[str], Any] | None = None,
    serve_record: Mapping[str, Any] | str | Path | None = None,
    endpoint: str = LOOPBACK_LOCAL_BASE_URL,
    run_fn: Callable[..., Any] | None = None,
    emit: Callable[[str], None] = print,
    clock: Callable[[], float] | None = None,
    heartbeat_seconds: float | None = 300,
    preservation_verifier: Callable[..., Any] | None = None,
    max_clusters: int | None = None,
    max_new_attempts: int | None = None,
) -> dict[str, Any]:
    """Run one production freeze as one sequential long job.

    ``fingerprint_source(cluster_id)`` returns ``(metadata, argv)``
    (or ``{"metadata": ..., "argv": ...}``); the default collects
    the real fingerprint from ``endpoint`` plus ``serve_record``.
    A refused or unreachable fingerprint raises
    :class:`FingerprintHalt` before the cluster's first reservation.
    Returns the sealed summary plus the runner's attempt events;
    ``complete`` is true only when every scheduled attempt is
    terminal in those events."""
    cfg = manifest.get("config") or {}
    if cfg.get("production") is not True and cfg.get("wave_id") not in PRODUCTION_WAVES:
        raise DriverError(
            "the long-job driver runs declared production manifests only; "
            "a non-production manifest takes the ordinary runner route")
    # No roots, no campaign: the runner captures every terminal
    # attempt under them, and the summary below re-hashes those
    # captures before it can call the wave complete.
    preservation_roots = validate_preservation_roots(
        cfg.get("production_preservation_roots"))
    clusters = schedule_clusters(manifest)
    order = {cluster: i for i, (cluster, _) in enumerate(clusters)}
    cluster_of = {e["attempt_id"]: cluster
                   for cluster, entries in clusters for e in entries}
    index_of = {e["attempt_id"]: i for i, e in enumerate(manifest["schedule"])}
    total_clusters, total_attempts = len(clusters), len(manifest["schedule"])
    for name, value in (("max_clusters", max_clusters),
                        ("max_new_attempts", max_new_attempts)):
        if value is not None and (type(value) is not int or value <= 0):
            raise DriverError(f"{name} must be a positive integer")
    if max_clusters is not None and max_new_attempts is not None:
        raise DriverError("name max_clusters or max_new_attempts, not both")
    # Initial terminal state, read without creating a store, so a
    # cluster segment bounds exactly the remaining attempts of the
    # next clusters and resume re-fingerprints the current cluster.
    initial_events = (Store(output).events("attempts")
                      if (Path(output) / "attempts.jsonl").exists() else [])
    initial_terminal = {e["attempt_id"] for e in initial_events
                        if e.get("status") not in (None, "started")}
    segment_clusters: list[str] = []
    bound = max_new_attempts
    if max_clusters is not None:
        remaining = [(c, [e for e in entries
                           if e["attempt_id"] not in initial_terminal])
                     for c, entries in clusters]
        remaining = [(c, e) for c, e in remaining if e][:max_clusters]
        segment_clusters = [c for c, _ in remaining]
        bound = sum(len(e) for _, e in remaining) or None
    state = {"clusters_done": 0, "attempts_done": 0, "current": "starting"}
    fingerprints: list[dict[str, Any]] = []
    admitted: set[str] = set()
    source = fingerprint_source or (
        lambda cluster: collect_pair_d_fingerprint(
            endpoint, serve_record, request_config=cfg))

    def progress(message: str) -> None:
        emit(f"[{_stamp(clock)}] production-campaign "
             f"clusters {state['clusters_done']}/{total_clusters} "
             f"attempts {state['attempts_done']}/{total_attempts}: {message}")

    def before_attempt(entry: Mapping[str, Any]) -> None:
        cluster = cluster_of[entry["attempt_id"]]
        # Entries before this one are processed (terminal, skipped,
        # or already recorded); counts never claim the current one.
        state["attempts_done"] = index_of[entry["attempt_id"]]
        state["clusters_done"] = order[cluster]
        state["current"] = f"{cluster} {entry['attempt_id']}"
        if cluster not in admitted:
            progress(f"Pair D fingerprint for cluster {cluster} "
                      "(metadata only, before its first reservation)")
            supplied = source(cluster)
            if isinstance(supplied, Mapping):
                metadata, argv = supplied.get("metadata"), supplied.get("argv") or ()
            else:
                metadata, argv = supplied
            record = validate_pair_d_fingerprint(
                metadata, argv, endpoint=endpoint, request_config=cfg)
            fingerprints.append({"cluster_id": cluster, **record})
            if not record["admitted"]:
                progress(f"Pair D fingerprint {record['status']} for "
                          f"cluster {cluster}; halting before spend")
                raise FingerprintHalt(cluster, record)
            admitted.add(cluster)
            progress(f"Pair D fingerprint admitted for cluster {cluster} "
                      f"({record['passed']}/{record['total']})")
        progress(f"starting {entry['attempt_id']}")

    stop = threading.Event()

    def heartbeat() -> None:
        while not stop.wait(heartbeat_seconds):
            progress(f"still running {state['current']}")

    thread = None
    if heartbeat_seconds:
        thread = threading.Thread(target=heartbeat, daemon=True,
                                  name="production-campaign-heartbeat")
        thread.start()
    progress("campaign starting in frozen schedule order")
    try:
        if run_fn is None:
            from .runner import run as run_fn  # deferred: runner is heavy
        kwargs = {} if bound is None else {"max_new_attempts": bound}
        attempts = list(run_fn(root, manifest, output,
                               before_attempt=before_attempt, **kwargs))
    finally:
        stop.set()
        if thread is not None:
            thread.join(timeout=5)
    terminal = {e["attempt_id"] for e in attempts
                if e.get("status") not in (None, "started")}
    state["attempts_done"] = sum(1 for e in manifest["schedule"]
                                 if e["attempt_id"] in terminal)
    state["clusters_done"] = sum(
        1 for _, entries in clusters
        if all(e["attempt_id"] in terminal for e in entries))
    captures = list((preservation_verifier or verify_campaign_captures)(
        manifest, attempts, preservation_roots))
    complete = state["attempts_done"] == total_attempts \
        and len(captures) == total_attempts \
        and not any(row["missing"] for row in captures)
    newly_terminal = len(terminal - initial_terminal)
    # A segment is complete only when its exact bound became terminal
    # with captures; a halt, probe block, or short return is neither
    # segment-complete nor wave-complete.
    segment_complete = bound is not None and newly_terminal == bound \
        and len(captures) == state["attempts_done"] \
        and not any(row["missing"] for row in captures)
    progress("campaign complete" if complete else
             "segment complete; wave remains incomplete" if segment_complete
             else "campaign returned incomplete; verdicts are in the store")
    return _seal({
        "kind": "production_campaign",
        "freeze_id": manifest.get("freeze_id"),
        "wave_id": cfg.get("wave_id"),
        "clusters": [cluster for cluster, _ in clusters],
        "clusters_done": state["clusters_done"],
        "clusters_total": total_clusters,
        "attempts_done": state["attempts_done"],
        "attempts_total": total_attempts,
        "complete": complete,
        "segment_complete": segment_complete,
        "segment_bound_new_attempts": bound,
        "segment_clusters": segment_clusters,
        "segment_newly_terminal": newly_terminal,
        "fingerprints": fingerprints,
        "preservation_roots": {k: str(v)
                               for k, v in preservation_roots.items()},
        "preservation_captures": captures,
        "attempts": attempts,
    })


# ------------------------------------------------------------ smoke

def measured_smoke_result(store: Store, attempt_id: str) -> dict[str, Any]:
    """One smoke attempt's outcome as its store records it.

    Measured tokens exist only when at least one call is recorded
    and every call reports integer usage; anything else is unknown
    spend (``actual_tokens=None``), never an estimate.  A limit is
    ceiling-censored.  ``passed`` is the registered smoke shape:
    terminal completed/limit, usage known, patch extraction
    recorded."""
    events = [e for e in store.events("attempts")
              if e.get("attempt_id") == attempt_id]
    terminal = next((e for e in reversed(events)
                     if e.get("status") not in (None, "started")), None)
    calls = [c for c in store.events("calls")
             if c.get("attempt_id") == attempt_id]
    actual = None
    if calls and all(type(c.get(f)) is int and c[f] >= 0
                     for c in calls for f in ("input_tokens", "output_tokens")):
        actual = sum(c["input_tokens"] + c["output_tokens"] for c in calls)
    status = (terminal or {}).get("status") or "unknown"
    patch = bool((terminal or {}).get("patch"))
    return {
        "attempt_id": attempt_id,
        "status": status,
        "reason": (terminal or {}).get("reason"),
        "calls": len(calls),
        "actual_tokens": actual,
        "censored": status == "limit",
        "patch_recorded": patch,
        "passed": status in ("completed", "limit") and actual is not None and patch,
    }


def run_smoke(
    ledger: Any,
    smoke_id: str,
    max_tokens: int,
    runner: Callable[[], Mapping[str, Any]],
    *,
    tripwire_store: Any = None,
    emit: Callable[[str], None] = print,
    clock: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """Reserve, run, and honestly settle one production smoke.

    The full ``max_tokens`` is reserved through
    ``ledger.reserve_extra(smoke_id, "smoke", ...)`` with no wave
    named, so it draws the ruled extras allocation against the hard
    cap; a ``HardStop`` propagates with ``runner`` never called.
    ``runner()`` returns a :func:`measured_smoke_result`-shaped
    mapping.  Censored charges the ceiling, measured settles at the
    count, and an error, unknown usage, or a bound violation keeps
    the full reservation -- the record says which, and ``ok`` is
    true only for a passed, settled smoke."""
    def progress(step: int, message: str) -> None:
        emit(f"[{_stamp(clock)}] production-smoke step {step}/3: {message}")

    progress(1, f"reserving {max_tokens} tokens for {smoke_id} "
                "against the hard cap")
    reservation = ledger.reserve_extra(
        smoke_id, "smoke", max_tokens, tripwire_store=tripwire_store,
        identity={"attempt_id": smoke_id})
    progress(2, f"running {smoke_id}")
    failures: list[str] = []
    try:
        result = dict(runner())
    except Exception as exc:  # noqa: BLE001 - spend may have happened
        result = {"status": "error",
                  "reason": f"{type(exc).__name__}: {' '.join(str(exc).split())[:200]}",
                  "actual_tokens": None, "censored": False, "passed": False}
        failures.append("smoke runner raised; spend is unknown")
    actual = result.get("actual_tokens")
    if type(actual) is not int or actual < 0:
        actual = None
    censored = result.get("censored") is True
    settled = None
    if censored or (result.get("status") in ("completed", "limit")
                    and actual is not None):
        try:
            settled = ledger.settle(smoke_id, censored=censored,
                                    actual_tokens=actual)
        except LedgerError as exc:
            failures.append(f"settlement refused, reservation stands: {exc}")
    elif not failures:
        failures.append(
            "spend is not measured (status "
            f"{result.get('status')!r}, actual_tokens "
            f"{result.get('actual_tokens')!r}); reservation stands")
    entry = settled or next(e for e in ledger.entries() if e["id"] == smoke_id)
    ok = settled is not None and result.get("passed",
                                              result.get("status") == "completed") is True
    progress(3, f"{smoke_id} {result.get('status')}; ledger entry "
                f"{entry['status']} at {entry['tokens']} tokens")
    return _seal({
        "kind": "production_smoke",
        "smoke_id": smoke_id,
        "max_tokens": max_tokens,
        "reservation": reservation,
        "ledger_entry": entry,
        "settled": settled is not None,
        "result": result,
        "ok": ok,
        "payload_exit_code": 0 if ok else 2,
        "failures": failures,
    })


def run_smoke_manifest(
    root: Any,
    manifest: Mapping[str, Any],
    output: Any,
    ledger: Any,
    smoke_id: str,
    *,
    max_tokens: int | None = None,
    run_fn: Callable[..., Any] | None = None,
    emit: Callable[[str], None] = print,
    clock: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """One separately frozen development smoke, ledger-reserved.

    The manifest must be the registered shape -- one scheduled
    attempt, ``purpose=development_smoke``, an integer token cap the
    reservation fully covers -- and the outcome is read back from
    the store the runner wrote, not from its return value alone."""
    cfg = manifest.get("config") or {}
    schedule = manifest.get("schedule") or []
    if cfg.get("purpose") != "development_smoke" or len(schedule) != 1:
        raise DriverError(
            "a production smoke is one separately frozen "
            "development_smoke attempt")
    if (cfg.get("production") is True or cfg.get("wave_id") in ("L-A", "L-B")) \
            and preserve_thinking_provenance(dict(cfg)) is None:
        raise DriverError(
            "production smoke config must carry request-side "
            "chat_template_kwargs exactly {'preserve_thinking': True} "
            "(Decision 64), inherited from its freeze")
    if cfg.get("production") is True and cfg.get("production_smoke_id") != smoke_id:
        raise DriverError("production smoke manifest production_smoke_id "
                          "must name the driver reservation exactly")
    cap = cfg.get("token_cap")
    if type(cap) is not int or cap <= 0:
        raise DriverError("smoke manifest requires a positive integer token_cap")
    maximum = cap if max_tokens is None else max_tokens
    if type(maximum) is not int or maximum < cap:
        raise DriverError(
            f"smoke reservation {maximum!r} does not cover the frozen "
            f"token_cap {cap}; enrollment never shrinks to fit")
    attempt_id = schedule[0]["attempt_id"]

    def runner() -> dict[str, Any]:
        fn = run_fn
        if fn is None:
            from .runner import run as fn
        fn(root, manifest, output, smoke=True)
        return measured_smoke_result(Store(output), attempt_id)

    return run_smoke(ledger, smoke_id, maximum, runner,
                     emit=emit, clock=clock)
