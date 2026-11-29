#!/usr/bin/env python3
"""helm_priorities_sync.py — regenerate $HELM_CONFIG_DIR/helm-priorities.yaml from the census table.

HELM-90: the priorities file has always claimed "AUTO-GENERATED from the census table by
helm_priorities_sync.py" but this script never existed; the file was hand-maintained.
This is that script.

Sources
-------
1. the census table (READ-ONLY)          — source of truth for per-system priority
   (system_key, default_priority, never_cloud). The census CHECK constraint already
   enforces P3-P7, or P1/P2 only with never_cloud.
2. helm_priorities_overlay.yaml      — the HAND-EDITABLE half, sitting next to this
   script. Carries what census cannot express today:
     _default:          fallback priority (default 6)
     aliases:           caller-vocabulary tokens that are not census systems
                        ("president", "crm", ...) — emitted as the aliases: section
     extra_map:         map entries for callers with NO census row (census gap —
                        each is flagged in the generated file; the right long-term
                        fix is a census row, then the overlay entry is ignored
                        with a WARNING because census wins)
     comments:          {key: [comment lines]} — documented operational decisions
                        (e.g. the 20260725 embeddings-priority-gate reasoning),
                        emitted verbatim above the entry so mechanical regeneration
                        never blows away recorded reasoning
     extra_never_cloud: never_cloud tokens with no census row
     memory_roster:     ST-004 D2 (review F-02): the memory-critical roster HELM
                        uses for thermal-RED / isolation exemption and lane aging,
                        DECOUPLED from never_cloud. 3..8 tokens, each never_cloud.
                        --apply is REFUSED when the key is absent or out of bounds.

Consumer contract (helm-proxy-v2.py, verified 20260821)
-------------------------------------------------------
_load_yaml_or_json -> yaml.safe_load; _resolve_priority merges map+aliases into ONE
table (equal precedence): explicit request priority > exact key > longest substring
match > _default. _resolve_never_cloud substring-matches the never_cloud list.
Reload: GET http://127.0.0.1:18790/reload (or SIGHUP).

Safety
------
- DEFAULT MODE IS DRY-RUN (prints unified diff + resolution-impact table; exit 3 if
  the live file would change, 0 if identical). --apply is required to write.
- Refuses to generate from an empty/suspiciously small census read (never silently
  drop every caller to _default because Postgres hiccuped).
- Validates every priority is int 1..7 and P1/P2 implies never_cloud (mirrors the
  census constraint for overlay entries).
- Refuses to write output that does not round-trip through yaml.safe_load into the
  exact shape the proxy consumes.
- --apply: timestamped backup of the live file, atomic tmp+rename in the same dir,
  ownership preserved. Byte-identical output => no write, no backup, no reload.
- Output is deterministic (no embedded timestamp) so the timer's no-op detection
  works by byte comparison.

Usage
-----
  helm_priorities_sync.py                     # dry-run diff vs live file (exit 3 if changed)
  helm_priorities_sync.py --apply             # backup + write live file
  helm_priorities_sync.py --apply --reload    # ... then GET HELM /reload (skipped on no-op)
  helm_priorities_sync.py --output /tmp/x.yaml   # write generated file elsewhere (dev/test)


"""

import argparse
import re
import difflib
import glob
import json
import os
import shutil
import sys
import tempfile
import urllib.request
from datetime import datetime

import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lib.config_paths import resolve as _resolve_cfg  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from dsn import find_dsn  # noqa: E402
# INFRA-464 (20261019): live file is $HELM_CONFIG_DIR/helm-priorities.yaml
# (default /srv/helm/config); <old-home> is a one-release, warned fallback.
LIVE_PATH = _resolve_cfg("HELM_PRIORITIES", "helm-priorities.yaml")
OVERLAY_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "helm_priorities_overlay.yaml")
if not os.path.exists(OVERLAY_PATH):          # a public checkout ships the template only
    OVERLAY_PATH += ".example"
