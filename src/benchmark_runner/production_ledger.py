"""Production tranche/cap hard stops, preservation, blinding, capture.

This is the machinery Leg 3 of the 2026-12-12 pre-spend gates found
absent: ``budget_guard`` only reports, defaults to no cap, and charges
actual call usage rather than censored ceiling charges, so nothing
refused an attempt that could breach a wave line, a tranche, or the
41,000,000-token program cap; and no bundle/blinding store or
capture-audit code existed at all.

What this module is, and is not:

- **A pre-spend guard, not a watcher.** ``ProductionLedger`` must
  reserve an attempt's full ceiling (or an extra's full maximum)
  *before* any call. A reservation that could breach the wave,
  tranche, or program cap raises :class:`HardStop` and is not
  recorded as admitted. A cap already reached ends enrollment in
  that scope (registration section 2.8; Amendment 1 B-14.3, read per
  tranche). Polling after spend is not a hard stop and is not offered
  here as one.
- **Censored charges count at the ceiling.** A ceiling-censored
  attempt charges its ceiling, never its lower measured native
  tokens (Wave L-0: 1,250,000 charged, 963,828 measured inside it).
  Measured tokens are recorded beside the charge, never added to it
  and never substituted for it.
- **No invented allocation.** Whether the seed draws Tranche 1, what
  the post-registration overhead total is (B-14.1: metered from
  registration forward, counted against the cap, unmetered said and
  never back-filled), what the throughput probe actually spent, and
  which line smoke/unfiled extras draw were all unruled on the
  record read 2026-12-12. Owner Decision 23 (2026-12-12 14:26 ET)
  then ruled the allocation -- seed in Tranche 1, smoke/unfiled from
  hard-cap headroom, overhead actuals only -- and
  :func:`decision_23_allocation` encodes exactly that ruling. The
  overhead and probe actuals are still never defaulted or estimated:
  they are explicit inputs or construction fails closed.
- **No headroom is handled by refusing, not shrinking.** Tranche 2
  at all-ceiling charges is exactly 88 x 250,000 = 22,000,000, the
  whole tranche. ``ensure_plan_fits`` checks a whole enrollment plan
  and raises with the shortfall; it never returns a reduced attempt
  count. Enrollment never silently shrinks (automated-now amendment
  section 5); a projection exceeding a tranche or the cap stops and
  returns to the owner.
- **Local store only.** Preservation and blinded bundles are written
  under caller-named local roots. Nothing here serves a model, spends
  a token, contacts a machine, or deletes anything: bundle stores
  refuse overwrite, and deletion is refused outright (Decisions 15
  and 21: nothing deleted until an archive destination is defined
  and verified; that destination is not this module's to invent).

Runner wiring (landed in the integration pass): a declared
production config makes ``runner.py`` call, before each attempt's
started event,::

    ledger.reserve_attempt(attempt_id, wave, ceiling_tokens,
                           tripwire_store=store, identity=identity)

and one after it ends, ``ledger.settle(attempt_id, ...)``. A
:class:`HardStop` reason contains "campaign budget", so the existing
``tripwires.classify_halt("limit", reason)`` maps it to
``premise_equipment`` / ``campaign_budget_exceeded`` and
``behavior_for`` halts the study; when ``tripwire_store`` is passed
the tripwire is recorded through ``tripwires.record_tripwire`` before
the exception propagates.

Capture: B-6.1 audits completeness against a denominator the
instrumentation does not control (git/pull-request records: merged
PRs and tagged delivery commits), never the hooks' own count; a
discrepancy above 2% is investigated and reported, and below 95%
affected verdicts are UNMEASURED (instrumentation). Leg 3 noted that
"merged PRs" cannot be the production denominator as written, since
contamination rules keep each arm on its own frozen copy with nothing
merged to a shared trunk. This module implements the registered
arithmetic and the registered source restriction, and takes the
independent event set from the caller. Owner Decision 43
(2026-12-13) then ruled the production denominator before outcomes:
all scheduled scored attempts in the frozen wave, model-limited
terminal and not accepted, an unfiled started attempt missing and
halting, smokes separate -- :func:`reconcile_scheduled_capture`.
"""
from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

from .arms import ALL_ARMS
from .store import Store, canonical, read_json, sha, utc, write_json
from .tripwires import record_tripwire
from .verified_write import write_bytes_verified

# Registered figures (automated-now amendment section 5; Decision 4).
# These are the only token numbers this module knows: every balance,
# wave line, and allocation comes from the caller's ruled config.
PROGRAM_CAP_TOKENS = 41_000_000
TRANCHE_CAPS = {"tranche1": 19_000_000, "tranche2": 22_000_000}

PROGRAM_ONLY = "program_only"
OUTSIDE_PROGRAM = "outside_program"

# Extras are real spend against the cap whatever they are called.
EXTRA_KINDS = ("smoke", "unfiled", "diagnostic", "equipment_retry", "overhead",
               "probe", "analysis", "other_extra")

_OPENING_LINES = ("seed", "overhead", "probe")
_CONFIG_KEYS = {"ruling_id", "program_cap", "tranche_caps", "wave_caps",
                "wave_tranche", "extras_allocation", *_OPENING_LINES}
_OPTIONAL_CONFIG_KEYS = {"opening_charges"}

_STREAM = "production_ledger"


class LedgerError(ValueError):
    """A config, ledger, bundle, or capture input that fails closed."""


class HardStop(RuntimeError):
    """A reservation refused, or a recorded charge, at/over a cap.

    ``scope`` names the binding line (``wave:<name>``, a tranche, or
    ``program``), ``cap``/``committed``/``requested`` carry the exact
    arithmetic, and ``recorded`` is True only when spend that already
    happened was written to the ledger before the stop was raised --
    a ledger that refuses to record real spend would undercount.
    """

    def __init__(self, scope, cap, committed, requested, *, recorded=False):
        self.scope, self.cap = scope, cap
        self.committed, self.requested = committed, requested
        self.recorded = recorded
        # "campaign budget" is load-bearing: tripwires.classify_halt
        # maps a limit reason containing "budget" to
        # premise_equipment/campaign_budget_exceeded, which halts.
        super().__init__(
            f"campaign budget hard stop: {scope} cap {cap}, committed "
            f"{committed}, requested {requested}, "
            f"shortfall {committed + requested - cap}"
            + ("; spend recorded before the stop" if recorded else
               "; nothing admitted"))


def _tokens(value, name, *, positive=False):
    if type(value) is not int or value < 0 or (positive and value == 0):
        raise LedgerError(
            f"{name} must be a {'positive' if positive else 'nonnegative'} "
            f"integer token count, got {value!r}")
    return value


def _name(value, what):
    if not isinstance(value, str) or not value.strip():
        raise LedgerError(f"{what} must be a nonempty string")
    return value


