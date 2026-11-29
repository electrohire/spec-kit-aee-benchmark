import argparse
import json
import os
import platform
import shutil
import subprocess
from pathlib import Path

from .experiment import ALL_ARMS, freeze, select, verify_freeze
from .matched_repair import MATCHED_ARMS
from .store import Store, read_json, write_json
from .verified_write import write_text_verified


def preflight(root):
    commands = {}
    for name in ("git", "gh", "uv", "docker", "codex", "swebench"):
        commands[name] = shutil.which(name) is not None
    try:
        result = subprocess.run(["docker", "info", "--format", "{{json .}}"], capture_output=True, timeout=15)
        docker = json.loads(result.stdout) if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError):
        docker = None
    free = shutil.disk_usage(root).free
    # Check API credential availability (informational for preflight;
    # validate_live() does the fail-closed check before paid runs). The
    # provider comes from BENCH_PROVIDER; live runs use the frozen manifest.
    try:
        from .provider import provider_name_from_env, provider_spec, resolve_auth
        resolve_auth(provider_spec({"provider": {"name": provider_name_from_env()}}))
        api_credential_present = True
    except Exception:
        api_credential_present = False
    return {"python": platform.python_version(), "platform": platform.system(), "commands": commands,
            "docker_ready": docker is not None, "docker_cpu": docker.get("NCPU") if docker else None,
            "docker_memory": docker.get("MemTotal") if docker else None,
            "free_bytes": free, "storage_check": free >= 120*1024**3,
            "api_credential_present": api_credential_present,
            "paid_calls_made": False}


def parser():
    p = argparse.ArgumentParser(description="ElectroHire reproducible workflow benchmark")
    p.add_argument("--root", type=Path, default=Path.cwd())
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("preflight")
    s = sub.add_parser("select")
    s.add_argument("input", type=Path); s.add_argument("output", type=Path)
    s.add_argument("--count", type=int, default=20); s.add_argument("--seed", type=int, default=20260917)
    s.add_argument("--exclude", action="append", default=["sympy__sympy-20590", "django__django-11099"])
    s = sub.add_parser("freeze"); s.add_argument("output", type=Path)
    s = sub.add_parser("freeze-wave-l0"); s.add_argument("output", type=Path)
    for command in ("dry-run", "run"):
        s = sub.add_parser(command); s.add_argument("manifest", type=Path)
        if command == "run":
            s.add_argument("output", type=Path); s.add_argument("--arm", choices=ALL_ARMS + MATCHED_ARMS)
            s.add_argument("--smoke", action="store_true")
    s = sub.add_parser("grade"); s.add_argument("store", type=Path)
    s.add_argument("--task-repo", type=Path, required=True); s.add_argument("--harness-repo", type=Path, required=True)
    s = sub.add_parser("grade-fleet"); s.add_argument("store", type=Path)
    s = sub.add_parser("aggregate"); s.add_argument("store", type=Path); s.add_argument("output", type=Path)
    s.add_argument("--synthetic", action="store_true")
    s = sub.add_parser("article-table"); s.add_argument("report", type=Path)
    s = sub.add_parser("lifecycle-report")
    s.add_argument("evidence", type=Path); s.add_argument("output", type=Path)
    return p


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.command == "preflight":
            result = preflight(args.root)
        elif args.command == "select":
            data = read_json(args.input)
            result = select(data, args.count, args.seed, args.exclude)
            write_json(args.output, result, exclusive=True)
        elif args.command == "freeze":
            result = freeze(args.root, args.output)
        elif args.command == "freeze-wave-l0":
            from .study_l import build_wave_l0_freeze
            result = build_wave_l0_freeze(args.output, root=args.root)
        elif args.command in ("dry-run", "run"):
            manifest = verify_freeze(args.root, read_json(args.manifest))
            if args.command == "dry-run":
                result = {"freeze_id": manifest["freeze_id"], "paid_calls_made": False, "schedule": manifest["schedule"]}
            else:
                from .runner import run
                result = run(args.root, manifest, args.output, args.arm, args.smoke)
        elif args.command == "grade":
            from .grading import grade
            versions = read_json(args.root/"manifests/versions.json")
            grade(Store(args.store), args.task_repo, args.harness_repo, versions["swebench_commit"], versions["tasks_commit"])
            result = {"status": "grading_finished"}
        elif args.command == "grade-fleet":
            from .fleet import grade_store
            graded = grade_store(Store(args.store))
            result = {"status": "fleet_grading_finished",
                      "graded": [{"attempt_id": row["attempt_id"],
                                  "resolved": row["resolved"]} for row in graded]}
        elif args.command == "aggregate":
            from .reporting import aggregate
            result = aggregate(Store(args.store), synthetic=args.synthetic)
            write_json(args.output, result, exclusive=True)
        elif args.command == "article-table":
            from .reporting import article_table
            print(article_table(read_json(args.report)))
            return 0
        elif args.command == "lifecycle-report":
            from .lifecycle import summarize, markdown
            from .markdown_presentation import format_markdown
            if args.output.suffix.lower() != ".json":
                raise ValueError("lifecycle output must have a .json suffix")
            markdown_path = args.output.with_suffix(".md")
            if args.output.exists() or markdown_path.exists():
                raise ValueError("lifecycle output already exists")
            try:
                result = summarize(read_json(args.evidence), args.evidence.parent)
            except (KeyError, TypeError) as exc:
                raise ValueError("invalid lifecycle evidence structure") from exc
            write_json(args.output, result, exclusive=True)
            # Verified write (fleet standard, 2026-10-28): existence
            # of both outputs was refused above, so the verified
            # write keeps the create-only contract while adding
            # fsync + read-back verification (SafeWriteError is a
            # RuntimeError, caught by this command's error handler).
            write_text_verified(markdown_path, format_markdown(markdown(result)))
        print(json.dumps(result, indent=2, allow_nan=False))
        return 0
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as e:
        print(f"error: {e}")
        return 2
