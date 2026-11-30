"""HELM-495 C9: no test passes ``<raw time.monotonic() base> +/- <constant>`` into a call unless the line says
``# real-clock``. That expression is how the HELM-430 / HELM-494 float flakes were written; use
tests/_clock.whole_second_now() for a synthetic clock instead."""
import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _raw_monotonic(v) -> bool:
    return (isinstance(v, ast.Call) and isinstance(v.func, ast.Attribute) and v.func.attr == "monotonic"
            and isinstance(v.func.value, ast.Name) and v.func.value.id == "time")


def _hits(path: Path) -> list:
    src = path.read_text()
    lines = src.splitlines()
    out = []
    for fn in ast.walk(ast.parse(src)):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        raw = {t.id for n in ast.walk(fn) if isinstance(n, ast.Assign) and _raw_monotonic(n.value)
               for t in n.targets if isinstance(t, ast.Name)}
        if not raw:
            continue
        for call in ast.walk(fn):
            if not isinstance(call, ast.Call):
                continue
            for a in list(call.args) + [k.value for k in call.keywords]:
                if (isinstance(a, ast.BinOp) and isinstance(a.op, (ast.Add, ast.Sub))
                        and isinstance(a.left, ast.Name) and a.left.id in raw
                        and isinstance(a.right, ast.Constant) and "real-clock" not in lines[a.lineno - 1]):
                    out.append(f"{path.relative_to(ROOT)}:{a.lineno}")
    return out


def test_no_fractional_synthetic_clock_in_tests():
    files = sorted(ROOT.glob("tests/**/*.py")) + sorted(ROOT.glob("telemetry/tests/*.py"))
    hits = [h for f in files for h in _hits(f)]
    assert hits == [], "use tests/_clock.whole_second_now() or mark the line '# real-clock': " + ", ".join(hits)


def test_lint_catches_the_flake_shape(tmp_path, monkeypatch):
    bad = tmp_path / "t.py"
    bad.write_text("import time\ndef test_x():\n    t0 = time.monotonic()\n    f(t0 + 21)\n"
                   "    g(now=t0 - 600)\n    h(t0 + 1)   # real-clock\n")
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)   # works under --import-mode=importlib too
    assert _hits(bad) == ["t.py:4", "t.py:5"]   # positional and now= caught; the marked line is not
