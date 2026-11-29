#!/usr/bin/env python3
"""Unit tests — HELM cloud-cascade per-app ORDERED permission routing.

Spec: <ops-tree>/docs/specs/2026-07-18_helm-cloud-cascade-app-permissions-spec-v1.md §5,
REVISED 20260718-2: llm_access is an ORDERED PREFERENCE LIST from
{free, cdp, paid, FORGE} — list order = routing priority; FORGE = local Ollama
as an in-list (usually terminal) modality; default/unknown/legacy/empty => ["FORGE"].

Covers the PURE functions: order_tiers_by_access, resolve_app_llm_access,
_tier_modality_of, _is_free_cap_exhausted (the account-wide free-cap detector
ported from Example-App src/openrouter_llm.py).

SAFETY: the proxy module is NEVER imported. The functions under test (plus their
module-level constants) are extracted from the candidate source with `ast` and
exec'd in an isolated namespace — no port bind, no network, no config reads, no
side effects. Safe to run next to the live service.

Run:   python3 <old-home>/test_helm_permissions.py        (standalone runner)
  or:  pytest <old-home>/test_helm_permissions.py
Env:   HELM_PERMISSIONS_SRC=/path/to/proxy.py overrides the source searched.
"""
import ast
import os
import sys
from pathlib import Path

_SEARCH = [
    os.environ.get("HELM_PERMISSIONS_SRC") or "",
    # INFRA-464 (20261019): the repo copy IS the live file; the frozen <old-home>
    # candidates are archived and no longer searched.
    str(Path(__file__).resolve().parents[1] / "helm-proxy-v2.py"),
]

_WANTED_FUNCS = {"order_tiers_by_access", "resolve_app_llm_access",
                 "_tier_modality_of", "_is_free_cap_exhausted"}
_WANTED_CONSTS = {"_CLOUD_MODALITIES", "_FORGE_MODALITY", "_ALL_MODALITIES",
                  "_CLOUD_MASTER_TRUTHY", "_PERMISSION_EXEMPT_KEYS", "_DEFAULT_LLM_ACCESS"}


def _load_pure_namespace():
    src_path = next((Path(p) for p in _SEARCH if p and Path(p).exists()), None)
    assert src_path is not None, f"no proxy source found in {_SEARCH!r}"
    tree = ast.parse(src_path.read_text())
    keep = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in _WANTED_FUNCS:
            keep.append(node)
        elif isinstance(node, ast.Assign):
            names = {t.id for t in node.targets if isinstance(t, ast.Name)}
            if names & _WANTED_CONSTS:
                keep.append(node)
    ns = {"_apps": {}}  # module-global read by resolve_app_llm_access
    exec(compile(ast.Module(body=keep, type_ignores=[]), str(src_path), "exec"), ns)
    missing = _WANTED_FUNCS - set(ns)
    assert not missing, f"functions not found in {src_path}: {missing}"
    return ns, src_path


NS, SRC = _load_pure_namespace()
order_tiers_by_access = NS["order_tiers_by_access"]
resolve_app_llm_access = NS["resolve_app_llm_access"]
_tier_modality_of = NS["_tier_modality_of"]
_is_free_cap_exhausted = NS["_is_free_cap_exhausted"]


def _set_apps(apps_doc):
    """Point the extracted resolve_app_llm_access at a fake helm-apps.yaml doc."""
    NS["_apps"] = apps_doc


# ---- fixtures (mirror candidate helm-routes.yaml shapes) ----------------------
LOCAL = ("LOCAL_HEAVY", {"provider": "ollama", "model": "huihui_ai/Qwen3.6-abliterated:35b"})
LOCAL2 = ("LOCAL_MID", {"provider": "ollama", "model": "huihui-e2b-16k"})
FREE = ("CLOUD_FREE", {"provider": "openrouter",
                       "model": "nvidia/nemotron-3-super-120b-a12b:free", "modality": "free"})
FREE2 = ("CLOUD_FREE_B", {"provider": "openrouter",
                          "model": "qwen/qwen3-32b:free", "modality": "free"})
CDP = ("CLOUD_CDP", {"provider": "cdp", "model": "claude-web-session", "modality": "cdp"})
PAID = ("CLOUD_PREMIUM", {"provider": "openrouter", "model": "sonnet-4-6", "modality": "paid"})
UNTAGGED = ("CLOUD_MYSTERY", {"provider": "openrouter", "model": "x:free"})  # no modality tag
CLAUDE_CODE = ("CLAUDE_CODE", {"provider": "claude_code", "model": None})
FORCED = ("FORCED", {"provider": "ollama", "model": "forced-model"})
# raw collection order from pick_tier_chain is [local, cloud] — ordering must be
# imposed by order_tiers_by_access, so fixtures deliberately start local-first.
TIERS = [LOCAL, FREE, CDP, PAID]


