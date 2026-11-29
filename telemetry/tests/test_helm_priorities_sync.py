"""TDD suite for helm_priorities_sync.py (HELM-90).

The generator is pure: generate_yaml(census_rows, overlay) -> str.
census_rows fixture mirrors the live census-table columns the sync reads
(system_key, default_priority, never_cloud). overlay mirrors the hand-editable
sidecar (aliases / extra_map / comments / extra_never_cloud / _default).

The generated text must parse (yaml.safe_load) into the exact shape
helm-proxy-v2.py's _resolve_priority / _resolve_never_cloud consume:
{_default: int, map: {str: int}, aliases: {str: int}, never_cloud: [str]}.
"""
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import helm_priorities_sync as sync  # noqa: E402


def rows(*triples):
    """(system_key, default_priority, never_cloud) triples -> census row dicts."""
    return [
        {"system_key": k, "default_priority": p, "never_cloud": nc}
        for (k, p, nc) in triples
    ]


BASIC_ROWS = rows(
    ("example-writer", 3, False),
    ("embed", 2, True),
    ("example-crawler", 5, False),
    ("example-memory", 2, True),
    ("example-hr", 6, False),
)

EMPTY_OVERLAY = {}

# ST-004 D2 (brief §5.2): the smallest overlay --apply accepts — a memory_roster of
# >= 3 tokens, every one of them never_cloud (BASIC_ROWS gives embed + example-memory).
MAIN_OVERLAY = {"extra_never_cloud": ["example-memory-search", "example-memory-augment"],
                "memory_roster": ["example-memory", "example-memory-search", "example-memory-augment"]}
ROSTER6 = ["example-memory", "example-memory-search", "example-memory-augment", "example-memory-index", "example-memory-chain", "example-memory-bridge"]
ROSTER7 = ROSTER6 + ["example-memory-v2"]   # HELM-275 (v3.2): the repo overlay roster


def gen(census_rows=None, overlay=None):
    return sync.generate_yaml(
        BASIC_ROWS if census_rows is None else census_rows,
        EMPTY_OVERLAY if overlay is None else overlay,
    )


# ---------------------------------------------------------------- core shape


def test_generates_map_from_census_rows():
    doc = yaml.safe_load(gen())
    assert doc["map"] == {
        "example-writer": 3,
        "embed": 2,
        "example-crawler": 5,
        "example-memory": 2,
        "example-hr": 6,
    }


def test_default_fallback_emitted():
    doc = yaml.safe_load(gen())
    assert doc["_default"] == 6


def test_overlay_can_override_default():
    doc = yaml.safe_load(gen(overlay={"_default": 5}))
    assert doc["_default"] == 5


def test_census_row_with_no_prior_yaml_precedent_is_emitted():
    """A brand-new census row (never present in the hand-maintained file)
    must appear in the generated map — census is the source of truth."""
    doc = yaml.safe_load(gen(BASIC_ROWS + rows(("brand-new-app", 4, False))))
    assert doc["map"]["brand-new-app"] == 4


def test_never_cloud_emitted_from_census():
    doc = yaml.safe_load(gen())
    assert sorted(doc["never_cloud"]) == ["embed", "example-memory"]


def test_generated_yaml_reparses_and_all_priorities_are_ints():
    doc = yaml.safe_load(gen())
    for k, v in doc["map"].items():
        assert isinstance(k, str) and isinstance(v, int), (k, v)


# ------------------------------------------------------------------- overlay


def test_overlay_extra_map_preserved_for_non_census_callers():
    """Callers with no census row (e.g. example-intake, example-research-loop today) must
    NOT be silently dropped — the overlay carries them."""
    doc = yaml.safe_load(gen(overlay={"extra_map": {"example-intake": 3}}))
    assert doc["map"]["example-intake"] == 3


def test_overlay_extra_map_entry_marked_as_census_gap_in_comments():
    text = gen(overlay={"extra_map": {"example-intake": 3}})
    joined = "\n".join(
        ln for ln in text.splitlines() if "example-intake" in ln
    )
    assert "no census row" in joined


