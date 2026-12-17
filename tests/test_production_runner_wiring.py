"""Production runner wiring: fail closed before provider or spend.

All sandboxes, providers, and attempts are fakes; the ledger is the
real ProductionLedger on a tmp root.  Fixture allocations are test
rulings, not a program allocation.  Nothing here contacts a model,
a serving endpoint, or Docker.
"""
import pytest

from benchmark_runner import runner
from benchmark_runner.production_ledger import HardStop, ProductionLedger
from benchmark_runner.store import Store

BASE = "a" * 40
IMAGE = f"registry.example/swe/task@sha256:{'d' * 64}"
ATTEMPT = "T-1--baseline--r1"


def allocation(wave_cap=250_000):
    return {
        "ruling_id": "test-fixture-ruling (not a program ruling)",
        "program_cap": 41_000_000,
        "tranche_caps": {"tranche1": 19_000_000, "tranche2": 22_000_000},
        "wave_caps": {"L-A": wave_cap},
        "wave_tranche": {"L-A": "tranche2"},
        "extras_allocation": "tranche1",
        "seed": {"tokens": 0, "allocation": "tranche1", "basis": "fixture"},
        "overhead": {"tokens": 0, "allocation": "tranche1", "basis": "fixture"},
        "probe": {"tokens": 0, "allocation": "tranche1", "basis": "fixture"},
    }


def manifest(tmp_path, *, production=True, fleet=False, wave_cap=250_000):
    cfg = {"purpose": "scored_comparison", "token_cap": 250_000,
           "global_cap_usd": 100, "attempt_cap_usd": 25}
    if production:
        # The freeze builder's config shape: explicit flag, wave_id,
        # summary allocation (never accepted as the ledger config),
        # plus the full ruled ledger allocation and persistent root.
        cfg.update({
            "production": True, "wave_id": "L-A", "chat_template_kwargs": {"preserve_thinking": True},
            "allocation": {"ruling_record": "fixture", "tranche_id": "tranche-2"},
            "production_ledger_allocation": allocation(wave_cap),
            "production_ledger_root": str(tmp_path / "ledger"),
            "production_preservation_roots": {
                "raw_root": str(tmp_path / "raw"),
                "blinded_root": str(tmp_path / "blinded"),
                "arm_key_root": str(tmp_path / "arm-key")},
        })
    task = {"instance_id": "T-1", "base_commit": BASE, "image": IMAGE}
    if fleet:
        task = {"instance_id": "T-1", "base_commit": BASE,
                "task_kind": "fleet_repo", "repo": "example/repo",
                "copy_root": str(tmp_path / "copies"),
                "acceptance": {"kind": "test_suite", "command": "pytest -q"}}
    return {"freeze_id": "f" * 64, "harness_commit": "c" * 40, "config": cfg,
            "tasks": {"tasks": [task]},
            "schedule": [{"task_id": "T-1", "arm": "baseline", "repeat": 1,
                          "attempt_id": ATTEMPT, "seed": 7}]}


class FakeSandbox:
    def __init__(self, details):
        self.details = details

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, command, timeout=60):
        if "rev-parse" in command:
            return {"exit_code": 0, "stdout": BASE + "\n", "stderr": ""}
        if command.startswith("tar -cf "):
            return {"exit_code": 0, "stdout": "", "stderr": ""}
        return {"exit_code": 1, "stdout": "", "stderr": ""}

    def copy_out(self, source, destination):
        from pathlib import Path
        destination = Path(destination)
        assert not destination.exists()
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(b"attempt tree tar")


DOCKER = {"image_id": "sha256:" + "e" * 64, "image": IMAGE,
          "mounts": [], "network": "none"}
DIRECTORY = {"sandbox": "directory", "directory": "/copies/T-1-A",
             "base_commit": BASE, "network": "unisolated (host process)",
             "mounts": [], "image": None}


def wire(monkeypatch, *, details=DOCKER, execute=None, provider=None):
    """Fake every live seam; return the call record."""
    seen = {"validate": 0, "providers": 0, "audits": []}
    monkeypatch.setattr(runner, "verify_freeze", lambda root, m: m)
    monkeypatch.setattr(runner, "validate_live",
                        lambda m, smoke=False: seen.__setitem__(
                            "validate", seen["validate"] + 1))
    monkeypatch.setattr(runner, "make_sandbox",
                        lambda task, entry, **kw: FakeSandbox(details))
    monkeypatch.setattr(runner, "require_isolated_copy",
                        lambda path, base: seen["audits"].append((str(path), base))
                        or {"ok": True})

    def make_provider(cfg, store, budget, identity):
        seen["providers"] += 1
        return provider(cfg, store, budget, identity) if provider else object()

    monkeypatch.setattr(runner, "make_provider", make_provider)
    monkeypatch.setattr(runner, "execute_attempt",
                        execute or (lambda *a, **k: {}))
    return seen