ENV_PATH = os.environ.get("HELM_TELEMETRY_ENV_FILE", "/etc/helm/telemetry.env")   # file holding the DSN (HELM_TELEMETRY_DSN_VAR)
# HELM-408: the census table (schema.table) is configurable; it is an SQL identifier, so it is validated before interpolation.
CENSUS_TABLE_RE = re.compile(r"^[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*$")


def census_table():
    t = os.environ.get("HELM_CENSUS_TABLE", "census.systems")
    if not CENSUS_TABLE_RE.match(t):
        raise SyncError(f"HELM_CENSUS_TABLE {t!r} is not a schema.table identifier")
    return t

RELOAD_URL = "http://127.0.0.1:18790/reload"
# Live census has ~80 rows (20260821). A read returning far fewer almost certainly
# means a broken query/connection, not a real mass-retirement of systems.
MIN_ROWS_DEFAULT = 40
# ST-004 D2: memory_roster size bounds. MIN mirrors helm-proxy-v2.py _MEMORY_ROSTER_MIN
# (below it HELM takes its degraded path); MAX guards against the F-02 widening
# (a roster of 32 exempts the advisory agents, example-grader-embed and the bench harness from thermal
# RED and isolation). Six today: example-memory, example-memory-search, example-memory-augment, example-memory-index, example-memory-chain, example-memory-bridge.
_MEMORY_ROSTER_MIN = 3
_MEMORY_ROSTER_MAX = 8
MEMORY_ROSTER_KEY = "memory_roster"
# HELM-201 (20261006): census cloud_policy values the proxy accepts (mirror helm-proxy-v2.py _CLOUD_POLICY_RE).
# HELM-207 (decision 20261101): the proxy's default for an identity with NO row is "never" (the lane is
# opt-in). The generator therefore lists EVERY census value, `shared:*`/`own:*` (the opt-ins) AND
# `never` (explicit rows keep "never on ANY identity wins" working when a request carries two ids).
CLOUD_POLICY_DEFAULT = "never"
CLOUD_POLICY_RE = re.compile(r"^(never|shared:minimax|own:[a-z0-9_-]+|own-then-shared:[a-z0-9_-]+)$")


class SyncError(Exception):
    """Fatal generation/validation problem — never write anything."""


# --------------------------------------------------------------------- fetch


def pgurl():
    u = find_dsn(ENV_PATH)      # HELM-413: shared with ingest.py and residency_poll.py
    if u:
        return u
    raise SyncError(f"no POSTGRES_URL in env or {ENV_PATH}")


def fetch_census():
    """READ-ONLY select from the census table. Import psycopg2 lazily so the pure
    generator (and its tests) need no DB stack."""
    import psycopg2
    db = psycopg2.connect(pgurl())
    try:
        cur = db.cursor()
        # HELM-201 (20261006): cloud_policy column (MiniMax lane per-caller policy).
        cur.execute(
            "SELECT system_key, default_priority, never_cloud, cloud_policy "
            f"FROM {census_table()} ORDER BY system_key"
        )
        return [
            {"system_key": k, "default_priority": p, "never_cloud": nc, "cloud_policy": cp}
            for (k, p, nc, cp) in cur.fetchall()
        ]
    finally:
        db.close()


def load_overlay(path):
    try:
        with open(path) as f:
            return yaml.safe_load(f) or {}
    except FileNotFoundError:
        return {}


# ------------------------------------------------------------------ generate


def _check_priority(key, val, never_cloud_set, enforce_nc=True):
    if not isinstance(val, int) or isinstance(val, bool) or not 1 <= val <= 7:
        raise SyncError(f"invalid priority for {key!r}: {val!r} (must be int 1..7)")
    if enforce_nc and val in (1, 2) and key not in never_cloud_set:
        raise SyncError(
            f"{key!r} has P{val} but is not never_cloud — mirrors census "
            "CHECK census_default_priority_ck; P1/P2 requires never_cloud"
        )


