#!/usr/bin/env bash
# HELM fresh-box install (HELM-320, 4.0).
#
#   deploy/install.sh [--prefix DIR] [--user NAME] [--group NAME] [--config-dir DIR] [--log-dir DIR]
#                     [--env-file FILE] [--python PATH] [--sbin-dir DIR] [--in-place]
#                     [--no-systemd] [--no-sudoers] [--no-ollama-check] [--dry-run]
#
#   Defaults (a stranger's box):  --prefix /opt/helm --user helm --group helm --config-dir PREFIX/config
#                                 --log-dir /var/log/helm --env-file /etc/helm/helm-proxy.env
#                                 --python /usr/bin/python3 --sbin-dir /usr/local/sbin
#   Existing installation:        a unit, drop-in, sudoers file or helper that this installer did not write makes it
#                                 refuse (exit 67) before any write; move the file aside or use --no-systemd/--no-sudoers.
#
# What it does, in order (every step prints what it did or "kept"):
#   1 preflight   python >= 3.12 with `yaml`; Ollama reachable on OLLAMA_HOST:OLLAMA_PORT (skip: --no-ollama-check)
#   2 files       copy the checkout into PREFIX (rsync, excludes .git/tests/_work_); --in-place = PREFIX is the checkout
#   3 config      config/*.example -> CONFIG_DIR/<name> ONLY if absent (never overwrites an operator's file)
#   4 log dir     LOG_DIR owned USER, mode 750
#   5 env file    deploy/helm-proxy.env.example -> ENV_FILE (600, USER) ONLY if absent; names only, you fill the values
#   5b identity   system user/group USER created if absent (needs sudo; skipped with --no-systemd); CONFIG_DIR and
#                 PREFIX/data chowned to USER so the proxy can write its runtime state there
#   6 units       deploy/systemd/*.in rendered (@PREFIX@ @USER@ @GROUP@ @CONFIG_DIR@ @LOG_DIR@ @ENV_FILE@ @PYTHON@) into
#                 /etc/systemd/system, daemon-reload, enable helm-proxy  (skip: --no-systemd; needs sudo)
#   6b sudoers    deploy/bin/helm-{compact-memory,flush-caches} -> SBIN_DIR (0755 root) + /etc/sudoers.d/helm-{compact,flush}
#                 (skip: --no-sudoers; needs sudo; validated with visudo -cf before install)
#   7 verify      prints the commands to run; it NEVER starts or restarts a unit (restarts are the operator's call).
#
#   8 manifest    PREFIX/.helm-install-manifest (HELM-331): every file and dir this install created or wrote, with
#                 sha256, plus prefix/user/version. deploy/uninstall.sh removes ONLY what it lists and refuses
#                 without it. Entries from earlier runs are kept, so a re-run never forgets what it created.
#
# Never overwrites (review 20261101, HELM-331): a unit, drop-in, sudoers file or root helper that already exists
# and was not written by an earlier run of this script (no manifest entry with its current sha256) REFUSES the whole
# run before anything is written. Move the hand-maintained file aside yourself, then re-run.
# Idempotent: a second run changes nothing and says so. --dry-run prints every command and runs none.
# Root is needed only for steps 6/6b and for a PREFIX/LOG_DIR the current user cannot write; the rest runs as you.
set -euo pipefail

HERE=$(cd "$(dirname "$0")/.." && pwd -P)       # repo checkout root (physical path)
PREFIX=${HELM_PREFIX:-/opt/helm}
USER_=helm
GROUP_=
CONFIG_DIR=
LOG_DIR=/var/log/helm
ENV_FILE=/etc/helm/helm-proxy.env
PYTHON=/usr/bin/python3
SBIN_DIR=${HELM_SBIN_DIR:-/usr/local/sbin}
IN_PLACE=0
NO_SYSTEMD=0
NO_SUDOERS=0
NO_OLLAMA=0
DRY=0
UNIT_DIR=${HELM_UNIT_DIR:-/etc/systemd/system}
SUDOERS_DIR=${HELM_SUDOERS_DIR:-/etc/sudoers.d}

