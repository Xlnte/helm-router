#!/usr/bin/env bash
# HELM uninstall (HELM-320; rewritten for HELM-331). Removes ONLY what deploy/install.sh recorded in the
# install manifest PREFIX/.helm-install-manifest. No manifest at PREFIX = REFUSED, nothing touched.
#
#   deploy/uninstall.sh [--prefix DIR] [--purge] [--dry-run]
#
#   --prefix DIR  the install prefix (default: $HELM_PREFIX or /opt/helm). Must be absolute, not /, not a
#                 top-level or system directory, not a home directory, and must hold the manifest.
#   --purge       also remove what install created for the operator: config files, PREFIX/data, the log
#                 dir and the env file. Files install did NOT create (runtime state, logs) are never removed.
#                 A config/env/log file edited since install is first copied to <file>.helm-purged-<timestamp> in the same
#                 directory (HELM-335); if that copy cannot be written the file is kept and the run exits 3.
#   --skip-changed  a unit, drop-in, sudoers file or helper that differs from what install wrote is kept (listed) and
#                 the rest is removed, instead of refusing the whole run with exit 66 (HELM-335).
#   --dry-run     print exactly what would be stopped and removed; change nothing.
#   --config-dir --log-dir --env-file --sbin-dir --in-place: accepted for compatibility and IGNORED; every
#                 path now comes from the manifest.
#
# Safety rules (HELM-331, after HELM-330 deleted live files with the old default args):
#   1 refuse unless the manifest exists at the realpath of PREFIX and records that same prefix
#   2 delete only paths listed in the manifest: no globbing, no rm -r, directories by rmdir only (and only
#     directories install itself created, only when empty)
#   3 every listed path must sit where install puts it (prefix/config/log/env, or a known HELM file name in the
#     recorded unit/sudoers/sbin dir); one bad entry refuses the whole run
#   4 a unit, drop-in, sudoers file or root helper whose content no longer matches the recorded sha256 refuses
#     the whole run before anything is stopped (protects hand-maintained units)
#   5 code files changed since install are kept and reported, not removed
#   6 a unit, drop-in, sudoers file or root helper is removed only when its recorded sha256 is what THIS checkout's
#     template renders to with the manifest's own parameters: a manifest copied or forged with the hash of a live,
#     hand-maintained file is refused (review 20261101)
#   7 config_dir/log_dir/env_file in the manifest must sit under the prefix or carry "helm" in their name (or sit under
#     a temp dir, for tests)
#   Env for tests only: HELM_SYSTEMCTL replaces the systemctl command. Honoured ONLY when the manifest's unit, sudoers
#   and sbin dirs all sit under a temp dir (/tmp, /var/tmp, /dev/shm, $TMPDIR); on a live box it is refused.
set -euo pipefail

PREFIX=${HELM_PREFIX:-/opt/helm}
PURGE=0
DRY=0
SKIP_CHANGED=0
RC=0
MANIFEST_NAME=.helm-install-manifest

while [ $# -gt 0 ]; do
  case "$1" in
    --prefix) [ $# -ge 2 ] || { echo "uninstall.sh: --prefix needs a value" >&2; exit 64; }; PREFIX=$2; shift 2 ;;
    --config-dir|--log-dir|--env-file|--sbin-dir)
      [ $# -ge 2 ] || { echo "uninstall.sh: $1 needs a value" >&2; exit 64; }
      echo "uninstall.sh: note: $1 is ignored; paths come from the install manifest" >&2; shift 2 ;;
    --in-place) echo "uninstall.sh: note: --in-place is ignored; the manifest records what install created" >&2; shift ;;
    --purge) PURGE=1; shift ;;
    --skip-changed) SKIP_CHANGED=1; shift ;;
    --dry-run) DRY=1; shift ;;
    -h|--help) sed -n '2,29p' "$0"; exit 0 ;;
    *) echo "uninstall.sh: unknown argument $1" >&2; exit 64 ;;
  esac
done

