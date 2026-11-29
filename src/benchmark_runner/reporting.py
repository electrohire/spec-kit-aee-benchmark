"""All-attempt economics and paired task-cluster bootstrap, without imputation."""
import random
import statistics
from decimal import Decimal

from .accounting import TOKEN_FIELDS, unique_calls
from .experiment import ARMS
from .store import read_json, sha


def artifact_bound(store, grade):
    """A grade counts only when bound to grader artifacts (FR-7.1): the
    recorded grader log (and any per-instance reports) must be
    content-addressed objects present in this store and hashing to their
    recorded digests, from a grader run that exited successfully. A
    hand-written grade with no grader run behind it is not bound."""
    if grade.get("grader_exit_code") != 0:
        return False
    refs = [grade.get("log")] + list(grade.get("reports") or [])
    refs = [r for r in refs if isinstance(r, dict) and r.get("sha256") and r.get("path")]
    if not refs:
        return False
    return all((store.root/ref["path"]).is_file()
               and sha((store.root/ref["path"]).read_bytes()) == ref["sha256"]
               for ref in refs)


def archived_runs(store):
    """Disclose host-setup archives of prior runs (FR-7.7): directories the
    setup script moved aside as `<run>-prev-<timestamp>`, with the distinct
    attempt ids they recorded. Their attempts are never in this report's
    denominators; they are provenance, disclosed rather than silent."""
    parent, prefix = store.root.parent, store.root.name + "-prev-"
    runs = []
    if parent.is_dir():
        for sibling in sorted(parent.iterdir()):
            if not (sibling.is_dir() and sibling.name.startswith(prefix)):
                continue
            attempts = set()
            stream = sibling/"attempts.jsonl"
            if stream.is_file():
                import json
                for line in stream.read_text().splitlines():
                    try:
                        attempts.add(json.loads(line)["attempt_id"])
                    except (ValueError, KeyError):
                        continue
            runs.append({"name": sibling.name, "attempts": len(attempts)})
    return {"count": len(runs), "attempts": sum(r["attempts"] for r in runs), "runs": runs}


def _freeze_reservation(store):
    """Charged-token reservation for one call from the frozen config:
    max_input_tokens + max_output_tokens, or None when no usable freeze
    config is available (unknown usage is then never fabricated)."""
    path = store.root/"freeze.json"
    if not path.exists():
        return None
    try:
        frozen = read_json(path)
    except (ValueError, OSError):
        return None
    config = frozen.get("config") if isinstance(frozen, dict) else None
    if not isinstance(config, dict):
        return None
    max_input, max_output = config.get("max_input_tokens"), config.get("max_output_tokens")
    if type(max_input) is int and type(max_output) is int:
        return max_input + max_output
    return None


def _charged_tokens(call, reservation):
    """Input + output for one call: measured usage when both counters
    are ints, otherwise the freeze reservation (which may be None)."""
    input_tokens, output_tokens = call.get("input_tokens"), call.get("output_tokens")
    if type(input_tokens) is int and type(output_tokens) is int:
        return input_tokens + output_tokens
    return reservation


def campaign_setup_line(store):
    """The measured campaign-setup line (Amendment 1 R-A2).

    Construction calls are the calls whose identity purpose is
    "campaign_setup". Each is charged input + output when both are
    known, otherwise its freeze reservation; if any such call has
    unknown usage and no freeze config is available the line's tokens
    are None rather than fabricated. Construction completions are the
    records in the "campaign_setups" stream (one per frozen setup,
    keyed by setup_key). A store with no construction at all returns
    zeros and an empty per-task mapping, never an error."""
    reservation = _freeze_reservation(store)
    per_task, total, unknown = {}, 0, False
    setup_calls = [c for c in store.events("calls") if c.get("purpose") == "campaign_setup"]
    for call in setup_calls:
        charged = _charged_tokens(call, reservation)
        task_id = call.get("task_id")
        if charged is None:
            unknown = True
            per_task[task_id] = None
        elif task_id not in per_task:
            per_task[task_id] = charged
            total += charged
        elif per_task[task_id] is not None:
            per_task[task_id] += charged
            total += charged
    return {"tokens": None if unknown else total, "calls": len(setup_calls),
            "per_task": per_task,
            "construction_records": len(store.events("campaign_setups"))}


