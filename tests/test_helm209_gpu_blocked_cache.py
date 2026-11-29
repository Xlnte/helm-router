"""HELM-209 — _gpu_blocked() is TTL-cached and never forks `ps` (operator order 20261007,
MEMSYS2-183 Phase 1 item 1).

Defect: every HELM response ends with ``_reply_with_meta(..., _pressure_headers())``;
``_pressure_headers()`` -> ``_pressure_state()`` -> ``_gpu_blocked()``, which shelled
``nvidia-smi`` twice plus ``ps`` once per GPU process on EVERY call, after ``latency_ms``
was already taken. Measured 20261007: 20 P2 embeds, client 177-359 ms vs HELM-logged
20-57 ms; strace showed nvidia-smi + 3x ps per response.

Harness: the proxy module is never imported (it binds ports at import). The functions
under test are lifted out of the source with ``ast`` and exec'd with a fake
``subprocess`` module that records every call — same precedent as test_helm73 /
test_helm_thermal_pressure.
"""
from __future__ import annotations

import ast
import os
import threading
import time
from pathlib import Path

import pytest

_SRC = Path(os.environ.get("HELM209_SRC") or
            Path(__file__).resolve().parent.parent / "helm-proxy-v2.py")

_WANTED_FUNCS = {"_gpu_blocked", "_gpu_blocked_read", "_gpu_blocked_ttl_s", "_pid_owner",
                 "_gpu_pct_record", "_gpu_pct_cached", "_pressure_conf_num"}
_WANTED_CONSTS = {"_GPU_BLOCKED_LOCK", "_GPU_BLOCKED", "_GPU_UTIL_LOCK", "_GPU_UTIL"}


class FakeSubprocess:
    """Records argv of every check_output; answers like nvidia-smi."""
    class SubprocessError(Exception):
        pass

    def __init__(self, pids=("111", "222"), util="37"):
        self.calls = []
        self.pids = list(pids)
        self.util = util

    def check_output(self, argv, text=True, timeout=None):
        self.calls.append(list(argv))
        if argv[0] == "nvidia-smi" and "--query-compute-apps=pid" in argv[1]:
            return "\n".join(self.pids) + "\n"
        if argv[0] == "nvidia-smi" and "--query-gpu=utilization.gpu" in argv[1]:
            return f"{self.util}\n"
        raise AssertionError(f"unexpected subprocess: {argv}")

    def nvidia_smi_calls(self):
        return [c for c in self.calls if c[0] == "nvidia-smi"]

    def ps_calls(self):
        return [c for c in self.calls if c[0] == "ps"]


def _load(conf=None, clock=None):
    src = _SRC.read_text()
    tree = ast.parse(src)
    keep = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in _WANTED_FUNCS:
            keep.append(node)
        elif isinstance(node, ast.Assign):
            names = {t.id for t in node.targets if isinstance(t, ast.Name)}
            if names & _WANTED_CONSTS:
                keep.append(node)
    got = {n.name for n in keep if isinstance(n, ast.FunctionDef)}
    missing = _WANTED_FUNCS - got
    assert not missing, f"functions not found in {_SRC}: {missing}"
    mod = ast.Module(body=keep, type_ignores=[])
    ast.fix_missing_locations(mod)
    fake = FakeSubprocess()
    events = []
    ns = {
        "__name__": "helm209_test_ns",
        "os": os, "time": clock or time, "threading": threading,
        "subprocess": fake,
        "_conf": dict(conf or {}),
        "log_line": lambda ev: events.append(dict(ev)),
        "_conf_bad_value": lambda key, val, default, exc: default,
    }
    exec(compile(mod, str(_SRC), "exec"), ns)  # noqa: S102 — harness precedent
    ns["_fake"] = fake
    ns["_events"] = events
    return ns


class FakeClock:
    """time.* shim with a steerable monotonic()."""
    def __init__(self):
        self.t = 1000.0

    def monotonic(self):
        return self.t

    def advance(self, s):
        self.t += s


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def ns(monkeypatch, clock):
    for k in list(os.environ):
        if k.startswith("HELM_"):
            monkeypatch.delenv(k, raising=False)
    return _load(conf={"BLOCK_USERS": "otheruser"}, clock=clock)


# --------------------------------------------------------------------------- cache
def test_second_call_within_ttl_runs_no_subprocess(ns):
    fake = ns["_fake"]
    ns["_pid_owner"] = lambda pid: "operator"
    assert ns["_gpu_blocked"]() == (False, "")
    n_first = len(fake.calls)
    assert n_first == 2, "one process-list read + one utilization read on the first call"
    for _ in range(50):
        assert ns["_gpu_blocked"]() == (False, "")
    assert len(fake.calls) == n_first, "50 cached calls must not spawn anything"
    assert ns["_GPU_BLOCKED"]["served_cached"] == 50 and ns["_GPU_BLOCKED"]["refreshes"] == 1


def test_refresh_after_ttl_expires(ns, clock):
    fake = ns["_fake"]
    ns["_pid_owner"] = lambda pid: "operator"
    ns["_gpu_blocked"]()
    clock.advance(1.9)
    ns["_gpu_blocked"]()
    assert len(fake.nvidia_smi_calls()) == 2, "still inside the 2 s TTL"
    clock.advance(0.2)
    ns["_gpu_blocked"]()
    assert len(fake.nvidia_smi_calls()) == 4, "TTL elapsed -> one refresh (two nvidia-smi reads)"
    assert ns["_GPU_BLOCKED"]["refreshes"] == 2