refuse() { printf 'uninstall.sh REFUSED: %s\nNothing was changed.\n' "$*" >&2; exit 65; }
say() { printf '%s\n' "$*"; }
run() { printf '  + %s\n' "$*"; [ "$DRY" = 1 ] || "$@"; }
as_root() { if [ "$(id -u)" = 0 ]; then run "$@"; else run sudo -n "$@"; fi; }
sysctl_() { if [ -n "${HELM_SYSTEMCTL:-}" ]; then run "$HELM_SYSTEMCTL" "$@"; else as_root systemctl "$@"; fi; }
# remove one file/symlink: as the current user when its directory is writable, else via sudo
rm_one() { if [ -w "$(dirname "$1")" ]; then run rm -f -- "$1"; else as_root rm -f -- "$1"; fi; }
rmdir_one() {  # only when empty; a non-empty dir is kept and reported
  local d=$1
  if [ "$DRY" = 1 ]; then printf '  + rmdir %s   (only if empty at that point)\n' "$d"; return 0; fi
  [ -d "$d" ] || return 0
  if [ -n "$(ls -A "$d" 2>/dev/null)" ]; then say "  kept    $d (not empty: holds files kept by this run or not created by install)"; return 0; fi
  if [ -w "$(dirname "$d")" ]; then run rmdir -- "$d"; else as_root rmdir -- "$d"; fi
}

# ---- 1 validate the prefix -----------------------------------------------------------------------
# A directory that must never be treated as an install prefix (or as a config/log dir to empty).
unsafe_dir() {  # $1 = absolute, already-resolved path; prints the reason when unsafe
  local p=$1 depth
  case "$p" in
    /) echo "is /"; return 0 ;;
  esac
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

