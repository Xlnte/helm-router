"""HELM-495 C9: a base time for tests that drive the code with their own clock.

With a fractional base, (t0 + 21) - (t0 + 1) can be 19.999... and miss a ">= 20 s" window by one ulp; on a fresh CI
runner (small monotonic values) that happened in ~2.4% of runs (HELM-430, HELM-494). A whole-second base makes the
arithmetic exact. Use it ONLY when every call takes the time as an argument; code that reads time.monotonic()
itself needs the real clock (mark such lines ``# real-clock``; tests/test_clock_lint.py enforces this)."""
import time


def whole_second_now() -> float:
    return float(round(time.monotonic()))