def ledger_entry(tmp_path):
    ledger = ProductionLedger(allocation(), root=str(tmp_path / "ledger"))
    return {e["id"]: e for e in ledger.entries()}[ATTEMPT]


def call(store, identity, inp, out):
    store.append("calls", {"attempt_id": identity["attempt_id"],
                           "input_tokens": inp, "output_tokens": out})


def test_production_without_allocation_refuses_before_anything(tmp_path, monkeypatch):
    seen = wire(monkeypatch)
    m = manifest(tmp_path)
    del m["config"]["production_ledger_allocation"]  # summary allocation stays
    with pytest.raises(ValueError, match="production_ledger_allocation"):
        runner.run(tmp_path, m, tmp_path / "store")
    assert seen == {"validate": 0, "providers": 0, "audits": []}
    assert not (tmp_path / "store").exists()


@pytest.mark.parametrize("mutate,match", [
    (lambda m: m["config"].pop("production_ledger_root"), "production_ledger_root"),
    (lambda m: m["config"].update(production_ledger_root="relative"), "absolute"),
    (lambda m: m["config"]["production_ledger_allocation"].pop("overhead"), "overhead"),
    (lambda m: m.update(kind="production_freeze", production_eligible=False,
                        production_gaps=["gate_not_verified:isolation"]), "not production eligible"),
    (lambda m: m["config"].update(share_campaign_setup=True), "unledgered"),
    (lambda m: m["config"].update(wave_id="L-0"), "wave_id"),
])
def test_production_config_fails_closed(tmp_path, monkeypatch, mutate, match):
    seen = wire(monkeypatch)
    m = manifest(tmp_path)
    mutate(m)
    with pytest.raises(ValueError, match=match):
        runner.run(tmp_path, m, tmp_path / "store")
    assert seen["providers"] == 0 and seen["validate"] == 0


def test_wave_id_alone_declares_production(tmp_path, monkeypatch):
    wire(monkeypatch)
    m = manifest(tmp_path)
    del m["config"]["production"], m["config"]["production_ledger_allocation"]
    with pytest.raises(ValueError, match="production_ledger_allocation"):
        runner.run(tmp_path, m, tmp_path / "store")


def test_cap_hard_stop_before_started_event_or_provider(tmp_path, monkeypatch):
    seen = wire(monkeypatch)
    with pytest.raises(HardStop, match="campaign budget"):
        runner.run(tmp_path, manifest(tmp_path, wave_cap=249_999), tmp_path / "store")
    assert seen["providers"] == 0
    store = Store(tmp_path / "store")
    assert list(store.events("attempts")) == []
    assert list(store.events("calls")) == []


def test_fleet_directory_without_isolation_refuses_before_provider(tmp_path, monkeypatch):
    seen = wire(monkeypatch, details=DIRECTORY)
    attempts = runner.run(tmp_path, manifest(tmp_path, fleet=True), tmp_path / "store")
    assert seen["providers"] == 0
    assert len(seen["audits"]) == 1 and seen["audits"][0][1] == BASE
    assert attempts[-1]["status"] == "error"
    assert "production sandbox refused" in attempts[-1]["reason"]
    assert list(Store(tmp_path / "store").events("calls")) == []
    # No provider ever existed, so the reservation settles at provable zero.
    entry = ledger_entry(tmp_path)
    assert entry["status"] == "charged" and entry["tokens"] == 0


def test_reservation_precedes_started_and_completed_settles_measured(tmp_path, monkeypatch):
    order = []
    real_reserve = ProductionLedger.reserve_attempt

    def reserve(self, attempt_id, wave, ceiling, *, tripwire_store=None, identity=None):
        order.append(("reserve", attempt_id, wave, ceiling,
                      list(tripwire_store.events("attempts"))))
        return real_reserve(self, attempt_id, wave, ceiling,
                            tripwire_store=tripwire_store, identity=identity)

    monkeypatch.setattr(ProductionLedger, "reserve_attempt", reserve)

    def execute(root, task, arm, provider, sandbox, store, identity, cfg, manifest=None):
        order.append(("execute", [e["status"] for e in store.events("attempts")]))
        call(store, identity, 100, 50)
        call(store, identity, 20, 5)
        return {}

    seen = wire(monkeypatch, execute=execute)
    attempts = runner.run(tmp_path, manifest(tmp_path), tmp_path / "store")
    assert seen["providers"] == 1 and attempts[-1]["status"] == "completed"
    assert order[0] == ("reserve", ATTEMPT, "L-A", 250_000, [])
    assert order[1] == ("execute", ["started"])
    entry = ledger_entry(tmp_path)
    assert entry["status"] == "charged" and entry["tokens"] == 175
    assert entry["censored"] is False and entry["measured_tokens"] == 175


