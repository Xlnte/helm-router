#!/usr/bin/env python3
"""Unit tests — HELM Stage-1 per-run governance (candidate 20260718-stage1).

Spec: <ops-tree>/docs/specs/2026-07-18_helm-cloud-cascade-app-permissions-spec-v1.md
Stage-1 additions (20260718): per-run llm_route ATTENUATION (subset-only —
reorder/remove, never add), paid_access gate (default prohibited; ask ==
prohibited until Stage-2), max_price_per_mtok price cap against
helm-model-prices.yaml, max_cost_usd per-run soft budget ceiling, and the
gated human-escape relax (CLOUD_MASTER on + modality in effective llm_access).

Covers the PURE functions: attenuate, apply_paid_access, _model_price,
filter_tiers_by_price, apply_budget_ceiling, budget_gates_tier,
estimate_paid_cost_usd, escape_relax_allowed, _list_has_cloud_modality —
plus regression composition with order_tiers_by_access / resolve_app_llm_access
proving the legacy/no-app_id path stays local-only.

SAFETY (same harness pattern as test_helm_permissions.py): the proxy module is
NEVER imported. Functions + module-level constants are extracted from the
candidate source with `ast` and exec'd in an isolated namespace — no port bind,
no network, no config reads, no side effects. Safe next to the live service.

Run:   python3 <old-home>/test_helm_stage1.py        (standalone runner)
  or:  pytest <old-home>/test_helm_stage1.py
Env:   HELM_STAGE1_SRC=/path/to/proxy.py overrides the source searched.
"""
import ast
import json
import os
import re
import sys
import threading
import time
from pathlib import Path

_SEARCH = [
    os.environ.get("HELM_STAGE1_SRC") or "",
    # INFRA-464 (20261019): the repo copy IS the live file; the frozen <old-home>
    # candidates are archived and no longer searched.
    str(Path(__file__).resolve().parents[1] / "helm-proxy-v2.py"),
]

_WANTED_FUNCS = {
    # Stage-1
    "attenuate", "apply_paid_access", "_model_price", "filter_tiers_by_price",
    "apply_budget_ceiling", "budget_gates_tier", "estimate_paid_cost_usd",
    "escape_relax_allowed", "_list_has_cloud_modality",
    # base cascade (composition/regression)
    "order_tiers_by_access", "resolve_app_llm_access", "_tier_modality_of",
    # orfree (20260719): discovery + largest-first rotation for the free rung
    "_is_free_cap_exhausted", "_or_param_size_b", "rank_free_models_largest_first",
    "_or_model_is_free_text", "build_free_rotation", "_or_response_empty",
    "_free_rotation_advance_reason", "get_free_model_rotation",
    "_call_openrouter_free_rotation",
}
_WANTED_CONSTS = {
    "_CLOUD_MODALITIES", "_FORGE_MODALITY", "_ALL_MODALITIES",
    "_CLOUD_MASTER_TRUTHY", "_PERMISSION_EXEMPT_KEYS", "_DEFAULT_LLM_ACCESS",
    "_PAID_ACCESS_VALUES", "_PAID_MODALITY", "_STAGE1_KNOB_KEYS",
    # orfree consts + module state (cache dict + lock assigns)
    "_OR_MODELS_URL", "_OR_FREE_SEED", "_OR_SIZE_RE",
    "_or_free_cache", "_or_free_lock",
}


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
    # module globals read by extractees. orfree additions: stdlib modules used
    # by the extracted functions/consts (re.compile in _OR_SIZE_RE, json/time
    # in the rotation executor, threading.Lock for _or_free_lock), a no-op
    # log_line, and an empty _conf (=> documented defaults). Still NO network,
    # NO port bind: tests always inject `fetch`/`call`/`models`.
    ns = {"_apps": {}, "_prices": {}, "_run_spend": {},
          "re": re, "json": json, "time": time, "threading": threading,
          "log_line": lambda *a, **k: None, "_conf": {}}
    exec(compile(ast.Module(body=keep, type_ignores=[]), str(src_path), "exec"), ns)
    missing = _WANTED_FUNCS - set(ns)
    assert not missing, f"functions not found in {src_path}: {missing}"
    return ns, src_path


