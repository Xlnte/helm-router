#!/usr/bin/env bash
# HELM-331 uninstall safety test (`make install-check`, and tests/install/test_uninstall_safety.py in the suite).
#
# Everything happens inside a disposable fake root under a temp dir: unit/sudoers/sbin dirs are redirected
# there, systemctl is replaced by a logger (HELM_SYSTEMCTL), and a `sudo` shim that always exits 1 is put
# first in PATH. The test ABORTS before running anything if `sudo -n true` still succeeds. The only runs that
# name a real system path (--prefix / and /opt) also pass --dry-run, so a broken guard still changes nothing.
#
# Output: one line per check, then `uninstall-safety: X/Y checks passed`. Exit 0 only when all pass.
set -uo pipefail

REPO=$(cd "$(dirname "$0")/../.." && pwd -P)
PY=${PYTHON:-/usr/bin/python3}
T=$(mktemp -d "${TMPDIR:-/tmp}/helm-uninst.XXXXXX"); T=$(realpath "$T")
KEEP=${KEEP:-0}
PASS=0; TOTAL=0
ok()   { TOTAL=$((TOTAL+1)); PASS=$((PASS+1)); printf 'PASS %2d %s\n' "$TOTAL" "$*"; }
bad()  { TOTAL=$((TOTAL+1)); printf 'FAIL %2d %s\n' "$TOTAL" "$*"; }
check(){ local d=$1; shift; if "$@" >/dev/null 2>&1; then ok "$d"; else bad "$d"; fi; }
cleanup() { [ "$KEEP" = 1 ] && echo "kept $T" || rm -rf "$T"; }
trap cleanup EXIT

# ---- safety precondition: sudo shim, fake systemctl ----------------------------------------------
mkdir -p "$T/shim"
printf '#!/bin/sh\necho "sudo shim: refused $*" >&2\nexit 1\n' > "$T/shim/sudo"
printf '#!/bin/sh\necho "real-systemctl shim: refused $*" >&2\nexit 1\n' > "$T/shim/systemctl"
printf '#!/bin/sh\necho "$*" >> "%s/systemctl.log"\n' "$T" > "$T/shim/fake-systemctl"
chmod +x "$T/shim/"*
export PATH="$T/shim:$PATH"
if sudo -n true 2>/dev/null; then echo "ABORT: sudo -n true succeeded; the sudo shim is not active" >&2; exit 2; fi
echo "uninstall-safety: repo=$REPO tmp=$T (sudo -n true fails: shim active)"
export HELM_SYSTEMCTL="$T/shim/fake-systemctl"
: > "$T/systemctl.log"
UN="$REPO/deploy/uninstall.sh"
IN="$REPO/deploy/install.sh"

snap() { (cd "$1" && find . -printf '%p %y %m %s\n' | sort; find . -type f -exec sha256sum {} + | sort) 2>/dev/null; }
same_tree() { [ "$(snap "$1")" = "$2" ]; }
no_systemctl() { [ ! -s "$T/systemctl.log" ]; }

# fake_root DIR: the directories a box has, redirected
fake_env() { export HELM_UNIT_DIR="$1/etc/systemd/system" HELM_SUDOERS_DIR="$1/etc/sudoers.d" HELM_SBIN_DIR="$1/usr/local/sbin"; }
mk_root() { mkdir -p "$1/etc/systemd/system" "$1/etc/sudoers.d" "$1/usr/local/sbin" "$1/opt" "$1/var/log" "$1/etc/helm"; }

# ---- 1 a Spark-like box: hand-maintained live HELM files, no /opt/helm, no manifest ---------------
S=$T/spark; mk_root "$S"; fake_env "$S"
mkdir -p "$S/etc/systemd/system/helm-proxy.service.d" "$S/srv/helm/lib"
echo "[Service]  # hand-maintained live unit" > "$S/etc/systemd/system/helm-proxy.service"
echo "[Service]" > "$S/etc/systemd/system/helm-proxy.service.d/override.conf"
echo "live sudoers" > "$S/etc/sudoers.d/helm-compact"; echo "live sudoers" > "$S/etc/sudoers.d/helm-flush"
echo "#!/bin/sh" > "$S/usr/local/sbin/helm-compact-memory"; echo "#!/bin/sh" > "$S/usr/local/sbin/helm-flush-caches"
echo "live proxy" > "$S/srv/helm/helm-proxy-v2.py"; echo x > "$S/srv/helm/lib/a.py"
mkdir -p "$S/opt/other"; echo keep > "$S/opt/other/keep.txt"
B=$(snap "$S")

