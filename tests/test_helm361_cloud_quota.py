"""HELM-361 (v3.8): MiniMax Token Plan quota breaker (design 20261106_HELM361_DESIGN.md s4, 8 tests).

Pure-module tests call lib/helm_cloud_quota.py directly. Proxy seams reuse the AST-extraction harness of
test_helm201_minimax (the proxy is never imported); every upstream call is a recorded fake, so nothing
reaches MiniMax, :18790, :11434 or Postgres.

Run:  python3 -m pytest tests/test_helm361_cloud_quota.py -q
"""
import ast
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import test_helm201_minimax as M            # noqa: E402
from lib import helm_cloud_quota as Q       # noqa: E402

_SRC = Path(__file__).resolve().parent.parent / "helm-proxy-v2.py"
_TREE = ast.parse(_SRC.read_text())
_FUNCS = ("_cloud_quota_mode", "_cloud_quota_cfg", "_cloud_quota_fault", "_cloud_quota_flush_events",
          "_cloud_quota_plan_cap", "_cloud_usage_tokens", "_cloud_quota_observe", "_cloud_quota_refusal_body",
          "_cloud_quota_gate", "_cloud_quota_compact", "_cloud_quota_status")
_CONSTS = ("_CLOUD_QUOTA_DEFAULTS", "_CLOUD_QUOTA_LOCK", "_CLOUD_QUOTA_FAULT_LAST")

QUOTA_BODY = {"type": "rate_limit_error", "http_code": "429",
              "message": "已达到 Token Plan 用量上限：请升级 Token Plan 套餐或购买积分补充用量。 (2056)"}
QUOTA_ERR = f"HTTP 429: {QUOTA_BODY}"
T0 = 1_000_000_000.0 - (1_000_000_000.0 % 3600) + 600     # 10 minutes past an hour boundary
CFG = {**Q.DEFAULTS, "mode": "breaker"}


@pytest.fixture
def ns(monkeypatch):
    n = M._load(monkeypatch)
    keep = [x for x in _TREE.body
            if (isinstance(x, ast.FunctionDef) and x.name in _FUNCS)
            or (isinstance(x, ast.Assign) and any(getattr(t, "id", None) in _CONSTS for t in x.targets))]
    assert {x.name for x in keep if isinstance(x, ast.FunctionDef)} == set(_FUNCS)
    n.update({"_hcq": Q, "_CLOUD_QUOTA": Q.CloudQuotaBreaker(), "_CLOUD_QUOTA_IMPORT_ERROR": None,
              "_minimax_retry_after_s": __import__("lib.helm_search.providers.minimax",
                                                   fromlist=["x"]).retry_after_s,
              "_conf_bad_value": lambda key, val, default, exc: (n["_events"].append(
                  {"event": "helm_conf_bad_value", "key": key}), default)[1],
              "_pressure_conf_num": lambda key, default, cast: cast(n["_conf"].get(key, default)),
              "_lounge_left": lambda *a, **k: None, "_priority_label": lambda p, a=None: f"P{p}",
              "_CLOUD_QUOTA_FAULT_LAST": {"cls": None, "t": 0.0}})
    n["_METRICS"].update({"cloud_quota_refusals_by_reason": {}})
    n["_metrics_lock"] = threading.Lock()
    exec(compile(ast.Module(body=keep, type_ignores=[]), str(_SRC), "exec"), n)   # noqa: S102
    return n


def _call(n):
    return n["_call_minimax"](M._TIER, M._p357(), "minimax", {})


def _quota_resp(n):
    n["_state"]["http_response"] = (429, dict(QUOTA_BODY), {}, QUOTA_ERR, False)
    n["_state"]["search_response"] = (200, {}, {}, None, True)


def _upstream_chat(n):
    return [h for h in n["_http"] if "chat/completions" in h["url"]]


# 1 -------------------------------------------------------------------------------------------
def test_plan_cap_classifier_and_rate_limited_regression(ns):
    assert Q.is_plan_cap_429(429, QUOTA_BODY, QUOTA_ERR) is True
    assert Q.is_plan_cap_429(429, None, QUOTA_ERR) is True                     # body unreadable, err text carries it
    assert Q.is_plan_cap_429(429, {"error": QUOTA_BODY}) is True               # nested shape
    assert Q.is_plan_cap_429(429, {"type": "rate_limit_error", "message": "too many requests per minute"}) is False
    assert Q.is_plan_cap_429(200, QUOTA_BODY) is False
    ns["_conf"]["HELM_CLOUD_QUOTA_MODE"] = "breaker"
    assert ns["_cloud_upstream_reason"](429, False, QUOTA_ERR, dict(QUOTA_BODY)) == "quota_exhausted"
    assert ns["_cloud_upstream_reason"](429, False, "HTTP 429: rl", {"type": "rate_limit_error", "message": "rpm"}) \
        == "rate_limited"                                                       # HELM-357 shape unchanged
    ns["_conf"]["HELM_CLOUD_QUOTA_MODE"] = "shadow"                            # shadow leaves the reason as today
    assert ns["_cloud_upstream_reason"](429, False, QUOTA_ERR, dict(QUOTA_BODY)) == "rate_limited"


