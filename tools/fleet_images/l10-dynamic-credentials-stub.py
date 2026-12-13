"""DEVIATION (owner Decision 39, 2026-12-13): L-10 image stub.

AXIOVEX/glossa-lab at base
643e68d2665030c6f5d0d2272e90c980dd46cfb6 hard-codes an import of
``dynamic_credentials`` from Muse VM credential machinery that is
not in the repo, not declared, and absent in any portable image, so
the registered backend suite cannot even collect. This minimal stub
is baked into the L-10 sandbox image only, identical for every arm.
It is NOT the real module and contains no credential machinery, no
credential names or values, and no network access: attaching a
surrogate raises, and reading a response only JSON-decodes it. The
base tests monkeypatch ``add_surrogate_to_request`` and fake HTTP.
"""
from __future__ import annotations

import json


def add_surrogate_to_request(request, credential_name, *,
                             allowed_hosts=None):
    """Refuse: no credentials exist in the benchmark sandbox."""
    raise RuntimeError(
        "L-10 benchmark stub (Decision 39): credential surrogates "
        "are unavailable in the network-none sandbox image")


def read_json_response(response):
    """JSON-decode an HTTP response body."""
    return json.loads(response.read().decode("utf-8"))
