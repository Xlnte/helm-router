"""HELM-331: run tests/install/test_uninstall_safety.sh inside the suite.

The shell test builds its own fake root, puts a `sudo` shim that always fails first in PATH, replaces
systemctl with a logger, and aborts if `sudo -n true` still succeeds. This wrapper adds a second shim
layer of its own so the suite never reaches a real sudo even if the script were edited carelessly.
"""
import os
import pathlib
import subprocess

import pytest

HERE = pathlib.Path(__file__).resolve().parent
SCRIPT = HERE / "test_uninstall_safety.sh"


@pytest.mark.skipif(not pathlib.Path("/usr/bin/rsync").exists(), reason="rsync not installed")
@pytest.mark.timeout(300)  # shell test on a slow shared runner; subprocess cap is 300 s
def test_uninstall_safety(tmp_path):
    shim = tmp_path / "shim"
    shim.mkdir()
    for name in ("sudo", "systemctl"):
        p = shim / name
        p.write_text("#!/bin/sh\necho \"pytest shim: refused $0 $*\" >&2\nexit 1\n")
        p.chmod(0o755)
    env = dict(os.environ, PATH=f"{shim}:{os.environ.get('PATH', '')}", TMPDIR=str(tmp_path))
    assert subprocess.run(["sudo", "-n", "true"], env=env).returncode != 0
    r = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=300)
    tail = "\n".join(r.stdout.splitlines()[-15:])
    assert r.returncode == 0, f"uninstall safety test failed:\n{r.stdout[-4000:]}\n{r.stderr[-2000:]}"
    assert "checks passed" in tail
