"""HELM-494: module-level names the proxy's path defaults read (``_HELM_HOME``, ``_HELM_LOG_DIR``, ``_config_paths``).

The house test pattern AST-extracts single assignments and functions from helm-proxy-v2.py and execs them in a
hand-built namespace; any extracted default that reads these names needs them there. Values match the proxy's own
derivation for this checkout with HELM_LOG unset."""
import sys
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:   # bare `pytest tests/x.py` does not put the repo root on sys.path
    sys.path.insert(0, _ROOT)

from lib import config_paths as _config_paths  # noqa: E402

PROXY_PATH_NS = {
    "_HELM_HOME": _ROOT,
    "_HELM_LOG_DIR": _config_paths.DEFAULT_LOG_DIR,
    "_config_paths": _config_paths,
}


def add_proxy_paths(ns: dict) -> dict:
    """Fill the three names into ``ns`` without overriding a value the test set itself."""
    for k, v in PROXY_PATH_NS.items():
        ns.setdefault(k, v)
    return ns