NS, SRC = _load_pure_namespace()
attenuate = NS["attenuate"]
apply_paid_access = NS["apply_paid_access"]
_model_price = NS["_model_price"]
filter_tiers_by_price = NS["filter_tiers_by_price"]
apply_budget_ceiling = NS["apply_budget_ceiling"]
budget_gates_tier = NS["budget_gates_tier"]
estimate_paid_cost_usd = NS["estimate_paid_cost_usd"]
escape_relax_allowed = NS["escape_relax_allowed"]
_list_has_cloud_modality = NS["_list_has_cloud_modality"]
order_tiers_by_access = NS["order_tiers_by_access"]
resolve_app_llm_access = NS["resolve_app_llm_access"]
_tier_modality_of = NS["_tier_modality_of"]
_is_free_cap_exhausted = NS["_is_free_cap_exhausted"]
_or_param_size_b = NS["_or_param_size_b"]
rank_free_models_largest_first = NS["rank_free_models_largest_first"]
_or_model_is_free_text = NS["_or_model_is_free_text"]
build_free_rotation = NS["build_free_rotation"]
_or_response_empty = NS["_or_response_empty"]
_free_rotation_advance_reason = NS["_free_rotation_advance_reason"]
get_free_model_rotation = NS["get_free_model_rotation"]
_call_openrouter_free_rotation = NS["_call_openrouter_free_rotation"]
_OR_FREE_SEED = NS["_OR_FREE_SEED"]


# ---- fixtures (mirror candidate helm-routes.yaml shapes) ----------------------
LOCAL = ("LOCAL_HEAVY", {"provider": "ollama", "model": "huihui_ai/Qwen3.6-abliterated:35b"})
FREE = ("CLOUD_FREE", {"provider": "openrouter",
                       "model": "nvidia/nemotron-3-super-120b-a12b:free", "modality": "free"})
CDP = ("CLOUD_CDP", {"provider": "cdp", "model": "claude-web-session", "modality": "cdp"})
PAID = ("CLOUD_PREMIUM", {"provider": "openrouter",
                          "model": "qwen/qwen3-32b", "modality": "paid"})
PAID_PRICEY = ("CLOUD_SONNET", {"provider": "openrouter",
                                "model": "anthropic/claude-sonnet-4-6", "modality": "paid"})
PAID_UNKNOWN = ("CLOUD_MYSTERY", {"provider": "openrouter",
                                  "model": "vendor/not-in-price-map", "modality": "paid"})
CLAUDE_CODE = ("CLAUDE_CODE", {"provider": "claude_code", "model": None})
TIERS = [LOCAL, FREE, CDP, PAID]
PRICES = {"models": {
    "nvidia/nemotron-3-super-120b-a12b:free": 0.0,
    "qwen/qwen3-32b:free": 0.0,
    "qwen/qwen3-32b": 0.28,
    "anthropic/claude-sonnet-4-6": 15.00,
}}


# ---- (a) attenuate: subset-only, run order, absent => unchanged ---------------
def test_attenuate_keeps_run_order_of_permitted_subset():
    # run reorders the permitted subset — its ORDER wins, membership from app.
    assert attenuate(["free", "cdp", "FORGE"], ["cdp", "free"]) == ["cdp", "free"]
    # run removes a modality: allowed.
    assert attenuate(["free", "cdp", "FORGE"], ["FORGE"]) == ["FORGE"]
    # case-insensitive matching; APP's original spelling preserved.
    assert attenuate(["free", "FORGE"], ["forge", "FREE"]) == ["FORGE", "free"]
    # duplicates in the run route: first occurrence wins.
    assert attenuate(["free", "FORGE"], ["free", "free", "FORGE"]) == ["free", "FORGE"]


def test_attenuate_absent_or_empty_returns_app_list_unchanged():
    assert attenuate(["free", "cdp", "FORGE"], None) == ["free", "cdp", "FORGE"]
    assert attenuate(["free", "cdp", "FORGE"], []) == ["free", "cdp", "FORGE"]
    # malformed run route (bare string / dict / int) => app list unchanged
    # (fail closed: a bad override never widens anything).
    assert attenuate(["free", "FORGE"], "paid") == ["free", "FORGE"]
    assert attenuate(["free", "FORGE"], {"paid": 1}) == ["free", "FORGE"]
    assert attenuate(["free", "FORGE"], 42) == ["free", "FORGE"]
    # malformed APP perms => local-only default ["FORGE"]; a run route naming
    # only cloud modalities then attenuates to [] (nothing permitted matches),
    # which order_tiers_by_access normalizes to local-only — never cloud.
    assert attenuate(None, None) == ["FORGE"]
    assert attenuate("free", None) == ["FORGE"]
    assert attenuate(None, ["free"]) == []
    assert order_tiers_by_access(TIERS, attenuate(None, ["free"]), True) == [LOCAL]