def _memory_roster(overlay, nc_set):
    """ST-004 D2: the overlay memory_roster, normalised (strip/lower, dedup, sorted) and
    validated: a list of non-empty strings, _MEMORY_ROSTER_MIN.._MEMORY_ROSTER_MAX long,
    every token never_cloud (review F-05: aging is cloud-safe only because roster callers
    never reach cloud). Returns None when the key is ABSENT (main() refuses --apply);
    raises SyncError when it is present and wrong (both modes)."""
    if MEMORY_ROSTER_KEY not in (overlay or {}):
        return None
    raw = overlay[MEMORY_ROSTER_KEY]
    if not isinstance(raw, list):
        raise SyncError(f"overlay {MEMORY_ROSTER_KEY} must be a list, got {type(raw).__name__}")
    roster = []
    for tok in raw:
        if not isinstance(tok, str) or not tok.strip():
            raise SyncError(f"overlay {MEMORY_ROSTER_KEY} entry {tok!r} is not a non-empty string")
        t = tok.strip().lower()
        if t not in roster:
            roster.append(t)
    roster.sort()
    if not _MEMORY_ROSTER_MIN <= len(roster) <= _MEMORY_ROSTER_MAX:
        raise SyncError(
            f"overlay {MEMORY_ROSTER_KEY} has {len(roster)} tokens; must be "
            f"{_MEMORY_ROSTER_MIN}..{_MEMORY_ROSTER_MAX} (review F-02: the roster must "
            "not widen to never_cloud, and below the floor HELM degrades)"
        )
    nc_norm = {str(k).strip().lower() for k in nc_set}  # the proxy matches never_cloud case-insensitively
    not_nc = [t for t in roster if t not in nc_norm]
    if not_nc:
        raise SyncError(
            f"overlay {MEMORY_ROSTER_KEY} tokens {not_nc} are not never_cloud — every memory "
            "roster caller must be pinned local (census never_cloud or extra_never_cloud)"
        )
    return roster