def test_aliases_come_from_overlay():
    doc = yaml.safe_load(
        gen(overlay={"aliases": {"president": 2, "example-memory-index": 3}})
    )
    assert doc["aliases"] == {"president": 2, "example-memory-index": 3}


def test_no_overlay_aliases_yields_empty_aliases_section():
    doc = yaml.safe_load(gen())
    assert doc.get("aliases") in ({}, None)


def test_comments_carried_forward_above_entry():
    """A documented decision (e.g. the 20260725 embeddings-priority-gate note
    on 'embed') must be emitted as comment lines immediately above the entry."""
    overlay = {
        "comments": {
            "embed": [
                "20260725 operator embeddings-priority-gate: generic/untagged "
                "embed caller identity = memory-adjacent -> P2."
            ]
        }
    }
    lines = gen(overlay=overlay).splitlines()
    entry_idx = next(
        i for i, ln in enumerate(lines) if ln.strip().startswith('"embed":')
    )
    above = lines[entry_idx - 1]
    assert above.strip().startswith("#")
    assert "embeddings-priority-gate" in above


def test_extra_never_cloud_merged_and_deduped():
    doc = yaml.safe_load(
        gen(overlay={"extra_never_cloud": ["example-memory", "specialcase"]})
    )
    assert doc["never_cloud"].count("example-memory") == 1
    assert "specialcase" in doc["never_cloud"]


# ----------------------------------------------------------------- conflicts


def test_conflict_census_wins_over_overlay_extra_map():
    """If an overlay extra_map key later gains a census row, census is SoT."""
    doc = yaml.safe_load(
        gen(overlay={"extra_map": {"example-crawler": 3}})
    )
    assert doc["map"]["example-crawler"] == 5  # census value, not overlay's 3


def test_conflict_emits_warning_comment():
    text = gen(overlay={"extra_map": {"example-crawler": 3}})
    assert "WARNING" in text and "example-crawler" in text


# ---------------------------------------------------------------- validation


def test_empty_census_refused():
    """Never generate a priorities file from zero census rows — that would
    silently drop every caller's priority to _default."""
    with pytest.raises(sync.SyncError):
        gen(census_rows=[])


def test_too_few_census_rows_refused():
    """Guard against a partial/broken census read (live table has ~80 rows)."""
    with pytest.raises(sync.SyncError):
        sync.generate_yaml(BASIC_ROWS, EMPTY_OVERLAY, min_rows=10)


def test_invalid_priority_rejected():
    with pytest.raises(sync.SyncError):
        gen(BASIC_ROWS + rows(("badapp", 9, False)))


def test_overlay_p2_without_never_cloud_rejected():
    """Mirror of the census CHECK constraint: P1/P2 requires never_cloud."""
    with pytest.raises(sync.SyncError):
        gen(overlay={"extra_map": {"sneaky": 2}})


def test_overlay_p2_with_never_cloud_accepted():
    doc = yaml.safe_load(
        gen(
            overlay={
                "extra_map": {"sneaky": 2},
                "extra_never_cloud": ["sneaky"],
            }
        )
    )
    assert doc["map"]["sneaky"] == 2


# ------------------------------------------------------- determinism / diff


def test_output_is_deterministic_and_timestamp_free():
    """Byte-identical output for identical inputs — the timer's no-op
    detection (and reload-skip) depends on it."""
    assert gen() == gen()


def test_diff_empty_when_unchanged():
    text = gen()
    assert sync.unified_diff(text, text, "helm-priorities.yaml") == ""


def test_diff_nonempty_when_changed():
    old = gen()
    new = gen(BASIC_ROWS + rows(("newapp", 4, False)))
    d = sync.unified_diff(old, new, "helm-priorities.yaml")
    assert "+" in d and "newapp" in d


# ------------------------------------------------------------------- impact


