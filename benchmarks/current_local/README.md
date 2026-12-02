# benchmarks/current_local — which protocol version is current

This directory accumulates every generation of the current-local study
protocol. Only the versions marked **current** below govern a new
campaign; everything else is an archived generation, kept because old
freeze manifests and retained reports hash-pin it. Do not start a run
from an archived version.

## Current

- `PROTOCOL-v2.md` — the current protocol document (corrected local
  study 02, including the v6 literal-argv action protocol and the
  fail-fast and scored-admission amendments). It supersedes
  `PROTOCOL.md`.
- `fail-fast-argv-v4.json` — the current fail-fast amendment
  (protocol `fail-fast-argv-v4`, native JSON v6 grammar). It is the
  version copied into new campaign preflights (see
  `scripts/launch_benchmark_mission.py`).
- `hallucination-cases-v2.json` — the current hallucination case
  corpus (v1 facts for case-09 and case-11 corrected; see the
  changelog entry in `PROTOCOL-v2.md`).
- `direct-worker-v1.json` and `infrastructure-recovery-v1.json` —
  single-version companions to the current protocol; no superseding
  version exists.

## Archived generations

- `PROTOCOL.md` — the original 2026-10-16 prospective protocol,
  superseded by `PROTOCOL-v2.md`. Its own header records that the
  attempt run under it did not establish valid completed-workflow
  exposure.
- `fail-fast-argv-v1.json`, `fail-fast-argv-v2.json`,
  `fail-fast-argv-v3.json` — superseded fail-fast amendments;
  `fail-fast-argv-v4.json` is current.
- `hallucination-cases-v1.json` — superseded case corpus;
  `hallucination-cases-v2.json` is current. The published v1 corpus
  and its results remain immutable as history.
- `legacy-action-command-v1.py.txt` — archived v1 action-command
  reference text.
- `legacy-v5/` — full copies of the v5-generation controllers
  (`action_protocol.py`, `current_local.py`, `repeated_local.py`),
  retained for historical replay of the v5 grammar only. The v6
  protocol in `PROTOCOL-v2.md` states they are not admitted as fresh
  calibration.
