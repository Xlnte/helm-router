"""INFRA-464 / HELM-494: config path resolution — <install dir>/config default, explicit
env override, one-release legacy fallback (HELM_LEGACY_CONFIG_DIR, HELM-408 D11:
off unless set) that is counted and warned, never silent."""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lib import config_paths as cp  # noqa: E402


@pytest.fixture(autouse=True)
def _reset():
    cp._reset_for_tests()
    yield
    cp._reset_for_tests()


# HELM-408 D11: the legacy directory is a key, not a code default. Tests name a placeholder.
OLD = "/old-config"
LEG = {"HELM_LEGACY_CONFIG_DIR": OLD}


def _exists_in(*paths):
    s = set(paths)
    return lambda p: p in s


def test_default_dir_is_config_beside_the_install():
    # HELM-494 L2: config/ under the directory that holds lib/, never a fixed path
    repo = str(Path(__file__).resolve().parents[1])
    assert cp.HELM_HOME == repo and cp.DEFAULT_CONFIG_DIR == repo + "/config"
    assert cp.config_dir({}) == repo + "/config"
    assert cp.config_dir({"HELM_CONFIG_DIR": "/etc/helm/"}) == "/etc/helm"


def test_explicit_env_var_wins_even_if_file_missing():
    warned = []
    p = cp.resolve("HELM_CONF", "helm.conf", environ={"HELM_CONF": "/x/y.conf"},
                   exists=_exists_in(OLD + "/helm.conf"), warn=warned.append)
    assert p == "/x/y.conf"
    assert warned == [] and cp.legacy_in_use() == []


def test_explicit_env_var_into_legacy_dir_is_recorded_as_legacy():
    """review 20261019: HELM_CONF=<old-home>/helm.conf set by an old unit is
    still a legacy read. /isolation must show it; [] would be a false 'moved'."""
    warned = []
    p = cp.resolve("HELM_CONF", "helm.conf",
                   environ={**LEG, "HELM_CONF": OLD + "/helm.conf"},
                   exists=_exists_in(OLD + "/helm.conf", cp.DEFAULT_CONFIG_DIR + "/helm.conf"),
                   warn=warned.append)
    assert p == OLD + "/helm.conf"          # explicit still wins (operator intent)
    assert cp.legacy_in_use() == [OLD + "/helm.conf"]
    assert len(warned) == 1 and "HELM_CONF" in warned[0] and "DEPRECATED" in warned[0]
    # not fooled by a sibling dir or a non-normalised spelling
    cp._reset_for_tests()
    cp.resolve("HELM_CONF", "helm.conf", environ={**LEG, "HELM_CONF": OLD + "2/helm.conf"},
               exists=lambda _p: True, warn=warned.append)
    assert cp.legacy_in_use() == []
    cp.resolve("HELM_CONF", "helm.conf", environ={**LEG, "HELM_CONF": OLD + "//x/../helm.conf"},
               exists=lambda _p: True, warn=warned.append)
    assert cp.legacy_in_use() == [OLD + "//x/../helm.conf"]


def test_new_path_preferred_when_both_exist():
    warned = []
    p = cp.resolve("HELM_ROUTES", "helm-routes.yaml", environ=LEG,
                   exists=_exists_in(cp.DEFAULT_CONFIG_DIR + "/helm-routes.yaml",
                                     OLD + "/helm-routes.yaml"),
                   warn=warned.append)
    assert p == cp.DEFAULT_CONFIG_DIR + "/helm-routes.yaml"
    assert warned == []


def test_legacy_fallback_is_used_counted_and_warned_once():
    warned = []
    ex = _exists_in(OLD + "/helm.conf")
    p1 = cp.resolve("HELM_CONF", "helm.conf", environ=LEG, exists=ex, warn=warned.append)
    p2 = cp.resolve("HELM_CONF", "helm.conf", environ=LEG, exists=ex, warn=warned.append)
    assert p1 == p2 == OLD + "/helm.conf"
    assert cp.legacy_in_use() == [OLD + "/helm.conf"]
    assert len(warned) == 1
    assert "DEPRECATED" in warned[0] and "INFRA-464" in warned[0]
    assert cp.DEFAULT_CONFIG_DIR + "/helm.conf" in warned[0]  # names where it SHOULD be


def test_neither_exists_returns_new_path_not_legacy():
    warned = []
    p = cp.resolve("HELM_APPS", "helm-apps.yaml", environ={},
                   exists=lambda _p: False, warn=warned.append)
    assert p == cp.DEFAULT_CONFIG_DIR + "/helm-apps.yaml"
    assert warned == [] and cp.legacy_in_use() == []


def test_custom_config_dir_env():
    p = cp.resolve("HELM_PRIORITIES", "helm-priorities.yaml",
                   environ={"HELM_CONFIG_DIR": "/etc/helm"},
                   exists=_exists_in("/etc/helm/helm-priorities.yaml"))
    assert p == "/etc/helm/helm-priorities.yaml"


def test_resolve_all_covers_every_proxy_config_file():
    out = cp.resolve_all(environ={}, exists=lambda _p: False)
    assert set(out) == {"HELM_CONF", "HELM_ROUTES", "HELM_PRIORITIES", "HELM_APPS",
                        "HELM_MODEL_PRICES", "HELM_FORCED_MODEL_STATE", "HELM_AGENT_FLAGS"}
    assert all(v.startswith(cp.DEFAULT_CONFIG_DIR + "/") for v in out.values())


