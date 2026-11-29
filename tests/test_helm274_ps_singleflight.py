"""HELM-274 (R2 S-4): single-flight /api/ps + failed-read cache (AST-extracted; no network)."""
import ast
import threading
import time
from pathlib import Path

_SRC = Path(__file__).resolve().parent.parent / "helm-proxy-v2.py"
_FUNCS = {"_memfit_loaded", "_memfit_conf", "_memfit_ollama_url"}
_CONSTS = {"_MEMFIT_DEFAULTS", "_MEMFIT_LOCK", "_MEMFIT_STATE"}


def _ns():
    keep = []
    for n in ast.parse(_SRC.read_text()).body:
        if isinstance(n, ast.FunctionDef) and n.name in _FUNCS:
            keep.append(n)
        elif isinstance(n, ast.Assign) and {t.id for t in n.targets if isinstance(t, ast.Name)} & _CONSTS:
            keep.append(n)
    mod = ast.Module(body=keep, type_ignores=[])
    ast.fix_missing_locations(mod)
    ns = {"os": __import__("os"), "time": time, "threading": threading, "_conf": {},
          "_conf_bad_value": lambda k, v, d, e: d}
    exec(compile(mod, str(_SRC), "exec"), ns)  # noqa: S102 - harness precedent
    return ns


def test_twenty_concurrent_misses_fetch_once():
    ns = _ns()
    calls = []
    gate = threading.Event()

    def fetch(url):
        calls.append(url)
        gate.wait(5)                      # hold the leader so the other 19 pile up behind it
        return {"models": [{"name": "m"}]}

    out = []
    ts = [threading.Thread(target=lambda: out.append(ns["_memfit_loaded"](fetch, "http://127.0.0.1:11535")))
          for _ in range(20)]
    for t in ts:
        t.start()
    time.sleep(0.3)
    gate.set()
    for t in ts:
        t.join(10)
    assert len(calls) == 1 and len(out) == 20 and all(o == [{"name": "m"}] for o in out)


def test_failed_read_cached_for_fail_ttl():
    ns = _ns()
    calls = []

    def boom(url):
        calls.append(url)
        raise OSError("down")

    f = ns["_memfit_loaded"]
    assert f(boom, "http://x:1", now=100.0) is None
    assert f(boom, "http://x:1", now=101.0) is None       # inside the 2.0 s fail TTL: no second probe
    assert len(calls) == 1
    assert f(boom, "http://x:1", now=102.5) is None       # past it: probed again
    assert len(calls) == 2
    assert f(boom, "http://x:1", now=103.0, fresh=True) is None   # fresh=True bypasses the cache
    assert len(calls) == 3