def validate_allocation_config(config):
    """Validate a ruled allocation config; fail closed on any gap.

    Required, with no defaults: ``ruling_id`` (the record the
    allocation comes from), the registered ``program_cap`` and
    ``tranche_caps`` exactly, ``wave_caps`` and ``wave_tranche`` over
    the same waves, ``extras_allocation``, and each opening line
    (``seed``, ``overhead``, ``probe``) as
    ``{"tokens", "allocation", "basis"}``. Overhead and probe may not
    be allocated outside the program (B-14.1 counts overhead against
    the cap; B-5.1 charges the probe to the program); only the seed
    may be, and only if the config says so explicitly. Unknown keys
    are refused so a misspelled line cannot silently drop spend.
    """
    if not isinstance(config, dict):
        raise LedgerError("allocation config must be a dict")
    missing = sorted(_CONFIG_KEYS - set(config))
    unknown = sorted(set(config) - _CONFIG_KEYS - _OPTIONAL_CONFIG_KEYS)
    if missing:
        raise LedgerError(
            "allocation config is missing ruled lines "
            f"{missing}; seed, overhead, probe, and extras allocation "
            "are unruled on the record and are never defaulted or "
            "back-filled here")
    if unknown:
        raise LedgerError(f"allocation config has unknown keys {unknown}")
    _name(config["ruling_id"], "ruling_id")
    if config["program_cap"] != PROGRAM_CAP_TOKENS:
        raise LedgerError(
            f"program_cap must be the registered {PROGRAM_CAP_TOKENS}, "
            f"got {config['program_cap']!r}")
    if config["tranche_caps"] != TRANCHE_CAPS:
        raise LedgerError(
            f"tranche_caps must be the registered {TRANCHE_CAPS}, "
            f"got {config['tranche_caps']!r}")
    wave_caps, wave_tranche = config["wave_caps"], config["wave_tranche"]
    if not isinstance(wave_caps, dict) or not wave_caps:
        raise LedgerError("wave_caps must name at least one wave line")
    if not isinstance(wave_tranche, dict) or set(wave_tranche) != set(wave_caps):
        raise LedgerError("wave_tranche must cover exactly the wave_caps waves")
    for wave, cap in wave_caps.items():
        _name(wave, "wave name")
        _tokens(cap, f"wave_caps[{wave!r}]", positive=True)
        tranche = wave_tranche[wave]
        if tranche not in TRANCHE_CAPS:
            raise LedgerError(f"wave {wave!r} names unknown tranche {tranche!r}")
        if cap > TRANCHE_CAPS[tranche]:
            raise LedgerError(
                f"wave {wave!r} cap {cap} exceeds its tranche "
                f"{tranche} cap {TRANCHE_CAPS[tranche]}")
    allocations = set(TRANCHE_CAPS) | {PROGRAM_ONLY}
    if config["extras_allocation"] not in allocations:
        raise LedgerError(
            "extras_allocation must be a tranche or program_only; "
            "smoke/unfiled/retry spend always counts against the cap")
    for line in _OPENING_LINES:
        entry = config[line]
        if not isinstance(entry, dict) or set(entry) not in (
                {"tokens", "allocation", "basis"},
                {"tokens", "allocation", "basis", "measurement"}):
            raise LedgerError(
                f"{line} must be exactly {{tokens, allocation, basis}} "
                "plus optional measurement; an unrecorded total is said "
                "and ruled on, never estimated")
        _tokens(entry["tokens"], f"{line}.tokens")
        _name(entry["basis"], f"{line}.basis")
        if "measurement" in entry and not (
                line == "overhead" and entry["measurement"] == "UNMEASURED"
                and entry["tokens"] == 0):
            raise LedgerError(
                "measurement is only overhead UNMEASURED with zero recorded "
                "tokens; it is never a zero actual or an estimate")
        allowed = allocations | ({OUTSIDE_PROGRAM} if line == "seed" else set())
        if entry["allocation"] not in allowed:
            raise LedgerError(
                f"{line}.allocation {entry['allocation']!r} is not one of "
                f"{sorted(allowed)}")
    charges = config.get("opening_charges", [])
    if not isinstance(charges, list):
        raise LedgerError("opening_charges must be a list")
    seen = set()
    for charge in charges:
        if not isinstance(charge, dict) or set(charge) != {
                "id", "kind", "tokens", "allocation", "wave", "basis", "censored"}:
            raise LedgerError("each opening charge must name id, kind, tokens, "
                              "allocation, wave, basis, and censored")
        _name(charge["id"], "opening charge id"); _name(charge["kind"], "opening charge kind")
        _name(charge["basis"], "opening charge basis")
        _tokens(charge["tokens"], "opening charge tokens", positive=True)
        if charge["id"] in seen or charge["allocation"] not in allocations \
                or type(charge["censored"]) is not bool:
            raise LedgerError("opening charges need unique ids, a cap allocation, "
                              "and boolean censored")
        seen.add(charge["id"])
        if charge["wave"] is not None and (
                charge["wave"] not in wave_caps
                or wave_tranche[charge["wave"]] != charge["allocation"]):
            raise LedgerError("opening charge wave must exist and match its tranche")
    return config



DECISION_23_RULING_ID = ("Owner Decision 23, 2026-12-12 14:26 ET: seed in "
                         "Tranche 1, smoke/unfiled from hard-cap headroom, "
                         "overhead actuals only")
SEED_TOKENS = 2_850_000
PROBE_SUBCAP_TOKENS = 300_000


