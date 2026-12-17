"""Decision 72: same runtime disk caps every arm, refuse, never truncate."""
import copy
import json
import subprocess

import pytest

from benchmark_runner import disk_caps, store as store_module
from benchmark_runner.disk_caps import (
    RUNTIME_DISK_CAPS, DiskCapError, inspect_cap_failures)
from benchmark_runner.isolation import DockerSandbox, docker_args
from benchmark_runner.production_freeze import decision_49_runner_config
from benchmark_runner.store import Store

IMAGE = "example/image@sha256:" + "a" * 64
INSPECT = {
    "Id": "b" * 64, "Image": "sha256:" + "e" * 64,
    "Mounts": [{"Type": "tmpfs", "Destination": "/tmp", "Source": "",
                "RW": True}],
    "HostConfig": {
        "NetworkMode": "none", "CapDrop": ["ALL"],
        "SecurityOpt": ["no-new-privileges:true"],
        "StorageOpt": {"size": "2147483648"},
        "Tmpfs": {"/tmp": "rw,noexec,nosuid,nodev,size=1073741824"},
        "Ulimits": [{"Name": "fsize", "Soft": 1073741824,
                     "Hard": 1073741824}],
        "LogConfig": {"Type": "json-file",
                      "Config": {"max-size": "16m", "max-file": "1"}}}}


def test_argv_carries_exact_caps_and_no_host_mount():
    args = docker_args(IMAGE, "test")
    joined = " ".join(args)
    for text in ("size=2147483648", "/tmp:rw,noexec,nosuid,nodev,size=1073741824",
                 "fsize=1073741824:1073741824", "max-size=16m", "max-file=1",
                 "--network=none"):
        assert text in joined
    assert not [a for a in args if a in ("-v", "--volume", "--mount")]


@pytest.mark.parametrize("mutate", [
    lambda i: i["HostConfig"].pop("StorageOpt"),
    lambda i: i["HostConfig"].update(StorageOpt={"size": "999"}),
    lambda i: i["HostConfig"].update(Tmpfs={}),
    lambda i: i["HostConfig"].update(Ulimits=[]),
    lambda i: i["HostConfig"].update(LogConfig={"Type": "json-file", "Config": {}}),
    lambda i: i["Mounts"].append({"Type": "bind", "Destination": "/host",
                                  "Source": "/", "RW": True}),
])
def test_unproved_or_drifted_cap_stops_the_unit(mutate):
    inspect = copy.deepcopy(INSPECT)
    assert inspect_cap_failures(inspect) == []
    mutate(inspect)
    assert inspect_cap_failures(inspect)
    calls = []

    def runner(argv, **kwargs):
        calls.append(argv)
        out = json.dumps([inspect]).encode() if argv[1] == "inspect" else b""
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr=b"")

    with pytest.raises(RuntimeError, match="isolation verification failed"):
        DockerSandbox(IMAGE, runner=runner).__enter__()
    assert [c[1] for c in calls][-1] == "rm"  # torn down, never used


def test_exec_stream_refuses_instead_of_truncating(monkeypatch):
    monkeypatch.setattr("benchmark_runner.isolation.EXEC_STREAM_BYTES", 4)

    def runner(argv, **kwargs):
        out = (json.dumps([INSPECT]).encode() if argv[1] == "inspect"
               else b"12345" if argv[1] == "exec" else b"")
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr=b"")

    with DockerSandbox(IMAGE, runner=runner) as sandbox:
        with pytest.raises(DiskCapError, match="without truncation"):
            sandbox.execute("cat big")


def test_store_caps_refuse_artifact_event_stream_and_root(tmp_path, monkeypatch):
    store = Store(tmp_path)
    monkeypatch.setattr(store_module, "ARTIFACT_BYTES", 4)
    with pytest.raises(DiskCapError):
        store.artifact(b"12345")
    monkeypatch.setattr(store_module, "ARTIFACT_BYTES", 10**6)
    monkeypatch.setattr(store_module, "STORE_BYTES", 4)
    with pytest.raises(DiskCapError, match="store root"):
        store.artifact(b"12345")
    monkeypatch.setattr(store_module, "STORE_BYTES", 10**6)
    monkeypatch.setattr(store_module, "EVENT_BYTES", 10)
    with pytest.raises(DiskCapError, match="event"):
        store.append("attempts", {"attempt_id": "x"})
    monkeypatch.setattr(store_module, "EVENT_BYTES", 10**6)
    monkeypatch.setattr(store_module, "STREAM_BYTES", 10)
    with pytest.raises(DiskCapError, match="stream"):
        store.append("attempts", {"attempt_id": "x"})
    assert not list(tmp_path.rglob("*.jsonl"))  # nothing partial landed


def test_caps_same_for_both_waves_and_exact_bytes():
    assert decision_49_runner_config("L-A")["runtime_disk_caps"] == \
        decision_49_runner_config("L-B")["runtime_disk_caps"] == RUNTIME_DISK_CAPS
    assert RUNTIME_DISK_CAPS["container_storage_bytes"] == 2147483648
    assert RUNTIME_DISK_CAPS["exec_stream_bytes"] == 16777216
    assert disk_caps.CAPTURE_TAR_BYTES == disk_caps.CONTAINER_TMPFS_BYTES