HELM_PREFIX="$S/opt/helm" "$UN" >"$T/r1.out" 2>&1; rc=$?
check "default args, no /opt/helm: refused (exit $rc)"          test "$rc" -ne 0
check "default args: says REFUSED"                              grep -q 'REFUSED' "$T/r1.out"
check "default args: no systemctl call"                         no_systemctl
check "default args: live units/sudoers/helpers untouched"      same_tree "$S" "$B"
HELM_PREFIX="$S/opt/helm" "$UN" --purge >"$T/r1b.out" 2>&1; rc=$?
check "default args --purge: refused, zero changes"             sh -c "[ $rc -ne 0 ] && [ ! -s '$T/systemctl.log' ]"
check "default args --purge: tree unchanged"                    same_tree "$S" "$B"
"$UN" --prefix "$S/srv/helm" >"$T/r2.out" 2>&1; rc=$?
check "hand-installed prefix with no manifest: refused"         sh -c "[ $rc -ne 0 ] && grep -q 'no install manifest' '$T/r2.out'"
check "hand-installed prefix: tree unchanged, no systemctl"     sh -c "[ '$(snap "$S" | sha256sum)' = '$(printf '%s\n' "$B" | sha256sum)' ] && [ ! -s '$T/systemctl.log' ]"

# ---- 2 prefix validation ---------------------------------------------------------------------------
ln -s / "$T/rootlink"; ln -s /opt "$T/optlink"
"$UN" --prefix '' >"$T/p1.out" 2>&1; rc=$?
check "--prefix '' refused"                                     sh -c "[ $rc -ne 0 ] && grep -q 'empty' '$T/p1.out'"
"$UN" --prefix / --dry-run >"$T/p2.out" 2>&1; rc=$?
check "--prefix / refused"                                      sh -c "[ $rc -ne 0 ] && grep -q 'REFUSED' '$T/p2.out'"
"$UN" --prefix /opt --dry-run >"$T/p3.out" 2>&1; rc=$?
check "--prefix /opt refused (top-level dir)"                   sh -c "[ $rc -ne 0 ] && grep -q 'top-level' '$T/p3.out'"
"$UN" --prefix /usr/local --dry-run >"$T/p4.out" 2>&1; rc=$?
check "--prefix /usr/local refused (system dir)"                sh -c "[ $rc -ne 0 ] && grep -q 'system directory' '$T/p4.out'"
"$UN" --prefix helm >"$T/p5.out" 2>&1; rc=$?
check "--prefix relative refused"                               sh -c "[ $rc -ne 0 ] && grep -q 'absolute' '$T/p5.out'"
"$UN" --prefix "$T/rootlink" >"$T/p6.out" 2>&1; rc=$?
check "--prefix symlink to / refused after realpath"            sh -c "[ $rc -ne 0 ] && grep -q 'resolves to /)' '$T/p6.out'"
"$UN" --prefix "$T/optlink" >"$T/p7.out" 2>&1; rc=$?
check "--prefix symlink to /opt refused after realpath"         sh -c "[ $rc -ne 0 ] && grep -q 'top-level' '$T/p7.out'"
check "prefix refusals: no systemctl call"                      no_systemctl
"$IN" --prefix '' --dry-run --no-ollama-check >"$T/i1.out" 2>&1; rc1=$?
"$IN" --prefix / --dry-run --no-ollama-check >"$T/i2.out" 2>&1; rc2=$?
"$IN" --prefix /opt --dry-run --no-ollama-check >"$T/i3.out" 2>&1; rc3=$?
check "install.sh refuses '' / and /opt prefixes"               sh -c "[ $rc1 -ne 0 ] && [ $rc2 -ne 0 ] && [ $rc3 -ne 0 ]"

# ---- 3 manifest-driven uninstall in a fake root ----------------------------------------------------
F=$T/fake; mk_root "$F"; fake_env "$F"
P=$F/opt/helm
INSTALL=(env HELM_TEST_ROOTLESS=1 "$IN" --prefix "$P" --user "$(id -un)" --group "$(id -gn)" --log-dir "$F/var/log/helm"
         --env-file "$F/etc/helm/helm-proxy.env" --python "$PY" --no-ollama-check)
