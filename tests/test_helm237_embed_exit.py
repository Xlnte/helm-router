"""HELM-237 / HELM-233 embedder exit, wave 4 (20261029; umbrella MEMSYS2-262).

Pins the config and script facts this wave changed, so a stray edit cannot quietly put
nomic-embed-text or mxbai-embed-large back into HELM's own callers:

  * `helm/embed` resolves to qwen3-embedding:0.6b-q8_0 (1024-dim) and to nothing else;
  * HELM pins exactly one general embedder warm (residency + resident_models), and it is qwen3;
  * deploy/bin/helm-warm-pin.sh pins qwen3 only, through HELM, as agent helm-warm-pin;
  * `_is_untagged_memory_embed_model` no longer claims helm/embed for the untagged memory client's
    768-dim space (that identity mint, HELM_UNTAGGED_V1_IDENTITY, is confined to the literal nomic name).

Same safety pattern as the other suites: the proxy is never imported; one function is
AST-extracted and exec'd. No network, no database.

Run:  python3 -m pytest /srv/helm/tests/test_helm237_embed_exit.py -q
"""
import ast
import re
from pathlib import Path

import pytest
import yaml

_REPO = Path(__file__).resolve().parent.parent
_SRC = _REPO / "helm-proxy-v2.py"
ROUTES = _REPO / "config" / "helm-routes.yaml.example"  # HELM-320: the shipped template
WARM_PIN = _REPO / "deploy" / "bin" / "helm-warm-pin.sh"

QWEN3 = "qwen3-embedding:0.6b-q8_0"
OLD = ("nomic-embed-text", "mxbai-embed-large")


@pytest.fixture(scope="module")
def routes():
    return yaml.safe_load(ROUTES.read_text(encoding="utf-8"))


def _embed_names(cfg):
    return {k: v for k, v in (cfg.get("semantic_models") or {}).items()
            if isinstance(v, dict) and v.get("embed_model")}


def test_helm_embed_resolves_to_qwen3_only(routes):
    embed = _embed_names(routes)
    assert list(embed) == ["helm/embed"], embed
    assert embed["helm/embed"]["embed_model"] == QWEN3
    # the dimension is named in the description so a caller moving from a 768-dim literal sees it
    assert "1024" in str(embed["helm/embed"].get("description", ""))


def test_no_semantic_name_points_at_an_old_embedder(routes):
    for name, spec in (routes.get("semantic_models") or {}).items():
        for old in OLD:
            assert old not in str(spec.get("embed_model", "")), (name, spec)


def test_tier1_pin_is_qwen3_and_never_an_old_embedder(routes):
    tier1 = routes["residency"]["tier1_always_warm"]
    names = [e["name"] for e in tier1]
    assert QWEN3 in names
    for old in OLD:
        assert not any(n.startswith(old) for n in names), names


def test_resident_models_registry_has_no_old_embedder(routes):
    resident = routes.get("resident_models") or {}
    models = {k: str(v.get("model", "")) for k, v in resident.items()}
    assert any(m == QWEN3 for m in models.values()), models
    for old in OLD:
        assert not any(old in k or old in m for k, m in models.items()), models


def test_warm_pin_script_pins_qwen3_only_through_helm():
    src = WARM_PIN.read_text(encoding="utf-8")
    code = "\n".join(l for l in src.splitlines() if not l.lstrip().startswith("#"))
    m = re.search(r"^for model in (.+); do$", code, re.M)
    assert m, "warm-pin loop not found"
    assert m.group(1).split() == [QWEN3], m.group(1)
    assert "/api/embed" in code and "18790" in code and "AGENT=helm-warm-pin" in code
    assert '"keep_alive":-1' in code
    for old in OLD:
        assert old not in code, old


def _untagged_memory_embed_model_fn():
    tree = ast.parse(_SRC.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "_is_untagged_memory_embed_model":
            ns = {}
            exec(compile(ast.Module(body=[node], type_ignores=[]), str(_SRC), "exec"), ns)
            return ns["_is_untagged_memory_embed_model"]
    raise AssertionError("_is_untagged_memory_embed_model not found")


@pytest.mark.parametrize("model,expected", [
    ("helm/embed", False),            # HELM-237: qwen3 space, not Example-Memory's
    ("nomic-embed-text", True), ("nomic-embed-text:latest", True),
    (QWEN3, False), ("mxbai-embed-large", False), ("", False), (None, False),
])
def test_memory_space_excludes_helm_embed(model, expected):
    assert _untagged_memory_embed_model_fn()(model) is expected


def test_embed_pool_env_has_six_slots_matching_live():
    """deploy/ollama-pools/pool-embed.env is the install source for /etc/ollama/pool-embed.env.
    HELM-284 raised the live pool to 6 slots; the repo file said 4 until the HELM-237 review
    (20261029), so a `sudo cp` from the repo would have evicted a pinned embedder."""
    env = {}
    for line in (_REPO / "deploy" / "ollama-pools" / "pool-embed.env").read_text(encoding="utf-8").splitlines():
        if line and not line.lstrip().startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    assert env["OLLAMA_MAX_LOADED_MODELS"] == "6", env
    assert env["OLLAMA_KEEP_ALIVE"] == "-1", env
    assert env["OLLAMA_HOST"] == "127.0.0.1:11536", env


def test_residency_doc_names_no_active_nomic_or_mxbai_pin():
    """docs/HELM-RESIDENCY.md §4 is the operator's map of warm-keepers. After HELM-237 no ACTIVE
    row may name nomic-embed-text or mxbai-embed-large as something still pinned."""
    doc = (_REPO / "docs" / "HELM-RESIDENCY.md").read_text(encoding="utf-8")
    sect = doc.split("## 4.", 1)[1].split("\n## ", 1)[0]
    rows = [l for l in sect.splitlines() if l.startswith("| `")]   # active rows; retired rows start with "| ~~"
    assert rows, "no active warm-keeper rows found"
    for row in rows:
        assert "qwen3-embedding" in row, row
        assert "re-pins both embedders" not in row, row
