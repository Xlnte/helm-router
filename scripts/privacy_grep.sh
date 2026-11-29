#!/usr/bin/env bash
# Publication gate (HELM go-public): every private pattern must match 0 tracked files.
# The pattern list is PRIVATE and untracked: scripts/privacy_patterns.local (or $PRIVACY_PATTERNS).
# Prints "pattern count"; exit 1 on any hit, exit 2 if the pattern file is missing (the gate never passes silently).
cd "$(dirname "$0")/.." || exit 2
pf="${PRIVACY_PATTERNS:-scripts/privacy_patterns.local}"
if [ ! -r "$pf" ]; then
  echo "privacy_grep: pattern file '$pf' not found. It is private and untracked; copy it from the private repo or set PRIVACY_PATTERNS=<path>." >&2
  exit 2
fi
bad=0; seen=0
while IFS= read -r p || [ -n "$p" ]; do
  case "$p" in ''|'#'*) continue;; esac
  seen=$((seen+1))
  if [ "${p#LEGACY:}" != "$p" ]; then
    q="${p#LEGACY:}"
    n=$(git grep -nE -- "$q" | wc -l)
    printf '%-40s %s\n' "legacy pattern" "$n"
  else
    n=$(git grep -ilE -- "$p" -- . | wc -l)
    printf '%-40s %s\n' "pattern #$seen" "$n"
  fi
  [ "$n" = 0 ] || bad=1
done < "$pf"
[ "$seen" -ge 1 ] || { echo "privacy_grep: pattern file is empty" >&2; exit 2; }
exit "$bad"