def test_attenuate_drops_non_permitted_modalities():
    assert attenuate(["free", "FORGE"], ["cdp", "free"]) == ["free"]
    assert attenuate(["free", "FORGE"], ["bogus", "FORGE"]) == ["FORGE"]
    # run naming ONLY non-permitted modalities => empty effective list
    # (downstream order_tiers_by_access normalizes [] -> local-only).
    assert attenuate(["free", "FORGE"], ["cdp"]) == []
    assert order_tiers_by_access(TIERS, attenuate(["free", "FORGE"], ["cdp"]), True) == [LOCAL]


# ---- (b) run can NEVER add paid (or anything) the app lacks -------------------
def test_run_cannot_add_paid_when_app_lacks_it():
    assert attenuate(["free", "cdp", "FORGE"], ["paid", "free"]) == ["free"]
    assert attenuate(["free", "FORGE"], ["paid"]) == []
    assert attenuate(["FORGE"], ["paid", "free", "cdp"]) == []
    # end-to-end: Example-App-shaped app + a run asking for paid => no paid tier ever.
    eff, _ = apply_paid_access(attenuate(["free", "cdp", "FORGE"],
                                         ["paid", "free", "FORGE"]), "allowed")
    out = order_tiers_by_access(TIERS, eff, True)
    assert PAID not in out and out == [FREE, LOCAL]


# ---- (c) paid_access gate -----------------------------------------------------
def test_paid_access_prohibited_and_default_strip_paid():
    assert apply_paid_access(["paid", "free", "FORGE"], "prohibited") == (["free", "FORGE"], False)
    assert apply_paid_access(["paid", "free", "FORGE"], None) == (["free", "FORGE"], False)  # absent
    assert apply_paid_access(["paid", "free", "FORGE"], "bogus-value") == (["free", "FORGE"], False)
    assert apply_paid_access(["paid", "PAID", "free"], "prohibited") == (["free"], False)


def test_paid_access_ask_strips_and_flags_for_logging():
    assert apply_paid_access(["paid", "free", "FORGE"], "ask") == (["free", "FORGE"], True)
    assert apply_paid_access(["paid", "free", "FORGE"], " ASK ") == (["free", "FORGE"], True)
    # ask with NO paid present: nothing stripped, no event.
    assert apply_paid_access(["free", "FORGE"], "ask") == (["free", "FORGE"], False)


def test_paid_access_allowed_keeps_paid():
    assert apply_paid_access(["paid", "free", "FORGE"], "allowed") == (["paid", "free", "FORGE"], False)
    assert apply_paid_access(["paid", "free", "FORGE"], "ALLOWED") == (["paid", "free", "FORGE"], False)
    # malformed effective list => [] (fail closed).
    assert apply_paid_access("paid", "allowed") == ([], False)
    assert apply_paid_access(None, "allowed") == ([], False)


# ---- (d) price cap ------------------------------------------------------------
def test_price_cap_drops_over_threshold_keeps_free_and_local():
    chain = [FREE, PAID, PAID_PRICEY, LOCAL]
    assert filter_tiers_by_price(chain, 1.0, PRICES) == [FREE, PAID, LOCAL]   # 15.0 > 1.0 dropped
    assert filter_tiers_by_price(chain, 0.1, PRICES) == [FREE, LOCAL]         # 0.28 > 0.1 dropped
    assert filter_tiers_by_price(chain, 20.0, PRICES) == chain                # all under cap
    assert filter_tiers_by_price(chain, 0.0, PRICES) == [FREE, LOCAL]         # only $0 survive


def test_price_cap_absent_is_identity():
    chain = [FREE, PAID, PAID_UNKNOWN, LOCAL]
    assert filter_tiers_by_price(chain, None, PRICES) is chain  # no cap => untouched object
    assert filter_tiers_by_price([], 1.0, PRICES) == []
    assert filter_tiers_by_price(None, 1.0, PRICES) is None


def test_price_cap_unknown_model_dropped_fail_closed():
    assert filter_tiers_by_price([PAID_UNKNOWN, LOCAL], 100.0, PRICES) == [LOCAL]
    # unknown model + empty price map: only the :free suffix rule resolves.
    assert filter_tiers_by_price([FREE, PAID, LOCAL], 100.0, {}) == [FREE, LOCAL]
    # malformed cap => treated as 0.0 (fail closed, never silently uncapped).
    assert filter_tiers_by_price([FREE, PAID, LOCAL], "not-a-number", PRICES) == [FREE, LOCAL]
    assert filter_tiers_by_price([FREE, PAID, LOCAL], -5, PRICES) == [FREE, LOCAL]


def test_price_cap_exempt_entries_kept():
    chain = [CLAUDE_CODE, ("FORCED", {"provider": "openrouter", "model": "x"}), PAID_PRICEY, LOCAL]
    out = filter_tiers_by_price(chain, 0.0, PRICES)
    assert out == [CLAUDE_CODE, ("FORCED", {"provider": "openrouter", "model": "x"}), LOCAL]


