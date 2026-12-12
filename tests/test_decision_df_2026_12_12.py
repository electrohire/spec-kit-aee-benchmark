import hashlib
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent


def load(name):
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_classification_is_conservative():
    m = load("reports_archive_manifest")
    assert m.classify("reports/README.md") == "keep_in_repo"
    assert m.classify("reports/aee-validation/x/claims.json") == "keep_in_repo"
    assert m.classify("reports/releases/x.json") == "keep_in_repo"
    assert m.classify("reports/local/s/objects/ab/cd") == \
        "archive_candidate_gate_consumed"
    assert m.classify("reports/local/s/grades.jsonl") == \
        "archive_candidate_gate_consumed"
    assert m.classify("reports/local/s/raw.bin") == "archive_candidate"
    assert m.classify("reports/workflow/x.bin") == "uncertain_keep"


def test_router_guard_fails_closed(tmp_path):
    m = load("run_real_router_tests")
    with pytest.raises(SystemExit):
        m.guard({})
    with pytest.raises(SystemExit):
        m.guard({"TOKEN_ROUTER_SCRIPT": str(tmp_path / "absent.py"),
                 "TOKEN_ROUTER_SHA256": "f" * 64})
    script = tmp_path / "router.py"
    script.write_text("# tool\n")
    with pytest.raises(SystemExit):
        m.guard({"TOKEN_ROUTER_SCRIPT": str(script),
                 "TOKEN_ROUTER_SHA256": "f" * 64})
    digest = hashlib.sha256(script.read_bytes()).hexdigest()
    assert m.guard({"TOKEN_ROUTER_SCRIPT": str(script),
                    "TOKEN_ROUTER_SHA256": digest}) == (str(script), digest)
    assert len(m.NODEIDS) == 2
