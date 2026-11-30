#!/usr/bin/env bash
# HELM-320 fresh-box acceptance test (design s4.2; `make install-check`).
#
# Installs this checkout into a temp PREFIX as the CURRENT user (no sudo, no systemd, no sudoers),
# starts the proxy on a free loopback port with ONLY the shipped config/*.example templates and an
# empty secrets env file, and checks /healthz + /v1/pressure. Never touches :18790 or :11434:
# OLLAMA_PORT=1 (closed), so the proxy runs with no backend; this proves start-up and health only,
# not routing. Every state path the proxy can write is redirected into the temp dir.
#
# Known limit until Phase B (B1): helm-proxy-v2.py does `sys.path.insert(0, "/srv/helm")`. On a box
# that HAS /srv/helm, `lib` would resolve there. The launcher below pre-imports `lib` from PREFIX so
# the installed copy is what runs; on a genuinely fresh box /srv/helm does not exist anyway.
#
# Output: one line per check, then `acceptance: X/Y checks passed`. Exit 0 only when all pass.
set -uo pipefail

REPO=$(cd "$(dirname "$0")/../.." && pwd)
PY=${PYTHON:-/usr/bin/python3}
T=$(mktemp -d "${TMPDIR:-/tmp}/helm-fresh.XXXXXX")
KEEP=${KEEP:-0}
PID=
PASS=0; TOTAL=0
ok()   { TOTAL=$((TOTAL+1)); PASS=$((PASS+1)); printf 'PASS %2d %s\n' "$TOTAL" "$*"; }
bad()  { TOTAL=$((TOTAL+1)); printf 'FAIL %2d %s\n' "$TOTAL" "$*"; }
check(){ local d=$1; shift; if "$@" >/dev/null 2>&1; then ok "$d"; else bad "$d"; fi; }
cleanup() {
  if [ -n "$PID" ] && kill -0 "$PID" 2>/dev/null; then kill "$PID"; wait "$PID" 2>/dev/null; fi
  [ "$KEEP" = 1 ] && echo "kept $T" || rm -rf "$T"
}
trap cleanup EXIT
echo "fresh-box test: repo=$REPO tmp=$T python=$PY"

INSTALL=("$REPO/deploy/install.sh" --prefix "$T/helm" --config-dir "$T/helm/config" --log-dir "$T/log"
         --env-file "$T/etc/helm-proxy.env" --python "$PY" --no-systemd --no-sudoers --no-ollama-check)

# 1. dry run creates nothing. Every root dir is redirected under $T (HELM_SBIN_DIR too: without it the
#    dry run read the box's live /usr/local/sbin helpers and refused when they differed; HELM-320 v3.2 merge).
HELM_UNIT_DIR="$T/units" HELM_SUDOERS_DIR="$T/sudoers" HELM_SBIN_DIR="$T/sbin" "$REPO/deploy/install.sh" --prefix "$T/dry" --log-dir "$T/drylog" --env-file "$T/dryetc/e.env" \
    --python "$PY" --no-ollama-check --dry-run >"$T/dry.out" 2>&1
check "dry-run exits 0"                         test $? -eq 0
check "dry-run created no files"                test ! -e "$T/dry" -a ! -e "$T/drylog" -a ! -e "$T/dryetc" -a ! -e "$T/units" -a ! -e "$T/sudoers" -a ! -e "$T/sbin"
check "dry-run plans the 9 unit files"          test "$(grep -c "install -m 644 .*$T/units/" "$T/dry.out")" -eq 9
check "dry-run plans 2 root helpers in temp sbin" test "$(grep -c "install -m 755 .*$T/sbin/" "$T/dry.out")" -eq 2
check "dry-run plans 2 sudoers files"           test "$(grep -c "install -m 440 .*$T/sudoers/" "$T/dry.out")" -eq 2
check "dry-run plans enable, never start"       sh -c "grep -q '+ .*systemctl enable helm-proxy.service' '$T/dry.out' && ! grep -Eq '^ *\+ .*systemctl (start|restart)' '$T/dry.out'"