def test_resolution_impact_reports_changed_tokens():
    """Impact preview: token 'example-memory-augment-auditor'-style case — a token that
    resolved via substring under the old table but exact under the new."""
    old_doc = {"_default": 6, "map": {"example-memory-augment": 3}, "aliases": {}}
    new_doc = {"_default": 6, "map": {"example-memory-augment": 3, "example-memory-augment-auditor": 6}, "aliases": {}}
    changes = sync.resolution_impact(old_doc, new_doc)
    assert ("example-memory-augment-auditor", 3, 6) in changes


def test_resolution_impact_matches_helm_precedence():
    """resolve() must reproduce helm-proxy-v2 _resolve_priority semantics:
    exact > longest substring > _default."""
    doc = {
        "_default": 6,
        "map": {"example-crawler-legacy": 5, "example-crawler-legacy-stage-b": 4},
        "aliases": {"example-platform": 4},
    }
    assert sync.resolve("example-crawler-legacy-stage-b", doc) == 4  # exact beats substring
    assert sync.resolve("example-crawler-legacy-stage-a", doc) == 5  # longest substring
    assert sync.resolve("example-platform-pans", doc) == 4  # alias substring
    assert sync.resolve("unknown-thing", doc) == 6  # _default


# ------------------------------------------------- review fixes (C1/I1/I2)


def test_alias_shadowing_census_key_refused():
    """I1: proxy merges map then aliases — aliases WIN exact-key collisions.
    An overlay alias colliding with a census system_key would silently override
    the SoT. Must refuse."""
    with pytest.raises(sync.SyncError):
        gen(overlay={"aliases": {"example-crawler": 2}})


def test_hostile_quote_in_census_key_roundtrips_as_syncerror_free_output():
    """I2: a system_key containing a double-quote must either emit correctly
    escaped yaml (preferred) — never an uncaught yaml.ParserError."""
    doc = yaml.safe_load(gen(BASIC_ROWS + rows(('we"ird', 4, False))))
    assert doc["map"]['we"ird'] == 4


def test_never_cloud_yaml11_token_stays_string():
    """I2: tokens like 'on'/'no' are booleans in YAML 1.1 — must be emitted
    quoted so they survive as strings."""
    doc = yaml.safe_load(gen(BASIC_ROWS + rows(("on", 4, True))))
    assert "on" in doc["never_cloud"]
    assert doc["map"]["on"] == 4


def test_comment_with_embedded_newline_refused():
    """Pin existing behavior: a comment line smuggling yaml via newline is
    refused (SyncError), never written."""
    with pytest.raises(sync.SyncError):
        gen(overlay={"comments": {"embed": ["foo\nbar: 9"]}})


def _main_env(tmp_path, monkeypatch, live_text=None):
    """Wire main() to fixture census + tmp files; no DB, no proxy."""
    monkeypatch.setattr(sync, "fetch_census", lambda: BASIC_ROWS)
    overlay = tmp_path / "overlay.yaml"
    # ST-004 D2: --apply is refused without a memory_roster (>= 3 never_cloud tokens).
    overlay.write_text(yaml.safe_dump(MAIN_OVERLAY))
    live = tmp_path / "live.yaml"
    if live_text is not None:
        live.write_text(live_text)
    calls = []
    monkeypatch.setattr(sync, "trigger_reload", lambda url=None: calls.append(1))
    return live, overlay, calls


def test_reload_fires_even_when_file_unchanged(tmp_path, monkeypatch):
    """C1 regression: after a write succeeds but a reload fails, the next
    timer run sees no byte change — it must STILL reload, or the proxy serves
    a stale table forever."""
    live, overlay, calls = _main_env(tmp_path, monkeypatch)
    live.write_text(sync.generate_yaml(BASIC_ROWS, {}))  # already in sync
    rc = sync.main(["--apply", "--reload", "--live", str(live),
                    "--overlay", str(overlay), "--min-rows", "1"])
    assert rc == 0
    assert calls, "no-change apply+reload run must still hit /reload"


def test_dry_run_exit_3_on_change_and_no_reload(tmp_path, monkeypatch):
    live, overlay, calls = _main_env(tmp_path, monkeypatch, live_text="_default: 6\nmap:\n")
    rc = sync.main(["--live", str(live), "--overlay", str(overlay),
                    "--min-rows", "1"])
    assert rc == 3
    assert not calls
    assert live.read_text() == "_default: 6\nmap:\n"  # untouched