"${INSTALL[@]}" >"$T/f-install.out" 2>&1; rc=$?
check "rootless install into fake root exits 0"                 test "$rc" -eq 0
M=$P/.helm-install-manifest
check "install wrote the manifest"                              test -f "$M"
check "manifest records prefix + user + version"                sh -c "grep -qx \"prefix	$P\" '$M' && grep -q '^user	' '$M' && grep -q '^version	' '$M'"
check "manifest lists the proxy, 9 unit files, 2 sudoers, 2 helpers" sh -c "grep -q '	$P/helm-proxy-v2.py\$' '$M' && [ \$(grep -cE '^entry	(unit|dropin)	f' '$M') -eq 9 ] && [ \$(grep -c '^entry	sudoers	' '$M') -eq 2 ] && [ \$(grep -c '^entry	helper	' '$M') -eq 2 ]"
check "fake systemctl got daemon-reload + enable, never start"  sh -c "grep -q 'enable helm-proxy.service' '$T/systemctl.log' && ! grep -Eq '^(start|restart)' '$T/systemctl.log'"
"${INSTALL[@]}" >"$T/f-install2.out" 2>&1
check "re-install: nothing to do, manifest entries kept"        sh -c "grep -q 'nothing to do' '$T/f-install2.out' && grep -q 'entries unchanged' '$T/f-install2.out' && grep -q '	$P/config/helm.conf\$' '$M'"
: > "$T/systemctl.log"
# things install did not create, and one code file changed by the operator
mkdir -p "$F/opt/sibling" "$P/lib/__pycache__"; echo keep > "$F/opt/sibling/keep.txt"
echo note > "$P/OPERATOR_NOTE"; echo '{}' > "$P/data/runtime.json"; echo pyc > "$P/lib/__pycache__/x.pyc"
echo '{"event":"x"}' > "$F/var/log/helm/route.jsonl"
echo "local patch" >> "$P/README.md"
B=$(snap "$F")
"$UN" --prefix "$P" --dry-run >"$T/dry.out" 2>&1; rc=$?
check "dry-run exits 0"                                         test "$rc" -eq 0
check "dry-run changed nothing"                                 same_tree "$F" "$B"
check "dry-run called no systemctl"                             no_systemctl
check "dry-run prints disable for the installed unit"           grep -q "+ $HELM_SYSTEMCTL disable --now helm-proxy.service" "$T/dry.out"
check "dry-run prints rm of the proxy file"                     grep -q "+ rm -f -- $P/helm-proxy-v2.py" "$T/dry.out"
check "dry-run lists foreign files as kept"                     sh -c "grep -q 'kept    $P/OPERATOR_NOTE' '$T/dry.out' && grep -q 'kept    $P/data/runtime.json' '$T/dry.out'"
check "dry-run never plans rm -r or a glob"                     sh -c "! grep -Eq '\\+ rm -(r|rf|fr)|\\*' '$T/dry.out'"
"$UN" --prefix "$P" >"$T/un.out" 2>&1; rc=$?
check "uninstall exits 0"                                       test "$rc" -eq 0
check "proxy + lib code removed"                                test ! -e "$P/helm-proxy-v2.py" -a ! -e "$P/lib/config_paths.py"
check "units, drop-in, sudoers, helpers removed"                sh -c "[ -z \"\$(find '$F/etc/systemd/system' '$F/etc/sudoers.d' '$F/usr/local/sbin' -mindepth 1)\" ]"
check "systemctl: disable --now on manifest units + daemon-reload only" sh -c "grep -qx 'disable --now helm-proxy.service' '$T/systemctl.log' && grep -qx 'daemon-reload' '$T/systemctl.log' && [ \$(wc -l < '$T/systemctl.log') -eq 9 ]"
check "sibling of the prefix kept"                              test -f "$F/opt/sibling/keep.txt"
check "operator file in prefix kept"                            test -f "$P/OPERATOR_NOTE"
check "runtime state + pycache kept"                            test -f "$P/data/runtime.json" -a -f "$P/lib/__pycache__/x.pyc"
check "operator-changed code file kept"                         sh -c "grep -q 'local patch' '$P/README.md' && grep -q 'kept    $P/README.md (changed since install)' '$T/un.out'"
check "config + env + log kept without --purge"                 test -f "$P/config/helm.conf" -a -f "$F/etc/helm/helm-proxy.env" -a -d "$F/var/log/helm"
check "manifest kept for a later --purge"                       test -f "$M"
: > "$T/systemctl.log"
"$UN" --prefix "$P" --purge >"$T/purge.out" 2>&1; rc=$?
check "--purge exits 0"                                         test "$rc" -eq 0
check "--purge removed config files + env file install created" test ! -e "$P/config/helm.conf" -a ! -e "$F/etc/helm/helm-proxy.env"
check "--purge kept files install did not create"               test -f "$P/data/runtime.json" -a -f "$F/var/log/helm/route.jsonl" -a -f "$P/OPERATOR_NOTE"
check "--purge: no systemctl call (units already gone)"         no_systemctl
check "fake root outside the prefix: only install-created paths gone" test -d "$F/opt" -a -d "$F/etc/helm" -a -f "$F/opt/sibling/keep.txt"