usage() { sed -n '2,30p' "$0"; }
while [ $# -gt 0 ]; do
  case "$1" in
    --prefix) PREFIX=$2; shift 2 ;;
    --user) USER_=$2; shift 2 ;;
    --group) GROUP_=$2; shift 2 ;;
    --config-dir) CONFIG_DIR=$2; shift 2 ;;
    --log-dir) LOG_DIR=$2; shift 2 ;;
    --env-file) ENV_FILE=$2; shift 2 ;;
    --python) PYTHON=$2; shift 2 ;;
    --sbin-dir) SBIN_DIR=$2; shift 2 ;;
    --in-place) IN_PLACE=1; shift ;;
    --no-systemd) NO_SYSTEMD=1; shift ;;
    --no-sudoers) NO_SUDOERS=1; shift ;;
    --no-ollama-check) NO_OLLAMA=1; shift ;;
    --dry-run) DRY=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "install.sh: unknown argument $1" >&2; usage >&2; exit 64 ;;
  esac
done
[ -n "$GROUP_" ] || GROUP_=$USER_

die()  { printf 'install.sh REFUSED: %s\n' "$*" >&2; exit 1; }
# Prefix validation (HELM-331): the same rules uninstall.sh applies, so install can never record a prefix
# that uninstall would have to refuse (and never rsync into / or /opt).
unsafe_dir() {
  local p=$1 depth
  [ "$p" != / ] || { echo "is /"; return 0; }
  depth=$(printf '%s' "$p" | tr -cd '/' | wc -c)
  [ "$depth" -ge 2 ] || { echo "is a top-level directory"; return 0; }
  case "$p" in
    /usr/local|/usr/lib|/usr/lib64|/usr/bin|/usr/sbin|/usr/share|/usr/src|/usr/include|/var/lib|/var/log|/var/cache|\
/var/tmp|/var/spool|/var/opt|/etc/systemd|/etc/sudoers.d|/etc/default|/opt/local)
      echo "is a system directory"; return 0 ;;
  esac
  case "$p" in /home/*) [ "$depth" -ge 3 ] || { echo "is a home directory"; return 0; } ;; esac
  if [ -n "${HOME:-}" ] && [ "$p" = "$(realpath -m "$HOME")" ]; then echo "is \$HOME"; return 0; fi
  # HELM-411: operator extension point. HELM_REFUSE_DIRS = colon-separated absolute paths refused as exact
  # matches (default empty = nothing extra). The reference deployment sets its own shared-tree paths here.
  if [ -n "${HELM_REFUSE_DIRS:-}" ]; then
    local d IFS=:
    for d in $HELM_REFUSE_DIRS; do
      [ -n "$d" ] || continue
      d=$(realpath -m -- "$d")
      if [ "$p" = "$d" ]; then echo "is on the HELM_REFUSE_DIRS list"; return 0; fi
    done
  fi
  return 1
}
case "$PREFIX" in "") die "--prefix is empty" ;; /*) ;; *) die "--prefix must be absolute (got '$PREFIX')" ;; esac
case "$PREFIX$CONFIG_DIR$LOG_DIR$ENV_FILE$SBIN_DIR$UNIT_DIR$SUDOERS_DIR" in *$'\n'*|*$'\t'*) die "a path contains a newline or tab" ;; esac
PREFIX=$(realpath -m -- "$PREFIX")
if why=$(unsafe_dir "$PREFIX"); then die "prefix $PREFIX $why"; fi
[ -n "$CONFIG_DIR" ] || CONFIG_DIR=$PREFIX/config
for v in CONFIG_DIR LOG_DIR ENV_FILE SBIN_DIR UNIT_DIR SUDOERS_DIR; do
  case "${!v}" in /*) ;; *) die "$v must be absolute (got '${!v}')" ;; esac
  printf -v "$v" '%s' "$(realpath -m -- "${!v}")"
done
for v in CONFIG_DIR LOG_DIR; do if why=$(unsafe_dir "${!v}"); then die "$v ${!v} $why"; fi; done
# the operator-facing paths must be HELM's (under the prefix, or with "helm" in the path): uninstall.sh applies the
# same rule, so install never records a layout uninstall would refuse
temp_dir() {  # $1 sits under a temp tree: the only place the test switches below are honoured
  case "$1" in /tmp/*|/var/tmp/*|/dev/shm/*) return 0 ;; esac
  [ -n "${TMPDIR:-}" ] && case "$1" in "$(realpath -m -- "$TMPDIR")"/*) return 0 ;; esac
  return 1
}
for v in CONFIG_DIR LOG_DIR ENV_FILE; do
  case "${!v}" in "$PREFIX"/*) continue ;; esac
  temp_dir "${!v}" && continue
  case "$(basename -- "${!v}")" in *helm*|*HELM*) ;; *) die "$v ${!v} is neither under $PREFIX nor a HELM path (no 'helm' in its name)" ;; esac
done
MANIFEST=$PREFIX/.helm-install-manifest
if [ -n "${HELM_SYSTEMCTL:-}" ]; then
  for v in UNIT_DIR SUDOERS_DIR SBIN_DIR; do
    temp_dir "${!v}" || die "HELM_SYSTEMCTL is set (a test-only switch) but $v ${!v} is not under a temp dir: unset it on a real box"
  done
fi

# Test hook (HELM-331): HELM_TEST_ROOTLESS=1 runs the root steps as the current user without sudo and without
# chown root, so tests/install can install units/sudoers/helpers into a fake root. Honoured ONLY when every
# root destination is redirected away from the live defaults and HELM_SYSTEMCTL replaces systemctl.
ROOTLESS=0
if [ "${HELM_TEST_ROOTLESS:-0}" = 1 ]; then
  temp_dir "$UNIT_DIR" && temp_dir "$SUDOERS_DIR" && temp_dir "$SBIN_DIR" && temp_dir "$PREFIX" \
    && [ -n "${HELM_SYSTEMCTL:-}" ] || die "HELM_TEST_ROOTLESS needs HELM_UNIT_DIR, HELM_SUDOERS_DIR, HELM_SBIN_DIR and --prefix under a temp dir, and HELM_SYSTEMCTL set"
  ROOTLESS=1
fi

say()  { printf '%s\n' "$*"; }
# run: print the command; execute unless --dry-run. Every mutating command goes through run.
run()  { printf '  + %s\n' "$*"; [ "$DRY" = 1 ] || "$@"; }
# as_root: prefix sudo -n when not root (steps 6/6b only).
as_root() { if [ "$(id -u)" = 0 ] || [ "$ROOTLESS" = 1 ]; then run "$@"; else run sudo -n "$@"; fi; }
sysctl_() { if [ -n "${HELM_SYSTEMCTL:-}" ]; then run "$HELM_SYSTEMCTL" "$@"; else as_root systemctl "$@"; fi; }
if [ "$ROOTLESS" = 1 ]; then ROOT_OWN=(); else ROOT_OWN=(-o root -g root); fi
CHANGED=0
# rec CLASS PATH [SHA]: record a path this run created or wrote, for the install manifest (step 8).
REC=()
rec() { REC+=("$1"$'\t'"${3:--}"$'\t'"$2"); }   # "-" = hash at write time (tab is IFS whitespace: no empty fields)

render() {  # render FILE.in -> stdout with the @VAR@ substitutions (uninstall.sh re-renders with the manifest's values)
  sed -e "s|@PREFIX@|$PREFIX|g" -e "s|@USER@|$USER_|g" -e "s|@GROUP@|$GROUP_|g" \
      -e "s|@CONFIG_DIR@|$CONFIG_DIR|g" -e "s|@LOG_DIR@|$LOG_DIR|g" -e "s|@ENV_FILE@|$ENV_FILE|g" \
      -e "s|@PYTHON@|$PYTHON|g" -e "s|@SBIN_DIR@|$SBIN_DIR|g" "$1"
}
# PRIOR: what an earlier run recorded (path -> sha256). ours PATH: the file is exactly what an earlier run wrote.
declare -A PRIOR=()
if [ -f "$MANIFEST" ] && [ ! -L "$MANIFEST" ]; then
  while IFS=$'\t' read -r k c t s p; do [ "$k" = entry ] && [ -n "${p:-}" ] && PRIOR[$p]=$s; done < "$MANIFEST"
fi
cur_sha() {
  if [ -r "$1" ]; then sha256sum < "$1" | cut -d' ' -f1
  elif [ "$(id -u)" != 0 ] && [ "$ROOTLESS" = 0 ] && sudo -n test -r "$1" 2>/dev/null; then sudo -n cat -- "$1" | sha256sum | cut -d' ' -f1
  fi
}
# ours PATH: the file is what an earlier run wrote. A root-owned 0440 file the installing user cannot read (and cannot
# read through sudo) is judged by the manifest alone (HELM-335: cmp -s on such a file was always false, so every run
# re-installed and re-recorded the sudoers files).
ours() {
  local s=${PRIOR[$1]:-} cur
  { [ -n "$s" ] && [ "$s" != - ]; } || return 1
  cur=$(cur_sha "$1"); [ -z "$cur" ] && return 0
  [ "$cur" = "$s" ]
}
# same_as_recorded DST SHA: DST already holds exactly SHA (the content this run would write). Reads the file when it can;
# when it cannot, true only if the manifest of an earlier run records DST with that same sha256.
same_as_recorded() {
  [ -e "$1" ] || return 1
  local cur; cur=$(cur_sha "$1")
  if [ -n "$cur" ]; then [ "$cur" = "$2" ]; return; fi
  [ "${PRIOR[$1]:-}" = "$2" ]
}
FOREIGN=()
chk_dest() {  # $1 what this run would write, $2 destination: identical or ours -> fine; anything else -> foreign
  [ -e "$2" ] || [ -L "$2" ] || return 0
  [ -L "$2" ] && { FOREIGN+=("$2 (a symlink)"); return 0; }
  cmp -s "$1" "$2" 2>/dev/null && return 0
  ours "$2" || FOREIGN+=("$2")
}

say "HELM install $(date +%Y-%m-%dT%H:%M:%S)  mode: $([ "$DRY" = 1 ] && echo 'DRY RUN (nothing below is executed)' || echo APPLY)"
say "  prefix=$PREFIX user=$USER_ group=$GROUP_ config=$CONFIG_DIR log=$LOG_DIR env=$ENV_FILE python=$PYTHON"
say "  systemd=$([ "$NO_SYSTEMD" = 1 ] && echo skip || echo "$UNIT_DIR") sudoers=$([ "$NO_SUDOERS" = 1 ] && echo skip || echo "$SUDOERS_DIR") in_place=$IN_PLACE"

# ---- 1 preflight ---------------------------------------------------------------------------------
say "== 1 preflight"
[ -x "$PYTHON" ] || die "python not executable: $PYTHON (--python)"
"$PYTHON" - <<'PY' || die "python >= 3.12 with the yaml module is required (pip install pyyaml / apt install python3-yaml)"
import sys
assert sys.version_info >= (3, 12), sys.version
import yaml  # noqa: F401
PY
say "  python ok: $("$PYTHON" -c 'import sys;print(sys.version.split()[0])') + yaml"
[ -f "$HERE/helm-proxy-v2.py" ] || die "not a HELM checkout: $HERE/helm-proxy-v2.py missing"
[ -f "$HERE/lib/config_paths.py" ] || die "not a HELM checkout: $HERE/lib/config_paths.py missing"
if [ "$NO_OLLAMA" = 1 ]; then
  say "  ollama check skipped (--no-ollama-check)"
else
  # HELM-334: probe the Ollama address the INSTALLED proxy will use (helm.conf), not only the installer's env.
  # Order: env OLLAMA_HOST/OLLAMA_PORT > CONFIG_DIR/helm.conf (kept from an earlier run) > the shipped helm.conf.example.
  CONF_SRC=$HERE/config/helm.conf.example; [ -f "$CONFIG_DIR/helm.conf" ] && CONF_SRC=$CONFIG_DIR/helm.conf
  CH=$(sed -n 's/^OLLAMA_HOST=//p' "$CONF_SRC" 2>/dev/null | tail -1); CP=$(sed -n 's/^OLLAMA_PORT=//p' "$CONF_SRC" 2>/dev/null | tail -1)
  OH=${OLLAMA_HOST:-${CH:-127.0.0.1}}; OP=${OLLAMA_PORT:-${CP:-11434}}
  say "  ollama address $OH:$OP (from $([ -n "${OLLAMA_HOST:-}" ] && echo "env OLLAMA_HOST" || echo "$CONF_SRC"))"
  if "$PYTHON" -c "import socket,sys; s=socket.socket(); s.settimeout(2); s.connect(('$OH',int('$OP')))" 2>/dev/null; then
    say "  ollama reachable at $OH:$OP"
  else
    die "ollama not reachable at $OH:$OP (set OLLAMA_HOST/OLLAMA_PORT, or --no-ollama-check to install anyway)"
  fi
fi

# ---- 1b never overwrite a root-owned file this installer did not write (review 20261101) -----
if [ "$NO_SYSTEMD" = 0 ]; then
  TMPC=$(mktemp -d)
  for t in "$HERE"/deploy/systemd/*.in "$HERE"/deploy/systemd/helm-proxy.service.d/*.in; do
    rel=${t#"$HERE"/deploy/systemd/}; out=${rel%.in}
    mkdir -p "$TMPC/$(dirname "$out")"; render "$t" > "$TMPC/$out"; chk_dest "$TMPC/$out" "$UNIT_DIR/$out"
  done
  rm -rf "$TMPC"
fi
if [ "$NO_SUDOERS" = 0 ]; then
  for h in helm-compact-memory helm-flush-caches; do chk_dest "$HERE/deploy/bin/$h" "$SBIN_DIR/$h"; done
  TMPC=$(mktemp -d)
  for t in "$HERE"/deploy/sudoers/*.in; do out=$(basename "${t%.sudoers.in}"); render "$t" > "$TMPC/$out"; chk_dest "$TMPC/$out" "$SUDOERS_DIR/$out"; done
  rm -rf "$TMPC"
fi
if [ "${#FOREIGN[@]}" -gt 0 ]; then
  printf 'install.sh REFUSED: these files exist and were not written by this installer (hand-maintained?); nothing was written:\n' >&2
  printf '  %s\n' "${FOREIGN[@]}" >&2
  printf 'Move them aside yourself (keep a copy), then re-run. install.sh never overwrites a unit, drop-in, sudoers file or root helper it did not create.\n' >&2
  exit 67
fi
say "  no foreign unit/drop-in/sudoers/helper in the way"

# ---- 2 files -------------------------------------------------------------------------------------
say "== 2 files -> $PREFIX"
if [ "$IN_PLACE" = 1 ]; then
  [ "$(cd "$PREFIX" 2>/dev/null && pwd)" = "$HERE" ] || die "--in-place but PREFIX ($PREFIX) is not this checkout ($HERE)"
  say "  in place: $PREFIX is the checkout, nothing copied"
else
  command -v rsync >/dev/null || die "rsync is required for a copy install (or use --in-place)"
  if [ ! -d "$PREFIX" ]; then run mkdir -p "$PREFIX"; rec code "$PREFIX"; fi
  # rsync -i lists what changed; empty output = idempotent no-op.
  if [ "$DRY" = 1 ]; then
    say "  + rsync -a -i --exclude .git --exclude tests --exclude _work_ --exclude data --exclude '*.bak-*' --exclude .helm-install-manifest $HERE/ $PREFIX/"
  else
    OUT=$(rsync -a -i --out-format='%i %n' --exclude .git --exclude tests --exclude _work_ --exclude data --exclude '*.bak-*' \
          --exclude .helm-install-manifest "$HERE/" "$PREFIX/")
    # count real transfers/creations only (>f, cd, cL); attribute-only dir touches (.d..t) are not changes
    N=$(printf '%s\n' "$OUT" | grep -c '^[>c]' || true)
    # manifest: every path rsync created or rewrote (itemize string is 11 chars, then a space, then the name)
    while IFS= read -r l; do
      case "$l" in '>'*|c*) n=${l:12}; n=${n%/}; [ -n "$n" ] && [ "$n" != . ] && rec code "$PREFIX/$n" ;; esac
    done <<<"$OUT"
    say "  rsync: $N path(s) changed$([ "$N" = 0 ] && echo ' (already up to date)')"
    [ "$N" = 0 ] || CHANGED=1
  fi
fi

# ---- 3 config ------------------------------------------------------------------------------------
say "== 3 config templates -> $CONFIG_DIR (copy if absent, never overwrite)"
if [ ! -d "$CONFIG_DIR" ]; then run mkdir -p "$CONFIG_DIR"; rec config "$CONFIG_DIR"; fi
for ex in "$HERE"/config/*.example; do
  name=$(basename "$ex" .example)
  if [ -e "$CONFIG_DIR/$name" ]; then
    say "  kept    $CONFIG_DIR/$name"
  else
    run cp "$ex" "$CONFIG_DIR/$name"; CHANGED=1; rec config "$CONFIG_DIR/$name"
  fi
done

# ---- 4 log dir -----------------------------------------------------------------------------------
say "== 4 log dir $LOG_DIR"
if [ -d "$LOG_DIR" ]; then
  say "  kept    $LOG_DIR"
else
  if [ "$DRY" = 1 ]; then
    say "  + mkdir -p $LOG_DIR"
  elif mkdir -p "$LOG_DIR" 2>/dev/null; then
    say "  + mkdir -p $LOG_DIR"
  else
    as_root mkdir -p "$LOG_DIR"
  fi
  CHANGED=1; rec log "$LOG_DIR"
fi
if [ "$(id -un)" != "$USER_" ] && [ "$NO_SYSTEMD" = 0 ]; then
  as_root chown "$USER_:$GROUP_" "$LOG_DIR"
  as_root chmod 750 "$LOG_DIR"
fi

# ---- 5 env file ----------------------------------------------------------------------------------
say "== 5 secrets env file $ENV_FILE"
if [ -e "$ENV_FILE" ]; then
  say "  kept    $ENV_FILE"
else
  d=$(dirname "$ENV_FILE")
  if [ "$DRY" = 1 ]; then
    run install -m 600 "$HERE/deploy/helm-proxy.env.example" "$ENV_FILE"
  elif [ -w "$d" ] || mkdir -p "$d" 2>/dev/null; then
    run install -m 600 "$HERE/deploy/helm-proxy.env.example" "$ENV_FILE"
  else
    as_root mkdir -p "$d"
    as_root install -m 600 -o "$USER_" -g "$GROUP_" "$HERE/deploy/helm-proxy.env.example" "$ENV_FILE"
  fi
  CHANGED=1; rec env "$ENV_FILE" "$(sha256sum < "$HERE/deploy/helm-proxy.env.example" | cut -d' ' -f1)"
  say "  FILL IN: HELM_PRESI_BOT_TOKEN, HELM_PRESI_CHAT_ID, HELM_PRESIDENT_TG_CHAT_ID, HELM_LOUNGE_PG_URL in $ENV_FILE (all may stay empty to run local-only)"
fi

# ---- 5b service identity + writable state dirs ----------------------------------------------------
if [ "$NO_SYSTEMD" = 1 ]; then
  say "== 5b identity: skipped (--no-systemd): the proxy runs as you, $(id -un)"
  if [ ! -d "$PREFIX/data" ]; then run mkdir -p "$PREFIX/data"; rec data "$PREFIX/data"; fi
else
  say "== 5b service identity $USER_:$GROUP_"
  if getent group "$GROUP_" >/dev/null; then say "  kept    group $GROUP_"; else as_root groupadd --system "$GROUP_"; CHANGED=1; fi
  if getent passwd "$USER_" >/dev/null; then say "  kept    user $USER_"
  else as_root useradd --system --no-create-home --shell /usr/sbin/nologin -g "$GROUP_" -d "$PREFIX" "$USER_"; CHANGED=1; fi
  if [ ! -d "$PREFIX/data" ]; then as_root mkdir -p "$PREFIX/data"; rec data "$PREFIX/data"; fi
  if [ "$IN_PLACE" = 1 ]; then
    say "  kept    ownership of $CONFIG_DIR and $PREFIX/data (--in-place; chown them yourself if the service user differs)"
  elif [ "$(id -un)" != "$USER_" ]; then
    as_root chown -R "$USER_:$GROUP_" "$CONFIG_DIR" "$PREFIX/data"
  fi
fi

# ---- 6 systemd units -----------------------------------------------------------------------------
if [ "$NO_SYSTEMD" = 1 ]; then
  say "== 6 systemd: skipped (--no-systemd). Rendered units would be:"
  for t in "$HERE"/deploy/systemd/*.in "$HERE"/deploy/systemd/helm-proxy.service.d/*.in; do
    rel=${t#"$HERE"/deploy/systemd/}; say "    $UNIT_DIR/${rel%.in}"
  done
else
  say "== 6 systemd units -> $UNIT_DIR"
  TMPU=$(mktemp -d)
  for t in "$HERE"/deploy/systemd/*.in "$HERE"/deploy/systemd/helm-proxy.service.d/*.in; do
    rel=${t#"$HERE"/deploy/systemd/}; out=${rel%.in}
    mkdir -p "$TMPU/$(dirname "$out")"; render "$t" > "$TMPU/$out"
    if same_as_recorded "$UNIT_DIR/$out" "$(sha256sum < "$TMPU/$out" | cut -d' ' -f1)"; then
      say "  kept    $UNIT_DIR/$out"
    else
      if [ ! -d "$UNIT_DIR/$(dirname "$out")" ]; then
        as_root mkdir -p "$UNIT_DIR/$(dirname "$out")"
        [ "$(dirname "$out")" = . ] || rec dropin "$UNIT_DIR/$(dirname "$out")"
      fi
      as_root install -m 644 "$TMPU/$out" "$UNIT_DIR/$out"; CHANGED=1
      case "$out" in */*) cls=dropin ;; *) cls=unit ;; esac
      rec "$cls" "$UNIT_DIR/$out" "$(sha256sum < "$TMPU/$out" | cut -d' ' -f1)"
    fi
  done
  rm -rf "$TMPU"
  sysctl_ daemon-reload
  sysctl_ enable helm-proxy.service
  say "  (helm-digest/helm-warm/helm-thermal-collector units are installed but NOT enabled; enable per box)"