# 1b. HELM_REFUSE_DIRS (HELM-411): an operator-listed directory is refused by install and uninstall; unlisted is not
HELM_REFUSE_DIRS="$T/nope:$T/refused" "$REPO/deploy/install.sh" --prefix "$T/refused" --python "$PY" --no-ollama-check --dry-run >"$T/refuse.out" 2>&1; rc=$?
check "HELM_REFUSE_DIRS: install refuses a listed prefix (exit $rc)" sh -c "[ $rc -ne 0 ] && grep -q 'HELM_REFUSE_DIRS' '$T/refuse.out' && [ ! -e '$T/refused' ]"
mkdir -p "$T/refused"; HELM_REFUSE_DIRS="$T/nope:$T/refused" "$REPO/deploy/uninstall.sh" --prefix "$T/refused" --dry-run >"$T/refuse2.out" 2>&1; rc=$?
check "HELM_REFUSE_DIRS: uninstall refuses a listed prefix (exit $rc)" sh -c "[ $rc -ne 0 ] && grep -q 'HELM_REFUSE_DIRS' '$T/refuse2.out'"
HELM_REFUSE_DIRS="$T/nope" HELM_UNIT_DIR="$T/units0" HELM_SUDOERS_DIR="$T/sudoers0" HELM_SBIN_DIR="$T/sbin0" "$REPO/deploy/install.sh" --prefix "$T/notlisted" --log-dir "$T/nl-log" --env-file "$T/nl-etc/e.env" --python "$PY" --no-ollama-check --dry-run >"$T/refuse3.out" 2>&1
check "HELM_REFUSE_DIRS: an unlisted prefix still installs (dry run exit 0)" test $? -eq 0