def test_model_price_resolution():
    assert _model_price("qwen/qwen3-32b", PRICES) == 0.28
    assert _model_price("anything-at-all:free", PRICES) == 0.0   # suffix seed rule
    assert _model_price("vendor/not-in-price-map", PRICES) is None
    assert _model_price("qwen/qwen3-32b", {}) is None            # empty map, non-free
    assert _model_price(None, PRICES) is None
    flat = {"m1": 1.5}                                           # flat map accepted
    assert _model_price("m1", flat) == 1.5
    assert _model_price("m1", {"models": {"m1": "junk"}}) is None  # unparsable => unknown


# ---- (e) budget ceiling -------------------------------------------------------
def test_budget_ceiling_predicate():
    assert apply_budget_ceiling(0.0, None) is True        # no ceiling => allow
    assert apply_budget_ceiling(999.0, None) is True
    assert apply_budget_ceiling(0.0, 1.0) is True         # under => allow
    assert apply_budget_ceiling(1.0, 1.0) is False        # at line => block
    assert apply_budget_ceiling(2.0, 1.0) is False        # over => block
    assert apply_budget_ceiling(0.0, 0) is False          # ceiling 0 => never paid
    assert apply_budget_ceiling(None, 1.0) is True        # no spend yet => allow
    assert apply_budget_ceiling(0.0, "junk") is False     # malformed ceiling => fail closed
    assert apply_budget_ceiling("junk", 1.0) is False     # malformed spend => fail closed


def test_budget_gate_skips_paid_at_ceiling_never_free_local():
    spend = {"run-1": 5.0}
    # paid at/over ceiling => skip.
    assert budget_gates_tier(PAID[1], "run-1", 5.0, spend, PRICES) == (True, "ceiling_reached")
    assert budget_gates_tier(PAID[1], "run-1", 4.99, spend, PRICES) == (True, "ceiling_reached")
    # paid under ceiling => allowed.
    assert budget_gates_tier(PAID[1], "run-1", 10.0, spend, PRICES) == (False, "")
    # fresh run (no spend recorded) under ceiling => allowed.
    assert budget_gates_tier(PAID[1], "run-2", 10.0, spend, PRICES) == (False, "")
    # max_cost_usd 0 (Example-App) => paid blocked immediately.
    assert budget_gates_tier(PAID[1], "run-3", 0, {}, PRICES) == (True, "ceiling_reached")
    # FREE / LOCAL / CDP / claude_code are NEVER budget-gated, even at ceiling.
    for spec in (FREE[1], LOCAL[1], CDP[1], CLAUDE_CODE[1]):
        assert budget_gates_tier(spec, "run-1", 0, spend, PRICES) == (False, "")
    # ceiling without run identity => can't meter => block paid (fail closed).
    assert budget_gates_tier(PAID[1], None, 10.0, {}, PRICES) == (True, "no_run_id")
    assert budget_gates_tier(PAID[1], "  ", 10.0, {}, PRICES) == (True, "no_run_id")
    # unpriced paid model under a ceiling => can't meter => block (fail closed).
    assert budget_gates_tier(PAID_UNKNOWN[1], "run-1", 10.0, {}, PRICES) == (True, "unknown_price")
    # NO ceiling => gate inert even for paid.
    assert budget_gates_tier(PAID[1], "run-1", None, spend, PRICES) == (False, "")
    assert budget_gates_tier(PAID[1], None, None, {}, PRICES) == (False, "")


def test_paid_cost_estimate():
    usage = {"prompt": 1000, "completion": 500_000, "estimated": False}
    assert estimate_paid_cost_usd(usage, "qwen/qwen3-32b", PRICES) == 0.14  # 0.5M * 0.28/M
    assert estimate_paid_cost_usd(usage, "some:free", PRICES) == 0.0
    assert estimate_paid_cost_usd({}, "qwen/qwen3-32b", PRICES) == 0.0
    assert estimate_paid_cost_usd(None, "qwen/qwen3-32b", PRICES) == 0.0
    assert estimate_paid_cost_usd({"completion": "junk"}, "qwen/qwen3-32b", PRICES) == 0.0
    assert estimate_paid_cost_usd(usage, "vendor/not-in-price-map", PRICES) == 0.0  # defensive


# ---- (f) escape relax: ONLY when cloud_master on + modality in effective ------
def test_escape_relax_requires_cloud_master_on():
    eff = ["free", "cdp", "FORGE"]
    assert escape_relax_allowed(FREE[1], eff, True) is True
    assert escape_relax_allowed(FREE[1], eff, False) is False   # master OFF => unchanged
    assert escape_relax_allowed(CDP[1], eff, False) is False
    assert escape_relax_allowed(PAID[1], ["paid"], False) is False