def generate_yaml(census_rows, overlay, min_rows=1):
    """Pure generator: census rows + overlay dict -> full file text.

    Deterministic; raises SyncError instead of producing a dangerous file.
    """
    if len(census_rows) < max(min_rows, 1):
        raise SyncError(
            f"census returned {len(census_rows)} rows (< {max(min_rows, 1)}) — "
            "refusing to generate; a broken read must never wipe the priorities map"
        )

    overlay = overlay or {}
    default = overlay.get("_default", 6)
    if not isinstance(default, int) or isinstance(default, bool) or not 1 <= default <= 7:
        raise SyncError(f"overlay _default invalid: {default!r}")

    census_map, census_nc = {}, set()
    cloud_policy = {}  # HELM-201/207: token -> policy, every census value (absent token = CLOUD_POLICY_DEFAULT = never)
    for row in census_rows:
        key = str(row["system_key"])
        census_map[key] = row["default_priority"]
        if row.get("never_cloud"):
            census_nc.add(key)
        cp = row.get("cloud_policy")
        if cp is not None and str(cp).strip() != "":
            cp = str(cp).strip()
            if not CLOUD_POLICY_RE.match(cp):
                raise SyncError(f"census cloud_policy for {key!r} is malformed: {cp!r}")
            cloud_policy[key] = cp
    for key, val in (overlay.get("extra_cloud_policy") or {}).items():
        # HELM-201: non-census identities (human users, bench ids); census wins exact keys.
        val = str(val).strip()
        if not CLOUD_POLICY_RE.match(val):
            raise SyncError(f"overlay extra_cloud_policy {key!r} is malformed: {val!r}")
        cloud_policy.setdefault(str(key), val)

    extra_map = dict(overlay.get("extra_map") or {})
    aliases = dict(overlay.get("aliases") or {})
    comments = dict(overlay.get("comments") or {})
    extra_nc = list(overlay.get("extra_never_cloud") or [])

    never_cloud = sorted(census_nc | {str(k) for k in extra_nc})
    nc_set = set(never_cloud)
    memory_roster = _memory_roster(overlay, nc_set)  # ST-004 D2; None = key absent
    # HELM-201: every memory-roster token MUST be cloud_policy 'never' (the proxy's memory
    # floor refuses them regardless; this keeps the census honest). Enforced only once
    # the column exists (a row carried it), so a pre-HELM-201 census still syncs.
    if memory_roster and any("cloud_policy" in r for r in census_rows):
        not_never = [tok for tok in memory_roster if cloud_policy.get(tok) != "never"]
        if not_never:
            raise SyncError(
                f"memory_roster tokens {not_never} are not cloud_policy='never' in {census_table()} "
                "(HELM-201: memory never reaches the MiniMax lane; "
                f"UPDATE {census_table()} SET cloud_policy='never' WHERE system_key=...)"
            )

    for key, val in census_map.items():
        # census rows: P1/P2-implies-never_cloud already DB-enforced, but re-check —
        # this generator is the last gate before the file HELM actually reads.
        _check_priority(key, val, nc_set)
    conflicts = sorted(set(extra_map) & set(census_map))
    for key in conflicts:
        del extra_map[key]  # census is SoT
    for key, val in extra_map.items():
        _check_priority(str(key), val, nc_set)
    # I1 (code review 20260821): the PROXY merges map then aliases — aliases WIN
    # exact-key collisions. An overlay alias colliding with a map key would
    # silently override the census SoT. Refuse outright.
    alias_shadow = sorted({str(k) for k in aliases} & set(census_map) | {str(k) for k in aliases} & set(extra_map))
    if alias_shadow:
        raise SyncError(
            f"overlay aliases shadow map keys {alias_shadow} — aliases win "
            "exact-key collisions in the proxy, which would override census. "
            "Remove the alias or the census/extra_map entry."
        )
    for key, val in aliases.items():
        # Aliases: range check only. P1/P2-implies-never_cloud is deliberately NOT
        # enforced here — map/alias priority is scheduling-order only (cloud needs
        # explicit request priority + the human-gated escape), and the live file has
        # carried "president": 2 / "dispatcher": 2 without never_cloud since 20260621.
        _check_priority(str(key), val, nc_set, enforce_nc=False)

    merged = {**{str(k): v for k, v in extra_map.items()}, **census_map}

    out = []
    a = out.append
    a(f"# AUTO-GENERATED from {census_table()} by helm_priorities_sync.py — DO NOT hand-edit.")
    a("# Regenerated by helm-priorities-sync.timer; hand edits are overwritten on the")
    a(f"# next sync. To change a value: UPDATE {census_table()}.default_priority/never_cloud")
    a("# (SoT). Aliases / per-entry comments / non-census callers live in the overlay:")
    a(f"#   {OVERLAY_PATH}")
    a("# Maps calling-agent / system token -> default scheduler priority (P1-P7).")
    a("# HELM resolution (_resolve_priority): explicit request priority > exact key >")
    a("# longest substring match > _default. map: and aliases: merge into ONE table.")
    a("# Only P1/P2 may route GENERAL cloud (OpenRouter, HELM-148); P1/P2 here requires census never_cloud=true.")
    a("# HELM-201 (20261006): the MiniMax lane is priority-independent and governed by cloud_policy: below")
    a("#   (memory always never; a token absent from cloud_policy = never, HELM-207).")
    a("# History: HELM-90.")
    a(f"_default: {default}")
    a("map:")
    for key in sorted(merged):
        for line in comments.get(key, []):
            a(f"  # {line}")
        if key in conflicts:
            pass  # census entry emitted below; warning attached there
        suffix = ""
        if key in extra_map:
            suffix = "  # overlay: no census row (HELM-90 census gap)"
        if key in conflicts:
            suffix = "  # WARNING: overlay extra_map entry ignored — census row exists (census wins)"
        # json.dumps: valid YAML double-quoted scalar with escaping — a key
        # containing '"' etc. round-trips instead of corrupting the file (I2).
        a(f"  {json.dumps(key)}: {merged[key]}{suffix}")
    a("aliases:")
    if not aliases:
        a("  {}")
    else:
        for key in sorted(aliases):
            for line in comments.get(key, []):
                a(f"  # {line}")
            a(f"  {json.dumps(str(key))}: {aliases[key]}")
    a(f"# Systems pinned local even at P1/P2 (v2, 20260621). SoT={census_table()}.never_cloud;")
    a("# substring-matched by _resolve_never_cloud (explicit request value wins).")
    a("never_cloud:")
    for key in never_cloud:
        # Quoted so YAML-1.1 booleans ("on"/"no"/...) survive as strings (I2).
        a(f"  - {json.dumps(key)}")
    if memory_roster is not None:
        a("# ST-004 D2 (review F-02): the memory-critical roster — thermal-RED exemption,")
        a("# benchmark-isolation exemption, WaitingRoom lane aging (_thermal_memory_roster).")
        a("# DECOUPLED from never_cloud. SoT=overlay memory_roster (census memory_critical")
        a(f"# later). {_MEMORY_ROSTER_MIN}..{_MEMORY_ROSTER_MAX} tokens, each never_cloud; forward-substring matched.")
        a(f"{MEMORY_ROSTER_KEY}:")
        for key in memory_roster:
            a(f"  - {json.dumps(key)}")
    # HELM-201: per-caller MiniMax lane policy. SoT the census table's cloud_policy; only rows
    # that differ from the default are listed (memory_roster tokens are always never).
    a("# HELM-201 (20261006): MiniMax lane policy per caller (helm-proxy-v2 _cloud_policy_for).")
    a(f"# SoT={census_table()}.cloud_policy (+ overlay extra_cloud_policy for non-census ids).")
    a("# Every census value is listed; a token absent from this map = never (HELM-207, decision 20261101).")
    a("# shared:*/own:* rows are the opt-ins. memory_roster tokens are never.")
    a("cloud_policy:")
    if not cloud_policy:
        a("  {}")
    for key in sorted(cloud_policy):
        a(f"  {json.dumps(key)}: {json.dumps(cloud_policy[key])}")
    text = "\n".join(out) + "\n"

    orphans = sorted(set(comments) - set(merged) - {str(k) for k in aliases})
    if orphans:
        # A census rename must not silently drop recorded reasoning.
        print(f"WARNING: overlay comments for unknown keys (not emitted): "
              f"{orphans}", file=sys.stderr)

    _validate_roundtrip(text, default, merged, aliases, never_cloud, memory_roster)
    return text