def decision_23_allocation(*, overhead_actual_tokens=None, overhead_basis=None,
                           probe_actual_tokens=None, probe_basis=None):
    """The ruled allocation config, from Leg 3's recorded figures.

    Decision 23 (2026-12-12 14:26 ET), line by line:

    - **Seed in Tranche 1**: 2,850,000, DEL-PROG-90DAY-001,
      ``estimated:true`` in its source and never back-filled. The
      estimate is the recorded line; the ruling places it, it does
      not re-measure it.
    - **Smoke/unfiled from hard-cap headroom**:
      ``extras_allocation`` is ``program_only``, so extras reserved
      through :meth:`ProductionLedger.reserve_extra` (with no wave
      named) count against the 41,000,000 program cap and against
      no tranche -- in particular not Tranche 2, whose 88 scored
      attempts at the 250,000 ceiling are its entire 22,000,000.
      The ledger has one extras line, so any other extra kind
      reserved the same way (equipment retry, analysis) also draws
      hard-cap headroom; Decision 23 names smoke/unfiled, and a
      different line for another kind would need its own ruling and
      machinery, not a silent exception here.
    - **Overhead actuals only**: post-registration overhead (U) was
      unrecorded on the Leg 3 record. It is an explicit actual input
      with its basis, or this refuses; no estimate, default, or
      back-fill is supplied, and 0 is accepted only as a stated
      actual with a basis that says so.
    - **Probe as the records state it**: a 300,000 sub-cap inside the
      total, actual omitted from the ledger records Leg 3 read. The
      actual is likewise an explicit input, refused above the
      sub-cap; the sub-cap itself is never charged as spend.

    Overhead and probe are ``program_only``: B-14.1 counts overhead
    against the cap and the probe sub-cap sits inside the total, and
    Decision 23 names a tranche only for the seed. Wave lines are
    the scored ceilings, not planning figures (L-A 40 x 250,000 =
    10,000,000 against 9,350,000 planning; L-B the remaining 48 =
    12,000,000; together Tranche 2 exactly), plus the recorded
    1,870,000 L-0 line in Tranche 1. Study P is deliberately absent
    -- its shape was inconsistent on the record (12,100,000 vs
    12,000,000) and P1/P2 have no harness identity -- so a P freeze
    fails closed on the unnamed wave. Prior spend (L-0 filed
    1,250,000 censored, unfiled 30,250, exact smoke 285,819
    (97,122+93,543+95,154), diagnostic 148) is seeded by
    :func:`decision_26_allocation`, not this historical Decision 23
    constructor.
    """
    if overhead_actual_tokens is None or overhead_basis is None:
        raise LedgerError(
            "Decision 23 overhead is actuals only: overhead_actual_tokens "
            "and overhead_basis are required explicit inputs; unknown U "
            "is never estimated, defaulted, or back-filled")
    if probe_actual_tokens is None or probe_basis is None:
        raise LedgerError(
            "probe_actual_tokens and probe_basis are required: the records "
            "state a 300,000 sub-cap and omit the actual, and neither the "
            "sub-cap nor zero is charged in its place")
    _tokens(overhead_actual_tokens, "overhead_actual_tokens")
    _tokens(probe_actual_tokens, "probe_actual_tokens")
    if probe_actual_tokens > PROBE_SUBCAP_TOKENS:
        raise LedgerError(
            f"probe actual {probe_actual_tokens} exceeds the registered "
            f"{PROBE_SUBCAP_TOKENS} sub-cap; that is a breach to rule on, "
            "not a config to build")
    return validate_allocation_config({
        "ruling_id": DECISION_23_RULING_ID,
        "program_cap": PROGRAM_CAP_TOKENS,
        "tranche_caps": dict(TRANCHE_CAPS),
        "wave_caps": {"L-0": 1_870_000, "L-A": 10_000_000, "L-B": 12_000_000},
        "wave_tranche": {"L-0": "tranche1", "L-A": "tranche2", "L-B": "tranche2"},
        "extras_allocation": PROGRAM_ONLY,
        "seed": {"tokens": SEED_TOKENS, "allocation": "tranche1",
                 "basis": "DEL-PROG-90DAY-001, estimated:true, never "
                          "back-filled (Leg 3, 2026-12-12); Decision 23 "
                          "places the seed in Tranche 1"},
        "overhead": {"tokens": overhead_actual_tokens,
                     "allocation": PROGRAM_ONLY,
                     "basis": _name(overhead_basis, "overhead_basis")},
        "probe": {"tokens": probe_actual_tokens, "allocation": PROGRAM_ONLY,
                  "basis": _name(probe_basis, "probe_basis")},
    })

DECISION_26_RULING_ID = ("Owner Decision 26, 2026-12-12 15:29 ET: upper "
                         "bounds charged, overhead U UNMEASURED; hard cap "
                         "governs recorded spend with disclosure")


def decision_26_allocation():
    """Decision 23 allocation with Decision 26 opening charges.

    Probe 193,956 is the ruled upper-bound policy charge, not an
    exact actual. Overhead carries zero *recorded* tokens and
    measurement UNMEASURED; cap compliance therefore speaks only to
    recorded spend. Smoke, unfiled, and diagnostic extras are exact
    and program-only, so Tranche 2 scored headroom is untouched.
    """
    charge = lambda id, kind, tokens, allocation, wave, basis, censored=False: {
        "id": id, "kind": kind, "tokens": tokens, "allocation": allocation,
        "wave": wave, "basis": basis, "censored": censored}
    return validate_allocation_config({
        "ruling_id": DECISION_26_RULING_ID,
        "program_cap": PROGRAM_CAP_TOKENS, "tranche_caps": dict(TRANCHE_CAPS),
        "wave_caps": {"L-0": 1_870_000, "L-A": 10_000_000, "L-B": 12_000_000},
        "wave_tranche": {"L-0": "tranche1", "L-A": "tranche2", "L-B": "tranche2"},
        "extras_allocation": PROGRAM_ONLY,
        "seed": {"tokens": SEED_TOKENS, "allocation": "tranche1",
                 "basis": "DEL-PROG-90DAY-001, estimated:true, never back-filled; Decision 23"},
        "overhead": {"tokens": 0, "allocation": PROGRAM_ONLY,
                     "measurement": "UNMEASURED",
                     "basis": "Decision 26: post-registration overhead U unmetered and unbounded; zero recorded tokens is not a zero actual"},
        "probe": {"tokens": 193_956, "allocation": PROGRAM_ONLY,
                  "basis": "Decision 26 upper-bound policy charge: recorded 171,240 + 36 unrecorded calls x 631; not an exact actual"},
        "opening_charges": [
            charge("opening:L-0-filed", "attempt", 1_250_000, "tranche1", "L-0",
                   "Wave L-0 5 filed ceiling-censored attempts", True),
            charge("opening:L-0-smoke", "smoke", 285_819, PROGRAM_ONLY, None,
                   "Exact real-smoke attempts 97,122+93,543+95,154 (gate C)"),
            charge("opening:L-0-unfiled", "unfiled", 30_250, PROGRAM_ONLY, None,
                   "Exact Wave L-0 unfiled spend (gate C)"),
            charge("opening:L-0-diagnostic", "diagnostic", 148, PROGRAM_ONLY, None,
                   "Exact usage-shape diagnostic, 74+74 (gate C)"),
        ],
    })