# ---- 4 a changed unit file refuses the whole run --------------------------------------------------
G=$T/mod; mk_root "$G"; fake_env "$G"
env HELM_TEST_ROOTLESS=1 "$IN" --prefix "$G/opt/helm" --user "$(id -un)" --group "$(id -gn)" --log-dir "$G/var/log/helm" \
    --env-file "$G/etc/helm/helm-proxy.env" --python "$PY" --no-ollama-check >"$T/g-install.out" 2>&1
echo "# hand edit" >> "$G/etc/systemd/system/helm-proxy.service"
: > "$T/systemctl.log"; B=$(snap "$G")
"$UN" --prefix "$G/opt/helm" >"$T/g.out" 2>&1; rc=$?
check "modified unit: refused (exit $rc)"                       sh -c "[ $rc -eq 66 ] && grep -q 'helm-proxy.service (sha256' '$T/g.out'"
check "modified unit: not stopped (no systemctl call)"          no_systemctl
check "modified unit: nothing removed"                          same_tree "$G" "$B"
"$UN" --prefix "$G/opt/helm" --dry-run >"$T/g2.out" 2>&1; rc=$?
check "modified unit: dry-run refuses too"                      test "$rc" -eq 66

# ---- 5 a tampered manifest refuses the whole run ---------------------------------------------------
K=$T/tamper; mk_root "$K"; fake_env "$K"
env HELM_TEST_ROOTLESS=1 "$IN" --prefix "$K/opt/helm" --user "$(id -un)" --group "$(id -gn)" --log-dir "$K/var/log/helm" \
    --env-file "$K/etc/helm/helm-proxy.env" --python "$PY" --no-ollama-check >"$T/k-install.out" 2>&1
echo victim > "$K/opt/victim.txt"
cp "$K/opt/helm/.helm-install-manifest" "$T/m.orig"
printf 'entry\tcode\tf\t-\t%s\n' "$K/opt/victim.txt" >> "$K/opt/helm/.helm-install-manifest"
: > "$T/systemctl.log"; B=$(snap "$K")
"$UN" --prefix "$K/opt/helm" >"$T/k.out" 2>&1; rc=$?
check "manifest entry outside the prefix: refused"              sh -c "[ $rc -ne 0 ] && grep -q 'outside where install writes' '$T/k.out'"
check "tampered manifest: nothing removed, no systemctl"        sh -c "[ '$(snap "$K" | sha256sum)' = '$(printf '%s\n' "$B" | sha256sum)' ] && [ ! -s '$T/systemctl.log' ]"
cp "$T/m.orig" "$K/opt/helm/.helm-install-manifest"
printf 'entry\tcode\tf\t-\t%s/../victim.txt\n' "$K/opt/helm" >> "$K/opt/helm/.helm-install-manifest"
"$UN" --prefix "$K/opt/helm" >"$T/k2.out" 2>&1; rc=$?
check "manifest entry with .. : refused"                        sh -c "[ $rc -ne 0 ] && grep -q 'not normalized' '$T/k2.out' && [ -f '$K/opt/victim.txt' ]"
cp "$T/m.orig" "$K/opt/helm/.helm-install-manifest"
printf 'entry\tunit\tf\t-\t%s/etc/systemd/system/sshd.service\n' "$K" >> "$K/opt/helm/.helm-install-manifest"
"$UN" --prefix "$K/opt/helm" >"$T/k3.out" 2>&1; rc=$?
check "manifest unit not a HELM unit name: refused"             sh -c "[ $rc -ne 0 ] && [ ! -s '$T/systemctl.log' ]"