# ---- required cases (coordinator rev 20260718-2) ------------------------------
def test_free_cdp_forge_routes_free_then_cdp_then_local():
    # Example-App's list: free cloud FIRST, cdp second, FORGE (local) LAST.
    out = order_tiers_by_access(TIERS, ["free", "cdp", "FORGE"], True)
    assert out == [FREE, CDP, LOCAL]


def test_forge_only_and_empty_and_none_local_only():
    assert order_tiers_by_access(TIERS, ["FORGE"], True) == [LOCAL]
    assert order_tiers_by_access(TIERS, [], True) == [LOCAL]      # empty == ["FORGE"]
    assert order_tiers_by_access(TIERS, None, True) == [LOCAL]


def test_paid_forge_routes_paid_then_local_no_free_no_cdp():
    out = order_tiers_by_access(TIERS, ["paid", "FORGE"], True)
    assert out == [PAID, LOCAL]


def test_cloud_master_off_collapses_to_local_regardless():
    assert order_tiers_by_access(TIERS, ["free", "cdp", "FORGE"], False) == [LOCAL]
    assert order_tiers_by_access(TIERS, ["paid"], False) == [LOCAL]
    assert order_tiers_by_access(TIERS, [], False) == [LOCAL]


def test_unknown_app_id_gets_default_forge():
    _set_apps({
        "apps": {"MAIU7K2P9QX4": {"name": "example-app",
                                  "llm_access": ["free", "cdp", "FORGE"]}},
        "default": {"llm_access": ["FORGE"], "search_access": ["free"]},
    })
    try:
        assert resolve_app_llm_access("NOT-A-REAL-APP") == ["FORGE"]
        assert resolve_app_llm_access(None) == ["FORGE"]     # absent app_id
        assert resolve_app_llm_access("") == ["FORGE"]       # blank app_id
        assert resolve_app_llm_access("MAIU7K2P9QX4") == ["free", "cdp", "FORGE"]
        # end-to-end: unknown app + master ON => local only
        acc = resolve_app_llm_access("NOT-A-REAL-APP")
        assert order_tiers_by_access(TIERS, acc, True) == [LOCAL]
        # end-to-end: Example-App => free -> cdp -> local
        acc = resolve_app_llm_access("MAIU7K2P9QX4")
        assert order_tiers_by_access(TIERS, acc, True) == [FREE, CDP, LOCAL]
    finally:
        _set_apps({})


# ---- additional coverage ------------------------------------------------------
def test_missing_apps_file_and_empty_list_normalize_to_forge():
    _set_apps({})  # helm-apps.yaml absent => _load_yaml_or_json returns {}
    assert resolve_app_llm_access("ANY") == ["FORGE"]
    assert resolve_app_llm_access(None) == ["FORGE"]
    _set_apps({"apps": {"X": {"llm_access": []}}})  # empty [] == ["FORGE"]
    try:
        assert resolve_app_llm_access("X") == ["FORGE"]
    finally:
        _set_apps({})


def test_list_order_is_authoritative_not_fixed_ladder():
    # Order comes from the LIST, not a hardcoded free<cdp<paid ranking.
    assert order_tiers_by_access(TIERS, ["cdp", "free", "FORGE"], True) == [CDP, FREE, LOCAL]
    assert order_tiers_by_access(TIERS, ["FORGE", "free"], True) == [LOCAL, FREE]


def test_no_forge_in_list_appends_local_floor_terminal():
    # LOCAL-FLOOR INVARIANT (fix 20260719, supersedes the rev2 "no FORGE =>
    # no local tier" doctrine): a FORGE-less llm_access (census sync emits
    # e.g. Example-App as [free, cdp]) gets the local group appended TERMINAL —
    # the chain always ends in the $0 floor, never comes back empty.
    assert order_tiers_by_access(TIERS, ["free"], True) == [FREE, LOCAL]
    assert order_tiers_by_access(TIERS, ["free", "cdp"], True) == [FREE, CDP, LOCAL]


def test_local_floor_survives_when_classification_has_no_cloud_tier():
    # LIVE REPRO 20260719: bare /api/chat => classification `drafting` =>
    # raw chain [LOCAL_MID] only (no cloud_tier, writing lock). App
    # MAIUU4GCPACB llm_access [free, cdp] (no FORGE) + CLOUD_MASTER on used
    # to filter the ONLY tier out => [] => {"error": "no tier resolved"}.
    # The floor must survive: chain == the local tier, never empty.
    assert order_tiers_by_access([LOCAL2], ["free", "cdp"], True) == [LOCAL2]
    # classification with no cloud_tier + [free, FORGE]: local floor kept.
    assert order_tiers_by_access([LOCAL2], ["free", "FORGE"], True) == [LOCAL2]
    # same list, master OFF: unchanged local-only behavior.
    assert order_tiers_by_access([LOCAL2], ["free", "cdp"], False) == [LOCAL2]


