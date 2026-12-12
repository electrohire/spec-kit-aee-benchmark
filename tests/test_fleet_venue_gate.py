"""Offline tests for fleet image manifest/driver (no network/Docker)."""
import importlib.util
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
_spec = importlib.util.spec_from_file_location(
    "fleet_venue_gate", ROOT / "tools/fleet_venue_gate.py")
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)


def test_manifest_six_clusters_exact_bases_and_pin_hashes():
    m = gate.load_manifest()
    assert [(c["cluster"], c["base_commit"][:7]) for c in m["clusters"]] == [
        ("L-09", "f9cf12c"), ("L-16", "b5539b3"), ("L-03", "918afb6"),
        ("L-05", "45ac46e"), ("L-12", "f9cf12c"), ("L-06", "b5539b3")]
    for c in m["clusters"]:
        assert all(re.fullmatch(r"[0-9a-f]{64}", h)
                   for h in c["pin_files"].values())


def test_dockerfiles_digest_pinned_deps_only_no_latest():
    m = gate.load_manifest()
    for kind in ("pip", "uv"):
        text = (ROOT / f"tools/fleet_images/Dockerfile.{kind}").read_text()
        assert ":latest" not in text
        assert m["base_image"] in text
        assert "COPY . " not in text and ".git" not in text
        assert "COPY --from=builder /opt/fleet-venv" in text
        assert "git jq" in text and "bash" in text
    assert "--require-hashes" in (
        ROOT / "tools/fleet_images/Dockerfile.pip").read_text()
    uv = (ROOT / "tools/fleet_images/Dockerfile.uv").read_text()
    assert "uv sync --locked --group dev --no-install-project" in uv
    assert m["uv_image"] in uv


def test_pin_by_digest_requires_same_loopback_repo():
    repo = gate.image_repo(5000, "L-09")
    good = f"{repo}@sha256:{'a' * 64}"
    assert gate.pin_by_digest(repo, [good]) == good
    for bad in ([], [f"ghcr.io/x/y@sha256:{'a' * 64}"], [good, good]):
        with pytest.raises(ValueError):
            gate.pin_by_digest(repo, bad)


def test_driver_never_publishes_externally_or_calls_models():
    text = (ROOT / "tools/fleet_venue_gate.py").read_text()
    assert "ghcr.io" not in text and "docker.io" not in text
    assert "127.0.0.1" in text and '"model_calls": 0' in text


def test_decision33_path_and_pytest_only_where_pins_lack_it():
    m = gate.load_manifest()
    for kind in ("pip", "uv"):
        text = (ROOT / f"tools/fleet_images/Dockerfile.{kind}").read_text()
        assert "/etc/profile.d/fleet-venv.sh" in text
        assert "export PATH=/opt/fleet-venv/bin:$PATH" in text
    extra = {c["cluster"] for c in m["clusters"] if c.get("extra_requirements")}
    assert extra == {"L-16", "L-06"}
    pins = (ROOT / "tools/fleet_images/pytest-deviation.txt").read_text()
    assert "pytest==9.2.0" in pins and pins.count("--hash=sha256:") == 10
    assert any("Decision 33" in d for d in m["known_deviations"])