# ---- 6 review 20261101: forged manifest with the LIVE hash, test switches on a "real" box, install clobber ----
L=$T/live; mk_root "$L"; fake_env "$L"; mkdir -p "$L/srv/helm"; cp -r "$REPO/deploy" "$L/srv/helm/"
printf '[Service]\nExecStart=/usr/bin/python3 /srv/helm/helm-proxy-v2.py  # hand-maintained\n' > "$L/etc/systemd/system/helm-proxy.service"
echo "live proxy" > "$L/srv/helm/helm-proxy-v2.py"
LH=$(sha256sum < "$L/etc/systemd/system/helm-proxy.service" | cut -d' ' -f1); PH=$(sha256sum < "$L/srv/helm/helm-proxy-v2.py" | cut -d' ' -f1)
{ printf 'format\t1\nprefix\t%s\nuser\t%s\ngroup\t%s\nversion\tx\npython\t%s\nin_place\t1\n' "$L/srv/helm" "$(id -un)" "$(id -gn)" "$PY"
  printf 'config_dir\t%s/config\nlog_dir\t%s/var/log/helm\nenv_file\t%s/etc/helm/helm-proxy.env\nunit_dir\t%s\nsudoers_dir\t%s\nsbin_dir\t%s\n' "$L/srv/helm" "$L" "$L" "$HELM_UNIT_DIR" "$HELM_SUDOERS_DIR" "$HELM_SBIN_DIR"
  printf 'entry\tunit\tf\t%s\t%s/helm-proxy.service\nentry\tcode\tf\t%s\t%s/helm-proxy-v2.py\n' "$LH" "$HELM_UNIT_DIR" "$PH" "$L/srv/helm"; } > "$L/srv/helm/.helm-install-manifest"
: > "$T/systemctl.log"; B=$(snap "$L")
"$UN" --prefix "$L/srv/helm" >"$T/l1.out" 2>&1; rc=$?
check "forged manifest with the LIVE unit hash: refused (render mismatch)" sh -c "[ $rc -eq 66 ] && grep -q 'not what .*renders to' '$T/l1.out'"
check "forged manifest: live unit not stopped, nothing removed"  sh -c "[ ! -s '$T/systemctl.log' ] && [ '$(snap "$L" | sha256sum)' = '$(printf '%s\n' "$B" | sha256sum)' ]"
sed -i "s#^unit_dir\t.*#unit_dir\t/etc/systemd/system#" "$L/srv/helm/.helm-install-manifest"
"$UN" --prefix "$L/srv/helm" >"$T/l2.out" 2>&1; rc=$?
check "HELM_SYSTEMCTL set but manifest unit_dir is live: refused"  sh -c "[ $rc -ne 0 ] && grep -q 'HELM_SYSTEMCTL is set' '$T/l2.out' && [ ! -s '$T/systemctl.log' ]"
sed -i "s#^unit_dir\t.*#unit_dir\t$HELM_UNIT_DIR#; s#^config_dir\t.*#config_dir\t/etc/ssl#" "$L/srv/helm/.helm-install-manifest"
"$UN" --prefix "$L/srv/helm" --purge --dry-run >"$T/l3.out" 2>&1; rc=$?
check "manifest config_dir outside prefix without 'helm' in it: refused" sh -c "[ $rc -ne 0 ] && grep -q 'neither under' '$T/l3.out'"
# install must not clobber the hand-maintained unit (Spark-like box S from section 1)
fake_env "$S"; B=$(snap "$S"); : > "$T/systemctl.log"
env HELM_TEST_ROOTLESS=1 "$IN" --prefix "$S/opt/helm" --user "$(id -un)" --group "$(id -gn)" --log-dir "$S/var/log/helm" \
    --env-file "$S/etc/helm/helm-proxy.env" --python "$PY" --no-ollama-check >"$T/s-install.out" 2>&1; rc=$?
check "install onto a box with hand-maintained units: refused (exit $rc), names them" sh -c "[ $rc -eq 67 ] && grep -q 'helm-proxy.service' '$T/s-install.out' && grep -q 'helm-compact-memory' '$T/s-install.out'"
check "install refusal: nothing written, no systemctl"            sh -c "same_tree '$S' \"\$B\" 2>/dev/null; [ '$(snap "$S" | sha256sum)' = '$(printf '%s\n' "$B" | sha256sum)' ] && [ ! -s '$T/systemctl.log' ] && [ ! -d '$S/opt/helm' ]"
env HELM_TEST_ROOTLESS=1 HELM_UNIT_DIR=/run/systemd/system "$IN" --prefix "$S/opt/helm" --dry-run --no-ollama-check >"$T/s-rootless.out" 2>&1; rc=$?
check "HELM_TEST_ROOTLESS with a unit dir outside a temp tree: refused" sh -c "[ $rc -ne 0 ] && grep -q 'under a temp dir' '$T/s-rootless.out'"
HELM_SYSTEMCTL=/bin/true HELM_UNIT_DIR=/etc/systemd/system "$IN" --prefix "$S/opt/helm" --dry-run --no-ollama-check >"$T/s-sysctl.out" 2>&1; rc=$?
check "install: HELM_SYSTEMCTL with the live unit dir: refused"   sh -c "[ $rc -ne 0 ] && grep -q 'HELM_SYSTEMCTL is set' '$T/s-sysctl.out'"
fake_env "$F"
"$IN" --prefix "$F/opt/helm2" --config-dir /etc/mystuff --dry-run --no-systemd --no-sudoers --no-ollama-check >"$T/s-cfg.out" 2>&1; rc=$?
check "install: --config-dir outside prefix without 'helm': refused" sh -c "[ $rc -ne 0 ] && grep -q 'neither under' '$T/s-cfg.out'"