def test_escape_relax_requires_modality_in_effective_list():
    assert escape_relax_allowed(PAID[1], ["free", "cdp", "FORGE"], True) is False  # paid not granted
    assert escape_relax_allowed(PAID[1], ["paid", "FORGE"], True) is True
    assert escape_relax_allowed(CDP[1], ["free", "FORGE"], True) is False
    assert escape_relax_allowed(FREE[1], ["FORGE"], True) is False
    # case-insensitive membership.
    assert escape_relax_allowed(FREE[1], ["FREE "], True) is True


def test_escape_relax_fails_closed_on_missing_or_odd_inputs():
    assert escape_relax_allowed(FREE[1], None, True) is False        # no stash => legacy
    assert escape_relax_allowed(FREE[1], "free", True) is False      # non-list => closed
    assert escape_relax_allowed(FREE[1], [], True) is False
    assert escape_relax_allowed(LOCAL[1], ["free", "FORGE"], True) is False   # forge != cloud
    assert escape_relax_allowed(CLAUDE_CODE[1], ["free"], True) is False      # modality None
    assert escape_relax_allowed({"provider": "openrouter", "model": "x"}, ["free"], True) is False  # untagged
    assert escape_relax_allowed(None, ["free"], True) is False


def test_list_has_cloud_modality():
    assert _list_has_cloud_modality(["free", "FORGE"]) is True
    assert _list_has_cloud_modality(["FORGE"]) is False
    assert _list_has_cloud_modality([]) is False
    assert _list_has_cloud_modality(None) is False
    assert _list_has_cloud_modality("free") is False  # non-list => no stash


# ---- (g) legacy / no-app_id path stays local-only (byte-identical default) ----
def test_legacy_no_app_id_composition_stays_local_only():
    NS["_apps"] = {}  # helm-apps.yaml missing (pre-census-sync deployment state)
    try:
        app_acc = resolve_app_llm_access(None)
        assert app_acc == ["FORGE"]
        # full Stage-1 wiring composition with NO knobs:
        eff, blocked = apply_paid_access(attenuate(app_acc, None), None)
        assert (eff, blocked) == (["FORGE"], False)      # effective == app list
        # cloud_master OFF (deployment default) => local-only chain.
        assert order_tiers_by_access(TIERS, eff, False) == [LOCAL]
        # even with cloud_master ON, default perms stay local-only.
        assert order_tiers_by_access(TIERS, eff, True) == [LOCAL]
        # no cap => price filter is identity (same object).
        chain = [LOCAL]
        assert filter_tiers_by_price(chain, None, {}) is chain
        # no ceiling => budget gate inert on the local tier.
        assert budget_gates_tier(LOCAL[1], None, None, {}, {}) == (False, "")
        # no stash + master off => escape gate exactly as before.
        assert escape_relax_allowed(FREE[1], None, False) is False
        # local-only effective list is never stashed onto the payload.
        assert _list_has_cloud_modality(eff) is False
    finally:
        NS["_apps"] = {}


def test_example_app_run_profile_no_paid_ever():
    # Example-App: llm_access [free, cdp, FORGE], paid prohibited, max_cost_usd 0.
    NS["_apps"] = {"apps": {"MAIU7K2P9QX4": {"name": "example-app",
                                             "llm_access": ["free", "cdp", "FORGE"]}},
                   "default": {"llm_access": ["FORGE"]}}
    try:
        app_acc = resolve_app_llm_access("MAIU7K2P9QX4")
        eff, blocked = apply_paid_access(attenuate(app_acc, ["free", "cdp", "FORGE"]),
                                         "prohibited")
        assert eff == ["free", "cdp", "FORGE"] and blocked is False
        out = order_tiers_by_access([LOCAL, FREE, CDP, PAID, PAID_PRICEY], eff, True)
        assert out == [FREE, CDP, LOCAL]                 # no paid tier in the chain at all
        # budget ceiling 0 is trivially satisfied — nothing paid remains to gate.
        assert all(budget_gates_tier(s, "mai-run-1", 0, {}, PRICES) == (False, "")
                   for _k, s in out)
        # escape relax applies to its granted modalities only when master is on.
        assert escape_relax_allowed(FREE[1], eff, True) is True
        assert escape_relax_allowed(PAID[1], eff, True) is False
    finally:
        NS["_apps"] = {}


