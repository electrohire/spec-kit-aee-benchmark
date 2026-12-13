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


def test_lb_manifest_ten_fleet_clusters_exact_bases():
    m = gate.load_manifest(gate.MANIFESTS["lb"], "lb")
    assert [(c["cluster"], c["base_commit"][:7]) for c in m["clusters"]] == [
        ("L-13", "45ac46e"), ("L-02", "918afb6"), ("L-07", "f9cf12c"),
        ("L-08", "f9cf12c"), ("L-10", "643e68d"), ("L-14", "0f2efcf"),
        ("L-04", "45ac46e"), ("L-18", "918afb6"), ("L-15", "45ac46e"),
        ("L-01", "918afb6")]
    la = gate.load_manifest()
    for key in ("base_image", "uv_image", "local_registry_image"):
        assert m[key] == la[key]
    assert not any(c.get("extra_requirements") for c in m["clusters"])
    assert gate.image_repo(5000, "L-10", "lb") == \
        "127.0.0.1:5000/wave-lb-fleet-l-10"


def test_l10_operator_lock_is_the_only_deviation(tmp_path):
    import json
    m = gate.load_manifest(gate.MANIFESTS["lb"], "lb")
    l10 = [c for c in m["clusters"] if c["cluster"] == "L-10"][0]
    assert l10["repo"] == "AXIOVEX/glossa-lab"
    assert l10["base_commit"] == \
        "643e68d2665030c6f5d0d2272e90c980dd46cfb6"
    assert [c["cluster"] for c in m["clusters"]
            if c.get("operator_lock")] == ["L-10"]
    lock = (ROOT / "tools/fleet_images"
            / l10["operator_lock"]["file"]).read_text()
    assert "--hash=sha256:" in lock and "glossa" not in lock.lower() \
        .replace("glossa-lab package", "")
    cmd = gate.cluster_spec(l10)["acceptance_command"]
    for fragment in ("cd backend", "GLOSSA_DEV_MODE=1", "-x",
                     "--ignore=tests/test_pipelines_gpu.py",
                     "--ignore=tests/test_install_gpu.py",
                     "exit ${PIPESTATUS[0]}"):
        assert fragment in cmd
    assert any("Decision 38" in d for d in m["known_deviations"])
    # Fail closed: lock drift, a missing lock, and a second lock.
    (tmp_path / l10["operator_lock"]["file"]).write_text(lock)
    for mutate in (
            lambda d: d["clusters"][4]["operator_lock"].update(
                sha256="0" * 64),
            lambda d: d["clusters"][4].pop("operator_lock"),
            lambda d: d["clusters"][0].update(
                operator_lock=d["clusters"][4]["operator_lock"]),
            lambda d: d["clusters"].reverse()):
        data = json.loads(gate.MANIFESTS["lb"].read_text())
        mutate(data)
        bad = tmp_path / "manifest-lb.json"
        bad.write_text(json.dumps(data))
        with pytest.raises(ValueError):
            gate.load_manifest(bad, "lb")


def test_l10_decision39_stub_only_raises_and_decodes(tmp_path):
    import io
    import json
    m = gate.load_manifest(gate.MANIFESTS["lb"], "lb")
    assert [c["cluster"] for c in m["clusters"]
            if c.get("image_stub")] == ["L-10"]
    l10 = [c for c in m["clusters"] if c["cluster"] == "L-10"][0]
    assert l10["image_stub"]["module"] == "dynamic_credentials"
    assert any("Decision 39" in d for d in m["known_deviations"])
    path = ROOT / "tools/fleet_images" / l10["image_stub"]["file"]
    text = path.read_text()
    assert "DEVIATION" in text and "/opt/muse" not in text
    spec = importlib.util.spec_from_file_location("l10_stub", path)
    stub = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(stub)
    with pytest.raises(RuntimeError, match="Decision 39"):
        stub.add_surrogate_to_request(object(), "x",
                                      allowed_hosts=["h"])
    assert stub.read_json_response(
        io.BytesIO(b'{"totalHits": 1}')) == {"totalHits": 1}
    assert "COPY stubs/ /opt/fleet-venv" in (
        ROOT / "tools/fleet_images/Dockerfile.pip").read_text()
    for name in (l10["operator_lock"]["file"], l10["image_stub"]["file"]):
        (tmp_path / name).write_bytes(
            (ROOT / "tools/fleet_images" / name).read_bytes())
    for mutate in (
            lambda d: d["clusters"][4]["image_stub"].update(
                sha256="0" * 64),
            lambda d: d["clusters"][4].pop("image_stub"),
            lambda d: d["clusters"][0].update(
                image_stub=d["clusters"][4]["image_stub"])):
        data = json.loads(gate.MANIFESTS["lb"].read_text())
        mutate(data)
        bad = tmp_path / "manifest-lb.json"
        bad.write_text(json.dumps(data))
        with pytest.raises(ValueError):
            gate.load_manifest(bad, "lb")


def test_l10_decision40_exact_base_red_deselect(tmp_path):
    import json
    m = gate.load_manifest(gate.MANIFESTS["lb"], "lb")
    node = "tests/test_aee_core.py::test_score_dict_shape"
    assert gate.L10_BASE_RED_DESELECT == node
    assert [c["cluster"] for c in m["clusters"]
            if c.get("base_red_deselect")] == ["L-10"]
    l10 = [c for c in m["clusters"] if c["cluster"] == "L-10"][0]
    assert l10["base_red_deselect"]["nodeid"] == node
    assert "Decision 40" in l10["base_red_deselect"]["deviation"]
    assert any("Decision 40" in d for d in m["known_deviations"])
    cmd = gate.cluster_spec(l10)["acceptance_command"]
    assert re.findall(r"--deselect[= ](\S+)", cmd) == [node]
    assert " -x " in cmd  # the rest of the CI argv stands
    for c in m["clusters"]:
        if c["cluster"] != "L-10":
            assert "--deselect" not in \
                gate.cluster_spec(c)["acceptance_command"]
    for name in (l10["operator_lock"]["file"], l10["image_stub"]["file"]):
        (tmp_path / name).write_bytes(
            (ROOT / "tools/fleet_images" / name).read_bytes())

    def strip(d):
        env = d["clusters"][4]["environment"]
        env["acceptance_command"] = env["acceptance_command"].replace(
            f" --deselect={node}", "")

    def widen(d):
        env = d["clusters"][4]["environment"]
        env["acceptance_command"] = env["acceptance_command"].replace(
            " -x ", " --deselect=tests/test_aee_core.py -x ")

    def swap(d):
        env = d["clusters"][4]["environment"]
        env["acceptance_command"] = env["acceptance_command"].replace(
            node, "tests/test_other.py::test_x")

    for mutate in (
            strip, widen, swap,
            lambda d: d["clusters"][4].pop("base_red_deselect"),
            lambda d: d["clusters"][4]["base_red_deselect"].update(
                nodeid="tests/test_other.py::test_x"),
            lambda d: d["clusters"][0].update(
                base_red_deselect=d["clusters"][4]["base_red_deselect"])):
        data = json.loads(gate.MANIFESTS["lb"].read_text())
        mutate(data)
        bad = tmp_path / "manifest-lb.json"
        bad.write_text(json.dumps(data))
        with pytest.raises(ValueError):
            gate.load_manifest(bad, "lb")