# ---- 7 HELM-335: purge backs up edited config, --skip-changed, root-only sudoers read as "kept" ----------------
inst_into() {  # DIR: rootless install into a fresh fake root DIR
  mk_root "$1"; fake_env "$1"
  env HELM_TEST_ROOTLESS=1 "$IN" --prefix "$1/opt/helm" --user "$(id -un)" --group "$(id -gn)" --log-dir "$1/var/log/helm" \
      --env-file "$1/etc/helm/helm-proxy.env" --python "$PY" --no-ollama-check >"$1/install.out" 2>&1
}
W=$T/purgebk; inst_into "$W"
echo "operator edit" >> "$W/opt/helm/config/helm.conf"; EDITED=$(sha256sum < "$W/opt/helm/config/helm.conf" | cut -d' ' -f1)
"$UN" --prefix "$W/opt/helm" --purge >"$T/w.out" 2>&1; rc=$?
BK=$(ls "$W/opt/helm/config/"helm.conf.helm-purged-* 2>/dev/null | head -1)
check "--purge: edited helm.conf backed up byte-identical, original removed (exit $rc)" sh -c "[ $rc -eq 0 ] && [ -n '$BK' ] && [ \"\$(sha256sum < '$BK' | cut -d' ' -f1)\" = '$EDITED' ] && [ ! -e '$W/opt/helm/config/helm.conf' ] && grep -q 'backup  ' '$T/w.out'"
V=$T/skipch; inst_into "$V"
echo "# hand edit" >> "$V/etc/systemd/system/helm-proxy.service"
: > "$T/systemctl.log"
"$UN" --prefix "$V/opt/helm" --skip-changed >"$T/v.out" 2>&1; rc=$?
check "--skip-changed: edited unit kept and not stopped, rest removed, exit 0 (exit $rc)" sh -c "[ $rc -eq 0 ] && [ -f '$V/etc/systemd/system/helm-proxy.service' ] && grep -q 'hand edit' '$V/etc/systemd/system/helm-proxy.service' && ! grep -q 'helm-proxy.service' '$T/systemctl.log' && [ ! -e '$V/etc/sudoers.d/helm-compact' ] && [ ! -e '$V/usr/local/sbin/helm-compact-memory' ] && [ ! -e '$V/opt/helm/helm-proxy-v2.py' ] && grep -q 'kept (changed since install; --skip-changed)' '$T/v.out'"
Q=$T/rootonly; inst_into "$Q"
MQ=$(sha256sum < "$Q/opt/helm/.helm-install-manifest" | cut -d' ' -f1)
chmod 000 "$Q/etc/sudoers.d/helm-compact" "$Q/etc/sudoers.d/helm-flush"
env HELM_TEST_ROOTLESS=1 "$IN" --prefix "$Q/opt/helm" --user "$(id -un)" --group "$(id -gn)" --log-dir "$Q/var/log/helm" \
    --env-file "$Q/etc/helm/helm-proxy.env" --python "$PY" --no-ollama-check >"$T/q2.out" 2>&1; rc=$?
chmod 600 "$Q/etc/sudoers.d/helm-compact" "$Q/etc/sudoers.d/helm-flush"
check "re-install with unreadable sudoers: reported kept via the manifest, not re-recorded (exit $rc)" sh -c "[ $rc -eq 0 ] && grep -q 'kept    $Q/etc/sudoers.d/helm-compact' '$T/q2.out' && grep -q 'nothing to do' '$T/q2.out'"

echo "--- dry-run transcript (fake root)"; cat "$T/dry.out"
echo "uninstall-safety: $PASS/$TOTAL checks passed"
[ "$PASS" = "$TOTAL" ] || exit 1
