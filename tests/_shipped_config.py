"""Shared rule for tests that read the committed ``config/helm-routes.yaml`` (HELM-285/289, R2 S-1).

The shipped file legitimately carries (a) temporary ``TEST_*`` bake-off tiers and (b) pool tiers that
set ``base_url`` together with ``backend:``. Tests about "what ships" must ignore (a) and accept (b).
"""
from __future__ import annotations


def shipped_tiers(routes: dict) -> dict:
    """Return the tiers a release actually ships: ``TEST_*`` keys dropped, non-dict entries dropped.

    A tier with ``base_url`` is legal only if it also sets ``backend`` (the pool label); anything else
    raises ``ValueError`` naming the tiers, so a test fails loudly instead of passing on a bad file.
    """
    tiers = {k: v for k, v in (routes.get("tiers") or {}).items()
             if isinstance(v, dict) and not str(k).startswith("TEST_")}
    bad = sorted(k for k, v in tiers.items() if v.get("base_url") and not v.get("backend"))
    if bad:
        raise ValueError(f"tiers with base_url but no backend: {bad}")
    return tiers