def test_cloud_granted_chain_nonempty_and_ends_local():
    # Invariant, both spellings of a cloud grant: chain is NON-empty and the
    # LAST entry is the local (ollama) floor.
    for acc in (["free", "cdp", "FORGE"], ["free", "cdp"], ["free"], ["cdp"]):
        out = order_tiers_by_access(TIERS, acc, True)
        assert out, f"empty chain for llm_access={acc}"
        assert out[-1][1].get("provider") == "ollama", f"no local floor for {acc}"


def test_forge_listed_position_kept_no_floor_duplicate():
    # FORGE explicitly listed non-terminal keeps its LISTED position and is
    # NOT re-appended by the floor rule (no duplicates).
    out = order_tiers_by_access(TIERS, ["FORGE", "free"], True)
    assert out == [LOCAL, FREE]
    assert sum(1 for _k, s in out if s.get("provider") == "ollama") == 1


def test_group_order_preserved_within_modality():
    tiers = [LOCAL, LOCAL2, FREE, FREE2, PAID]
    out = order_tiers_by_access(tiers, ["free", "FORGE"], True)
    assert out == [FREE, FREE2, LOCAL, LOCAL2]  # rotation ladder order kept per group


def test_untagged_cloud_tier_dropped_fail_closed():
    out = order_tiers_by_access([LOCAL, UNTAGGED, FREE], ["free", "cdp", "paid", "FORGE"], True)
    assert out == [FREE, LOCAL]


def test_case_insensitive_and_duplicates():
    assert order_tiers_by_access(TIERS, ["FREE", " Cdp ", "forge"], True) == [FREE, CDP, LOCAL]
    assert order_tiers_by_access(TIERS, ["free", "FREE", "FORGE", "free"], True) == [FREE, LOCAL]


def test_unknown_tokens_ignored():
    assert order_tiers_by_access(TIERS, ["bogus", "free", "FORGE"], True) == [FREE, LOCAL]
    # all-invalid list falls back to ["FORGE"]
    assert order_tiers_by_access(TIERS, ["bogus", "nope"], True) == [LOCAL]


def test_exempt_synthesized_entries_emit_first():
    # CLAUDE_CODE prefer-entry + FORCED are exempt (gated downstream by
    # spark_only/panic/human-escape) — keeps legacy `coding` chains byte-identical.
    tiers = [CLAUDE_CODE, LOCAL, PAID]
    assert order_tiers_by_access(tiers, ["FORGE"], False) == [CLAUDE_CODE, LOCAL]
    assert order_tiers_by_access(tiers, ["paid", "FORGE"], True) == [CLAUDE_CODE, PAID, LOCAL]
    assert order_tiers_by_access([FORCED, LOCAL], [], False) == [FORCED, LOCAL]


def test_empty_and_malformed_inputs():
    assert order_tiers_by_access([], ["free"], True) == []
    assert order_tiers_by_access(None, ["free"], True) is None
    assert order_tiers_by_access([LOCAL, "garbage"], ["free", "FORGE"], True) == [LOCAL]
    # bare string llm_access iterates per-char -> no valid tokens -> ["FORGE"]
    assert order_tiers_by_access(TIERS, "free", True) == [LOCAL]
    assert order_tiers_by_access(TIERS, 42, True) == [LOCAL]  # non-iterable -> ["FORGE"]


def test_tier_modality_of():
    assert _tier_modality_of(LOCAL[1]) == "forge"     # provider ollama == FORGE
    assert _tier_modality_of(FREE[1]) == "free"
    assert _tier_modality_of(CDP[1]) == "cdp"
    assert _tier_modality_of(PAID[1]) == "paid"
    assert _tier_modality_of(UNTAGGED[1]) is None     # untagged cloud -> drop
    assert _tier_modality_of({"provider": "openrouter", "modality": "BOGUS"}) is None
    assert _tier_modality_of(None) is None


def test_free_cap_detector_matches_example_app_semantics():
    # Ported from Example-App src/openrouter_llm.py — same inputs, same verdicts.
    assert _is_free_cap_exhausted(429, '{"error":{"message":"Rate limit exceeded: free-models-per-day"}}') is True
    assert _is_free_cap_exhausted(429, "Rate limit exceeded: daily quota for free tier") is True
    assert _is_free_cap_exhausted(429, "throttled, retry later") is False      # per-model 429 -> rotate
    assert _is_free_cap_exhausted(500, "free-models-per-day") is False         # not a 429
    assert _is_free_cap_exhausted(429, "") is False
    assert _is_free_cap_exhausted(None, "ratelimit free per day") is True      # status unknown, wording matches


# ---- standalone runner --------------------------------------------------------
def _main():
    import traceback
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    failed = 0
    print(f"source under test: {SRC}")
    for name, fn in tests:
        try:
            fn()
            print(f"PASS  {name}")
        except Exception:
            failed += 1
            print(f"FAIL  {name}")
            traceback.print_exc()
    print(f"{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(_main())