def arm_token_totals(store, *, setup_share=False):
    """Charged tokens per arm over scored calls only.

    Calls with purpose "campaign_setup" are construction, never scored,
    and are excluded here. With setup_share=True the symmetric R-A2
    treatment applies: each task's setup tokens are added once to each
    Spec Kit arm ("spec_kit", "spec_kit_aee" and "spec_kit_aee_authored"
    carry the same per-task setup amount); the baseline arm is
    untouched. An arm whose scored calls (or, when shared, the setup
    line) contain unknown usage with no freeze reservation to charge
    reports None, never a guess."""
    reservation = _freeze_reservation(store)
    arms = {}
    for call in store.events("calls"):
        if call.get("purpose") == "campaign_setup":
            continue
        arm = call.get("arm")
        charged = _charged_tokens(call, reservation)
        if charged is None:
            arms[arm] = None
        elif arm not in arms:
            arms[arm] = charged
        elif arms[arm] is not None:
            arms[arm] += charged
    line = campaign_setup_line(store)
    if setup_share:
        for arm in ("spec_kit", "spec_kit_aee", "spec_kit_aee_authored"):
            if arm not in arms:
                continue
            if arms[arm] is None or line["tokens"] is None:
                arms[arm] = None
            else:
                arms[arm] += line["tokens"]
    return {"arms": arms, "setup_applied": bool(setup_share),
            "setup_tokens": line["tokens"]}


_PHASE_CATEGORIES = {"constitution": "setup", "specify": "specification",
                     "plan": "specification", "tasks": "specification",
                     "implement": "implementation", "converge": "assessment_and_repair",
                     "solve": "implementation"}


def _category_tokens(calls, reservation):
    """Charged-token split by category over every call, each call
    counted exactly once: a construction call (purpose
    "campaign_setup") counts to "setup" regardless of its phase,
    otherwise the phase decides, and an unknown phase is "other". A
    category containing an unchargeable unknown-usage call is None."""
    categories = {"setup": 0, "specification": 0, "implementation": 0,
                  "assessment_and_repair": 0, "other": 0}
    for call in calls:
        if call.get("purpose") == "campaign_setup":
            category = "setup"
        else:
            category = _PHASE_CATEGORIES.get(call.get("phase"), "other")
        charged = _charged_tokens(call, reservation)
        if charged is None:
            categories[category] = None
        elif categories[category] is not None:
            categories[category] += charged
    return categories


def ratio(n, d):
    return None if d == 0 or n is None else float(n/d)


def metrics(rows):
    n = len(rows)
    resolved = sum(r.get("resolved") is True for r in rows)
    costs = [r.get("cost") for r in rows]
    total = None if any(c is None for c in costs) else sum(costs, Decimal(0))
    durations = sorted(r["duration_seconds"] for r in rows if r.get("duration_seconds") is not None)
    return dict(attempts=n, resolved=resolved, resolved_rate=ratio(resolved, n),
                unknown_grades=sum(r.get("resolved") is None for r in rows),
                total_cost=float(total) if total is not None else None,
                cost_per_attempt=ratio(total, n), cost_per_resolved=ratio(total, resolved),
                cost_per_resolved_reason="no resolutions" if not resolved else ("unknown cost" if total is None else None),
                limit_hit_rate=ratio(sum(r.get("status") == "limit" for r in rows), n),
                repair_count=sum(r.get("repair_count", 0) for r in rows),
                tool_calls=sum(r.get("tool_calls", 0) for r in rows),
                latency_median=statistics.median(durations) if durations else None,
                latency_p95=durations[min(len(durations)-1, int(.95*len(durations)))] if durations else None,
                tokens={k: None if any(r[k] is None for r in rows) else sum(r[k] for r in rows) for k in TOKEN_FIELDS},
                false_acceptances=sum(r.get("assessment_outcome") in ("pass", "warn") and r.get("resolved") is False for r in rows),
                unnecessary_blocks=sum(r.get("assessment_outcome") not in (None, "pass", "warn") and r.get("resolved") is True for r in rows))