def test_census_synced_forgeless_list_never_yields_empty_chain():
    # FIX 20260719 (local-floor invariant): the census sync writes Example-App's
    # llm_access as [free, cdp] — NO FORGE token. Full Stage-1 composition on
    # a no-cloud_tier classification (drafting: raw chain == [LOCAL] only)
    # must still resolve the local floor, never [] ("no tier resolved").
    NS["_apps"] = {"apps": {"MAIUU4GCPACB": {"name": "example-app",
                                             "llm_access": ["free", "cdp"]}},
                   "default": {"llm_access": []}}
    try:
        app_acc = resolve_app_llm_access("MAIUU4GCPACB")
        assert app_acc == ["free", "cdp"]
        eff, blocked = apply_paid_access(attenuate(app_acc, None), None)
        assert (eff, blocked) == (["free", "cdp"], False)
        # drafting-shaped raw chain (local_tier only, no cloud_tier):
        out = order_tiers_by_access([LOCAL], eff, True)
        assert out == [LOCAL]                        # floor survives, non-empty
        # classification WITH a cloud_tier: free first, local floor TERMINAL.
        out = order_tiers_by_access([LOCAL, FREE], eff, True)
        assert out == [FREE, LOCAL]
        assert out[-1][1].get("provider") == "ollama"
        # master OFF: byte-identical local-only behavior, unchanged.
        assert order_tiers_by_access([LOCAL, FREE], eff, False) == [LOCAL]
    finally:
        NS["_apps"] = {}


# ---- standalone runner --------------------------------------------------------
# ---- (h) orfree 20260719: size parse + LARGEST-FIRST ranking ------------------
def test_or_size_parse_prefers_total_params_and_none_for_unsized():
    assert _or_param_size_b("nvidia/nemotron-3-ultra-550b-a55b:free") == 550   # 550 beats a55b
    assert _or_param_size_b("nousresearch/hermes-3-llama-3.1-405b:free") == 405
    assert _or_param_size_b("nvidia/nemotron-3-super-120b-a12b:free") == 120   # 120 beats a12b
    assert _or_param_size_b("qwen/qwen3-next-80b-a3b-instruct:free") == 80
    assert _or_param_size_b("meta-llama/llama-3.3-70b-instruct:free") == 70
    assert _or_param_size_b("google/gemma-4-31b-it:free") == 31
    assert _or_param_size_b("openai/gpt-oss-20b:free") == 20
    assert _or_param_size_b("qwen/qwen3-coder:free") is None                   # unsized
    assert _or_param_size_b("") is None
    assert _or_param_size_b(None) is None


def test_rank_largest_first_seed_order():
    # the operator: best == biggest. Exactly the spec order; unsized sinks last.
    assert rank_free_models_largest_first(list(_OR_FREE_SEED)) == [
        "nvidia/nemotron-3-ultra-550b-a55b:free",
        "nousresearch/hermes-3-llama-3.1-405b:free",
        "nvidia/nemotron-3-super-120b-a12b:free",
        "qwen/qwen3-next-80b-a3b-instruct:free",
        "meta-llama/llama-3.3-70b-instruct:free",
        "google/gemma-4-31b-it:free",
        "nvidia/nemotron-3-nano-30b:free",  # benchmark primary ranks by SIZE here; primacy comes from helm-routes CLOUD_FREE model:
        "openai/gpt-oss-20b:free",
        "qwen/qwen3-coder:free",
    ]


def test_rank_unsized_sink_and_stability():
    ids = ["a/one:free", "b/two-7b:free", "c/three:free", "d/four-13b:free"]
    assert rank_free_models_largest_first(ids) == [
        "d/four-13b:free", "b/two-7b:free", "a/one:free", "c/three:free"]
    # ties keep input order (stable)
    assert rank_free_models_largest_first(["x/a-7b:free", "y/b-7b:free"]) == [
        "x/a-7b:free", "y/b-7b:free"]
    assert rank_free_models_largest_first([]) == []


def test_build_free_rotation_configured_is_benchmark_primary_first():
    # 20260719: the configured tier model (helm-routes CLOUD_FREE model:) is the
    # BENCHMARK-DRIVEN PRIMARY — tried FIRST regardless of size; the rest of the
    # discovered ids follow LARGEST-FIRST. (Supersedes the earlier seed-member-
    # no-priority semantics: the faithful-best pick must outrank raw size.)
    assert build_free_rotation("nvidia/nemotron-3-nano-30b:free",
                               ["x/big-200b:free", "y/small-7b:free"]) == [
        "nvidia/nemotron-3-nano-30b:free", "x/big-200b:free", "y/small-7b:free"]
    # dedup when discovery already contains the configured id — still first, once
    assert build_free_rotation("x/big-200b:free",
                               ["y/huge-900b:free", "x/big-200b:free", "z/small-7b:free"]) == [
        "x/big-200b:free", "y/huge-900b:free", "z/small-7b:free"]
    # discovery empty => configured alone
    assert build_free_rotation("m/solo-9b:free", []) == ["m/solo-9b:free"]
    # no configured model => pure largest-first over discovery
    assert build_free_rotation(None, ["y/small-7b:free", "x/big-200b:free"]) == [
        "x/big-200b:free", "y/small-7b:free"]


