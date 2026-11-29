"""R2 S-17: config/helm.conf.example documents every new Release 2 key (brief S-17 / s6).

The source is grepped, not a hand list, so a flag added later without an example row fails here.
HELM_LOUNGE_PG_URL is process env (never a helm.conf key) but must still be named in the example
so an operator finds where it lives.

Run:  python3 -m pytest tests/test_r2_conf_example.py -q
"""
import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
# Error-string constants that share the HELM_LOUNGE_/HELM_BAGS_ prefix but are not configuration.
_NOT_KEYS = {"HELM_BAGS_DISABLED", "HELM_LOUNGE_DB_DOWN", "HELM_LOUNGE_IMPORT_ERROR"}
_EXTRA = {"HELM_THERMAL_GREEN_LOW_PRIO_LIMIT", "HELM_NUM_CTX_PIN", "HELM_MEMFIT_LAYER_SUM_INSTANCES",
          "HELM_CHANNELS_CHAT_ENABLED", "HELM_MEMFIT_PS_FAIL_TTL_S", "HELM_CONTIG_PS_FAIL_TTL_S"}


def test_conf_example_names_every_lounge_bags_key():
    src = (_ROOT / "helm-proxy-v2.py").read_text(encoding="utf-8")
    src += "\n" + "\n".join(p.read_text(encoding="utf-8") for p in (_ROOT / "lib").glob("*.py"))
    keys = set(re.findall(r"HELM_(?:LOUNGE|BAGS)_[A-Z0-9_]+", src)) - _NOT_KEYS
    keys |= {k for k in _EXTRA if k in src}
    assert {"HELM_LOUNGE_ENABLED", "HELM_LOUNGE_DB_ENABLED", "HELM_LOUNGE_PG_URL", "HELM_BAGS_ENABLED",
            "HELM_BAGS_CALLBACK_ALLOW", "HELM_NUM_CTX_PIN", "HELM_THERMAL_GREEN_LOW_PRIO_LIMIT"} <= keys, \
        "the source grep found fewer keys than the release adds: the pattern is stale"
    text = (_ROOT / "config" / "helm.conf.example").read_text(encoding="utf-8")
    missing = sorted(k for k in keys if not re.search(r"^#\s*" + re.escape(k) + r"\b", text, re.M))
    assert missing == [], f"config/helm.conf.example has no row for: {missing}"
    # The DSN is documented as process env, never as an active helm.conf line.
    assert not re.search(r"^HELM_LOUNGE_PG_URL\s*=\s*\S", text, re.M)
    assert "helm-proxy.env" in text
