# HELM-320 build/test entry points.
PYTHON ?= python3
# diff baseline: the Step-0 merge commit (3.8 merged into the 4.0 packaging branch; not present in a single-commit public clone). Since then the proxy and lib/ carry only
# the reviewed public-release hunks (HELM-329/334/335 + privacy scrub), so `make equivalence` is informational now.
BASE   ?= 37ca2a9

.PHONY: test lint install-check equivalence leaks privacy check

test:            ## full suite (tests/ + telemetry/tests)
	$(PYTHON) -m pytest -q tests telemetry/tests

lint:            ## silent-failure detector set; reports counts, never edits
	ruff check --select S110,S112,E722,BLE001 --statistics . || true

install-check:   ## fresh-box acceptance test (temp prefix, free port, /healthz + /v1/pressure) + HELM-331 uninstall safety in a fake root
	bash tests/install/test_fresh_box.sh
	bash tests/install/test_uninstall_safety.sh

equivalence:     ## list proxy/lib hunks since $(BASE) (informational: the public-release hunks are expected)
	@git cat-file -e $(BASE)^{commit} 2>/dev/null || { echo "equivalence: base $(BASE) is not in this clone (the public repository starts at 4.0); nothing to compare"; exit 0; }
	@git diff --quiet $(BASE) -- helm-proxy-v2.py lib/ \
	  && echo "equivalence OK: helm-proxy-v2.py + lib/ identical to $(BASE)" \
	  || { echo "equivalence FAILED: proxy or lib/ differs from $(BASE)"; git diff --stat $(BASE) -- helm-proxy-v2.py lib/; exit 1; }

leaks:           ## gitleaks over the tree (one deliberate fixture in .gitleaksignore)
	gitleaks dir . --no-banner --redact

privacy:         ## publication grep list: every pattern must match 0 files
	bash scripts/privacy_grep.sh

check: test install-check leaks privacy
