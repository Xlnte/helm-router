#!/usr/bin/env python3
"""HELM UI thermal-chart collector (decision 20261006). READ-ONLY against HELM.

Samples HELM /pressure every STEP_S seconds and appends one JSONL row to a 48 h ring file
(v2.31 / HELM-292: + swap free %, memory PSI %, Shmem % and GPU-held % from `memstat`);
publishes pre-aggregated per-range JSON files (<=720 points each) for the status page.
A failed poll writes NOTHING: the page renders the missing time as a gap, never as 0.
Writes are atomic (tmp + rename). Does not throttle, gate or alter HELM in any way.
"""
import json, os, time, urllib.request

HELM = os.environ.get("HELM_URL", "http://127.0.0.1:18790")
# HELM-495: default <install dir>/status, not a fixed path.
OUT = os.environ.get("THERMAL_OUT_DIR") or os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "status")
STEP_S = 30
KEEP_S = 48 * 3600
RAW = os.path.join(OUT, "thermal_history.jsonl")
# range name -> (window_s, bucket_s)  ; window/bucket <= 720 points
RANGES = {"15m": (900, 30), "1h": (3600, 30), "6h": (21600, 30), "24h": (86400, 120), "48h": (172800, 240)}
ORDER = {"GREEN": 0, "YELLOW": 1, "ORANGE": 2, "RED": 3}


def get(path, timeout=5):
    with urllib.request.urlopen(HELM + path, timeout=timeout) as r:
        return json.load(r)


def atomic_write(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.chmod(tmp, 0o644)   # Caddy (other) must be able to read
    os.replace(tmp, path)


def _pct(num, den):
    """HELM-292: a GB value as % of its total (None when either side is missing) so the four
    memory series share the chart's 0-100 % axis; the page shows the GB readouts live."""
    try:
        return round(100.0 * float(num) / float(den), 1) if num is not None and den else None
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def sample():
    p = get("/pressure")
    ms = p.get("memstat") or {}   # HELM-292: swap free / PSI / Shmem / GPU-held (None = gap)
    return [round(time.time(), 1), p.get("thermal_max_c"), p.get("thermal_state"), p.get("gpu_pct"),
            p.get("cpu_pct"), p.get("ram_pct"), p.get("running"),
            _pct(ms.get("swap_free_gb"), ms.get("swap_total_gb")), ms.get("psi_some_avg10"),
            _pct(ms.get("shmem_gb"), ms.get("mem_total_gb")), _pct(ms.get("gpu_held_gb"), ms.get("mem_total_gb"))]


def thresholds():
    try:
        return get("/thermal-history?window_s=2&max_points=1").get("thresholds_c") or {}
    except Exception:
        return {}


def load_rows():
    rows = []
    try:
        with open(RAW) as f:
            for ln in f:
                try:
                    rows.append(json.loads(ln))
                except ValueError:
                    pass
    except FileNotFoundError:
        pass
    return rows


def aggregate(rows, bucket):
    """Per bucket: temp=max, state=worst, gpu/cpu/ram=mean, running=max; HELM-292: swap free=min, PSI=max,
    Shmem/GPU-held=mean. Empty buckets stay absent (gap)."""
    if bucket <= STEP_S:
        return rows
    out, cur, key = [], [], None
    for r in rows + [None]:
        k = None if r is None else int(r[0] // bucket)
        if cur and k != key:
            def vals(i): return [x[i] for x in cur if len(x) > i and x[i] is not None]
            t, g, c, m, n = vals(1), vals(3), vals(4), vals(5), vals(6)
            st = max((x[2] for x in cur if x[2] in ORDER), key=lambda s: ORDER[s], default=None)
            avg = lambda a: round(sum(a) / len(a), 1) if a else None
            # HELM-292 memory series (indexes 7-10): swap free % = MIN of the bucket (the danger is
            # the low point), PSI = max, Shmem / GPU-held = mean. Rows older than v2.31 have 7 fields.
            sw, ps, sh, gh = vals(7), vals(8), vals(9), vals(10)
            out.append([round(key * bucket + bucket / 2, 1), max(t) if t else None, st, avg(g), avg(c), avg(m), max(n) if n else None,
                        min(sw) if sw else None, max(ps) if ps else None, avg(sh), avg(gh)])
            cur = []
        if r is not None:
            cur.append(r); key = k
    return out


def publish(rows, th, now, last_pub):
    for name, (win, bucket) in RANGES.items():
        if now - last_pub.get(name, 0) < bucket:   # long ranges change slowly; skip redundant rewrites
            continue
        pts = aggregate([r for r in rows if r[0] >= now - win], bucket)
        doc = {"range": name, "window_s": win, "step_s": bucket, "generated": round(now, 1),
               "thresholds_c": th, "points": pts}
        atomic_write(os.path.join(OUT, "thermal_%s.json" % name), json.dumps(doc, separators=(",", ":")))
        last_pub[name] = now


def main():
    rows = [r for r in load_rows() if r[0] >= time.time() - KEEP_S]
    atomic_write(RAW, "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows))
    last_pub, th, last_compact, fails = {}, {}, time.time(), 0
    while True:
        t0 = time.time()
        try:
            row = sample()
            with open(RAW, "a") as f:
                f.write(json.dumps(row, separators=(",", ":")) + "\n")
            rows.append(row); fails = 0
            th = thresholds() or th
        except Exception as e:   # HELM down/slow: record nothing (gap), count, keep looping
            fails += 1
            print("thermal_collector: poll failed (%d consecutive): %r" % (fails, e), flush=True)
        now = time.time()
        if now - last_compact > 3600:
            rows = [r for r in rows if r[0] >= now - KEEP_S]
            atomic_write(RAW, "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows))
            last_compact = now
        try:
            publish(rows, th, now, last_pub)
        except Exception as e:
            print("thermal_collector: publish failed: %r" % e, flush=True)
        time.sleep(max(1, STEP_S - (time.time() - t0)))


if __name__ == "__main__":
    main()