def _validate_roundtrip(text, default, merged, aliases, never_cloud, memory_roster=None):
    """The generated bytes must parse into exactly what the proxy will consume."""
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise SyncError(f"generated file is not parseable yaml: {e}") from e
    if not isinstance(doc, dict):
        raise SyncError("generated file does not parse to a dict")
    if doc.get("_default") != default:
        raise SyncError("round-trip mismatch: _default")
    if doc.get("map") != merged:
        raise SyncError("round-trip mismatch: map")
    if (doc.get("aliases") or {}) != aliases:
        raise SyncError("round-trip mismatch: aliases")
    if (doc.get("never_cloud") or []) != never_cloud:
        raise SyncError("round-trip mismatch: never_cloud")
    if doc.get(MEMORY_ROSTER_KEY) != memory_roster:
        raise SyncError(f"round-trip mismatch: {MEMORY_ROSTER_KEY}")


# ------------------------------------------------------------- diff / impact


def unified_diff(old_text, new_text, name):
    if old_text == new_text:
        return ""
    return "".join(
        difflib.unified_diff(
            old_text.splitlines(keepends=True),
            new_text.splitlines(keepends=True),
            fromfile=f"{name} (live)",
            tofile=f"{name} (generated)",
        )
    )


def resolve(agent_id, doc):
    """Reimplementation of helm-proxy-v2.py _resolve_priority (non-explicit path)
    for impact preview: exact > longest substring (bidirectional) > _default."""
    doc = doc or {}
    table = {}
    table.update(doc.get("map") or {})
    table.update(doc.get("aliases") or {})
    default = doc.get("_default", 6)
    aid = (agent_id or "").lower()
    if not table or not aid:
        return default
    if aid in table:
        return table[aid]
    best_key, best_val = None, None
    for key, val in table.items():
        kl = str(key).lower()
        if kl and (kl in aid or aid in kl):
            if best_key is None or len(kl) > len(best_key):
                best_key, best_val = kl, val
    return best_val if best_key is not None else default


