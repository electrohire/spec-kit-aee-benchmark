"""The campaign arm vocabulary: the single source every module consumes.

Before this module existed, the arm names were re-enumerated in more
than ten places in four mutually inconsistent variants, and the
fourth arm (Study L's authored arm) was silently missing from
several of them. The sharpest instance: the telemetry schema's enum
omitted the authored arm, so identity validation rejected the arm
before any model call (the Wave L-0 arm D halt, December 2026).
Every consumer now imports from here — the experiment registry, the
telemetry schema, the fleet letter map, the workflow AEE set, the
lifecycle report, the upstream adapter, reporting and the CLI — so
adding or renaming an arm is a one-place change, and
tests/test_arm_vocabulary.py fails if any consumer's copy drifts
from this one.
"""

# The pilot/default arm set (Arms A-C).
ARMS = ("baseline", "spec_kit", "spec_kit_aee")

# Study L (prospective, 2026-11-29): Arm D — spec-kit + AEE with the
# specs, claims and task-specific tests authored for the task and
# priced to the deliverable — is a fourth arm identity, distinct
# from Arm C (``spec_kit_aee``: the same flow verifying against a
# genuinely pre-existing suite).
AUTHORED_ARM = "spec_kit_aee_authored"

# The full arm vocabulary a campaign may name.
ALL_ARMS = ARMS + (AUTHORED_ARM,)

# The matched-repair cloud-port arms: a separate family that shares
# the telemetry contract but is never a campaign arm.
MATCHED_ARMS = ("diagnose", "repair_ordinary", "repair_guided", "repair_workflow")

# Every arm the telemetry schema may log: the campaign vocabulary
# plus the matched-repair family. Derived, never re-typed, so a new
# campaign arm enters the telemetry enum by construction.
TELEMETRY_ARMS = ALL_ARMS + MATCHED_ARMS

# Study L assignment-artifact letters, one per campaign arm.
ARM_LETTERS = {
    "baseline": "A",
    "spec_kit": "B",
    "spec_kit_aee": "C",
    "spec_kit_aee_authored": "D",
}
LETTER_ARMS = {letter: arm for arm, letter in ARM_LETTERS.items()}

# The arms that run the AEE/Evaluator phase discipline: Arm C and
# Arm D run identical phases and extensions; they differ only in the
# verifier rule recorded per attempt.
AEE_ARMS = ("spec_kit_aee", "spec_kit_aee_authored")

# Verifier provenance per arm (experiment spec K-2 made mechanical):
# recorded on every attempt identity, so C and D stay separate in
# the store, in metering and in every report. ``none`` is the
# recorded value for arms with no verifier rule; arms outside this
# vocabulary (for example the matched-repair arms) have no
# provenance and none is invented for them.
VERIFIER_PROVENANCE = {"baseline": "none", "spec_kit": "none",
                       "spec_kit_aee": "preexisting",
                       AUTHORED_ARM: "authored_for_task"}


def verifier_provenance_of(arm):
    return VERIFIER_PROVENANCE.get(arm)