class ProductionLedger:
    """Reservations and charges against wave, tranche, and program caps.

    Committed tokens in a scope are opening lines allocated there,
    plus settled/recorded charges, plus active reservations at their
    full ceiling. A reservation is admitted only if every scope it
    draws stays at or under its cap with the reservation included --
    exactly at the cap is admitted (Tranche 2 all-ceiling is exactly
    its cap), and the next token in that scope is refused.

    With ``root`` the ledger is an append-only hash-chained stream in
    a local :class:`~benchmark_runner.store.Store`, bound to the
    config's SHA-256: reopening under a different allocation config
    is refused, because a balance is only meaningful under the
    ruling that produced it. Without ``root`` it is in-memory, for
    plan checks and tests.
    """

    def __init__(self, config, root=None):
        self.config = validate_allocation_config(config)
        self.config_sha256 = sha(canonical(self.config))
        self._entries = {}   # id -> entry dict (latest state)
        self._store = Store(root) if root is not None else None
        for line in _OPENING_LINES:
            entry = self.config[line]
            self._entries[f"opening:{line}"] = self._entry(
                f"opening:{line}", line, entry["tokens"],
                allocation=entry["allocation"], status="charged",
                basis=entry["basis"],
                **({"measurement": entry["measurement"]} if "measurement" in entry else {}))
        for charge in self.config.get("opening_charges", []):
            self._entries[charge["id"]] = self._entry(
                charge["id"], charge["kind"], charge["tokens"], wave=charge["wave"],
                allocation=charge["allocation"], status="charged",
                basis=charge["basis"], censored=charge["censored"])
        if self._store is not None:
            events = self._store.events(_STREAM)
            if not events:
                self._store.append(_STREAM, {
                    "event": "opened", "ruling_id": self.config["ruling_id"],
                    "config_sha256": self.config_sha256, "timestamp": utc()})
            else:
                opened = events[0]
                if opened.get("config_sha256") != self.config_sha256:
                    raise LedgerError(
                        "ledger store was opened under a different "
                        "allocation config; balances do not transfer "
                        "between rulings")
                for event in events[1:]:
                    self._apply(event)

    # -- entry bookkeeping ------------------------------------------------

    def _entry(self, entry_id, kind, tokens, *, wave=None, allocation=None,
               status, **extra):
        if wave is not None and allocation is None:
            allocation = self.config["wave_tranche"][wave]
        return {"id": entry_id, "kind": kind, "tokens": tokens,
                "wave": wave, "allocation": allocation, "status": status,
                **extra}

    def _apply(self, event):
        if event.get("event") not in ("reserved", "charged", "settled"):
            raise LedgerError(f"unknown ledger event {event.get('event')!r}")
        entry = event["entry"]
        if event["event"] == "settled" and entry["id"] not in self._entries:
            raise LedgerError(f"settlement for unknown reservation {entry['id']!r}")
        self._entries[entry["id"]] = entry

    def _record(self, event_name, entry):
        if self._store is not None:
            self._store.append(_STREAM, {"event": event_name, "entry": entry,
                                         "timestamp": utc()})
        self._entries[entry["id"]] = entry
        return dict(entry)

    def entries(self):
        return [dict(e) for e in self._entries.values()]

    # -- arithmetic --------------------------------------------------------

    def _scopes(self, wave, allocation):
        """(scope, cap) pairs an entry in this wave/allocation draws."""
        scopes = []
        if wave is not None:
            scopes.append((f"wave:{wave}", self.config["wave_caps"][wave]))
        if allocation in TRANCHE_CAPS:
            scopes.append((allocation, TRANCHE_CAPS[allocation]))
        if allocation != OUTSIDE_PROGRAM:
            scopes.append(("program", PROGRAM_CAP_TOKENS))
        return scopes

    def _in_scope(self, entry, scope):
        if scope.startswith("wave:"):
            return entry["wave"] == scope[5:]
        if scope == "program":
            return entry["allocation"] != OUTSIDE_PROGRAM
        return entry["allocation"] == scope

    def committed(self, scope):
        """Opening + charges + active reservations in one scope."""
        return sum(e["tokens"] for e in self._entries.values()
                   if self._in_scope(e, scope))

    def totals(self):
        """Committed/cap/headroom for every wave, tranche, and program."""
        scopes = [(f"wave:{w}", c) for w, c in sorted(self.config["wave_caps"].items())]
        scopes += sorted(TRANCHE_CAPS.items()) + [("program", PROGRAM_CAP_TOKENS)]
        return {scope: {"committed": self.committed(scope), "cap": cap,
                        "headroom": cap - self.committed(scope),
                        "cap_reached": self.committed(scope) >= cap}
                for scope, cap in scopes}

    def _breach(self, wave, allocation, tokens):
        for scope, cap in self._scopes(wave, allocation):
            committed = self.committed(scope)
            if committed + tokens > cap:
                return HardStop(scope, cap, committed, tokens)
        return None

    # -- the guard ----------------------------------------------------------

    def recorded_spend_disclosure(self):
        """Cap scope disclosure that must travel with ledger totals."""
        unmeasured = self.config["overhead"].get("measurement") == "UNMEASURED"
        return {"program_cap_scope": "recorded spend" if unmeasured else "program spend",
                "overhead_measurement": "UNMEASURED" if unmeasured else "recorded",
                "establishes_total_including_overhead": not unmeasured}

    def ensure_plan_fits(self, wave, attempt_count, ceiling_tokens,
                         extras_reserve_tokens=0):
        """Check a whole enrollment plan; raise, never shrink it.

        Scored attempts draw the wave, its tranche, and the program.
        The extras reserve draws the ruled ``extras_allocation`` with
        no wave named (Decision 47): program-only smoke therefore
        counts against the program cap only, never the wave or
        Tranche 2.  Scopes are summed before checking, so scored plus
        extras cannot jointly breach the program cap.  Returns the
        arithmetic on a fit; raises :class:`HardStop` otherwise.
        """
        if wave not in self.config["wave_caps"]:
            raise LedgerError(f"unknown wave {wave!r}")
        _tokens(attempt_count, "attempt_count", positive=True)
        _tokens(ceiling_tokens, "ceiling_tokens", positive=True)
        _tokens(extras_reserve_tokens, "extras_reserve_tokens")
        scored = attempt_count * ceiling_tokens
        planned = {}
        for scope, cap in self._scopes(wave, self.config["wave_tranche"][wave]):
            planned[scope] = [cap, scored]
        for scope, cap in self._scopes(None, self.config["extras_allocation"]):
            planned.setdefault(scope, [cap, 0])[1] += extras_reserve_tokens
        for scope, (cap, tokens) in planned.items():
            committed = self.committed(scope)
            if committed + tokens > cap:
                raise HardStop(scope, cap, committed, tokens)
        return {"wave": wave, "attempt_count": attempt_count,
                "ceiling_tokens": ceiling_tokens,
                "extras_reserve_tokens": extras_reserve_tokens,
                "extras_allocation": self.config["extras_allocation"],
                "scored_tokens": scored,
                "planned_tokens": scored + extras_reserve_tokens,
                "planned_by_scope": {k: v[1] for k, v in planned.items()}}

    def reserve_attempt(self, attempt_id, wave, ceiling_tokens, *,
                        tripwire_store=None, identity=None):
        """Admit one attempt at its full ceiling, or hard-stop.

        This is the pre-call guard: it reserves the worst case, so an
        admitted attempt cannot breach a cap however it censors. On
        refusal, a tripwire is recorded first when a store is given.
        """
        _name(attempt_id, "attempt_id")
        if wave not in self.config["wave_caps"]:
            raise LedgerError(f"unknown wave {wave!r}")
        _tokens(ceiling_tokens, "ceiling_tokens", positive=True)
        if attempt_id in self._entries:
            raise LedgerError(f"attempt {attempt_id!r} is already in the ledger")
        breach = self._breach(wave, self.config["wave_tranche"][wave],
                              ceiling_tokens)
        if breach:
            if tripwire_store is not None:
                record_tripwire(tripwire_store,
                                identity or {"attempt_id": attempt_id},
                                "limit", str(breach))
            raise breach
        return self._record("reserved", self._entry(
            attempt_id, "attempt", ceiling_tokens, wave=wave,
            status="reserved", ceiling_tokens=ceiling_tokens))

    def reserve_extra(self, extra_id, kind, max_tokens, *, wave=None,
                      tripwire_store=None, identity=None):
        """Admit smoke/unfiled/retry/overhead spend at its maximum.

        Extras draw the config's ruled ``extras_allocation`` -- the
        allocation Leg 3 found missing for Tranche 2's zero headroom.
        A ``wave``, when named, also draws that wave line, whatever
        tranche the extras allocation names; unnamed extras draw no
        wave line. Refusal is the same hard stop as an attempt's.
        """
        _name(extra_id, "extra_id")
        if kind not in EXTRA_KINDS:
            raise LedgerError(f"extra kind must be one of {EXTRA_KINDS}")
        _tokens(max_tokens, "max_tokens", positive=True)
        if wave is not None and wave not in self.config["wave_caps"]:
            raise LedgerError(f"unknown wave {wave!r}")
        if extra_id in self._entries:
            raise LedgerError(f"extra {extra_id!r} is already in the ledger")
        allocation = self.config["extras_allocation"]
        breach = self._breach(wave, allocation, max_tokens)
        if breach:
            if tripwire_store is not None:
                record_tripwire(tripwire_store,
                                identity or {"attempt_id": extra_id},
                                "limit", str(breach))
            raise breach
        return self._record("reserved", self._entry(
            extra_id, kind, max_tokens, wave=wave, allocation=allocation,
            status="reserved", ceiling_tokens=max_tokens))

    def settle(self, reservation_id, *, censored=False, actual_tokens=None):
        """Settle a reservation: censored at ceiling, else at actual.

        A censored attempt charges its full ceiling; ``actual_tokens``
        (measured native) may be recorded beside it and changes
        nothing. An uncensored settlement requires the actual count
        -- unknown spend keeps its reservation, it is never released
        on a guess. An actual above the reserved ceiling is a bound
        violation and raises with the reservation still standing.
        """
        entry = self._entries.get(reservation_id)
        if entry is None or entry["status"] != "reserved":
            raise LedgerError(f"no active reservation {reservation_id!r}")
        if type(censored) is not bool:
            raise LedgerError("censored must be a boolean")
        if actual_tokens is not None:
            _tokens(actual_tokens, "actual_tokens")
            if actual_tokens > entry["ceiling_tokens"]:
                raise LedgerError(
                    f"actual {actual_tokens} exceeds the reserved ceiling "
                    f"{entry['ceiling_tokens']} for {reservation_id!r}; "
                    "bound violation, reservation stands")
        if not censored and actual_tokens is None:
            raise LedgerError(
                "uncensored settlement requires actual_tokens; unknown "
                "spend keeps its full reservation")
        settled = {**entry, "status": "charged", "censored": censored,
                   "measured_tokens": actual_tokens,
                   "tokens": entry["ceiling_tokens"] if censored else actual_tokens}
        return self._record("settled", settled)

    def record_charge(self, charge_id, kind, *, wave=None, allocation=None,
                      censored=False, ceiling_tokens=None, actual_tokens=None,
                      basis=None):
        """Record spend that already happened (for example Wave L-0).

        Censored charges require the ceiling and count at it;
        uncensored charges require the actual count. Allocation is
        the wave's tranche when a wave is named, else the explicit
        ``allocation`` -- one of the two is required, because an
        unallocated charge is exactly the missing-line failure this
        module exists to prevent. Spend that breaches a cap is
        written first and then raised as a :class:`HardStop` with
        ``recorded=True``: the ledger tells the truth, then stops.
        """
        _name(charge_id, "charge_id")
        _name(kind, "kind")
        if charge_id in self._entries:
            raise LedgerError(f"charge {charge_id!r} is already in the ledger")
        if wave is not None and wave not in self.config["wave_caps"]:
            raise LedgerError(f"unknown wave {wave!r}")
        if wave is None and allocation is None:
            raise LedgerError("a charge needs a wave or an explicit allocation")
        if allocation is not None and allocation not in (
                set(TRANCHE_CAPS) | {PROGRAM_ONLY}):
            raise LedgerError(f"unknown allocation {allocation!r}")
        if type(censored) is not bool:
            raise LedgerError("censored must be a boolean")
        if censored:
            if ceiling_tokens is None:
                raise LedgerError("a censored charge requires its ceiling")
            tokens = _tokens(ceiling_tokens, "ceiling_tokens", positive=True)
            if actual_tokens is not None:
                _tokens(actual_tokens, "actual_tokens")
                if actual_tokens > tokens:
                    raise LedgerError("measured tokens exceed the ceiling")
        else:
            if actual_tokens is None:
                raise LedgerError("an uncensored charge requires actual_tokens")
            tokens = _tokens(actual_tokens, "actual_tokens")
        entry = self._entry(charge_id, kind, tokens, wave=wave,
                            allocation=allocation, status="charged",
                            censored=censored, ceiling_tokens=ceiling_tokens,
                            measured_tokens=actual_tokens, basis=basis)
        breach = self._breach(wave, entry["allocation"], tokens)
        self._record("charged", entry)
        if breach:
            raise HardStop(breach.scope, breach.cap, breach.committed,
                           tokens, recorded=True)
        return dict(entry)