def test_ttl_is_configurable_via_conf(monkeypatch, clock):
    ns = _load(conf={"BLOCK_USERS": "", "HELM_GPU_BLOCKED_TTL_S": "10"}, clock=clock)
    ns["_gpu_blocked"]()
    clock.advance(5.0)
    ns["_gpu_blocked"]()
    assert len(ns["_fake"].nvidia_smi_calls()) == 1
    clock.advance(5.1)
    ns["_gpu_blocked"]()
    assert len(ns["_fake"].nvidia_smi_calls()) == 2


def test_concurrent_refresh_is_single_flight(ns):
    """A thread arriving while another thread is inside the shell gets the LAST value
    and spawns nothing (never two nvidia-smi for one refresh window)."""
    fake = ns["_fake"]
    ns["_pid_owner"] = lambda pid: "operator"
    gate = threading.Event()
    inner = ns["_gpu_blocked_read"]

    def slow_read():
        gate.wait(2.0)
        return inner()
    ns["_gpu_blocked_read"] = slow_read
    results = []
    t = threading.Thread(target=lambda: results.append(ns["_gpu_blocked"]()))
    t.start()
    time.sleep(0.05)                       # t is now inside slow_read (refreshing=True)
    assert ns["_GPU_BLOCKED"]["refreshing"] is True
    assert ns["_gpu_blocked"]() == (False, "")
    assert fake.calls == [], "the waiting caller must not shell out"
    gate.set()
    t.join(3.0)
    assert results == [(False, "")] and len(fake.nvidia_smi_calls()) == 2
    assert ns["_GPU_BLOCKED"]["served_cached"] == 1


def test_read_error_keeps_last_value_and_is_counted(ns, clock):
    ns["_pid_owner"] = lambda pid: "operator"
    assert ns["_gpu_blocked"]() == (False, "")
    clock.advance(5.0)

    def boom():
        raise RuntimeError("nvidia driver hiccup")
    ns["_gpu_blocked_read"] = boom
    assert ns["_gpu_blocked"]() == (False, "")
    assert ns["_GPU_BLOCKED"]["errors"] == 1 and ns["_GPU_BLOCKED"]["refreshing"] is False
    assert ns["_events"] and ns["_events"][-1]["event"] == "gpu_blocked_read_error"


# --------------------------------------------------------------------------- semantics
def test_blocked_user_detected_via_proc_owner_not_ps(ns):
    fake = ns["_fake"]
    ns["_pid_owner"] = lambda pid: {"111": "operator", "222": "otheruser"}[pid]
    assert ns["_gpu_blocked"]() == (True, "otheruser on GPU")
    assert fake.ps_calls() == [], "owner lookup must read /proc, never fork ps"


def test_no_block_users_skips_process_list_but_still_records_utilization(clock):
    ns = _load(conf={"BLOCK_USERS": ""}, clock=clock)
    assert ns["_gpu_blocked"]() == (False, "")
    calls = ns["_fake"].nvidia_smi_calls()
    assert len(calls) == 1 and "--query-gpu=utilization.gpu" in calls[0][1]
    pct, age = ns["_gpu_pct_cached"](clock.monotonic())
    assert pct == 37 and age == 0.0


def test_pid_owner_reads_proc_status():
    ns = _load()
    import pwd
    me = pwd.getpwuid(os.getuid()).pw_name
    assert ns["_pid_owner"](os.getpid()) == me
    assert ns["_pid_owner"](2 ** 22 + 12345) is None      # no such process -> None, no raise
    assert ns["_pid_owner"]("not-a-pid") is None


def test_gpu_blocked_still_has_no_bench_mode_shortcut():
    """HELM-114 guard kept: the cached wrapper and the read must not re-grow BENCH_MODE."""
    src = _SRC.read_text()
    tree = ast.parse(src)
    for name in ("_gpu_blocked", "_gpu_blocked_read"):
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
        code = "\n".join(ln for ln in ast.get_source_segment(src, fn).splitlines()
                         if not ln.strip().startswith("#"))
        assert '"BENCH_MODE"' not in code


def _body_code(src, fn):
    """Source of a function's statements, docstring excluded, comment lines dropped."""
    stmts = fn.body[1:] if (fn.body and isinstance(fn.body[0], ast.Expr)
                            and isinstance(getattr(fn.body[0], "value", None), ast.Constant)) else fn.body
    out = []
    for st in stmts:
        out += [ln for ln in ast.get_source_segment(src, st).splitlines()
                if not ln.strip().startswith("#")]
    return "\n".join(out)


def test_response_path_functions_do_not_shell_out_directly():
    """_pressure_state/_pressure_headers run on EVERY response: the only subprocess they
    may reach is the cached _gpu_blocked(); `ps` is gone from the file's hot path."""
    src = _SRC.read_text()
    tree = ast.parse(src)
    for name in ("_pressure_state", "_pressure_headers", "_gpu_blocked"):
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
        code = _body_code(src, fn)
        assert "subprocess." not in code and "nvidia-smi" not in code, name
    read = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_gpu_blocked_read")
    assert '"ps"' not in _body_code(src, read)
