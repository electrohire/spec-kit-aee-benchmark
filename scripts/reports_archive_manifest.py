"""Deterministic archive manifest for reports/ (Decision 15, 2026-12-12).

Classification only; this script never moves or deletes anything.
Gate-consumed evidence (scripts/check_evidence.py objects, streams,
file manifests) is labelled as such: relocating it needs a checker
amendment, never silent removal. Uncertain stays.
"""
import hashlib
import json
import subprocess
import sys
from pathlib import Path

STREAMS = {"attempts", "calls", "grades", "budget", "tools", "history",
           "assessments", "assessment_errors"}


def classify(path: str) -> str:
    parts = path.split("/")
    if len(parts) == 2 or parts[1] in ("aee-validation", "releases"):
        return "keep_in_repo"
    if path.endswith(".md") or parts[-1] == "files-sha256.json":
        return "keep_in_repo"
    if parts[1] in ("local", "offline") and (
            "objects" in parts
            or (parts[-1].endswith(".jsonl")
                and parts[-1][:-6] in STREAMS)):
        return "archive_candidate_gate_consumed"
    if parts[1] in ("local", "offline"):
        return "archive_candidate"
    return "uncertain_keep"


def main(root=Path("."), out=None):
    files = subprocess.check_output(
        ["git", "ls-files", "reports"], cwd=root, text=True).splitlines()
    commit = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    entries = []
    for name in sorted(files):
        data = (root / name).read_bytes()
        entries.append({"path": name, "bytes": len(data),
                        "sha256": hashlib.sha256(data).hexdigest(),
                        "classification": classify(name)})
    manifest = {"source_commit": commit, "file_count": len(entries),
                "total_bytes": sum(e["bytes"] for e in entries),
                "entries": entries}
    text = json.dumps(manifest, indent=1, sort_keys=True) + "\n"
    if out:
        Path(out).write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return manifest


if __name__ == "__main__":
    main(out=sys.argv[1] if len(sys.argv) > 1 else None)