# -- preservation (amendment section 3) ------------------------------------

#: Every deliverable preserved exactly as produced: repository copy,
#: base commit, diff, transcripts/metering, test-oracle output, freeze
#: and harness identity, and hashes. The file items below plus the
#: identity fields of :func:`preserve_attempt` are that list, whole.
PRESERVED_ITEMS = ("repository_copy", "diff", "transcripts", "metering",
                   "oracle_output")

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")


def _bundle_dir(root, bundle_id):
    if not isinstance(bundle_id, str) or not _ID.fullmatch(bundle_id) \
            or bundle_id in (".", ".."):
        raise LedgerError(f"invalid bundle id {bundle_id!r}")
    return Path(root) / bundle_id


def _item_files(value, item):
    """{relative posix path: bytes} for one preserved item.

    Bytes, a file, or a directory tree (a repository copy). Symlinks
    fail closed: a link is not the thing it points at, and copying
    through one could preserve material outside the copy.
    """
    if isinstance(value, (bytes, bytearray)):
        return {item: bytes(value)}
    path = Path(value)
    if path.is_symlink() or not path.exists():
        raise LedgerError(f"preserved item {item!r} is missing or a symlink: {path}")
    if path.is_file():
        return {item: path.read_bytes()}
    files = {}
    for child in sorted(path.rglob("*")):
        if child.is_symlink():
            raise LedgerError(f"preserved item {item!r} contains a symlink: {child}")
        if child.is_file():
            files[child.relative_to(path).as_posix()] = child.read_bytes()
    if not files:
        raise LedgerError(f"preserved item {item!r} is an empty directory")
    return files