def test_reload_failure_exits_2_after_apply(tmp_path, monkeypatch):
    live, overlay, _ = _main_env(tmp_path, monkeypatch, live_text="_default: 6\nmap:\n")

    def boom(url=None):
        raise OSError("proxy down")

    monkeypatch.setattr(sync, "trigger_reload", boom)
    rc = sync.main(["--apply", "--reload", "--live", str(live),
                    "--overlay", str(overlay), "--min-rows", "1"])
    assert rc == 2
    # file WAS applied despite reload failure
    assert yaml.safe_load(live.read_text())["map"]["example-writer"] == 3


# ------------------------------------------- ST-004 D2: memory_roster (brief §5.2)


def _roster_overlay(roster, extra_nc=None):
    return {"extra_never_cloud": list(extra_nc if extra_nc is not None else roster),
            "memory_roster": list(roster)}


def test_memory_roster_emitted_sorted_deduped_lowercased():
    doc = yaml.safe_load(gen(overlay=_roster_overlay(["Example-Memory-Augment", "example-memory", "example-memory-search", "example-memory-augment "])))
    assert doc["memory_roster"] == ["example-memory", "example-memory-augment", "example-memory-search"]
    assert "memory_roster:" in gen(overlay=_roster_overlay(["example-memory-augment", "example-memory", "example-memory-search"]))


def test_memory_roster_absent_generates_without_the_section():
    """Dry-run stays informative on a pre-ST-004 overlay; the apply gate is in main()."""
    doc = yaml.safe_load(gen())
    assert "memory_roster" not in doc


@pytest.mark.parametrize("roster", [
    [],
    ["example-memory"],
    ["example-memory", "example-memory-search"],                                            # 2 < _MEMORY_ROSTER_MIN
    ["m%d" % i for i in range(9)],                                       # 9 > _MEMORY_ROSTER_MAX
])
def test_memory_roster_out_of_bounds_refused(roster):
    with pytest.raises(sync.SyncError, match="memory_roster"):
        gen(overlay=_roster_overlay(roster))


def test_memory_roster_bounds_are_three_to_eight():
    assert sync._MEMORY_ROSTER_MIN == 3 and sync._MEMORY_ROSTER_MAX == 8
    assert yaml.safe_load(gen(overlay=_roster_overlay(["m%d" % i for i in range(8)])))["memory_roster"]


@pytest.mark.parametrize("bad", ["example-memory", ["example-memory", "", "example-memory-augment"], ["example-memory", 3, "example-memory-augment"], {"a": 1}])
def test_memory_roster_must_be_a_list_of_non_empty_strings(bad):
    with pytest.raises(sync.SyncError, match="memory_roster"):
        gen(overlay={"extra_never_cloud": ["example-memory-search", "example-memory-augment"], "memory_roster": bad})


def test_memory_roster_token_must_be_never_cloud():
    """Review F-05: aging is cloud-safe only because every roster caller is never_cloud."""
    with pytest.raises(sync.SyncError, match="never_cloud"):
        gen(overlay=_roster_overlay(["example-memory", "example-memory-search", "example-grader"], extra_nc=["example-memory-search"]))


def test_memory_roster_roundtrip_validated():
    text = gen(overlay=_roster_overlay(ROSTER6))
    assert yaml.safe_load(text)["memory_roster"] == sorted(ROSTER6)
    assert text == gen(overlay=_roster_overlay(ROSTER6))       # deterministic


def test_apply_refused_when_overlay_has_no_memory_roster(tmp_path, monkeypatch, capsys):
    live, overlay, calls = _main_env(tmp_path, monkeypatch, live_text="_default: 6\nmap:\n")
    overlay.write_text("{}\n")
    rc = sync.main(["--apply", "--reload", "--live", str(live), "--overlay", str(overlay),
                    "--min-rows", "1"])
    assert rc == 1
    err = capsys.readouterr().err                       # read ONCE (PR #3 review FN-2)
    assert "SYNC REFUSED" in err and "memory_roster" in err
    assert live.read_text() == "_default: 6\nmap:\n"        # untouched
    assert not calls