def test_proxy_source_has_no_home_dir_config_default():
    """The seven config defaults in helm-proxy-v2.py go through the resolver;
    no `os.environ.get("HELM_*", "/home/<user>/...")` literal may come back."""
    src = (Path(__file__).resolve().parents[1] / "helm-proxy-v2.py").read_text()
    import re
    hits = re.findall(r'os\.environ\.get\(\s*"HELM_[A-Z_]+"\s*,\s*"/home/[^"]+"', src)
    assert hits == [], hits


def test_live_unit_files_point_at_srv_helm_config():
    repo = Path(__file__).resolve().parents[1]
    for rel in ("deploy/systemd/helm-proxy.service.in",):
        text = (repo / rel).read_text()
        live = [l for l in text.splitlines()
                if "/home/" in l and not l.lstrip().startswith("#")]
        assert live == [], f"{rel}: {live}"


def test_legacy_fallback_is_off_when_the_key_is_unset():
    """HELM-408 D11: the public default names no legacy directory. With HELM_LEGACY_CONFIG_DIR unset,
    a file present only in an old home dir is NOT read, and nothing is recorded or warned."""
    warned = []
    assert cp.legacy_config_dir({}) == "" and cp.legacy_config_dir({"HELM_LEGACY_CONFIG_DIR": " "}) == ""
    p = cp.resolve("HELM_CONF", "helm.conf", environ={},
                   exists=_exists_in(OLD + "/helm.conf"), warn=warned.append)
    assert p == cp.DEFAULT_CONFIG_DIR + "/helm.conf"
    p = cp.resolve("HELM_CONF", "helm.conf", environ={"HELM_CONF": OLD + "/helm.conf"},
                   exists=lambda _p: True, warn=warned.append)
    assert p == OLD + "/helm.conf"                       # explicit still wins, but is not a "legacy" read
    assert warned == [] and cp.legacy_in_use() == []
    src = (Path(__file__).resolve().parents[1] / "lib" / "config_paths.py").read_text()
    assert "/home/" not in src                           # no user home directory in the shipped code


def test_legacy_key_restores_the_old_fallback_and_reads_the_environment(monkeypatch):
    monkeypatch.setenv("HELM_LEGACY_CONFIG_DIR", OLD + "/")
    monkeypatch.delenv("HELM_ROUTES", raising=False)
    monkeypatch.delenv("HELM_CONFIG_DIR", raising=False)
    assert cp.legacy_config_dir() == OLD                  # environ=None -> os.environ, trailing slash dropped
    warned = []
    p = cp.resolve("HELM_ROUTES", "helm-routes.yaml", exists=_exists_in(OLD + "/helm-routes.yaml"),
                   warn=warned.append)
    assert p == OLD + "/helm-routes.yaml" and cp.legacy_in_use() == [p] and len(warned) == 1


def test_log_dir_follows_helm_log():
    """HELM-494 L2: log-file defaults go beside HELM_LOG; /var/log/helm when it is unset or bare."""
    assert cp.log_dir({}) == "/var/log/helm"
    assert cp.log_dir({"HELM_LOG": "route.jsonl"}) == "."          # beside the route log, in the working dir
    assert cp.log_dir({"HELM_LOG": "  "}) == "/var/log/helm"
    assert cp.log_dir({"HELM_LOG": " /home/u/helm/log/route.jsonl "}) == "/home/u/helm/log"


def test_no_fixed_install_path_in_code_defaults():
    """HELM-494 L1/L2/L3, HELM-495 A1: no code default in any shipped Python file names /srv/helm or
    /var/log/helm except lib/config_paths.DEFAULT_LOG_DIR; in shell scripts only helm-digest.sh's HELM_LOG default."""
    import re
    import subprocess
    root = Path(__file__).resolve().parents[1]
    tracked = subprocess.run(["git", "-C", str(root), "ls-files"], capture_output=True, text=True).stdout.split()
    if not tracked:   # not a git checkout (e.g. an unpacked archive): scan the tree
        tracked = [str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()]
    py = [r for r in tracked if r.endswith(".py") and not r.startswith(("tests/", "telemetry/tests/"))]
    sh = [r for r in tracked if r.startswith("scripts/") and r.endswith(".sh")]
    assert "helm-proxy-v2.py" in py and "lib/config_paths.py" in py
    hits = []
    for rel in py:
        for n, line in enumerate((root / rel).read_text().splitlines(), 1):
            code = line.split("#", 1)[0]
            if re.search(r'["\'](/srv/helm|/var/log/helm)[/"\']', code) and "DEFAULT_LOG_DIR =" not in code:
                hits.append(f"{rel}:{n}")
    for rel in sh:
        for n, line in enumerate((root / rel).read_text().splitlines(), 1):
            code = line.split("#", 1)[0] if not line.lstrip().startswith("#") else ""
            if re.search(r"/srv/helm|/var/log/helm", code) and not (
                    rel == "scripts/helm-digest.sh" and code.startswith('export HELM_LOG="${HELM_LOG:-/var/log/helm/')):
                hits.append(f"{rel}:{n}")
    assert hits == [], hits