fi

# ---- 6b sudoers + root helpers -------------------------------------------------------------------
if [ "$NO_SUDOERS" = 1 ]; then
  say "== 6b sudoers: skipped (--no-sudoers). The contig gate's compaction falls back to admit-without-compact."
else
  say "== 6b root helpers -> $SBIN_DIR, sudoers -> $SUDOERS_DIR"
  for h in helm-compact-memory helm-flush-caches; do
    if same_as_recorded "$SBIN_DIR/$h" "$(sha256sum < "$HERE/deploy/bin/$h" | cut -d' ' -f1)"; then
      say "  kept    $SBIN_DIR/$h"
    else
      as_root install -m 755 "${ROOT_OWN[@]}" "$HERE/deploy/bin/$h" "$SBIN_DIR/$h"; CHANGED=1
      rec helper "$SBIN_DIR/$h" "$(sha256sum < "$HERE/deploy/bin/$h" | cut -d' ' -f1)"
    fi
  done
  TMPS=$(mktemp -d)
  for t in "$HERE"/deploy/sudoers/*.in; do
    out=$(basename "${t%.sudoers.in}"); render "$t" > "$TMPS/$out"
    if [ "$DRY" = 0 ]; then visudo -cf "$TMPS/$out" >/dev/null || die "sudoers render failed validation: $out"; fi
    if same_as_recorded "$SUDOERS_DIR/$out" "$(sha256sum < "$TMPS/$out" | cut -d' ' -f1)"; then
      say "  kept    $SUDOERS_DIR/$out"
    else
      as_root install -m 440 "${ROOT_OWN[@]}" "$TMPS/$out" "$SUDOERS_DIR/$out"; CHANGED=1
      rec sudoers "$SUDOERS_DIR/$out" "$(sha256sum < "$TMPS/$out" | cut -d' ' -f1)"
    fi
  done
  rm -rf "$TMPS"
fi

# ---- 8 install manifest (HELM-331) ---------------------------------------------------------------
# Format (tab-separated): header "key<TAB>value" lines, then "entry<TAB>class<TAB>type<TAB>sha256<TAB>path".
# class: code config data log env unit dropin sudoers helper; type: f file, l symlink (sha of target), d dir.
# Merge rule: this run's entries win; earlier entries whose path still exists are carried over unchanged
# (so a config file created on run 1 and kept on run 2 stays recorded with its install-time hash).
say "== 8 install manifest $MANIFEST"
if [ "$DRY" = 1 ]; then
  say "  + (write $MANIFEST: ${#REC[@]} path(s) this run would create or write, merged with any earlier manifest)"
else
  VER=$(cat "$HERE/VERSION" 2>/dev/null || echo unknown)
  TMPM=$(mktemp "$PREFIX/.helm-install-manifest.XXXXXX")
  declare -A SEEN=()
  {
    printf '# HELM install manifest: written by deploy/install.sh, read by deploy/uninstall.sh (HELM-331). Do not edit.\n'
    printf 'format\t1\nprefix\t%s\nuser\t%s\ngroup\t%s\nversion\t%s\nwritten_at\t%s\n' \
      "$PREFIX" "$USER_" "$GROUP_" "$VER" "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    printf 'config_dir\t%s\nlog_dir\t%s\nenv_file\t%s\nunit_dir\t%s\nsudoers_dir\t%s\nsbin_dir\t%s\nin_place\t%s\npython\t%s\n' \
      "$CONFIG_DIR" "$LOG_DIR" "$ENV_FILE" "$UNIT_DIR" "$SUDOERS_DIR" "$SBIN_DIR" "$IN_PLACE" "$PYTHON"
    for r in "${REC[@]}"; do
      IFS=$'\t' read -r c s p <<<"$r"
      [ -n "$p" ] || die "internal: empty manifest path for class $c"
      [ -n "${SEEN[$p]:-}" ] && continue; SEEN[$p]=1
      if [ -L "$p" ]; then t=l; s=$(printf '%s' "$(readlink -- "$p")" | sha256sum | cut -d' ' -f1)
      elif [ -d "$p" ]; then t=d; s=-
      else t=f; [ "$s" != - ] || s=$(sha256sum < "$p" | cut -d' ' -f1); fi
      printf 'entry\t%s\t%s\t%s\t%s\n' "$c" "$t" "$s" "$p"
    done
    if [ -f "$MANIFEST" ] && [ ! -L "$MANIFEST" ]; then
      while IFS=$'\t' read -r k c t s p; do
        [ "$k" = entry ] && [ -n "${p:-}" ] || continue
        [ -n "${SEEN[$p]:-}" ] && continue
        { [ -e "$p" ] || [ -L "$p" ]; } || continue
        SEEN[$p]=1; printf 'entry\t%s\t%s\t%s\t%s\n' "$c" "$t" "$s" "$p"
      done < "$MANIFEST"
    fi
  } > "$TMPM"
  chmod 644 "$TMPM"
  if [ -f "$MANIFEST" ] && cmp -s <(grep '^entry' "$TMPM") <(grep '^entry' "$MANIFEST"); then
    rm -f "$TMPM"; say "  kept    $MANIFEST (entries unchanged)"
  else
    mv -f "$TMPM" "$MANIFEST"; say "  wrote   $MANIFEST ($(grep -c '^entry' "$MANIFEST") entries)"
  fi
fi

# ---- 7 verify (printed, never run) ---------------------------------------------------------------
PORT=$( { sed -n 's/^PROXY_PORT=\([0-9]*\).*/\1/p' "$CONFIG_DIR/helm.conf" 2>/dev/null || true; } | tail -1); PORT=${PORT:-18790}
if [ "$DRY" = 1 ]; then say "== 7 dry run complete: nothing was executed"
else say "== 7 done: $([ "$CHANGED" = 1 ] && echo 'changes applied' || echo 'nothing to do (already installed)')"; fi
if [ "$NO_SYSTEMD" = 1 ]; then
  say "  Start it yourself, in the foreground (no unit was installed):"
  say "    cd $PREFIX && set -a && . $ENV_FILE && set +a && \\"
  say "      HELM_CONFIG_DIR=$CONFIG_DIR HELM_CONF=$CONFIG_DIR/helm.conf HELM_LOG=$LOG_DIR/route.jsonl \\"
  say "      HELM_ISOLATION_STATE=$CONFIG_DIR/helm-isolation.json HELM_CLOUD_APPROVAL_DIR=$PREFIX/data/cloud-approvals \\"
  say "      PYTHONPATH=$PREFIX $PYTHON helm-proxy-v2.py"
  say "    curl -s 127.0.0.1:$PORT/healthz; echo"
else
  say "  Start it yourself (install.sh never starts or restarts a unit):"
  say "    sudo systemctl start helm-proxy && sleep 2"
  say "    curl -s 127.0.0.1:$PORT/healthz; echo"
  say "    curl -s 127.0.0.1:$PORT/v1/pressure | python3 -m json.tool | head"
  say "    journalctl -u helm-proxy -n 20 --no-pager; tail -n 20 $LOG_DIR/proxy.log"
fi
say "  Acceptance test without systemd: tests/install/test_fresh_box.sh"