def test_dry_run_without_memory_roster_warns_and_still_shows_the_diff(tmp_path, monkeypatch, capsys):
    live, overlay, calls = _main_env(tmp_path, monkeypatch, live_text="_default: 6\nmap:\n")
    overlay.write_text("{}\n")
    rc = sync.main(["--live", str(live), "--overlay", str(overlay), "--min-rows", "1"])
    out = capsys.readouterr().out
    assert rc == 3 and "WARNING" in out and "memory_roster" in out
    assert not calls


def test_apply_accepted_with_memory_roster(tmp_path, monkeypatch):
    live, overlay, calls = _main_env(tmp_path, monkeypatch, live_text="_default: 6\nmap:\n")
    rc = sync.main(["--apply", "--reload", "--live", str(live), "--overlay", str(overlay),
                    "--min-rows", "1"])
    assert rc == 0 and calls
    assert yaml.safe_load(live.read_text())["memory_roster"] == ["example-memory", "example-memory-augment", "example-memory-search"]


def test_dry_run_reports_memory_roster_changes(tmp_path, monkeypatch, capsys):
    live, overlay, _ = _main_env(tmp_path, monkeypatch, live_text="_default: 6\nmap:\n")
    sync.main(["--live", str(live), "--overlay", str(overlay), "--min-rows", "1"])
    out = capsys.readouterr().out
    assert "# MEMORY_ROSTER added (3): example-memory, example-memory-augment, example-memory-search" in out


# --------------------------------------- ST-004 D2: the repo overlay vs today's live shape

REPO_OVERLAY = Path(__file__).resolve().parent.parent / "helm_priorities_overlay.yaml.example"


def test_repo_overlay_has_index_p2_index_never_cloud_and_the_six_roster():
    ov = yaml.safe_load(REPO_OVERLAY.read_text())
    assert ov["aliases"]["example-memory-index"] == 2                       # HELM-144
    assert "example-memory-index" in ov["extra_never_cloud"]
    assert sorted(ov["memory_roster"]) == sorted(ROSTER7)


def test_repo_overlay_dry_run_does_not_demote_index_or_drop_its_never_cloud():
    """Brief §5.3 fixes 1 + 4 replayed through the script's own impact preview against
    a live-shaped doc (example-memory-index alias 2, example-memory-index never_cloud, no memory_roster)."""
    ov = yaml.safe_load(REPO_OVERLAY.read_text())
    census = rows(("example-memory", 2, True), ("example-memory-search", 2, True), ("example-memory-augment", 2, True),
                  ("example-memory-chain", 2, True), ("example-memory-bridge", 2, True), ("embed", 2, True),
                  ("example-memory-index-access", 2, True), ("example-memory-index-canon", 5, True), ("example-crawler", 5, False),
                  ("example-memory-v2", 5, True))
    new_doc = yaml.safe_load(sync.generate_yaml(census, ov))
    old_doc = {"_default": 6,
               "map": {k["system_key"]: k["default_priority"] for k in census},
               "aliases": {"example-memory-index": 2, "president": 2, "dispatcher": 2, "crm": 3, "example-platform": 4, "main": 4},
               "never_cloud": sorted(["example-memory", "example-memory-search", "example-memory-augment", "example-memory-chain", "example-memory-bridge",
                                      "embed", "example-memory-index", "example-memory-index-access", "example-memory-index-canon"])}
    changes = sync.resolution_impact(old_doc, new_doc)
    assert not [c for c in changes if c[0].startswith("example-memory-index")], changes
    added, removed = sync.never_cloud_impact(old_doc, new_doc)
    assert "example-memory-index" not in removed
    assert new_doc["memory_roster"] == sorted(ROSTER7)
    assert sync.resolve("example-memory-index-embed", new_doc) == 2
