"""Decision 72 runtime disk caps: one table, every arm, fail closed.

Values and derivation: docs/runtime-disk-caps.md.  A breach raises
DiskCapError (or the daemon refuses the container); nothing here
truncates study evidence to fit.
"""
from __future__ import annotations

import os
from pathlib import Path

CONTAINER_STORAGE_BYTES = 2 * 1024**3
CONTAINER_TMPFS_BYTES = 1024**3
CONTAINER_FSIZE_BYTES = 1024**3
DOCKER_LOG_BYTES = 16_777_216
EXEC_STREAM_BYTES = 16_777_216
ARTIFACT_BYTES = 64 * 1024**2
EVENT_BYTES = 4 * 1024**2
STREAM_BYTES = 128 * 1024**2
STORE_BYTES = 2 * 1024**3
CAPTURE_TAR_BYTES = 1024**3
CAPTURE_ITEM_BYTES = 64 * 1024**2

RUNTIME_DISK_CAPS = {
    "container_storage_bytes": CONTAINER_STORAGE_BYTES,
    "container_tmpfs_bytes": CONTAINER_TMPFS_BYTES,
    "container_fsize_bytes": CONTAINER_FSIZE_BYTES,
    "docker_log_bytes": DOCKER_LOG_BYTES,
    "docker_log_files": 1,
    "exec_stream_bytes": EXEC_STREAM_BYTES,
    "artifact_bytes": ARTIFACT_BYTES,
    "event_bytes": EVENT_BYTES,
    "stream_bytes": STREAM_BYTES,
    "store_bytes": STORE_BYTES,
    "capture_tar_bytes": CAPTURE_TAR_BYTES,
    "capture_item_bytes": CAPTURE_ITEM_BYTES,
    "breach": "refuse or stop the unit; never truncate study evidence",
}


class DiskCapError(RuntimeError):
    """A runtime disk cap was breached or cannot be proved enforced."""


def docker_cap_args() -> list[str]:
    return [
        "--storage-opt", f"size={CONTAINER_STORAGE_BYTES}",
        "--tmpfs", f"/tmp:rw,noexec,nosuid,nodev,size={CONTAINER_TMPFS_BYTES}",
        "--ulimit", f"fsize={CONTAINER_FSIZE_BYTES}:{CONTAINER_FSIZE_BYTES}",
        "--log-driver=json-file",
        "--log-opt", "max-size=16m", "--log-opt", "max-file=1",
    ]


def _size_option(text) -> int | None:
    for part in str(text or "").split(","):
        if part.startswith("size="):
            value = part[5:]
            return int(value) if value.isdigit() else None
    return None


def inspect_cap_failures(inspect) -> list[str]:
    """Exact caps from ``docker inspect``, never from the argv meant.

    An unsupported or ignored bound (for example rootless storage
    quotas the driver cannot enforce) is a failure, so the unit stops.
    The only mount allowed is the capped tmpfs at /tmp.
    """
    host = inspect.get("HostConfig") or {}
    failures = []
    storage = (host.get("StorageOpt") or {}).get("size")
    if str(storage) != str(CONTAINER_STORAGE_BYTES):
        failures.append(f"storage-opt size is {storage!r}, "
                        f"not {CONTAINER_STORAGE_BYTES}")
    tmpfs = host.get("Tmpfs") or {}
    if set(tmpfs) != {"/tmp"} or _size_option(tmpfs.get("/tmp")) != CONTAINER_TMPFS_BYTES:
        failures.append(f"tmpfs is {tmpfs!r}, not only /tmp at "
                        f"{CONTAINER_TMPFS_BYTES} bytes")
    ulimits = {u.get("Name"): u for u in (host.get("Ulimits") or [])
               if isinstance(u, dict)}
    fsize = ulimits.get("fsize") or {}
    if (fsize.get("Soft"), fsize.get("Hard")) != (CONTAINER_FSIZE_BYTES,) * 2:
        failures.append(f"fsize ulimit is {fsize!r}, not "
                        f"{CONTAINER_FSIZE_BYTES} soft and hard")
    log = host.get("LogConfig") or {}
    if log.get("Type") != "json-file" or (log.get("Config") or {}) != {
            "max-size": "16m", "max-file": "1"}:
        failures.append(f"docker log config is {log!r}, not json-file "
                        "max-size=16m max-file=1")
    for mount in inspect.get("Mounts") or []:
        if not (mount.get("Type") == "tmpfs"
                and mount.get("Destination") == "/tmp"):
            failures.append(f"mount other than the capped /tmp tmpfs: {mount!r}")
    return failures


def check_bytes(what: str, size: int, cap: int) -> None:
    if size > cap:
        raise DiskCapError(
            f"{what} is {size} bytes, over the {cap}-byte runtime disk "
            "cap; refusing without truncation")


def tree_bytes(root) -> int:
    total = 0
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            path = Path(dirpath) / name
            if not path.is_symlink():
                total += path.stat().st_size
    return total
