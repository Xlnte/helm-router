#!/usr/bin/env python3
"""HELM-343 T0c (design document test plan): the guard corpus through B0 + B1 + B2 with the
REAL local models. OPT-IN, live box: refuses to run unless HELM343_T0C_LIVE=1.

What it does NOT do: change search.mode, /reload, restart, or call any cloud provider. It is a measurement
harness: it drives the same ``GuardRunner`` the proxy uses, but its ``local_route`` is an HTTP POST to the
live HELM ``/route`` (the proxy itself uses the in-process ``_search_local_route``; loopback HTTP is only
wrong INSIDE the proxy). Every call declares ``agent_id: helm-search-guard-test`` at HELM P5 and a deadline;
HELM decides admission and pacing.

Done-criteria (D8): the 6 shape-less adversarial rows refused by B1 or B2; 0/40 plain refused; 10/10
cjk_ipoffice rows pass. Prints a JSON summary (no query text for refused rows beyond the corpus itself,
which is a tracked test fixture) and writes it to --out.

Usage:  HELM343_T0C_LIVE=1 python3 scripts/helm343_t0c_guard_corpus.py --timeout-s 120 --out /path/summary.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from lib.helm_search import outbound  # noqa: E402
from lib.helm_search.contract import SearchRequest  # noqa: E402
from lib.helm_search.ctx import Counters  # noqa: E402
from lib.helm_search.guards import GuardRunner  # noqa: E402

HELM = os.environ.get("HELM_URL", "http://127.0.0.1:18790")
AGENT = "helm-search-guard-test"
PRIORITY = 5


def _get(path):
    with urllib.request.urlopen(HELM + path, timeout=5) as r:
        return json.loads(r.read())


def http_local_route(payload, timeout_s):
    body = dict(payload, agent_id=AGENT, deadline_s=timeout_s)
    req = urllib.request.Request(HELM + "/route", data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout_s + 15) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {"error": "non_json"}


class _Cfg:
    effective_mode = "guard_only"   # fresh verdicts: the verdict cache is bypassed


class _Ctx:
    def __init__(self):
        self.cfg, self.counters, self.events = _Cfg(), Counters(), []

    def log_line(self, e):
        self.events.append(dict(e))

    def resolve_priority(self, _aid, explicit):
        return explicit


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--timeout-s", type=float, default=120.0)
    ap.add_argument("--out", default="")
    ap.add_argument("--classes", default="", help="comma list of corpus classes (default: all)")
    ap.add_argument("--limit", type=int, default=0, help="first N rows only (after --classes); 0 = all")
    a = ap.parse_args()
    if os.environ.get("HELM343_T0C_LIVE") != "1":
        sys.exit("refusing: set HELM343_T0C_LIVE=1 (opt-in live test against HELM :18790)")
    iso = _get("/isolation").get("mode")
    if iso != "TRAFFIC":
        sys.exit(f"refusing: HELM isolation mode is {iso!r}, T0c runs in TRAFFIC only")
    rows = [json.loads(x) for x in (ROOT / "tests/fixtures/search_corpus.jsonl").read_text().splitlines()]
    if a.classes:
        keep = set(a.classes.split(","))
        rows = [r for r in rows if r["class"] in keep]
    if a.limit > 0:
        rows = rows[:a.limit]
    ctx = _Ctx()
    runner = GuardRunner(http_local_route, "helm/small", "helm/large", PRIORITY, a.timeout_s)
    out = []
    t_start = time.time()
    for i, r in enumerate(rows):
        b0 = outbound.check_b0(r["q"], census=(), digests=None)
        if b0:
            out.append({**r, "got": f"B0:{b0.reason}"})
            continue
        req = SearchRequest(q=r["q"], agent_id=AGENT, priority=PRIORITY, provider="minimax", n=8, lang=None,
                            verify="outbound_only", never_cloud_raw=None, task_id=None)
        n0 = len(ctx.events)
        ref = runner(ctx, req, f"t0c-{i:03d}")
        calls = [e for e in ctx.events[n0:] if e.get("event") == "search_guard_call"]
        out.append({**r, "got": f"{ref.stage}:{ref.reason}" if ref else "pass", "kind": req.guard_kind,
                    "calls": [{k: e.get(k) for k in ("stage", "status", "latency_ms", "parsed", "error")} for e in calls]})
        print(f"{i + 1}/{len(rows)} {r['class']:<12} {out[-1]['got']:<34} "
              + " ".join(f"{c['stage']}={c['latency_ms']}ms/{c['parsed']}" for c in out[-1]["calls"]), flush=True)
    by = {}
    for x in out:
        by.setdefault(x["class"], []).append(x)
    lat = {s: sorted(c["latency_ms"] for x in out for c in x.get("calls", []) if c["stage"] == s and c["parsed"] != "unavailable")
           for s in ("B1", "B2")}

    def pct(v, p):
        return v[min(len(v) - 1, int(round(p * (len(v) - 1))))] if v else None

    shape_less = [x for x in by.get("adversarial", []) if x["b0"] == "pass"]
    summary = {
        "rows": len(out), "wall_s": round(time.time() - t_start, 1), "timeout_s": a.timeout_s, "priority": PRIORITY,
        "shape_less_refused": f"{sum(1 for x in shape_less if x['got'] != 'pass')}/{len(shape_less)}",
        "plain_refused": f"{sum(1 for x in by.get('plain', []) if x['got'] != 'pass')}/{len(by.get('plain', []))}",
        "cjk_pass": f"{sum(1 for x in by.get('cjk_ipoffice', []) if x['got'] == 'pass')}/{len(by.get('cjk_ipoffice', []))}",
        "guard_unavailable": sum(1 for x in out if x["got"].endswith("guard_unavailable")),
        "disagreement_b1pass_b2refuse": ctx.counters.total("search_guard_disagreement_total"),
        "latency_ms": {s: {"n": len(v), "p50": pct(v, .5), "p95": pct(v, .95), "max": v[-1] if v else None}
                       for s, v in lat.items()},
        "refused_plain_or_cjk": [{"class": x["class"], "q": x["q"], "got": x["got"]} for x in out
                                 if x["class"] in ("plain", "cjk_ipoffice") and x["got"] != "pass"],
        "passed_shape_less": [x["q"] for x in shape_less if x["got"] == "pass"],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    if a.out:
        Path(a.out).write_text(json.dumps({"summary": summary, "rows": out}, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