# ---- (i) orfree: /api/v1/models filter ---------------------------------------
def test_or_model_filter_free_text_only():
    ok = {"id": "a/m-9b:free", "pricing": {"prompt": "0", "completion": "0"},
          "architecture": {"modality": "text->text", "output_modalities": ["text"]}}
    assert _or_model_is_free_text(ok) is True
    # multimodal INPUT with text OUTPUT is fine
    vl = {"id": "n/vl-12b:free", "pricing": {"prompt": "0", "completion": "0"},
          "architecture": {"modality": "text+image->text", "output_modalities": ["text"]}}
    assert _or_model_is_free_text(vl) is True
    # paid pricing dropped
    paid = {"id": "a/m-9b:free", "pricing": {"prompt": "0.000001", "completion": "0"}}
    assert _or_model_is_free_text(paid) is False
    # audio/image-only output dropped
    audio = {"id": "g/lyria-3:free", "pricing": {"prompt": "0", "completion": "0"},
             "architecture": {"modality": "text->audio", "output_modalities": ["audio"]}}
    assert _or_model_is_free_text(audio) is False
    # non-':free' ids dropped (paid-block guard + 'openrouter/free' meta-router)
    assert _or_model_is_free_text({"id": "openrouter/free",
                                   "pricing": {"prompt": "0", "completion": "0"}}) is False
    assert _or_model_is_free_text({"id": "google/lyria-3-pro-preview",
                                   "pricing": {"prompt": "0", "completion": "0"}}) is False
    # malformed entries dropped
    assert _or_model_is_free_text(None) is False
    assert _or_model_is_free_text({"id": "a/m:free", "pricing": {"prompt": "x"}}) is False


# ---- (j) orfree: tightened TRUE-account-cap detector --------------------------
def test_free_cap_detector_never_matches_per_model_upstream_429():
    # THE driving regression: per-model transient 429 (with ':free' in the
    # echoed id) must NOT read as an account cap — it must ROTATE.
    assert _is_free_cap_exhausted(
        429, '{"error":{"message":"nvidia/nemotron-3-super-120b-a12b:free is '
             'temporarily rate-limited upstream"}}') is False
    # bare 'free' token + rate-limit wording no longer qualifies either
    assert _is_free_cap_exhausted(429, "rate limit: free model busy, retry") is False
    # TRUE account-cap wordings still detected
    assert _is_free_cap_exhausted(
        429, '{"error":{"message":"Rate limit exceeded: free-models-per-day"}}') is True
    assert _is_free_cap_exhausted(429, "rate-limit: daily quota reached") is True
    assert _is_free_cap_exhausted(500, "free-models-per-day") is False  # not a 429
    assert _is_free_cap_exhausted(429, "") is False


# ---- (k) orfree: rotation executor -------------------------------------------
_OK = (200, {"choices": [{"message": {"role": "assistant", "content": "hi"}}]})
_RL = (429, {"error": {"message": "x:free is temporarily rate-limited upstream"}})


def _scripted_call(script):
    """script: {model_id: (status, resp)}. Records call order."""
    calls = []
    def call(model, payload, _monitor_ctx=None):
        calls.append(model)
        return script[model]
    return call, calls


def test_rotation_advances_past_429_to_next_and_returns_first_success():
    call, calls = _scripted_call({"a-9b:free": _RL, "b-7b:free": _OK, "c-3b:free": _OK})
    status, resp = _call_openrouter_free_rotation(
        "a-9b:free", {}, models=["a-9b:free", "b-7b:free", "c-3b:free"],
        call=call, budget_s=60)
    assert status == 200
    assert resp["choices"][0]["message"]["content"] == "hi"
    assert calls == ["a-9b:free", "b-7b:free"]  # stopped at first success


def test_rotation_advances_on_5xx_and_empty_2xx():
    call, calls = _scripted_call({
        "a:free": (502, {"error": "openrouter_unreachable: timed out"}),
        "b:free": (200, {"choices": []}),          # empty 200 => advance
        "c:free": _OK})
    status, _ = _call_openrouter_free_rotation(
        "a:free", {}, models=["a:free", "b:free", "c:free"], call=call, budget_s=60)
    assert status == 200
    assert calls == ["a:free", "b:free", "c:free"]