def test_limit_settles_censored_at_ceiling(tmp_path, monkeypatch):
    def execute(root, task, arm, provider, sandbox, store, identity, cfg, manifest=None):
        call(store, identity, 10, 5)
        raise runner.LimitHit("next request token reservation exceeds attempt cap")

    wire(monkeypatch, execute=execute)
    attempts = runner.run(tmp_path, manifest(tmp_path), tmp_path / "store")
    assert attempts[-1]["status"] == "limit"
    entry = ledger_entry(tmp_path)
    assert entry["tokens"] == 250_000 and entry["censored"] is True
    assert entry["measured_tokens"] == 15


@pytest.mark.parametrize("execute", [
    lambda store, identity: call(store, identity, None, 5) or {},
    lambda store, identity: {},
])
def test_unknown_spend_keeps_reservation(tmp_path, monkeypatch, execute):
    wire(monkeypatch, execute=lambda r, t, a, p, s, store, identity, c, m=None:
         execute(store, identity))
    runner.run(tmp_path, manifest(tmp_path), tmp_path / "store")
    entry = ledger_entry(tmp_path)
    assert entry["status"] == "reserved" and entry["tokens"] == 250_000


def test_error_after_provider_keeps_reservation(tmp_path, monkeypatch):
    def execute(root, task, arm, provider, sandbox, store, identity, cfg, manifest=None):
        call(store, identity, 10, 5)
        raise RuntimeError("transport died mid-attempt")

    wire(monkeypatch, execute=execute)
    attempts = runner.run(tmp_path, manifest(tmp_path), tmp_path / "store")
    assert attempts[-1]["status"] == "error"
    assert ledger_entry(tmp_path)["status"] == "reserved"


def test_non_production_takes_none_of_the_production_paths(tmp_path, monkeypatch):
    def forbidden(*a, **k):
        raise AssertionError("production path taken for a non-production config")

    seen = wire(monkeypatch, details=DIRECTORY)
    monkeypatch.setattr(runner, "ProductionLedger", forbidden)
    monkeypatch.setattr(runner, "require_production_sandbox", forbidden)
    monkeypatch.setattr(runner, "require_isolated_copy", forbidden)
    attempts = runner.run(tmp_path, manifest(tmp_path, production=False, fleet=True),
                          tmp_path / "store")
    assert [e["status"] for e in attempts] == ["started", "completed"]
    assert seen["providers"] == 1
    assert not (tmp_path / "ledger").exists()


def test_fresh_ledger_under_recorded_prior_charges_refuses(tmp_path, monkeypatch):
    seen = wire(monkeypatch)
    m = manifest(tmp_path)
    m["config"]["allocation"]["program_prior_charged_tokens"] = 1_000_000
    with pytest.raises(ValueError, match="not seeded"):
        runner.run(tmp_path, m, tmp_path / "store")
    assert seen["providers"] == 0
    assert list(Store(tmp_path / "store").events("attempts")) == []


def test_production_smoke_spends_only_driver_extra(tmp_path, monkeypatch):
    def execute(root, task, arm, provider, sandbox, store, identity, cfg, manifest=None):
        call(store, identity, 100, 50)
        return {"patch": "artifact"}
    wire(monkeypatch, execute=execute)
    m = manifest(tmp_path)
    m["config"].update(purpose="development_smoke", token_cap=150_000,
                       production_smoke_id="smoke-L-A-fleet")
    m["config"]["production_ledger_allocation"]["extras_allocation"] = "program_only"
    with pytest.raises(ValueError, match="no active driver reservation"):
        runner.run(tmp_path, m, tmp_path / "unreserved", smoke=True)
    ledger = ProductionLedger(m["config"]["production_ledger_allocation"],
                              root=str(tmp_path / "ledger"))
    ledger.reserve_extra("smoke-L-A-fleet", "smoke", 150_000)
    attempts = runner.run(tmp_path, m, tmp_path / "store", smoke=True)
    assert attempts[-1]["status"] == "completed"
    entries = {e["id"]: e for e in ProductionLedger(
        m["config"]["production_ledger_allocation"],
        root=str(tmp_path / "ledger")).entries()}
    assert ATTEMPT not in entries  # never a scored reservation
    assert entries["smoke-L-A-fleet"]["status"] == "reserved"  # driver settles
    assert entries["smoke-L-A-fleet"]["allocation"] == "program_only"