def difference(a, b):
    absolute = None if a is None or b is None else a-b
    return dict(absolute=absolute, percent=None if absolute is None or b == 0 else 100*absolute/b)


def paired_bootstrap(rows, left, right, samples=2000, seed=20260917):
    by_task = {}
    for row in rows:
        by_task.setdefault(row["task_id"], {}).setdefault(row["arm"], []).append(row)
    # Pair complete repetition sets only; publish excluded task count, never hide it.
    paired = {t: arms for t, arms in by_task.items() if left in arms and right in arms
              and {r["repeat"] for r in arms[left]} == {r["repeat"] for r in arms[right]}}
    keys = sorted(paired)
    fields = ("resolved_rate", "total_cost", "cost_per_attempt", "cost_per_resolved")
    result = {"paired_tasks": len(keys), "excluded_tasks": len(by_task)-len(keys), "samples": samples}
    if not keys:
        return {**result, "intervals": None}
    rng, draws = random.Random(seed), {f: [] for f in fields}
    for _ in range(samples):
        sampled = rng.choices(keys, k=len(keys))
        lm = metrics([r for t in sampled for r in paired[t][left]])
        rm = metrics([r for t in sampled for r in paired[t][right]])
        for field in fields:
            if lm[field] is not None and rm[field] is not None:
                draws[field].append(lm[field]-rm[field])
    result["intervals"] = {}
    for field, values in draws.items():
        values.sort()
        result["intervals"][field] = {"low": values[int(.025*len(values))] if values else None,
                                      "high": values[min(len(values)-1, int(.975*len(values)))] if values else None,
                                      "defined_samples": len(values)}
    return result


