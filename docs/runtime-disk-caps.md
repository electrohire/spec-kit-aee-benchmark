# Runtime disk caps (Decision 72, 2026-12-17)

Same caps for every arm. A cap breach refuses or stops the unit with a named error; study evidence is never silently truncated. If the Docker daemon cannot enforce a bound, or `docker inspect` does not show it exactly, the sandbox is torn down before any provider exists.

## Derivation, recorded before the code

Inputs read first: the benchmarking pre-packet allocation blockers record of 2026-12-17 (schema stdout/stderr 16,777,216 B per stream per unit; container writable layer, scratch, full tool output, stores, patches, grading logs and capture copies uncapped in code at `1f6e4d7b`; dated strict over-20% cumulative ceiling 297,529,708,544 B at 2026-12-17T12:06:16Z, not an allocation), the ChronoMesh allocation-bounds record of 2026-12-17 (node log cap 16,777,216 B per stream, progress/checkpoint/outputs/state uncapped there; recommended harness runtime caps with refusal semantics), this repository's code (120 calls, 250,000 tokens per attempt, 8 GB memory, 4 CPUs, snapshot tar at `/tmp/attempt-repository.tar`), and the zero-model C0 census root bytes (existing roots only, used as scale evidence, never extrapolated as a bound: L-A copies 2,025,833,538 B over 24 fleet copies, L-B copies 4,113,602,559 B over 40, the largest Wave L-0 store 3,648,269 B).

Caps are therefore set well above observed scale, below runaway scale, and in exact bytes so an allocation manifest can price them:

| Bound | Bytes | Enforcement |
| --- | ---: | --- |
| Container writable layer | 2,147,483,648 (2 GiB) | `--storage-opt size=`, inspect-verified |
| Container `/tmp` tmpfs | 1,073,741,824 (1 GiB) | `--tmpfs`, inspect-verified; holds the snapshot tar |
| Container single file | 1,073,741,824 (1 GiB) | `--ulimit fsize=`, inspect-verified |
| Docker container log | 16,777,216 x 1 file | `json-file max-size=16m,max-file=1`, inspect-verified. This log is the idle `sleep infinity` process only; exec evidence is captured through the API, never this log |
| One exec stream | 16,777,216 | refusal before anything is stored; no truncation |
| One store artifact | 67,108,864 (64 MiB) | refusal in `Store.artifact` |
| One store event record | 4,194,304 (4 MiB) | refusal in `Store.append` |
| One store stream file | 134,217,728 (128 MiB) | refusal before append |
| One store root, total | 2,147,483,648 (2 GiB) | refusal before artifact/append |
| Capture repository tar | 1,073,741,824 (1 GiB) | tmpfs bound plus post-copy check |
| Other capture item | 67,108,864 (64 MiB) | refusal before write |

2 GiB writable layer is over ten times the mean staged fleet copy and must also hold the workflow tree and test scratch; 1 GiB tmpfs must hold a whole-tree tar. Whether every real cluster tree, including SWE testbeds already in their images, fits is a venue proof owed, not a claim here: a tree that does not fit stops that unit for a ruling, the cap is never raised silently. Rootless Docker `--storage-opt size=` support depends on the storage driver and filesystem quotas, so venue support is likewise unproved until a zero-model venue canary shows the inspect fields and an over-cap write failing.

## What this does not establish

Allocation admission (caps must still be priced per unit and device, including conditional L-B, re-issues, cleanup/verify, recovery, ChronoMesh state/progress, blinded copies and harness roots, against a fresh disk read), venue enforcement, recovery, or that any unit is dispatch-ready. SWE grading containers created by the upstream grader, host harness/venv roots, and ChronoMesh progress/state remain outside this harness change and stay named allocation blockers. Progress in this harness is stdout, bounded by the node log cap; no harness checkpoint file exists in production code.
