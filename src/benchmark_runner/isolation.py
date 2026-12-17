"""Only shell commands cross into fresh network-disabled upstream containers."""
import json
import os
import re
import subprocess
import uuid
import shutil
import tempfile
from pathlib import Path

from .disk_caps import (EXEC_STREAM_BYTES, RUNTIME_DISK_CAPS, check_bytes,
                        docker_cap_args, inspect_cap_failures)


def docker_args(image, name):
    if not re.fullmatch(r"[^\s]+@sha256:[a-f0-9]{64}", image):
        raise ValueError("solver image must be pinned by registry digest")
    return ["docker", "run", "-d", "--rm", "--name", name, "--network=none",
            "--cap-drop=ALL", "--security-opt=no-new-privileges", "--pids-limit=256",
            "--memory=8g", "--cpus=4", *docker_cap_args(),
            "--workdir=/testbed", "--entrypoint=/bin/sh",
            image, "-c", "sleep infinity"]


def _exec_result(result):
    for stream in ("stdout", "stderr"):
        value = getattr(result, stream) or b""
        size = len(value) if isinstance(value, bytes) else len(str(value).encode())
        check_bytes(f"container exec {stream}", size, EXEC_STREAM_BYTES)
    return {"exit_code": result.returncode,
            "stdout": _decode(result.stdout),
            "stderr": _decode(result.stderr)}


def _decode(value):
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value or "")


def container_evidence(inspect, image):
    """Isolation evidence in production_isolation's shape, taken only
    from ``docker inspect`` output -- never from the argv we meant
    to run or a manifest assertion."""
    host = inspect.get("HostConfig") or {}
    return {
        "kind": "container",
        "container_id": inspect.get("Id") or "",
        "image": image,
        "image_id": inspect.get("Image"),
        "network_mode": host.get("NetworkMode"),
        "cap_drop": list(host.get("CapDrop") or []),
        "security_opt": list(host.get("SecurityOpt") or []),
        "mounts": [{"source": m.get("Source"), "destination": m.get("Destination"),
                    "type": m.get("Type"), "rw": m.get("RW")}
                   for m in (inspect.get("Mounts") or [])],
        "runtime_disk_caps": dict(RUNTIME_DISK_CAPS),
        "disk_cap_failures": inspect_cap_failures(inspect),
    }