# 2 -------------------------------------------------------------------------------------------
def test_opens_on_third_consecutive_quota_429_and_served_resets_count():
    b = Q.CloudQuotaBreaker()
    for i in range(2):
        b.observe("minimax", "quota_429", None, T0 + i, CFG)
    assert b.decide("minimax", 6, T0 + 3, CFG).action == "admit"               # 2nd does not open
    b.observe("minimax", "served", 1900, T0 + 4, CFG)                          # served in between: count back to 0
    for i in range(2):
        b.observe("minimax", "quota_429", None, T0 + 5 + i, CFG)
    assert b.decide("minimax", 6, T0 + 8, CFG).action == "admit"
    b.observe("minimax", "quota_429", None, T0 + 9, CFG)                       # 3rd consecutive
    d = b.decide("minimax", 6, T0 + 10, CFG)
    assert d.refuse and d.reason == "quota_exhausted" and d.state == "open"
    assert [e["to"] for e in b.drain_events()] == ["open"]


# 3 -------------------------------------------------------------------------------------------
def test_open_breaker_refuses_503_sends_nothing_holds_no_slot(ns):
    ns["_conf"]["HELM_CLOUD_QUOTA_MODE"] = "breaker"
    _quota_resp(ns)
    for _ in range(3):
        s, r = _call(ns)
        assert s == 429 and r["reason"] == "quota_exhausted"                   # upstream answered, class is the new one
    before_http, before_admits = len(ns["_http"]), len(ns["_CLOUD_WR"].admits)
    s, r = _call(ns)
    assert s == 503 and r["error"] == "cloud_not_served" and r["error_id"] == "HELM-CLOUD-QUOTA"
    assert r["status"] == "deferred" and r["reason"] == "quota_exhausted" and r["where"] == "cloud_quota_breaker"
    assert r["fallback"] in ("none", "local") and r["breaker_state"] == "open" and r["retry_after_ms"] >= 15000
    assert r["retry_after_source"] in ("hour_boundary", "learned_window", "upstream_retry_after")
    h = r["_meta"]["headers"]
    assert h["Retry-After"] == str(-(-r["retry_after_ms"] // 1000)) and h["X-Helm-Cloud-Reason"] == "quota_exhausted"
    assert h["X-Helm-Provider-Region"] == "CN"
    assert len(ns["_http"]) == before_http                                     # no search POST, no chat POST
    assert len(ns["_CLOUD_WR"].admits) == before_admits and ns["_CLOUD_WR"].releases == ns["_CLOUD_WR"].releases[:before_admits]
    assert any(e["event"] == "cloud_quota_refused" for e in ns["_events"])
    assert "PROMPT-TEXT" not in str(ns["_events"][-3:]) and "sk-test" not in str(r)


# 4 -------------------------------------------------------------------------------------------
def test_reset_estimate_sources_and_clamps():
    def opened(cfg, hint=None, window_start=None, now=T0):
        b = Q.CloudQuotaBreaker()
        if window_start is not None:
            b.observe("k", "served", 100, window_start, cfg)                   # sets nothing; window start via reset below
            st = b._key("k")
            st.window_start = window_start
        for i in range(3):
            b.observe("k", "quota_429", None, now + i, cfg, hint)
        st = b._key("k")
        return st.reset_at - (now + 2), st.retry_source
    wait, src = opened(CFG)
    boundary_wait = (Q.floor_hour(T0 + 2) + 3600 + 30) - (T0 + 2)
    assert src == "hour_boundary" and wait == pytest.approx(boundary_wait)
    wait, src = opened(CFG, hint=120)
    assert src == "upstream_retry_after" and wait == pytest.approx(120)
    wait, src = opened(CFG, window_start=T0 - 1000)
    assert src == "learned_window" and wait == pytest.approx(min(3600, 18000 - 1000 - 2))   # clamped to 1 h
    wait, src = opened(CFG, hint=2)
    assert wait == pytest.approx(15)                                           # floor clamp
    wait, src = opened(CFG, hint=999999)
    assert wait == pytest.approx(3600)                                         # ceiling clamp
    near = Q.floor_hour(T0) + 3590
    wait, _ = opened(CFG, now=near)
    assert wait >= 15                                                          # boundary 10 s away is lifted to the floor


# 5 -------------------------------------------------------------------------------------------
def test_probe_single_flight_closes_on_served_reopens_on_429():
    b = Q.CloudQuotaBreaker()
    for i in range(3):
        b.observe("k", "quota_429", None, T0 + i, CFG)
    reset = b._key("k").reset_at
    assert b.decide("k", 6, reset - 1, CFG).reason == "quota_exhausted"
    first = b.decide("k", 6, reset + 1, CFG)
    assert first.action == "probe"                                             # exactly one forwarded at the estimate
    second = b.decide("k", 6, reset + 2, CFG)
    assert second.refuse and second.reason == "quota_probe_pending" and second.retry_after_s == 15   # F-2: the floor
    b.observe("k", "quota_429", None, reset + 3, CFG)                          # probe fails
    st = b._key("k")
    assert st.state == "open" and st.retry_source == "probe_interval" and st.reset_at == pytest.approx(reset + 303)
    assert st.probe_failed_total == 1
    assert b.decide("k", 6, reset + 4, CFG).retry_after_s == pytest.approx(299)   # open again, no upstream traffic
    probe2 = b.decide("k", 6, reset + 304, CFG)
    assert probe2.action == "probe"
    b.observe("k", "served", 2000, reset + 306, CFG)                           # probe succeeds
    st = b._key("k")
    assert st.state == "closed" and len(st.learned_resets) == 1 and st.window_start is not None
    assert b.decide("k", 6, reset + 307, CFG).action == "admit"
    # an `other` outcome (timeout) frees the probe slot: the next arrival probes again
    b2 = Q.CloudQuotaBreaker()
    for i in range(3):
        b2.observe("k", "quota_429", None, T0 + i, CFG)
    r2 = b2._key("k").reset_at
    assert b2.decide("k", 6, r2 + 1, CFG).action == "probe"
    b2.observe("k", "other", None, r2 + 2, CFG)
    assert b2.decide("k", 6, r2 + 3, CFG).action == "probe"


# 6 -------------------------------------------------------------------------------------------
def test_mode_off_is_inert_and_shadow_forwards_and_logs(ns):
    _quota_resp(ns)
    for _ in range(5):                                                         # mode unset = off
        s, r = _call(ns)
        assert s == 429 and r["reason"] == "rate_limited"                      # byte-identical 3.7 classification
    assert len(_upstream_chat(ns)) == 5
    assert not [e for e in ns["_events"] if e["event"].startswith("cloud_quota")]
    assert ns["_CLOUD_QUOTA"].snapshot(T0, CFG) == {}                          # decide/observe never ran
    ns["_conf"]["HELM_CLOUD_QUOTA_MODE"] = "shadow"
    for _ in range(3):
        _call(ns)
    n_before = len(_upstream_chat(ns))
    s, r = _call(ns)                                                           # would be refused, but is forwarded
    assert s == 429 and len(_upstream_chat(ns)) == n_before + 1
    sh = [e for e in ns["_events"] if e["event"] == "cloud_quota_shadow"]
    assert sh and sh[-1]["would_refuse"] is True and sh[-1]["reason"] == "quota_exhausted"
    assert not [e for e in ns["_events"] if e["event"] == "cloud_quota_refused"]
    ns["_conf"]["HELM_CLOUD_QUOTA_MODE"] = "bogus"
    assert ns["_cloud_quota_mode"]() == "off" and any(e["event"] == "helm_conf_bad_value" for e in ns["_events"])


# 7 -------------------------------------------------------------------------------------------
def test_pacing_reserve_release_and_inert_without_budget():
    cfg = {**Q.DEFAULTS, "mode": "pace", "window_tokens": 1_800_000}
    ws = T0 - 1800                                                             # window started 30 min ago
    def fresh(elapsed, spent):
        b = Q.CloudQuotaBreaker()
        st = b._key("k")
        st.window_start = T0 - elapsed * 18000
        st.spent = int(spent)
        return b
    b = fresh(0.10, 0.50 * 1_800_000)
    d6 = b.decide("k", 6, T0, cfg)
    assert d6.refuse and d6.reason == "quota_paced" and d6.source == "pace" and 15 <= d6.retry_after_s <= 3600
    assert b.decide("k", 2, T0, cfg).action == "admit"                         # P1-P4 keep the reserve
    assert fresh(0.85, 0.50 * 1_800_000).decide("k", 6, T0, cfg).action == "admit"   # reserve released at 80 %
    # slope check: the refused P6 is told to wait until the line catches up, not a constant
    line_need = (0.50 * 1_800_000 + 2000) - 1_800_000 * 0.8 * (0.10 / 0.80)
    expect = line_need / (1_800_000 * 0.8 / (18000 * 0.80))
    assert d6.retry_after_s == pytest.approx(min(expect, (0.80 - 0.10) * 18000, 3600), rel=1e-6)
    nb = Q.CloudQuotaBreaker()                                                 # no window_start observed: never refuses
    assert nb.decide("k", 6, T0, cfg).action == "admit"
    nobudget = Q.CloudQuotaBreaker()
    nobudget._key("k").window_start = ws
    c2 = {**cfg, "window_tokens": None}
    assert nobudget.decide("k", 6, T0, c2).action == "admit" and nobudget._key("k").pace_skipped_no_budget == 1


# 8 -------------------------------------------------------------------------------------------
def test_pressure_block_and_gate_fault_never_blocks_the_call(ns):
    ns["_conf"]["HELM_CLOUD_QUOTA_MODE"] = "breaker"
    _quota_resp(ns)
    for _ in range(4):
        _call(ns)                                                              # 3 upstream 429s open it, 4th is refused
    snap = ns["_cloud_quota_status"]()
    mm = snap["minimax"]
    assert snap["mode"] == "breaker" and snap["import_ok"] is True
    assert mm["state"] == "open" and mm["refused_by_reason"] == {"quota_exhausted": 1}
    assert mm["opens_total"] == 1 and mm["refused_by_priority"]
    assert ns["_METRICS"]["cloud_quota_refusals_total"] == 1 and ns["_METRICS"]["cloud_quota_opens_total"] == 1
    comp = ns["_cloud_quota_compact"](snap)
    assert comp["state"] == "open" and comp["mode"] == "breaker"
    # a fault inside decide: logged + counted, the call proceeds as 3.7 (forwarded, not blocked, not skipped silently)
    class Boom(Q.CloudQuotaBreaker):
        def decide(self, *a, **k):
            raise RuntimeError("boom")
    ns["_CLOUD_QUOTA"] = Boom()
    ns["_state"]["http_response"] = M._ok_http()
    n_before = len(_upstream_chat(ns))
    s, r = _call(ns)
    assert s == 200 and len(_upstream_chat(ns)) == n_before + 1
    flt = [e for e in ns["_events"] if e["event"] == "cloud_quota_fault"]
    assert flt and flt[-1]["exception_class"] == "RuntimeError" and flt[-1]["operation"] == "gate"
    assert ns["_METRICS"]["cloud_quota_fault_total"] >= 1
    assert ns["_cloud_quota_status"]()["fault_total"] >= 1


# 9 (review F-1) ------------------------------------------------------------------------
def test_failed_probe_keeps_learned_window_and_upstream_hint():
    """A correctly learned 5 h window is probed hourly (max_retry clamp), not every 300 s: after a
    failed hourly probe the next estimate is the window end again, source learned_window. Only the
    hour-boundary guess, once disproved, falls back to the probe cadence. An upstream hint wins."""
    b = Q.CloudQuotaBreaker()
    st = b._key("k")
    st.window_start = T0 - 600                                                 # window ends at T0 + 17400 (4 h 50 min)
    for i in range(3):
        b.observe("k", "quota_429", None, T0 + i, CFG)
    assert st.state == "open" and st.retry_source == "learned_window"
    assert st.reset_at == pytest.approx(T0 + 2 + 3600)                        # clamped: hourly probe
    assert b.decide("k", 6, st.reset_at + 1, CFG).action == "probe"
    b.observe("k", "quota_429", None, st.reset_at + 5, CFG)                   # the hourly probe fails
    assert st.state == "open" and st.retry_source == "learned_window"          # window end still ahead: keep it
    assert st.reset_at == pytest.approx(T0 + 2 + 3600 + 5 + 3600)
    assert st.probe_failed_total == 1
    # window end passed and still 429: the learned window is stale -> probe cadence, not the hour guess
    late = T0 + 17400 + 100
    st.reset_at = late - 1
    assert b.decide("k", 6, late, CFG).action == "probe"
    b.observe("k", "quota_429", None, late + 2, CFG)
    assert st.retry_source == "probe_interval" and st.reset_at == pytest.approx(late + 2 + 300)
    # an upstream Retry-After on the failed probe wins over everything
    st.reset_at = late + 400
    assert b.decide("k", 6, late + 401, CFG).action == "probe"
    b.observe("k", "quota_429", None, late + 402, CFG, 120)
    assert st.retry_source == "upstream_retry_after" and st.reset_at == pytest.approx(late + 402 + 120)
    # no learned window at all: hour-boundary guess disproved -> probe cadence (design 3.2 unchanged)
    b2 = Q.CloudQuotaBreaker()
    for i in range(3):
        b2.observe("k", "quota_429", None, T0 + i, CFG)
    s2 = b2._key("k")
    assert s2.retry_source == "hour_boundary"
    assert b2.decide("k", 6, s2.reset_at + 1, CFG).action == "probe"
    b2.observe("k", "quota_429", None, s2.reset_at + 3, CFG)
    assert s2.retry_source == "probe_interval"
