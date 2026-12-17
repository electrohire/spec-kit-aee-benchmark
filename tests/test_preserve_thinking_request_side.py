"""Decision 64: preserve_thinking is request-side or it refuses.

Offline fakes only; no model, serving endpoint, or spend.  Wave L-0
never sent the key, so a bare serve true must never admit again.
"""
import copy
import sys
from decimal import Decimal
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_amendment1_transport import (  # noqa: E402
    CFG as LOCAL_CFG, IDENTITY, MODEL, stub_server)
from test_production_freeze import spec  # noqa: E402
from test_production_gate_a import ARGV, metadata  # noqa: E402

from benchmark_runner.accounting import Budget  # noqa: E402
from benchmark_runner.local_provider import LocalProvider  # noqa: E402
from benchmark_runner.preflight import preserve_thinking_provenance  # noqa: E402
from benchmark_runner.production_drivers import DriverError, run_smoke_manifest  # noqa: E402
from benchmark_runner.production_freeze import (  # noqa: E402
    ProductionFreezeError, build_production_freeze,
    decision_49_runner_config, verify_production_freeze)
from benchmark_runner.production_isolation import validate_pair_d_fingerprint  # noqa: E402
from benchmark_runner.production_window import (  # noqa: E402
    dual_smokes, fingerprint_record, request_config_from_record)
from benchmark_runner.store import Store, canonical, sha  # noqa: E402
from benchmark_runner.study_l import wave_l0_config  # noqa: E402

REQUEST = {"chat_template_kwargs": {"preserve_thinking": True}}
BAD = (None, {}, {"chat_template_kwargs": {}},
       {"chat_template_kwargs": {"preserve_thinking": False}},
       {"chat_template_kwargs": {"preserve_thinking": 1}},
       {"chat_template_kwargs": {"preserve_thinking": True,
                                 "enable_thinking": False}})
SERVE = {"grammar": False, "max_input_tokens": 57344,
         "max_output_tokens": 8192}
# Real Pair D argv spells no preserve flag; absence is not proof.
ARGV_NO_PRESERVE = ARGV[:-2]


def test_decision_49_config_and_payload_carry_it(tmp_path, monkeypatch):
    for wave in ("L-A", "L-B"):
        cfg = decision_49_runner_config(wave)
        assert cfg["chat_template_kwargs"] == {"preserve_thinking": True}
        assert preserve_thinking_provenance(cfg)["config_sha256"] == \
            sha(canonical(cfg))
    monkeypatch.setenv("LOCAL_MODEL_NAME", MODEL)
    monkeypatch.delenv("LOCAL_MODEL_API_KEY", raising=False)
    with stub_server("sse") as (server, base_url):
        monkeypatch.setenv("LOCAL_MODEL_BASE_URL", base_url)
        store = Store(tmp_path / "store")
        cfg = {**LOCAL_CFG,
               "chat_template_kwargs":
                   decision_49_runner_config("L-A")["chat_template_kwargs"]}
        LocalProvider(cfg, store, Budget(store, Decimal("100"),
                                         Decimal("25")),
                      IDENTITY).query(
                          [{"role": "user", "content": "hi"}], "solve", 30)
    assert server.last_payload["chat_template_kwargs"] == \
        {"preserve_thinking": True}


@pytest.mark.parametrize("bad", BAD[1:])
def test_freeze_builder_and_verify_refuse(bad):
    broken = spec()
    broken["runner_config"].pop("chat_template_kwargs", None)
    broken["runner_config"].update(bad)
    with pytest.raises(ProductionFreezeError, match="preserve_thinking"):
        build_production_freeze(broken)
    freeze = build_production_freeze(spec())
    freeze["config"].pop("chat_template_kwargs", None)
    freeze["config"].update(copy.deepcopy(bad))
    freeze["freeze_id"] = sha(canonical(
        {k: v for k, v in freeze.items() if k != "freeze_id"}))
    with pytest.raises(ProductionFreezeError, match="preserve_thinking"):
        verify_production_freeze(freeze)


def test_validator_request_side_only():
    admitted = validate_pair_d_fingerprint(
        metadata(preserve_thinking=None), ARGV_NO_PRESERVE,
        request_config=REQUEST)
    assert admitted["admitted"] and admitted["passed"] == 11
    assert admitted["preserve_thinking_provenance"]["config_sha256"] == \
        sha(canonical(REQUEST))
    for bad in BAD:  # bare metadata true included: metadata() says True
        record = validate_pair_d_fingerprint(
            metadata(), ARGV_NO_PRESERVE, request_config=bad)
        assert not record["admitted"]
        assert record["checks"]["preserve_thinking"] is False
    for argv in (ARGV_NO_PRESERVE + ["--no-preserve-thinking"],
                 ARGV_NO_PRESERVE + ["--chat-template-kwargs",
                                     '{"preserve_thinking": false}']):
        record = validate_pair_d_fingerprint(
            metadata(), argv, request_config=REQUEST)
        assert not record["admitted"]
        assert record["checks"]["preserve_thinking"] is False


def test_bare_serve_true_and_smoke_absence_refuse():
    source = lambda: (metadata(), ARGV_NO_PRESERVE)  # noqa: E731
    bare = fingerprint_record(
        serve_record={**SERVE, "preserve_thinking": True},
        source=source, emit=lambda s: None)
    assert not bare["admitted"]
    # Smoke config inherits the freeze config by deepcopy, key included.
    freeze = build_production_freeze(spec())
    smoke_cfg = copy.deepcopy(freeze["config"])
    smoke_cfg.update(purpose="development_smoke", token_cap=150_000)
    assert smoke_cfg["chat_template_kwargs"] == {"preserve_thinking": True}
    assert request_config_from_record({"freeze": freeze}) == freeze["config"]
    manifest = {"config": smoke_cfg, "schedule": [{"attempt_id": "T"}]}
    del smoke_cfg["chat_template_kwargs"]
    with pytest.raises(DriverError, match="preserve_thinking"):
        run_smoke_manifest(".", manifest, "out", None, "smoke-x")
    smokes = [{"smoke_id": x, "manifest": {"config": dict(REQUEST)},
               "output": x} for x in "ab"]
    smokes[1]["manifest"]["config"] = {}
    with pytest.raises(DriverError, match="preserve_thinking"):
        dual_smokes(".", smokes, None, serve_record=SERVE,
                    fingerprint_source=source,
                    smoke_fn=lambda *a, **k: {"ok": True},
                    emit=lambda s: None)


def test_l0_builder_stays_historical():
    assert "chat_template_kwargs" not in wave_l0_config([])