class DockerSandbox:
    def __init__(self, image, runner=None):
        self.image = image
        self.name = "aee-bench-" + uuid.uuid4().hex
        # Injected only by offline tests; production is subprocess.run.
        self._runner = runner or subprocess.run
        self.details = None
        self.isolation_evidence = None

    def _run(self, argv, **kwargs):
        return self._runner(argv, **kwargs)

    def _inspect(self):
        result = self._run(["docker", "inspect", self.name],
                           check=True, capture_output=True, timeout=20)
        return json.loads(_decode(result.stdout))[0]

    def __enter__(self):
        self._run(docker_args(self.image, self.name), check=True, capture_output=True, timeout=120)
        try:
            details = self._inspect()
            failures = inspect_cap_failures(details)
            if details["HostConfig"]["NetworkMode"] != "none":
                failures.append("network is not none")
            if failures:
                raise RuntimeError("isolation verification failed: "
                                   + "; ".join(failures))
            self.isolation_evidence = container_evidence(details, self.image)
            self.details = {"image_id": details["Image"], "image": self.image,
                            "mounts": self.isolation_evidence["mounts"],
                            "runtime_disk_caps": dict(RUNTIME_DISK_CAPS),
                            "network": "none"}
            return self
        except BaseException:
            self.__exit__()
            raise

    def execute(self, command, timeout=60):
        result = self._run(["docker", "exec", self.name, "bash", "-lc", command],
                           capture_output=True, timeout=timeout)
        return _exec_result(result)

    def copy_in(self, source, destination):
        """One explicit ``docker cp`` into the container; never a mount.

        The destination is a plain absolute container path, so a caller
        cannot smuggle docker flags or a second container through it.
        """
        if not re.fullmatch(r"/[A-Za-z0-9_./-]+", str(destination)) \
                or ".." in Path(destination).parts:
            raise ValueError("container destination must be a plain "
                             "absolute path without '..'")
        self._run(["docker", "cp", str(source),
                   self.name + ":" + str(destination)],
                  check=True, capture_output=True, timeout=600)

    def copy_out(self, source, destination):
        """One explicit ``docker cp`` out of the container; never a mount.

        The source is a plain absolute container path (the same rule
        as :meth:`copy_in`) and the destination must not exist, so a
        preservation snapshot can never overwrite an earlier one.
        """
        if not re.fullmatch(r"/[A-Za-z0-9_./-]+", str(source)) \
                or ".." in Path(source).parts:
            raise ValueError("container source must be a plain "
                             "absolute path without '..'")
        destination = Path(destination)
        if destination.exists() or destination.is_symlink():
            raise ValueError(
                f"refusing to overwrite existing copy-out {destination}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        self._run(["docker", "cp", self.name + ":" + str(source),
                   str(destination)], check=True, capture_output=True,
                  timeout=600)

    def stage_workflow(self, root):
        """Copy a strict allowlist of pristine core assets, never controller memory."""
        with tempfile.TemporaryDirectory(prefix="workflow-assets-") as folder:
            target = Path(folder)/"workflow"
            for part in ("scripts/python", "templates"):
                shutil.copytree(Path(root)/".specify"/part, target/".specify"/part,
                                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            (target/".specify/memory").mkdir()
            shutil.copyfile(target/".specify/templates/constitution-template.md",
                            target/".specify/memory/constitution.md")
            # The sandbox drops ALL capabilities (including CAP_DAC_OVERRIDE),
            # so its root cannot write into a tree owned by the host uid unless
            # the mode permits it. These are throwaway assets in a
            # network-disabled sandbox: make them world-writable before the
            # docker cp, otherwise `git init` fails with Permission denied.
            for dirpath, _dirnames, filenames in os.walk(target):
                os.chmod(dirpath, 0o777)
                for filename in filenames:
                    os.chmod(os.path.join(dirpath, filename), 0o666)
            self._run(["docker", "cp", str(target), self.name+":/workflow"],
                      check=True, capture_output=True, timeout=30)
            # /workflow is owned by the host uid while git runs as the
            # sandbox's root: mark it safe so later git commands (status, add,
            # commit) do not fail on dubious ownership.
            result = self.execute("cd /workflow && git init -q && "
                                  "git config --global --add safe.directory /workflow && "
                                  "mkdir -p specs")
            if result["exit_code"]:
                raise RuntimeError("workflow staging failed")

    def __exit__(self, *exc):
        self._run(["docker", "rm", "-f", self.name], capture_output=True, timeout=30)


# The copy's real in-container home, deliberately deeper than
# ``/testbed`` and deliberately generic.  Fleet suites compute
# paths like ``Path(__file__).resolve().parents[3]`` at collection
# time (L-05, spec-kit-aee tests/test_draft_claims.py): at a shallow
# ``/testbed`` that index does not exist and the suite errors before
# any test runs, while a host-shaped path would leak the host layout
# into the attempt.  ``/testbed`` stays the name prompts and runner
# commands use, as a symlink to this tree, so ``resolve()`` lands
# here and ``parents[3]`` is ``/sandbox`` -- a directory holding
# nothing but this attempt, so sibling-checkout probes find nothing
# and skip cleanly.
FLEET_CONTAINER_TREE = "/sandbox/attempt/testbed"


class FleetContainerSandbox(DockerSandbox):
    """Production fleet sandbox: one audited copy, ``docker cp`` only.

    The per-arm copy is copied into a fresh digest-pinned,
    network-none, cap-drop-ALL, no-new-privileges container at
    ``FLEET_CONTAINER_TREE``, with ``/testbed`` a symlink to it;
    nothing is bind-mounted, so sibling copies, the
    source clones, the harness, and the records are not present in
    the container's filesystem at all (not merely unmentioned in a
    prompt).  The workflow allowlist stages at ``/workflow`` through
    the inherited ``docker cp`` route.  The host copy is never
    written by the attempt: the patch is extracted through
    :meth:`execute` before teardown, exactly as for upstream tasks,
    and the clean host copy remains what grading clones.

    The container runs as the host uid/gid so the copied tree stays
    writable with ALL capabilities dropped (no CAP_DAC_OVERRIDE, no
    CAP_CHOWN to repair ownership with).  Evidence is re-read from
    ``docker inspect`` after the copy lands and checked here, so a
    container that acquired a mount, a network, or a capability is
    torn down before any provider exists; the same record is what
    ``production_isolation.production_sandbox_gate`` consumes.
    """

    def __init__(self, directory, base_commit, image, runner=None):
        if not isinstance(image, str) or not image.strip():
            raise ValueError(
                "production fleet sandbox requires a digest-pinned image "
                "(config production_fleet_sandbox_image or task "
                "sandbox_image); none is invented or defaulted")
        image = image.strip()
        docker_args(image, "preflight")  # the harness's digest rule
        if image.split("@sha256:")[0].endswith(":latest"):
            raise ValueError(
                "production fleet sandbox image must not be the :latest "
                "tag, even with a digest: pin the versioned name by digest")
        super().__init__(image, runner=runner)
        self.directory = Path(directory)
        self.base_commit = base_commit

    def _args(self):
        # Not --workdir=/testbed: Docker would create it root-owned,
        # and with ALL capabilities dropped nobody could hand it to
        # the attempt uid.  The tree arrives by docker cp instead,
        # carrying the copy's own ownership; exec names /testbed.
        args = ["--workdir=/" if a == "--workdir=/testbed" else a
                for a in docker_args(self.image, self.name)]
        # Insert before the image: docker_args ends [image, -c, sleep].
        return args[:-3] + [
            "--user", f"{os.getuid()}:{os.getgid()}",
            "--env", "HOME=/tmp",
        ] + args[-3:]

    def execute(self, command, timeout=60):
        result = self._run(
            ["docker", "exec", "--workdir", "/testbed", self.name,
             "bash", "-lc", command], capture_output=True, timeout=timeout)
        return _exec_result(result)

    def _checked_evidence(self):
        evidence = container_evidence(self._inspect(), self.image)
        failures = []
        failures.extend(evidence["disk_cap_failures"])
        if evidence["network_mode"] != "none":
            failures.append(f"network_mode is {evidence['network_mode']!r}")
        if "ALL" not in evidence["cap_drop"]:
            failures.append(f"cap_drop is {evidence['cap_drop']!r}, not ALL")
        if "no-new-privileges" not in " ".join(
                str(s) for s in evidence["security_opt"]):
            failures.append("no-new-privileges is absent")
        if not re.fullmatch(r"[0-9a-f]{12,64}", str(evidence["container_id"])):
            failures.append("inspect carries no container id")
        if failures:
            raise RuntimeError(
                "fleet container isolation verification failed: "
                + "; ".join(failures))
        return evidence

    def __enter__(self):
        if not self.directory.is_dir() or not (self.directory / ".git").is_dir():
            raise RuntimeError(
                f"fleet task copy {self.directory} is missing or is not a "
                "standalone git directory")
        self._run(self._args(), check=True, capture_output=True, timeout=120)
        try:
            self._checked_evidence()
            # The image's own /testbed or /workflow, if any, is not
            # this attempt's tree and must not ride along.
            # As uid 0, the owner of / in any ordinary image; an
            # image whose trees this cannot clear fails closed here
            # rather than lending the attempt somebody else's tree.
            self._run(["docker", "exec", "--user", "0:0", "--workdir", "/",
                       self.name, "/bin/sh", "-c",
                       "rm -rf /testbed /workflow /sandbox && "
                       "mkdir -p /sandbox/attempt"],
                      check=True, capture_output=True, timeout=60)
            self._run(["docker", "cp", str(self.directory),
                       self.name + ":" + FLEET_CONTAINER_TREE],
                      check=True, capture_output=True, timeout=600)
            self._run(["docker", "exec", "--user", "0:0", "--workdir", "/",
                       self.name, "/bin/sh", "-c",
                       f"ln -s {FLEET_CONTAINER_TREE} /testbed"],
                      check=True, capture_output=True, timeout=60)
            state = self.execute(
                "git config --global --add safe.directory /testbed && "
                "git rev-parse HEAD && git status --porcelain")
            if state["exit_code"] or state["stdout"].strip() != self.base_commit:
                raise RuntimeError(
                    "fleet container does not contain a clean base checkout")
            self.isolation_evidence = self._checked_evidence()
            self.details = {
                "sandbox": "fleet_container",
                "directory": str(self.directory),
                "base_commit": self.base_commit,
                "image": self.image,
                "image_id": self.isolation_evidence["image_id"],
                "container_id": self.isolation_evidence["container_id"],
                "mounts": self.isolation_evidence["mounts"],
                "runtime_disk_caps": dict(RUNTIME_DISK_CAPS),
                "network": "none",
                "transfer": "docker cp (no host mounts; capped /tmp tmpfs)",
                "container_tree": FLEET_CONTAINER_TREE,
                "isolation_evidence": self.isolation_evidence,
            }
            return self
        except BaseException:
            self.__exit__()
            raise


class DirectorySandbox:
    """B-3.1 directory-copy sandbox for Study L fleet tasks.

    The attempt executes directly in a per-arm clone of the task
    repository at its base commit. Isolation is the copy itself — one
    arm per copy, copies never shared — and there is deliberately no
    container: no network or resource isolation is claimed, and the
    details record says so. The Spec Kit workflow tree is staged in a
    sibling directory (``<copy>.workflow``) so workflow assets never
    enter the copy's git state or the attempt's patch, and it is torn
    down when the attempt ends, mirroring container teardown.
    """

    def __init__(self, directory, base_commit=None):
        self.directory = Path(directory)
        self.base_commit = base_commit
        self.workflow_dir = self.directory.parent / (self.directory.name + ".workflow")
        self.details = None

    def __enter__(self):
        if not self.directory.is_dir():
            raise RuntimeError(f"fleet task copy {self.directory} does not exist")
        if self.base_commit is not None:
            state = self.execute("git rev-parse HEAD && git status --porcelain")
            if state["exit_code"] or state["stdout"].strip() != self.base_commit:
                raise RuntimeError("fleet task copy is not a clean base checkout")
        self.details = {
            "sandbox": "directory",
            "directory": str(self.directory),
            "base_commit": self.base_commit,
            "network": "unisolated (host process)",
            "mounts": [],
            "image": None,
        }
        return self

    def execute(self, command, timeout=60):
        # Present the harness's logical paths: /testbed is the copy,
        # /workflow the sibling workflow tree, exactly as the frozen
        # prompts and the runner's own commands name them.
        command = command.replace("/workflow", str(self.workflow_dir))
        command = command.replace("/testbed", str(self.directory))
        result = subprocess.run(["bash", "-lc", command], cwd=self.directory,
                                capture_output=True, timeout=timeout)
        return {"exit_code": result.returncode,
                "stdout": result.stdout.decode("utf-8", errors="replace"),
                "stderr": result.stderr.decode("utf-8", errors="replace")}

    def stage_workflow(self, root):
        """Stage the same pristine asset allowlist as the container
        sandbox, into the sibling workflow tree."""
        if self.workflow_dir.exists():
            raise RuntimeError("workflow tree already staged for this copy")
        target = self.workflow_dir
        for part in ("scripts/python", "templates"):
            shutil.copytree(Path(root)/".specify"/part, target/".specify"/part,
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        (target/".specify/memory").mkdir(parents=True)
        shutil.copyfile(target/".specify/templates/constitution-template.md",
                        target/".specify/memory/constitution.md")
        init = subprocess.run(["git", "init", "-q"], cwd=target,
                              capture_output=True, timeout=30)
        (target/"specs").mkdir(exist_ok=True)
        if init.returncode:
            raise RuntimeError("workflow staging failed")

    def __exit__(self, *exc):
        shutil.rmtree(self.workflow_dir, ignore_errors=True)
