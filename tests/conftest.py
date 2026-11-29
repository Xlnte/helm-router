"""HELM test-suite guard rails (HELM-217 test sweep, 20261011).

Per-test wall-clock cap. The suite has hung past 600 s before (tests waiting on a
WaitingRoom/ThermalGate timeout that HELM-195c made unbounded); a hang must fail the
one test, not stall the whole run. No third-party plugin is required: the cap uses
SIGALRM on the main thread, which interrupts time.sleep(), Thread.join() and lock waits.
If pytest-timeout is installed it takes over (``--timeout`` / ``timeout`` marker) and
this guard stands down.

Override per test with ``@pytest.mark.timeout(seconds)``; override globally with
``HELM_TEST_TIMEOUT_S`` (default 60). ``0`` disables.

These tests exec functions out of helm-proxy-v2.py into a namespace with fakes; nothing
here may reach the live HELM (:18790), Ollama (:11434) or a database. A test that does is
a defect, not a flake.
"""
from __future__ import annotations

import os
import signal
import threading

import pytest

DEFAULT_TIMEOUT_S = 60


def pytest_configure(config):
    config.addinivalue_line("markers", "timeout(seconds): per-test wall-clock cap (SIGALRM guard)")


def _cap_for(item) -> float:
    m = item.get_closest_marker("timeout")
    if m is not None and m.args:
        return float(m.args[0])
    return float(os.environ.get("HELM_TEST_TIMEOUT_S", DEFAULT_TIMEOUT_S))


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item):
    cap = _cap_for(item)
    plugin_present = item.config.pluginmanager.hasplugin("timeout")
    if (cap <= 0 or plugin_present or threading.current_thread() is not threading.main_thread()
            or not hasattr(signal, "SIGALRM")):
        yield
        return

    def _on_alarm(signum, frame):  # noqa: ARG001
        raise TimeoutError(f"{item.nodeid} exceeded {cap:g} s (HELM test guard; "
                           f"HELM_TEST_TIMEOUT_S or @pytest.mark.timeout to change)")

    prev = signal.signal(signal.SIGALRM, _on_alarm)
    signal.setitimer(signal.ITIMER_REAL, cap)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, prev)