def _item_manifest(files):
    hashes = {name: {"sha256": sha(data), "bytes": len(data)}
              for name, data in sorted(files.items())}
    return {"files": hashes, "sha256": sha(canonical(hashes))}


def preserve_attempt(root, bundle_id, *, files, base_commit, freeze_id,
                     harness_identity):
    """Preserve one deliverable exactly, under a local root, once.

    ``files`` must carry exactly :data:`PRESERVED_ITEMS` (bytes, file
    paths, or a directory for the repository copy); the identity
    fields are required strings. Every file is SHA-256'd into a
    manifest whose own hash covers the items and identities. An
    existing bundle is refused, never overwritten or merged into;
    a failed write leaves the partial directory in place for the
    operator rather than deleting evidence.
    """
    if not isinstance(files, dict) or set(files) != set(PRESERVED_ITEMS):
        raise LedgerError(
            f"preserved files must be exactly {list(PRESERVED_ITEMS)}, "
            f"got {sorted(files) if isinstance(files, dict) else files!r}")
    for value, what in ((base_commit, "base_commit"), (freeze_id, "freeze_id"),
                        (harness_identity, "harness_identity")):
        _name(value, what)
    target = _bundle_dir(root, bundle_id)
    if target.exists():
        raise LedgerError(f"refusing to overwrite preserved bundle {target}")
    contents = {item: _item_files(files[item], item) for item in PRESERVED_ITEMS}
    target.mkdir(parents=True)
    items = {}
    for item, item_files in contents.items():
        for name, data in item_files.items():
            destination = target / item / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            if data:
                write_bytes_verified(destination, data)
            else:
                destination.write_bytes(b"")  # empty diff/output is a fact
        items[item] = _item_manifest(item_files)
    manifest = {"schema": "preserved-bundle-v1", "bundle_id": bundle_id,
                "base_commit": base_commit, "freeze_id": freeze_id,
                "harness_identity": harness_identity, "items": items,
                "preserved_at": utc()}
    manifest["manifest_sha256"] = sha(canonical(
        {k: v for k, v in manifest.items() if k != "preserved_at"}))
    write_json(target / "manifest.json", manifest, exclusive=True)
    return manifest


def verify_preserved(root, bundle_id):
    """Re-hash a preserved bundle against its manifest, both ways.

    Missing, altered, and extra files all fail: preservation that
    cannot be re-proved is not preservation, and an extra file in a
    sealed bundle is as much a finding as a missing one.
    """
    target = _bundle_dir(root, bundle_id)
    manifest = read_json(target / "manifest.json")
    expected = sha(canonical({k: v for k, v in manifest.items()
                              if k not in ("preserved_at", "manifest_sha256")}))
    if manifest.get("manifest_sha256") != expected:
        raise LedgerError(f"bundle {bundle_id!r} manifest hash mismatch")
    for item in PRESERVED_ITEMS:
        on_disk = {p.relative_to(target / item).as_posix(): p.read_bytes()
                   for p in sorted((target / item).rglob("*")) if p.is_file()}
        if _item_manifest(on_disk) != manifest["items"][item]:
            raise LedgerError(
                f"bundle {bundle_id!r} item {item!r} does not match its "
                "manifest (missing, altered, or extra files)")
    return manifest


def delete_bundle(root, bundle_id):
    """Always refused. Decision 24 defines the archive destination
    (GitHub release attachments), but gate-consumed evidence moves
    only after the checker amendment and a restore test; neither is
    this module's to assert, and nothing is deleted or moved here."""
    raise LedgerError(
        "bundle deletion is refused: Decision 24 archive (GitHub "
        "release attachments) requires the checker amendment and a "
        "restore test before evidence moves, and deletion is never "
        "this module's operation")


# -- blinded scoring bundles (B-7.1) ----------------------------------------

#: Hand-written source, conservatively. Documents, claims, plans,
#: logs, data, and generated artifacts are never in a scored bundle,
#: so anything not plainly source is dropped, not debated.
SOURCE_SUFFIXES = (".py", ".js", ".jsx", ".ts", ".tsx", ".c", ".h",
                   ".cc", ".cpp", ".hpp", ".rs", ".go", ".java", ".rb",
                   ".sh", ".sql", ".css", ".html")

_ARTIFACT_PARTS = {".specify", ".workflow", "specs", "claims", "plans",
                   "logs", "__pycache__", "node_modules", ".git"}
_FLOW_MARKERS = ("spec_kit", "spec-kit", "speckit", "aee", "baseline",
                 "authored", "claims", "phase")


def _scrub_arms(text):
    """Replace every arm identifier, uniformly for every arm.

    The same transform runs whatever produced the bundle, so the
    scrub itself carries no signal; a task statement that names a
    flow generically loses the name in all arms' bundles alike.
    Longest first, so ``spec_kit_aee_authored`` is not half-eaten by
    ``spec_kit``.
    """
    for arm in sorted(ALL_ARMS, key=len, reverse=True):
        text = re.sub(re.escape(arm), "neutral_flow", text, flags=re.IGNORECASE)
    return text


def _is_artifact(path):
    parts = PurePosixPath(path).parts
    return bool(_ARTIFACT_PARTS & set(parts)) or \
        PurePosixPath(path).suffix.lower() not in SOURCE_SUFFIXES