def aggregate(store, *, synthetic=False):
    # Reading the streams verifies their hash chains; a broken chain raises.
    streams = {name: store.verify_stream(name)
               for name in ("attempts", "calls", "grades", "budget")}
    latest = {r["attempt_id"]: r for r in store.events("attempts")}
    grades, unverified_grades = {}, []
    for grade in store.events("grades"):
        if grade["attempt_id"] in grades and grades[grade["attempt_id"]] != grade:
            raise ValueError("multiple differing grades; select an explicit analysis version")
        grades[grade["attempt_id"]] = grade
    # Grades with no bound grader artifact never reach the numerator: they
    # are excluded (the attempt's grade becomes unknown) and disclosed.
    for attempt_id, grade in list(grades.items()):
        if not artifact_bound(store, grade):
            unverified_grades.append(attempt_id)
            del grades[attempt_id]
    calls = unique_calls(store.events("calls"))
    reservations = {e["call_id"]: e for e in store.events("budget")}
    rows = []
    for attempt in latest.values():
        usage = [c for c in calls if c["attempt_id"] == attempt["attempt_id"]]
        # No calls means measured zero model usage for a failed pre-call attempt.
        totals = {k: None if any(c[k] is None for c in usage) else sum(c[k] for c in usage) for k in TOKEN_FIELDS}
        charge = None if any(c["cost"] is None for c in usage) else sum((Decimal(c["cost"]) for c in usage), Decimal(0))
        if any(e["attempt_id"] == attempt["attempt_id"] and e["status"] == "reserved" for e in reservations.values()):
            charge = None
            totals = dict.fromkeys(TOKEN_FIELDS, None)
        rows.append({**attempt, **totals, "cost": charge,
                     "resolved": grades.get(attempt["attempt_id"], {}).get("resolved")})
    # Arms observed in the store beyond the pilot set (Study L's
    # authored arm) are reported as their own arm, never pooled into
    # another arm's line; a three-arm store reports exactly as before.
    observed_arms = list(ARMS) + sorted({r["arm"] for r in rows} - set(ARMS))
    arms = {arm: metrics([r for r in rows if r["arm"] == arm]) for arm in observed_arms}
    comparisons = {}
    pairs = [("spec_kit", "baseline"), ("spec_kit_aee", "baseline"),
             ("spec_kit_aee", "spec_kit")]
    for extra in observed_arms:
        if extra not in ARMS:
            # The C-2 contrast first: an extra arm is compared
            # against each pilot arm, the pre-existing-verifier arm
            # included, never silently dropped from the report.
            pairs += [(extra, "baseline"), (extra, "spec_kit"),
                      (extra, "spec_kit_aee")]
    for a, b in pairs:
        comparisons[f"{a}_vs_{b}"] = {"differences": {k: difference(arms[a][k], arms[b][k])
            for k in ("resolved_rate", "total_cost", "cost_per_attempt", "cost_per_resolved")},
            "task_cluster_bootstrap": paired_bootstrap(rows, a, b)}
    frozen = read_json(store.root/"freeze.json") if (store.root/"freeze.json").exists() else None
    unattempted = [s["attempt_id"] for s in frozen["schedule"] if s["attempt_id"] not in latest] if frozen else []
    # Amendment 1 R-A2: campaign setup is a measured line once any
    # construction happened; a construction-free store keeps the
    # historical unattributable setup_cost exactly.
    setup_line = campaign_setup_line(store)
    if setup_line["calls"] > 0 or setup_line["construction_records"] > 0:
        setup_cost = setup_line["tokens"]
        setup_cost_reason = ("campaign construction tokens charged to the setup line "
                             "(calls with purpose campaign_setup); controller session "
                             "usage and human time excluded")
    else:
        setup_cost = None
        setup_cost_reason = "controller session usage and human time not attributable"
    return {"status": "synthetic_fixture" if synthetic else ("not_run" if not rows else "observed"),
            "unattempted_ids": unattempted, "unattempted_count": len(unattempted),
            "integrity": {"streams": streams, "verified_grades": len(grades),
                          "unverified_grade_attempts": sorted(unverified_grades)},
            "archived_runs": archived_runs(store),
            "cost_basis": "list_price_estimate", "currency": "USD", "arms": arms,
            "comparisons": comparisons, "setup_cost": setup_cost,
            "setup_cost_reason": setup_cost_reason,
            "campaign_setup": setup_line,
            "category_tokens": _category_tokens(calls, _freeze_reservation(store)),
            "amortized_cost": None, "amortized_cost_reason": "requires measured setup cost and declared reuse count"}


def article_table(report):
    lines = [f"Status: **{report['status']}**", "", "| Arm | Attempts | Resolved | Cost (USD estimate) | Cost / resolved |",
             "|---|---:|---:|---:|---:|"]
    def show(x):
        return "undefined" if x is None else str(round(x, 6)) if isinstance(x, float) else str(x)
    for arm, m in report["arms"].items():
        lines.append(f"| {arm} | {m['attempts']} | {m['resolved']} | {show(m['total_cost'])} | {show(m['cost_per_resolved'])} |")
    archived = report.get("archived_runs") or {}
    if archived.get("count"):
        lines += ["", f"Archived prior runs disclosed: {archived['count']} "
                      f"({archived['attempts']} attempts) excluded from the denominators above."]
    unverified = (report.get("integrity") or {}).get("unverified_grade_attempts") or []
    if unverified:
        lines += ["", f"Grades excluded as unverified (no bound grader artifact): {len(unverified)}."]
    return "\n".join(lines)+"\n"
