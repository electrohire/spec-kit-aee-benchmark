"""Serving constants for local inference outside the Pair D recipe.

Pair D itself is defined once, in benchmark_runner.preflight
(PAIR_D_RECIPE), and is not repeated here. What lives here are the
local-serving facts other modules used to re-type as bare literals
(slop pass BEN-07, 2026-12-02): the local model's name and the
local endpoint defaults. Values are unchanged from the literals
they replace.
"""

# The local weights' model name, as the local server reports it.
# NOT the Pair D alias: Pair D serves the quantized build under
# "qwen3.8-27b-q5" (preflight.PAIR_D_RECIPE); this is the name the
# unquantized local model answers to in the upstream and probe
# paths.
LOCAL_MODEL_NAME = "qwen3.8-27b"

# local_provider's default endpoint (the LOCAL_MODEL_BASE_URL
# environment variable overrides it).
DEFAULT_LOCAL_BASE_URL = "http://localhost:8080/v1"

# The loopback form of the local endpoint, as frozen into the
# Study L campaign configuration (study_l.LOCAL_BASE_URL).
LOOPBACK_LOCAL_BASE_URL = "http://127.0.0.1:8080/v1"