def normalize_diff(diff_text):
    """The B-7.1 normalized diff, mechanically.

    Unified diff over hand-written source files only: phase-artifact
    and non-source sections dropped whole, commit metadata before the
    first section dropped, ``index`` lines and ``---``/``+++``
    timestamps stripped, a path that would reveal the producing flow
    neutralized to ``neutral-<n><suffix>``, and arm identifiers
    scrubbed from what remains. An empty diff is a legitimate
    deliverable and normalizes to empty. Text that is not a
    ``diff --git`` unified diff fails closed rather than being
    passed through unexamined.
    """
    if not isinstance(diff_text, str):
        raise LedgerError("diff must be text")
    if not diff_text.strip():
        return {"diff": "", "kept_files": [], "dropped_files": 0}
    sections = re.split(r"(?m)^(?=diff --git )", diff_text)
    sections = [s for s in sections if s.startswith("diff --git ")]
    if not sections:
        raise LedgerError("diff carries no 'diff --git' sections; refusing "
                          "to pass unexamined text into a scored bundle")
    kept, dropped, out, neutral = [], 0, [], 0
    for section in sections:
        header = section.splitlines()[0]
        match = re.fullmatch(r"diff --git a/(.+) b/(.+)", header)
        if not match:
            raise LedgerError(f"unparseable diff header {header!r}")
        old, new = match.groups()
        path = new if new != "/dev/null" else old
        if _is_artifact(path):
            dropped += 1
            continue
        if any(marker in path.lower() for marker in _FLOW_MARKERS):
            neutral += 1
            shown = f"neutral-{neutral}{PurePosixPath(path).suffix}"
        else:
            shown = path
        kept.append(shown)
        lines = [f"diff --git a/{shown} b/{shown}"]
        for line in section.splitlines()[1:]:
            if line.startswith(("index ", "similarity index", "rename from",
                                "rename to", "Binary files")):
                if line.startswith("Binary files"):
                    raise LedgerError(
                        "binary section in a source diff; a scored bundle "
                        "carries hand-written source text only")
                continue
            if line.startswith("--- "):
                lines.append("--- /dev/null" if "/dev/null" in line
                             else f"--- a/{shown}")
            elif line.startswith("+++ "):
                lines.append("+++ /dev/null" if "/dev/null" in line
                             else f"+++ b/{shown}")
            else:
                lines.append(line)
        out.append("\n".join(lines))
    text = _scrub_arms("\n".join(out) + ("\n" if out else ""))
    return {"diff": text, "kept_files": kept, "dropped_files": dropped}


def build_blinded_bundle(blinded_root, arm_key_path, *, blinded_id,
                         attempt_id, arm, task_statement, diff_text,
                         acceptance):
    """Write one B-7.1 scored bundle and its separate arm-key entry.

    What a scorer sees, and all they see: the task statement, the
    normalized diff, and the acceptance outcome as pass/fail counts
    only (``{"passed", "failed"}``, exactly). No arm identity, no
    attempt id, no spec/claims/plan/log/commit material. The mapping
    from ``blinded_id`` to attempt and arm goes only into the arm-key
    file, which must live outside the blinded root; an existing
    bundle or key entry is refused, never overwritten. B-7.2
    arm-guess elicitation remains the blinding measure -- this
    construction does not establish that the diff carries no
    stylistic fingerprint.
    """
    _name(attempt_id, "attempt_id")
    if arm not in ALL_ARMS:
        raise LedgerError(f"unknown arm {arm!r}")
    _name(task_statement, "task_statement")
    if not isinstance(acceptance, dict) or set(acceptance) != {"passed", "failed"}:
        raise LedgerError("acceptance must be pass/fail counts only: "
                          "{passed, failed}")
    for key in ("passed", "failed"):
        _tokens(acceptance[key], f"acceptance.{key}")
    target = _bundle_dir(blinded_root, blinded_id)
    if any(a in blinded_id.lower() for a in ALL_ARMS):
        raise LedgerError("blinded_id itself names an arm")
    key_path = Path(arm_key_path)
    if key_path.resolve().is_relative_to(Path(blinded_root).resolve()):
        raise LedgerError("the arm key must be held outside the blinded store")
    if target.exists():
        raise LedgerError(f"refusing to overwrite blinded bundle {target}")
    key = read_json(key_path) if key_path.exists() else {}
    if blinded_id in key:
        raise LedgerError(f"arm key already carries {blinded_id!r}")
    normalized = normalize_diff(diff_text)
    bundle = {"schema": "blinded-bundle-v1", "blinded_id": blinded_id,
              "task_statement": _scrub_arms(task_statement),
              "normalized_diff": normalized["diff"],
              "acceptance": dict(acceptance)}
    serialized = canonical(bundle).decode("utf-8").lower()
    leaked = [a for a in ALL_ARMS if a in serialized]
    if leaked or attempt_id.lower() in serialized:
        raise LedgerError(
            f"blinded bundle would leak identity {leaked or [attempt_id]!r}; "
            "refusing to write it")
    bundle["content_sha256"] = sha(canonical(bundle))
    target.mkdir(parents=True)
    write_json(target / "bundle.json", bundle, exclusive=True)
    key[blinded_id] = {"attempt_id": attempt_id, "arm": arm,
                       "content_sha256": bundle["content_sha256"],
                       "dropped_files": normalized["dropped_files"]}
    key_path.parent.mkdir(parents=True, exist_ok=True)
    write_json(key_path, key)
    return bundle


# -- capture completeness (B-6.1) -------------------------------------------

#: Denominators the instrumentation does not control. A hooks/lifecycle
#: count is not on this list and cannot be added by a caller string.
DENOMINATOR_SOURCES = ("git_pr_records", "tagged_delivery_commits",
                       "schedule_and_tagged_delivery_commits")


def independent_denominator(records):
    """Event ids reconstructed from git/PR records, never from hooks.

    Each record is ``{"kind": "merged_pr"|"tagged_delivery_commit",
    "id": ...}``. Anything else -- in particular a lifecycle or hook
    record offered as its own denominator -- fails closed.
    """
    ids = []
    for record in records:
        if not isinstance(record, dict) or record.get("kind") not in (
                "merged_pr", "tagged_delivery_commit"):
            raise LedgerError(
                "denominator records must be merged PRs or tagged "
                f"delivery commits, got {record!r}")
        ids.append(_name(record.get("id"), "denominator record id"))
    return ids