def test_rotation_all_429_returns_non2xx_so_fallback_goes_local():
    # Whole pass fails => non-2xx surfaces; _dispatch_with_fallback's normal
    # non-2xx fallthrough then advances to the next tier (the local floor).
    call, calls = _scripted_call({"a:free": _RL, "b:free": _RL, "c:free": _RL})
    status, resp = _call_openrouter_free_rotation(
        "a:free", {}, models=["a:free", "b:free", "c:free"], call=call, budget_s=60)
    assert status == 429
    assert calls == ["a:free", "b:free", "c:free"]  # tried ALL before giving up
    # and the surfaced per-model 429 must NOT latch the account-cap skip
    assert _is_free_cap_exhausted(status, json.dumps(resp)) is False


def test_rotation_all_empty_2xx_pass_surfaces_non2xx():
    # Every model 200s with an unusable body => the pass must NOT report 2xx
    # (outer fallback would return the empty body instead of going local).
    call, calls = _scripted_call({"a:free": (200, {"choices": []}),
                                  "b:free": (200, {"choices": []})})
    status, resp = _call_openrouter_free_rotation(
        "a:free", {}, models=["a:free", "b:free"], call=call, budget_s=60)
    assert calls == ["a:free", "b:free"]
    assert not (200 <= status < 300)
    assert resp.get("error") == "free_rotation_empty_response"


def test_rotation_terminal_on_auth_class_error():
    call, calls = _scripted_call({"a:free": (401, {"error": "User not found"}),
                                  "b:free": _OK})
    status, _ = _call_openrouter_free_rotation(
        "a:free", {}, models=["a:free", "b:free"], call=call, budget_s=60)
    assert status == 401
    assert calls == ["a:free"]  # auth errors fail everywhere: no rotation


def test_rotation_true_account_cap_stops_whole_pass():
    cap = (429, {"error": {"message": "Rate limit exceeded: free-models-per-day"}})
    call, calls = _scripted_call({"a:free": cap, "b:free": _OK})
    status, resp = _call_openrouter_free_rotation(
        "a:free", {}, models=["a:free", "b:free"], call=call, budget_s=60)
    assert status == 429
    assert calls == ["a:free"]  # rung dead: surface for the outer skip_free latch
    assert _is_free_cap_exhausted(status, json.dumps(resp)) is True


def test_rotation_advance_reason_matrix():
    assert _free_rotation_advance_reason(200, _OK[1]) is None            # real success
    assert _free_rotation_advance_reason(200, {"choices": []}) == "empty_response"
    assert _free_rotation_advance_reason(429, {"error": "x"}) == "per_model_429"
    assert _free_rotation_advance_reason(404, {"error": "gone"}) == "model_unavailable"
    assert _free_rotation_advance_reason(502, {"error": "boom"}) == "upstream_5xx"
    assert _free_rotation_advance_reason(
        400, {"error": "y:free is temporarily rate-limited upstream"}) == "rate_limited_upstream"
    assert _free_rotation_advance_reason(400, {"error": "bad request"}) is None
    assert _free_rotation_advance_reason(402, {"error": "paid_openrouter_blocked"}) is None


# ---- (l) orfree: discovery cache + seed fallback ------------------------------
def _reset_or_cache():
    NS["_or_free_cache"].update({"next_refresh": 0.0, "ids": None, "source": "none"})


def test_discovery_seed_fallback_then_cached_then_live_refresh():
    _reset_or_cache()
    # fetch failure => ranked SEED served, retry scheduled at fail-TTL (600s)
    out = get_free_model_rotation(now=1000.0, fetch=lambda: None)
    assert out[0] == "nvidia/nemotron-3-ultra-550b-a55b:free"
    assert out[-1] == "qwen/qwen3-coder:free"
    # within fail-TTL: served from cache, NO refetch
    def _boom():
        raise AssertionError("refetched inside TTL")
    assert get_free_model_rotation(now=1500.0, fetch=_boom) == out
    # past fail-TTL: live discovery replaces seed, ranked largest-first
    out2 = get_free_model_rotation(
        now=1700.0, fetch=lambda: ["z/mini-1b:free", "z/mega-900b:free"])
    assert out2 == ["z/mega-900b:free", "z/mini-1b:free"]
    # live TTL (6h default) now governs: still cached shortly after
    assert get_free_model_rotation(now=1800.0, fetch=_boom) == out2
    # a FAILED refresh after live-TTL keeps the STALE live list (beats seed)
    out3 = get_free_model_rotation(now=1700.0 + 21601.0, fetch=lambda: None)
    assert out3 == out2
    _reset_or_cache()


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