def resolution_impact(old_doc, new_doc):
    """For every token either table knows, how would HELM resolve it before vs
    after? Returns sorted [(token, old_priority, new_priority)] for changes only.
    Covers exact AND substring effects (the dangerous, non-obvious part of a
    map change)."""
    tokens = set()
    for doc in (old_doc, new_doc):
        doc = doc or {}
        tokens |= set(doc.get("map") or {})
        tokens |= set(doc.get("aliases") or {})
    changes = []
    for tok in sorted(tokens):
        before, after = resolve(tok, old_doc), resolve(tok, new_doc)
        if before != after:
            changes.append((tok, before, after))
    return changes


def memory_roster_impact(old_doc, new_doc):
    """ST-004 D2: (added, removed) roster tokens between the live and generated docs."""
    old = set((old_doc or {}).get(MEMORY_ROSTER_KEY) or [])
    new = set((new_doc or {}).get(MEMORY_ROSTER_KEY) or [])
    return sorted(new - old), sorted(old - new)


def never_cloud_impact(old_doc, new_doc):
    old = set((old_doc or {}).get("never_cloud") or [])
    new = set((new_doc or {}).get("never_cloud") or [])
    return sorted(new - old), sorted(old - new)


# ---------------------------------------------------------------- apply path


def apply_to_live(new_text, live_path):
    """Backup live file, then atomic write preserving ownership/mode.
    Caller has already established new_text != live bytes."""
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = None
    st = None
    if os.path.exists(live_path):
        st = os.stat(live_path)
        backup = f"{live_path}.bak-{ts}-presync"
        shutil.copy2(live_path, backup)
    d = os.path.dirname(live_path) or "."
    fd, tmp = tempfile.mkstemp(prefix=".helm-priorities-sync-", dir=d)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(new_text)
            f.flush()
            os.fsync(f.fileno())
        if st is not None:
            os.chmod(tmp, st.st_mode & 0o7777)
            os.chown(tmp, st.st_uid, st.st_gid)  # keep the live file's owner (<operator>:<service-group> after INFRA-464)
        else:
            os.chmod(tmp, 0o644)
        os.replace(tmp, live_path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    _prune_backups(live_path)
    return backup


def _prune_backups(live_path, keep=10):
    """Keep the newest `keep` sync backups; hourly churn must not litter
    the target dir unboundedly. Never touches non-sync backups."""
    try:
        baks = sorted(glob.glob(f"{live_path}.bak-*-presync"))
        for old in baks[:-keep]:
            os.unlink(old)
    except OSError:
        pass


def trigger_reload(url=RELOAD_URL):
    with urllib.request.urlopen(url, timeout=10) as resp:
        body = resp.read().decode("utf-8", "replace")
    try:
        ok = json.loads(body).get("reloaded") is True
    except (ValueError, AttributeError):
        ok = False
    if not ok:
        raise SyncError(f"HELM /reload unexpected response: {body[:200]}")


def _do_reload():
    """Returns True on success; prints a loud message on failure."""
    try:
        trigger_reload()
    except Exception as e:
        print(f"RELOAD FAILED (on-disk file is current, proxy may be serving "
              f"an older table): {e}", file=sys.stderr)
        return False
    print(f"HELM reloaded via {RELOAD_URL}")
    return True


# ---------------------------------------------------------------------- main


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Regenerate helm-priorities.yaml from the census table (HELM-90). "
                    "Default mode is a read-only dry-run diff."
    )
    ap.add_argument("--apply", action="store_true",
                    help="write the live file (backup + atomic replace)")
    ap.add_argument("--reload", action="store_true",
                    help="after --apply changed the file, GET HELM /reload")
    ap.add_argument("--output", metavar="PATH",
                    help="write generated yaml to PATH instead of touching the "
                         "live file (dev/verification)")
    ap.add_argument("--live", default=LIVE_PATH,
                    help=f"live priorities file to diff/replace (default {LIVE_PATH})")
    ap.add_argument("--overlay", default=OVERLAY_PATH,
                    help=f"overlay yaml (default {OVERLAY_PATH})")
    ap.add_argument("--min-rows", type=int, default=MIN_ROWS_DEFAULT,
                    help=f"refuse if census returns fewer rows (default {MIN_ROWS_DEFAULT})")
    args = ap.parse_args(argv)

    try:
        census = fetch_census()
        overlay = load_overlay(args.overlay)
        new_text = generate_yaml(census, overlay, min_rows=args.min_rows)
    except SyncError as e:
        print(f"SYNC REFUSED: {e}", file=sys.stderr)
        return 1

    # ST-004 D2: a generated file without memory_roster puts HELM on its degraded
    # roster path (logged, counted, memory_roster_degraded on /v1/pressure). Same
    # refusal shape as the small-census guard: never write it.
    roster_absent = MEMORY_ROSTER_KEY not in (overlay or {})
    if roster_absent and args.apply:
        print(f"SYNC REFUSED: overlay {args.overlay} has no {MEMORY_ROSTER_KEY} "
              f"({_MEMORY_ROSTER_MIN}..{_MEMORY_ROSTER_MAX} never_cloud tokens) — "
              "HELM would run on its degraded roster path", file=sys.stderr)
        return 1

    if args.output:
        with open(args.output, "w") as f:
            f.write(new_text)
        print(f"generated -> {args.output} ({len(census)} census rows)")
        # fall through: still show the diff vs live for review

    try:
        with open(args.live) as f:
            old_text = f.read()
    except FileNotFoundError:
        old_text = ""

    diff = unified_diff(old_text, new_text, os.path.basename(args.live))
    if not diff:
        print(f"no changes: {args.live} already matches census+overlay "
              f"({len(census)} rows)")
        if args.apply and args.reload:
            # C1 (code review 20260821): a previous run may have written the
            # file and then failed its reload — byte-equality must NOT skip
            # convergence, or the proxy serves a stale table forever.
            # reload_config is a cheap idempotent file re-read.
            return 0 if _do_reload() else 2
        return 0

    old_doc = yaml.safe_load(old_text) if old_text else {}
    new_doc = yaml.safe_load(new_text)
    print(diff)
    changes = resolution_impact(old_doc, new_doc)
    if changes:
        print("# RESOLUTION IMPACT (token: old -> new effective priority, "
              "non-explicit callers):")
        for tok, before, after in changes:
            print(f"#   {tok}: P{before} -> P{after}")
    added, removed = never_cloud_impact(old_doc, new_doc)
    if added:
        print(f"# NEVER_CLOUD added ({len(added)}): {', '.join(added)}")
        print("# NOTE: never_cloud does double duty in the proxy — pin-local "
              "(_resolve_never_cloud) AND cloud-escape hard-block "
              "(_agent_is_blocked_caller): these callers become ineligible "
              "for human-approved cloud spill (substring-matched).")
    if removed:
        print(f"# NEVER_CLOUD removed ({len(removed)}): {', '.join(removed)}")
    r_added, r_removed = memory_roster_impact(old_doc, new_doc)
    if r_added:
        print(f"# MEMORY_ROSTER added ({len(r_added)}): {', '.join(r_added)}")
    if r_removed:
        print(f"# MEMORY_ROSTER removed ({len(r_removed)}): {', '.join(r_removed)}")
    if roster_absent:
        print(f"# WARNING: overlay has no {MEMORY_ROSTER_KEY} — --apply will be REFUSED "
              "(ST-004 D2); add the roster to the overlay first.")

    if not args.apply:
        print("# dry-run: nothing written. Re-run with --apply to write "
              f"{args.live} (+ --reload to apply to the running proxy).")
        return 3

    backup = apply_to_live(new_text, args.live)
    print(f"applied: {args.live} (backup: {backup})")
    if args.reload:
        # File IS applied at this point; on failure the proxy keeps serving the
        # old table — exit 2, and the next timer run's no-change path retries
        # the reload (C1).
        if not _do_reload():
            return 2
    else:
        print("# NOTE: running proxy still has the old table until "
              f"GET {RELOAD_URL} (or SIGHUP).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
