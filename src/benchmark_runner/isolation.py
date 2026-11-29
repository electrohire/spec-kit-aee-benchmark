"""Only shell commands cross into fresh network-disabled upstream containers."""
import json
import os
import re
import subprocess
import uuid
import shutil
import tempfile
from pathlib import Path


def docker_args(image, name):
    if not re.fullmatch(r"[^\s]+@sha256:[a-f0-9]{64}", image):
        raise ValueError("solver image must be pinned by registry digest")
    return ["docker", "run", "-d", "--rm", "--name", name, "--network=none",
            "--cap-drop=ALL", "--security-opt=no-new-privileges", "--pids-limit=256",
            "--memory=8g", "--cpus=4", "--workdir=/testbed", "--entrypoint=/bin/sh",
            image, "-c", "sleep infinity"]


class DockerSandbox:
    def __init__(self, image):
        self.image = image
        self.name = "aee-bench-" + uuid.uuid4().hex

    def __enter__(self):
        subprocess.run(docker_args(self.image, self.name), check=True, capture_output=True, timeout=120)
        try:
            details = json.loads(subprocess.check_output(["docker", "inspect", self.name], timeout=20))[0]
            if details["Mounts"] or details["HostConfig"]["NetworkMode"] != "none":
                raise RuntimeError("isolation verification failed")
            self.details = {"image_id": details["Image"], "image": self.image,
                            "mounts": [], "network": "none"}
            return self
        except BaseException:
            self.__exit__()
            raise

    def execute(self, command, timeout=60):
        result = subprocess.run(["docker", "exec", self.name, "bash", "-lc", command],
                                capture_output=True, timeout=timeout)
        return {"exit_code": result.returncode,
                "stdout": result.stdout.decode("utf-8", errors="replace"),
                "stderr": result.stderr.decode("utf-8", errors="replace")}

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
            subprocess.run(["docker", "cp", str(target), self.name+":/workflow"],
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
        subprocess.run(["docker", "rm", "-f", self.name], capture_output=True, timeout=30)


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