def capture_audit(denominator_ids, captured_ids, *, denominator_source):
    """B-6.1 reconciliation against the independent denominator.

    Completeness is captured-and-expected over the denominator, never
    over the hooks' own count. Discrepancy is (missing + unexpected)
    over the denominator: above 2% it is flagged for investigation
    and reporting at the next gate; below 95% completeness the
    affected verdicts are UNMEASURED (instrumentation). An empty
    denominator fails closed -- it establishes nothing, least of all
    100%. Duplicates are reported, not silently absorbed. This does
    not establish that git/PR records are complete either, and it
    does not cover B-6.2 human-time reconstruction.
    """
    if denominator_source not in DENOMINATOR_SOURCES:
        raise LedgerError(
            f"denominator_source must be one of {DENOMINATOR_SOURCES}; "
            "the hooks' own count is never the denominator")
    denominator = list(denominator_ids)
    captured = list(captured_ids)
    if not denominator:
        raise LedgerError("empty independent denominator establishes nothing")
    for value in denominator + captured:
        _name(value, "capture event id")
    expected, seen = set(denominator), set(captured)
    missing, unexpected = sorted(expected - seen), sorted(seen - expected)
    completeness = len(expected & seen) / len(expected)
    discrepancy = (len(missing) + len(unexpected)) / len(expected)
    return {
        "denominator_source": denominator_source,
        "denominator": len(expected),
        "captured": len(expected & seen),
        "missing": missing,
        "unexpected": unexpected,
        "duplicate_denominator_ids": len(denominator) - len(expected),
        "duplicate_captured_ids": len(captured) - len(seen),
        "completeness": completeness,
        "discrepancy": discrepancy,
        "investigate": discrepancy > 0.02,
        "verdict": ("UNMEASURED (instrumentation)" if completeness < 0.95
                    else "capture bar met"),
    }


DECISION_43_RULING_ID = "owner-decision-43-2026-12-13"
#: Attempt statuses that file a terminal record. ``skipped`` never
#: started and ``started`` never filed; neither is captured.
TERMINAL_ATTEMPT_STATUSES = ("completed", "limit", "error", "cancelled",
                             "infrastructure_failure")


def reconcile_scheduled_capture(freeze, attempt_events, *, smoke_ids=()):
    """Decision 43 capture reconciliation, independent of the hooks.

    The denominator is every scored attempt scheduled in the frozen
    wave -- read from the freeze's own schedule, never from the
    attempt events being audited, so missing work cannot shrink it.
    A model-limited attempt (status ``limit``) is terminal and not
    accepted. A started attempt with no terminal record is unfiled,
    counts missing, and halts. Smokes are separate: caller-named
    smoke ids are reported beside the audit, never in it, and a
    smoke id that is also scheduled is a refusal. Completed means
    captured only; acceptance is grading's to decide, not capture's.
    This is machinery and fixture proof only -- it does not verify
    the production gate, which needs a real wave's records.
    """
    if not isinstance(freeze, dict) or not isinstance(freeze.get("schedule"), list) \
            or not freeze["schedule"]:
        raise LedgerError("freeze must carry a non-empty scheduled wave")
    config = freeze.get("config") or {}
    if config.get("purpose") not in (None, "scored_comparison"):
        raise LedgerError("capture denominator is a scored wave, not a smoke")
    scheduled = []
    for entry in freeze["schedule"]:
        if not isinstance(entry, dict):
            raise LedgerError("schedule entries must be mappings")
        scheduled.append(_name(entry.get("attempt_id"), "scheduled attempt_id"))
    if len(scheduled) != len(set(scheduled)):
        raise LedgerError("frozen schedule duplicates an attempt_id")
    entries = config.get("schedule_entries")
    if entries is not None and [e.get("attempt_id") for e in entries] != scheduled:
        raise LedgerError("config schedule_entries disagree with the freeze schedule")
    smokes = [_name(s, "smoke_id") for s in smoke_ids]
    if set(smokes) & set(scheduled):
        raise LedgerError("a smoke id is also a scheduled scored attempt")

    by_id = {}
    for event in attempt_events:
        if not isinstance(event, dict):
            raise LedgerError("attempt events must be mappings")
        attempt_id = _name(event.get("attempt_id"), "attempt event id")
        status = _name(event.get("status"), "attempt event status")
        by_id.setdefault(attempt_id, []).append(status)

    rows, captured = [], []
    for attempt_id in scheduled:
        statuses = by_id.get(attempt_id, [])
        terminal = [s for s in statuses if s in TERMINAL_ATTEMPT_STATUSES]
        started = "started" in statuses
        if len(terminal) > 1:
            state = "duplicate_terminal"
        elif terminal:
            state = terminal[0]
            captured.append(attempt_id)
        elif started:
            state = "unfiled_started"
        elif statuses:
            state = statuses[-1]          # e.g. skipped: never captured
        else:
            state = "not_started"
        rows.append({
            "attempt_id": attempt_id, "state": state, "started": started,
            "terminal": len(terminal) == 1,
            "model_limited": state == "limit",
            "acceptance": ("not_accepted" if state == "limit"
                           else "grading_decides" if state == "completed"
                           else None),
            "terminal_without_started": bool(terminal) and not started,
        })
    unfiled = [r["attempt_id"] for r in rows if r["state"] == "unfiled_started"]
    missing = [r["attempt_id"] for r in rows if r["attempt_id"] not in captured]
    unexpected = sorted(set(by_id) - set(scheduled) - set(smokes))
    anomalies = [r["attempt_id"] for r in rows
                 if r["state"] == "duplicate_terminal" or r["terminal_without_started"]]
    completeness = len(captured) / len(scheduled)
    discrepancy = (len(missing) + len(unexpected)) / len(scheduled)
    return {
        "ruling_id": DECISION_43_RULING_ID,
        "denominator_source": "frozen_wave_schedule",
        "wave_id": freeze.get("wave_id"),
        "denominator": len(scheduled),
        "captured": len(captured),
        "model_limited": [r["attempt_id"] for r in rows if r["model_limited"]],
        "missing": missing,
        "unfiled_started": unfiled,
        "unexpected": unexpected,
        "anomalies": anomalies,
        "smokes_separate": sorted(set(smokes) & set(by_id)),
        "completeness": completeness,
        "discrepancy": discrepancy,
        "investigate": discrepancy > 0.02,
        "halt": bool(unfiled),
        "complete": not (missing or unexpected or anomalies),
        "verdict": ("HALT (unfiled started attempt)" if unfiled
                    else "UNMEASURED (instrumentation)" if completeness < 0.95
                    else "capture bar met"),
        "attempts": rows,
    }


__all__ = [
    "DECISION_23_RULING_ID", "DENOMINATOR_SOURCES", "EXTRA_KINDS",
    "HardStop", "LedgerError", "PROBE_SUBCAP_TOKENS", "SEED_TOKENS",
    "OUTSIDE_PROGRAM", "PRESERVED_ITEMS", "PROGRAM_CAP_TOKENS",
    "PROGRAM_ONLY", "ProductionLedger", "SOURCE_SUFFIXES", "TRANCHE_CAPS",
    "DECISION_26_RULING_ID", "build_blinded_bundle", "capture_audit",
    "decision_23_allocation", "decision_26_allocation",
    "delete_bundle",
    "DECISION_43_RULING_ID", "TERMINAL_ATTEMPT_STATUSES",
    "independent_denominator", "normalize_diff", "preserve_attempt",
    "reconcile_scheduled_capture",
    "validate_allocation_config", "verify_preserved",
]