case "$PREFIX" in
  "") refuse "--prefix is empty" ;;
  /*) ;;
  *) refuse "--prefix must be an absolute path (got '$PREFIX')" ;;
esac
case "$PREFIX" in *$'\n'*) refuse "--prefix contains a newline" ;; esac
[ -d "$PREFIX" ] || refuse "no HELM install at $PREFIX (directory absent; on a box where HELM was installed by hand there is nothing for this script to remove)"
RP=$(realpath -e -- "$PREFIX")
if why=$(unsafe_dir "$RP"); then refuse "prefix $PREFIX (resolves to $RP) $why"; fi
MF=$RP/$MANIFEST_NAME
[ ! -L "$MF" ] || refuse "$MF is a symlink"
[ -f "$MF" ] || refuse "no install manifest at $MF: this prefix was not installed by deploy/install.sh (HELM-331), so nothing will be removed"

# ---- 2 parse + validate the manifest -------------------------------------------------------------
declare -A H=()
ENTRIES=()          # "class<TAB>type<TAB>sha<TAB>path"
TAB=$'\t'
while IFS= read -r line || [ -n "$line" ]; do
  case "$line" in ''|'#'*) continue ;; esac
  key=${line%%"$TAB"*}
  if [ "$key" = entry ]; then ENTRIES+=("${line#entry"$TAB"}")
  else H[$key]=${line#*"$TAB"}; fi
done < "$MF"
[ "${H[format]:-}" = 1 ] || refuse "manifest $MF: unknown format '${H[format]:-}'"
[ "${H[prefix]:-}" = "$RP" ] || refuse "manifest $MF records prefix '${H[prefix]:-}', not $RP"
for k in config_dir log_dir env_file unit_dir sudoers_dir sbin_dir; do
  v=${H[$k]:-}
  case "$v" in /*) ;; *) refuse "manifest $MF: $k '$v' is not absolute" ;; esac
  [ "$(realpath -m -- "$v")" = "$v" ] || refuse "manifest $MF: $k '$v' is not a normalized path"
done
for k in config_dir log_dir; do
  if why=$(unsafe_dir "${H[$k]}"); then refuse "manifest $MF: $k ${H[$k]} $why"; fi
done

under() { case "$2" in "$1"/*) return 0 ;; esac; return 1; }   # $2 strictly below $1
temp_dir() {  # $1 sits under a temp tree: the only place the test switches are honoured
  case "$1" in /tmp/*|/var/tmp/*|/dev/shm/*) return 0 ;; esac
  [ -n "${TMPDIR:-}" ] && case "$1" in "$(realpath -m -- "$TMPDIR")"/*) return 0 ;; esac
  return 1
}
if [ -n "${HELM_SYSTEMCTL:-}" ]; then
  for k in unit_dir sudoers_dir sbin_dir; do
    temp_dir "${H[$k]}" || refuse "HELM_SYSTEMCTL is set (a test-only switch) but manifest $k ${H[$k]} is not under a temp dir: unset HELM_SYSTEMCTL on a real box"
  done
fi
# the operator-facing dirs must be HELM's: under the prefix, or with "helm" somewhere in the path (a forged header
# pointing config_dir at /etc/ssl would otherwise let --purge remove listed files there)
for k in config_dir log_dir env_file; do
  v=${H[$k]}
  under "$RP" "$v" || temp_dir "$v" || case "$(basename -- "$v")" in *helm*|*HELM*) ;; *) refuse "manifest $MF: $k $v is neither under $RP nor a HELM path (no 'helm' in its name)" ;; esac
done
UNITS="helm-proxy.service helm-digest.timer helm-digest.service helm-warm.timer helm-warm.service helm-thermal-collector.service helm-outbound-snapshot.timer helm-outbound-snapshot.service"
in_list() { local x; for x in $2; do [ "$x" = "$1" ] && return 0; done; return 1; }
DROPDIR=${H[unit_dir]}/helm-proxy.service.d
check_entry() {  # class type path -> return 0 when the path is where install would have put it
  local c=$1 t=$2 p=$3 b d
  b=$(basename -- "$p"); d=$(dirname -- "$p")
  case "$c" in
    code)    { [ "$t" = d ] && [ "$p" = "$RP" ]; } || under "$RP" "$p" ;;
    config)  { [ "$t" = d ] && [ "$p" = "${H[config_dir]}" ]; } || under "${H[config_dir]}" "$p" ;;
    data)    [ "$p" = "$RP/data" ] || under "$RP/data" "$p" ;;
    log)     { [ "$t" = d ] && [ "$p" = "${H[log_dir]}" ]; } || under "${H[log_dir]}" "$p" ;;
    env)     [ "$t" = f ] && [ "$p" = "${H[env_file]}" ] ;;
    unit)    [ "$t" = f ] && [ "$d" = "${H[unit_dir]}" ] && in_list "$b" "$UNITS" ;;
    dropin)  { [ "$t" = d ] && [ "$p" = "$DROPDIR" ]; } || { [ "$t" = f ] && [ "$d" = "$DROPDIR" ] && case "$b" in *.conf) true ;; *) false ;; esac; } ;;
    sudoers) [ "$t" = f ] && [ "$d" = "${H[sudoers_dir]}" ] && in_list "$b" "helm-compact helm-flush" ;;
    helper)  [ "$t" = f ] && [ "$d" = "${H[sbin_dir]}" ] && in_list "$b" "helm-compact-memory helm-flush-caches" ;;
    *) return 1 ;;
  esac
}
declare -A LISTED=()
for e in "${ENTRIES[@]}"; do
  IFS="$TAB" read -r c t s p <<<"$e"
  [ -n "${p:-}" ] || refuse "manifest $MF: malformed entry '$e'"
  case "$t" in f|l|d) ;; *) refuse "manifest $MF: bad type '$t' for $p" ;; esac
  case "$p" in /*) ;; *) refuse "manifest $MF: entry path not absolute: $p" ;; esac
  [ "$(realpath -m -- "$p")" = "$p" ] || refuse "manifest $MF: entry path not normalized (.. or //): $p"
  check_entry "$c" "$t" "$p" || refuse "manifest $MF: entry outside where install writes ($c $p)"
  # the parent must not be a symlink that escapes the recorded location
  [ ! -e "$(dirname -- "$p")" ] || [ "$(realpath -e -- "$(dirname -- "$p")")" = "$(dirname -- "$p")" ] \
    || refuse "manifest $MF: parent of $p is reached through a symlink"
  LISTED[$p]=1
done

hash_now() {  # current sha256 of a file or symlink target string; empty when unreadable
  local p=$1
  if [ -L "$p" ]; then printf '%s' "$(readlink -- "$p")" | sha256sum | cut -d' ' -f1
  elif [ -r "$p" ]; then sha256sum < "$p" | cut -d' ' -f1
  elif [ "$(id -u)" != 0 ] && sudo -n test -r "$p" 2>/dev/null; then sudo -n cat -- "$p" | sha256sum | cut -d' ' -f1
  fi
}
type_now() { if [ -L "$1" ]; then echo l; elif [ -d "$1" ]; then echo d; elif [ -e "$1" ]; then echo f; else echo -; fi; }
# render FILE.in with the manifest's parameters: the same substitutions install.sh made (keep the two in step)
render() {
  sed -e "s|@PREFIX@|$RP|g" -e "s|@USER@|${H[user]:-}|g" -e "s|@GROUP@|${H[group]:-}|g" \
      -e "s|@CONFIG_DIR@|${H[config_dir]}|g" -e "s|@LOG_DIR@|${H[log_dir]}|g" -e "s|@ENV_FILE@|${H[env_file]}|g" \
      -e "s|@PYTHON@|${H[python]:-}|g" -e "s|@SBIN_DIR@|${H[sbin_dir]}|g" "$1"
}
expected_sha() {  # class path -> sha256 this checkout's template renders to; "no-template:PATH" when it cannot be proven
  local c=$1 p=$2 b t; b=$(basename -- "$p")
  case "$c" in
    unit)    t=$RP/deploy/systemd/$b.in ;;
    dropin)  t=$RP/deploy/systemd/helm-proxy.service.d/$b.in ;;
    sudoers) t=$RP/deploy/sudoers/$b.sudoers.in ;;
    helper)  t=$RP/deploy/bin/$b ;;
  esac
  [ -f "$t" ] || { printf 'no-template:%s' "$t"; return 0; }
  if [ "$c" = helper ]; then sha256sum < "$t" | cut -d' ' -f1; else render "$t" | sha256sum | cut -d' ' -f1; fi
}

# ---- 3 hash gate for root-owned files (before anything is stopped) --------------------------------
BAD=()
declare -A SKIP=()
bad() { BAD+=("$2"); SKIP[$1]=1; }   # $1 = path, $2 = message (HELM-412: no dynamic-scope $p)
for e in "${ENTRIES[@]}"; do
  IFS="$TAB" read -r c t s p <<<"$e"
  case "$c" in unit|dropin|sudoers|helper) ;; *) continue ;; esac
  [ "$t" = f ] || continue
  tn=$(type_now "$p")
  [ "$tn" = - ] && continue
  if [ "$tn" != f ]; then bad "$p" "$p (now type $tn, installed as a regular file)"; continue; fi
  hn=$(hash_now "$p")
  [ -n "$hn" ] || { bad "$p" "$p (cannot read it to verify)"; continue; }
  [ "$hn" = "$s" ] || { bad "$p" "$p (sha256 $hn, manifest $s)"; continue; }
  # rule 6: the recorded hash must be what install would have produced from this checkout's templates
  if [ "$c" != helper ] && [ -z "${H[python]:-}" ]; then bad "$p" "$p (manifest has no python line, so its template cannot be re-rendered; re-run deploy/install.sh to re-record)"; continue; fi
  ex=$(expected_sha "$c" "$p")
  case "$ex" in no-template:*) bad "$p" "$p (cannot prove install wrote it: ${ex#no-template:} is missing)"; continue ;; esac
  [ "$ex" = "$s" ] || bad "$p" "$p (recorded sha256 $s is not what $RP/deploy renders to ($ex): not written by this installer, or the checkout changed since; reinstall to re-record)"
done
if [ "${#BAD[@]}" -gt 0 ] && [ "$SKIP_CHANGED" = 0 ]; then
  printf 'uninstall.sh REFUSED: these root-owned files are not what this installer wrote (changed since install, or never written by it); they may be hand-maintained, so no unit is stopped and nothing is removed:\n' >&2
  printf '  %s\n' "${BAD[@]}" >&2
  printf 'Nothing was changed. Reconcile by hand, reinstall with deploy/install.sh to re-record them, or re-run with --skip-changed to keep them and remove the rest.\n' >&2
  exit 66
fi

# ---- 4 act -----------------------------------------------------------------------------------------
say "HELM uninstall $(date +%Y-%m-%dT%H:%M:%S)  mode: $([ "$DRY" = 1 ] && echo 'DRY RUN (nothing below is executed)' || echo APPLY)  purge=$PURGE"
say "  manifest=$MF  prefix=$RP  version=${H[version]:-?}  entries=${#ENTRIES[@]}"

if [ "${#BAD[@]}" -gt 0 ]; then
  say "== kept (changed since install; --skip-changed)"
  for b_ in "${BAD[@]}"; do say "  kept    $b_"; done
fi

scope() {  # is this class removed in this mode?
  case "$1" in code|unit|dropin|sudoers|helper) return 0 ;; config|data|log|env) [ "$PURGE" = 1 ] ;; *) return 1 ;; esac
}

say "== units (stop + disable only units this install wrote, content verified)"
STOPPED=0
for pass in timer service; do
  for e in "${ENTRIES[@]}"; do
    IFS="$TAB" read -r c t s p <<<"$e"
    [ "$c" = unit ] || continue
    b=$(basename -- "$p")
    case "$b" in *."$pass") ;; *) continue ;; esac
    [ -z "${SKIP[$p]:-}" ] || continue   # --skip-changed: a unit that is not ours is not stopped
    if [ -e "$p" ]; then sysctl_ disable --now "$b"; STOPPED=1
    else say "  absent  $p"; fi
  done
done
[ "$STOPPED" = 1 ] || say "  (no installed unit present)"

say "== files (manifest entries only)"
REMOVED_UNITS=0
BACKUPS=()
for e in "${ENTRIES[@]}"; do
  IFS="$TAB" read -r c t s p <<<"$e"
  [ "$t" = d ] && continue
  if ! scope "$c"; then continue; fi
  [ -z "${SKIP[$p]:-}" ] || continue   # --skip-changed: already listed under "kept"
  tn=$(type_now "$p")
  if [ "$tn" = - ]; then say "  absent  $p"; continue; fi
  if [ "$tn" != "$t" ]; then say "  kept    $p (now type $tn, installed as $t)"; continue; fi
  if [ "$c" = code ] && [ "$(hash_now "$p")" != "$s" ]; then
    say "  kept    $p (changed since install)"; continue
  fi
  case "$c" in config|env|log)
    if [ "$(hash_now "$p")" != "$s" ]; then
      bk="$p.helm-purged-$(date +%Y%m%dT%H%M%S)"
      if run cp -p -- "$p" "$bk"; then
        say "  backup  $p -> $bk (edited since install; delete the backup when you no longer need it)"
        BACKUPS+=("$bk")
      else
        say "  kept    $p (edited since install and the backup copy could not be written)"; RC=3; continue
      fi
    fi ;; esac
  rm_one "$p"
  case "$c" in unit|dropin) REMOVED_UNITS=1 ;; esac
done
[ "$REMOVED_UNITS" = 0 ] || sysctl_ daemon-reload

say "== directories install created (deepest first, rmdir only)"
DIRS=()
for e in "${ENTRIES[@]}"; do
  IFS="$TAB" read -r c t s p <<<"$e"
  [ "$t" = d ] || continue
  scope "$c" || continue
  [ "$p" = "$RP" ] && continue                     # the prefix itself goes last, after the manifest
  DIRS+=("$p")
done
if [ "${#DIRS[@]}" -gt 0 ]; then
  while IFS= read -r d; do rmdir_one "$d"; done < <(printf '%s\n' "${DIRS[@]}" | awk '{ print gsub("/","/") "\t" $0 }' | sort -t"$TAB" -k1,1nr | cut -f2-)
fi

say "== not created by install (never removed by this script)"
FOREIGN=0
for root in "$RP" "${H[config_dir]}" "${H[log_dir]}"; do
  [ -d "$root" ] || continue
  while IFS= read -r -d '' f; do
    [ "$f" = "$MF" ] && continue
    [ -n "${LISTED[$f]:-}" ] && continue
    under "$RP" "$f" && [ "$root" != "$RP" ] && continue   # config dir under prefix: walked once
    say "  kept    $f"; FOREIGN=$((FOREIGN+1))
  done < <(find "$root" -mindepth 1 -maxdepth 3 -print0 2>/dev/null | sort -z)
done
[ "$FOREIGN" = 0 ] && say "  (none)"

say "== manifest"
if [ "$DRY" = 1 ]; then
  say "  + (rewrite $MF with the entries still present, or remove it and rmdir $RP when none remain)"
  say "== dry run complete: nothing was executed"
  exit 0
fi
LEFT=()
for e in "${ENTRIES[@]}"; do
  IFS="$TAB" read -r c t s p <<<"$e"
  [ "$p" = "$RP" ] && continue
  [ "$(type_now "$p")" = - ] || LEFT+=("$e")
done
if [ "${#LEFT[@]}" = 0 ]; then
  run rm -f -- "$MF"
  if [ -n "${LISTED[$RP]:-}" ]; then rmdir_one "$RP"; else say "  kept    $RP (existed before install)"; fi
else
  TMPM=$(mktemp "$RP/.helm-install-manifest.XXXXXX")
  { grep -v "^entry$TAB" "$MF"; for e in "${LISTED[$RP]:+code${TAB}d${TAB}-${TAB}$RP}" "${LEFT[@]}"; do [ -n "$e" ] && printf 'entry\t%s\n' "$e"; done; } > "$TMPM"
  run mv -f -- "$TMPM" "$MF"
  say "  kept    $MF (${#LEFT[@]} entries remain: config/data/log/env or kept files; --purge removes what install created)"
fi
if [ "${#BACKUPS[@]}" -gt 0 ]; then say "== backups of edited files (remove when no longer needed)"; printf '  %s\n' "${BACKUPS[@]}"; fi
say "== done"
exit "$RC"