# 2. real install, user mode
"${INSTALL[@]}" >"$T/install1.out" 2>&1
check "install exits 0"                         test $? -eq 0
check "proxy + lib copied"                      test -f "$T/helm/helm-proxy-v2.py" -a -f "$T/helm/lib/config_paths.py"
check "tests/ and .git not copied"              test ! -e "$T/helm/tests" -a ! -e "$T/helm/.git"
check "sql/005 route_events DDL installed (HELM-328)" test -s "$T/helm/sql/005_route_events.sql" -a -s "$T/helm/sql/005_route_events_down.sql"
check "sql/006 telemetry tables DDL installed (HELM-328)" test -s "$T/helm/sql/006_telemetry_tables.sql" -a -s "$T/helm/sql/006_telemetry_tables_down.sql"
check "sql/003 role file creates bi_ro before granting to it (HELM-427)" sh -c "f='$T/helm/sql/003_lounge_role.sql'; c=\$(grep -n \"CREATE ROLE bi_ro NOLOGIN\" \"\$f\" | head -1 | cut -d: -f1); g=\$(grep -n 'TO bi_ro' \"\$f\" | head -1 | cut -d: -f1); test -n \"\$c\" -a -n \"\$g\" -a \"\$c\" -lt \"\$g\""
n_ex=$(ls "$REPO"/config/*.example | wc -l); n_live=0
for ex in "$REPO"/config/*.example; do [ -f "$T/helm/config/$(basename "$ex" .example)" ] && n_live=$((n_live+1)); done
check "every config/*.example rendered ($n_live/$n_ex)" test "$n_live" -eq "$n_ex"
check "routes = shipped template byte-for-byte" cmp -s "$REPO/config/helm-routes.yaml.example" "$T/helm/config/helm-routes.yaml"
check "env file mode 600"                       test "$(stat -c %a "$T/etc/helm-proxy.env")" = 600
check "env file holds no values"                sh -c "! grep -Eq '^[A-Z_]+=.+' '$T/etc/helm-proxy.env'"

# 2b. shipped defaults are safe for a stranger (HELM-320 package review): cloud off, no Ollama
#     restart, no Telegram ids, every proxy state path pinned by the unit template.
check "helm.conf.example: CLOUD_MASTER=false"      grep -qx 'CLOUD_MASTER=false' "$REPO/config/helm.conf.example"
check "helm.conf.example: HELM73_RESTART_ENABLED=false" grep -qx 'HELM73_RESTART_ENABLED=false' "$REPO/config/helm.conf.example"
check "routes example: spark_only: true"          grep -Eq '^spark_only: *true' "$REPO/config/helm-routes.yaml.example"
# HELM-332: whole tracked tree (proxy included since HELM-329 L1).
check "no Telegram chat id literal anywhere in the tree" sh -c "! git -C '$REPO' grep -qIE -- '-?100[0-9]{9,}' -- . ':!tests/fixtures/*'"
check "unit template pins HELM_SBIN_DIR to the installer's --sbin-dir (HELM-334)" grep -q '^Environment=HELM_SBIN_DIR=@SBIN_DIR@$' "$REPO/deploy/systemd/helm-proxy.service.in"
check "unit template pins HELM_ISOLATION_STATE"   grep -q '^Environment=HELM_ISOLATION_STATE=@CONFIG_DIR@/' "$REPO/deploy/systemd/helm-proxy.service.in"

# 2b. --in-place never chowns the checkout (HELM-333)
HELM_UNIT_DIR="$T/units" HELM_SUDOERS_DIR="$T/sudoers" HELM_SBIN_DIR="$T/sbin" "$REPO/deploy/install.sh" --prefix "$REPO" --in-place --user nobody --group nogroup \
    --log-dir "$T/iplog" --env-file "$T/ipetc/e.env" --config-dir "$T/ipcfg" --python "$PY" --no-ollama-check --dry-run >"$T/inplace.out" 2>&1
check "in-place dry-run plans no chown"         sh -c "[ -s '$T/inplace.out' ] && ! grep -q 'chown -R' '$T/inplace.out'"

# 3. idempotent
echo "OPERATOR EDIT" >> "$T/helm/config/agent-flags.yaml"
"${INSTALL[@]}" >"$T/install2.out" 2>&1
check "second install exits 0"                  test $? -eq 0
check "second install: nothing to do"           grep -q 'nothing to do' "$T/install2.out"
check "operator config edit kept"               grep -q 'OPERATOR EDIT' "$T/helm/config/agent-flags.yaml"
sed -i '/OPERATOR EDIT/d' "$T/helm/config/agent-flags.yaml"

# 4. start the proxy on a free port, no backend, every write path inside $T
PORT=$("$PY" -c 'import socket;s=socket.socket();s.bind(("127.0.0.1",0));print(s.getsockname()[1])')
CONF="$T/helm/config/helm.conf"
setkv() { if grep -q "^$1=" "$CONF"; then sed -i "s|^$1=.*|$1=$2|" "$CONF"; else echo "$1=$2" >> "$CONF"; fi; }
setkv PROXY_PORT "$PORT"; setkv OLLAMA_HOST 127.0.0.1; setkv OLLAMA_PORT 1
setkv CLOUD_APPROVAL_DIR "$T/data/cloud-approvals"
for k in HELM73_ENABLED HELM_MEMRELIEF_ENABLED HELM_RESIDENCY_ENABLED HELM_CONTIG_ENABLED \
         HELM_CONTIG_FLUSH_ENABLED HELM_LOUNGE_DB_ENABLED; do setkv "$k" false; done
# Channels in the shipped routes point at Spark's Ollama pool ports (11536, 11546-11548); startup
# probes them with GET /api/version. Drop the block from the TEMP copy so the smoke touches no live
# backend at all (the shipped template itself was already compared byte-for-byte above).
"$PY" - "$T/helm/config/helm-routes.yaml" <<'PYEOF'
import sys, yaml
p = sys.argv[1]; d = yaml.safe_load(open(p))
d.pop("channels", None)
yaml.safe_dump(d, open(p, "w"), sort_keys=False)
PYEOF
mkdir -p "$T/data"
ISO_BEFORE=$(stat -c %Y.%s /srv/helm/config/helm-isolation.json 2>/dev/null || echo absent)
(
  cd "$T/helm" || exit 1
  set -a; . "$T/etc/helm-proxy.env"; set +a
  # HELM-495 A4: started the way a stranger would: the script itself, no pre-import, no PYTHONPATH and no
  # per-file path variables, so the run proves L1 (lib/ from this install) and L2 (defaults follow the
  # install dir, HELM_CONFIG_DIR and HELM_LOG). PYTHONVERBOSE logs where every module was loaded from.
  env -u PYTHONPATH HELM_CONFIG_DIR="$T/helm/config" HELM_LOG="$T/log/route.jsonl" \
      HELM_PROXY_PORT="$PORT" OLLAMA_HOST=127.0.0.1 OLLAMA_PORT=1 \
      HELM73_ENABLED=false \
      HELM_MEMRELIEF_ENABLED=false HELM_RESIDENCY_ENABLED=false HELM_CONTIG_ENABLED=false \
      HELM_CONTIG_FLUSH_ENABLED=false HELM_BRIDGE_BIND= PYTHONVERBOSE=1 \
      "$PY" helm-proxy-v2.py >"$T/log/proxy.log" 2>&1 &
  echo $! > "$T/pid"
)
PID=$(cat "$T/pid")
LIVE_ISO=/srv/helm/config/helm-isolation.json   # read-only stat: the proxy must not touch the live file
up=0
for _ in $(seq 1 40); do
  if curl -sf -o "$T/healthz.out" "http://127.0.0.1:$PORT/healthz"; then up=1; break; fi
  kill -0 "$PID" 2>/dev/null || break
  sleep 0.5
done
check "proxy process started (pid $PID)"        test -n "$PID"
check "/healthz 200 on 127.0.0.1:$PORT"         test "$up" = 1
check "/v1/pressure returns valid JSON"         sh -c "curl -sf 'http://127.0.0.1:$PORT/v1/pressure' | '$PY' -c 'import sys,json; json.load(sys.stdin)'"
check "startup event logged in temp route.jsonl" grep -q '"event": *"startup"' "$T/log/route.jsonl"
check "proxy read the temp config, not /srv/helm" grep -q "\"conf_path\": *\"$CONF\"" "$T/log/route.jsonl"
check "listener on loopback only"               grep -q '"bind": *"127.0.0.1"' "$T/log/route.jsonl"
check "no legacy config-path warning"           sh -c "! grep -q 'DEPRECATED config path' '$T/log/proxy.log' '$T/log/route.jsonl'"
check "no live backend probed (no channels_configured)" sh -c "! grep -q '\"channels_configured\"' '$T/log/proxy.log' '$T/log/route.jsonl'"
check "no Traceback in proxy.log"               sh -c "! grep -q Traceback '$T/log/proxy.log'"
check "lib/ loaded from this install (L1)"      grep -q "$T/helm/lib/config_paths.py" "$T/log/proxy.log"
check "nothing imported from /srv/helm (L1)"   sh -c "! grep -q 'code object from .*/srv/helm/' '$T/log/proxy.log'"
check "no PermissionError: defaults stay in the temp install (L2)" sh -c "! grep -q PermissionError '$T/log/proxy.log' '$T/log/route.jsonl'"
check "live isolation state untouched"          test "$(stat -c %Y.%s "$LIVE_ISO" 2>/dev/null || echo absent)" = "$ISO_BEFORE"
kill "$PID" 2>/dev/null; wait "$PID" 2>/dev/null; PID=
check "proxy stopped cleanly"                   sh -c "! curl -sf 'http://127.0.0.1:$PORT/healthz'"

echo "acceptance: $PASS/$TOTAL checks passed"
if [ "$PASS" != "$TOTAL" ]; then echo "--- proxy.log tail"; tail -n 30 "$T/log/proxy.log"; exit 1; fi
