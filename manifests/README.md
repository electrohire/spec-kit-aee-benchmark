# Manifests: freeze chain index

Freeze files are immutable records. A freeze's `freeze_id` is the
hash of its own contents, so supersession is never written into an
old freeze (an added field would invalidate the record); it is
recorded here, and — where the chain has one — in the superseding
freeze's own `supersedes` field. This index is the map a reader of
this directory otherwise had no way to draw (slop pass BEN-11,
2026-12-02).

## Offline chain (SWE-bench pilot era)

All four pin the same pilot config and seed; each successor's file
set is a superset of its predecessor's (verified from the records).

| File | freeze_id | Status |
|---|---|---|
| `offline-freeze.json` | `d4e687cc98e4e1859af5969ea35ed56b284f91437e53da5ca7c5d6100356dd77` | superseded by v1 |
| `offline-freeze-v1.json` | `f7040ac517a6980888197fc923407a3a0b51caffc63535be75f4129985d32b69` | superseded by v2 |
| `offline-freeze-v2.json` | `60289b8dbe09687e2e61bff7d08bd8f4ffd32cc667b5f4fb4614c1eb21807f1b` | superseded by v3 |
| `offline-freeze-v3.json` | `af94c23b0015a496242aeb7820484d16d20b1df5fc2fa500c5e54a3a5ee8dc9d` | last of the offline chain; no successor |

## Condensation record

`freeze-condensation-v1.json` predates the freeze_id shape: it
carries `freeze`/`created` keys and no `freeze_id`. It is a
standalone record, part of neither chain.

## Wave L-0 chain (Study L)

- `freeze-study-l-wave-l0.json` — the base campaign freeze. Its
  committed test (`test_committed_freeze_is_this_build`) makes it
  a this-build record: it is rebuilt whenever frozen harness source
  changes, so its freeze_id moves with the tree. Read the current
  value from the file; the ids below are the stable as-run records.
- `freeze-study-l-wave-l0-superseding.json` — freeze_id
  `d55c0207431928098a77c34dd3ddc4f93a76078fed364ad3324ed4ef6a61c363`,
  the gate-proven production freeze; its `supersedes` field names
  the pre-production base
  `4524d7f423c5d4d5adcd4168bf13780542e1a8c4449405ed55cfd205ec519419`.
  As-run record; never rebuilt.
- `freeze-study-l-wave-l0-smoke.json` — freeze_id
  `7f959200373670f0b6a130886cf63f115d9684b243b5369dc91159db83d7e028`,
  the smoke campaign freeze. As-run record; never rebuilt.
- The derived production freeze
  `bc810dc24068ac3d96416dcd63d695541e7b66c608ffdae090ef195700df49c3`
  (the superseding freeze with its schedule reduced to the five
  unrun attempts, under the owner's fresh-store ruling) lives with
  the wave records, not in this repository.

## Other files

- `tasks.json` — the SWE-bench pilot task set the offline freezes
  pin.
- `versions.json` — SWE-bench pilot pins only (extension archives,
  vendored digests, grading commits); its own `scope` field says
  so. Study L serving pins live in
  `src/benchmark_runner/preflight.py` and the freeze manifests.
