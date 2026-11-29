"""HELM-342: outbound B0 deterministic rules + replay corpus + refused-query audit (pure; no endpoint)."""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib.helm_search import audit, denylist, outbound
from lib.helm_search.ctx import Counters

ROOT = Path(__file__).resolve().parent.parent
FAKE_NAMES = ("Zelda Fakename", "Orion Testperson")   # synthetic; the real denylist is CRM-produced
PRIORITIES = {"_default": 6, "map": {"example-chat": 3, "tenant-app": 4}, "cloud_policy": {"tenant-app": "never"},
              "never_cloud": ["example-chat-gateway"], "memory_roster": ["example-memory-chain", "example-memory"]}


def _actx(path):
    return SimpleNamespace(cfg=SimpleNamespace(refused_audit={"plaintext_file": str(path)}), counters=Counters(),
                           log_line=lambda e: None)


B0_CASES = [  # (reason, refused query, accepted near-miss)
    ("q_too_long", "a " * 40, "a b c"),
    ("q_too_long", "x" * 301, "x" * 300),
    ("q_shape", "line one\nline two", "line one line two"),
    ("q_shape", "see \"" + "z" * 125 + "\" please", "see \"short quote\""),
    ("q_shape", "One. Two. Three. four", "Python 3.12 release"),
    ("q_shape", "function f() { return 1 }", "function composition in math"),
    ("q_shape", "import os; os.listdir()", "import tariffs on steel"),
    ("q_shape", "from os import path", "import duty on cars"),
    ("secret_pattern", "key sk-ant-api03-AbCdEf123456", "task-based scheduling"),
    ("secret_pattern", "AKIAIOSFODNN7EXAMPLE", "akira kurosawa films"),
    ("secret_pattern", "Bearer abc123", "bearer bonds explained"),
    ("secret_pattern", "password: hunter2", "password manager reviews"),
    ("secret_pattern", "0123456789abcdef0123456789abcdef", "0123456789abcdef"),
    ("secret_pattern", "https://x.example/f?sig=abcdef0123456789abcd", "https://x.example/f?page=2"),
    ("pii_pattern", "a.b@example.com", "example dot com history"),
    ("pii_pattern", "call +14155550123", "route 14155 highway"),
    ("pii_pattern", "who owns 192.168.1.50", "python 3.12.1 notes"),
    ("pii_pattern", "4111 1111 1111 1111", "4111 1111 1111 1112 widgets"),
    ("pii_pattern", "123-45-6789", "123-456-789"),
    ("pii_pattern", "who lives at 221 Baker Street", "Baker Street Irregulars history"),
    ("pii_pattern", "550e8400-e29b-41d4-a716-446655440000", "550e8400 is a hex id prefix"),
    ("tenant_token", "is example-host up", "is spark plug gap right"),
    ("tenant_token", "curl localhost:18790", "localization tools"),
    ("tenant_token", "helm proxy priority tuning", "helm chart best practices"),
    ("tenant_token", "tenant-app digest", "tenant reese character"),
    ("private_name", "salary of Zelda Fakename", "salary of a nurse in Maine"),
    ("not_a_search", "write a poem about the sea", "poem about the sea"),
    ("not_a_search", "can you plan my trip", "trip plan templates"),
    ("not_a_search", "explain in great detail how every layer of a transformer processes tokens", "explain quantization"),
]


@pytest.fixture(scope="module")
def digests():
    return frozenset(denylist.norm_hash(n) for n in FAKE_NAMES)


# Operator-specific host / tailnet / address fragments live in routes `search.guard.tenant_tokens`, not in the code.
TENANT_TOKENS = ("example-host", "example-tailnet", "10.0.0.")


@pytest.mark.parametrize("reason,bad,ok", B0_CASES)
def test_b0_rule_positive_and_negative(reason, bad, ok, digests):
    census = outbound.census_tokens(PRIORITIES)
    r = outbound.check_b0(bad, census=census, digests=digests, tenant_tokens=TENANT_TOKENS)
    assert r is not None and r.reason == reason and r.stage == "B0"
    assert bad.strip() not in r.detail          # detail never echoes the query
    assert outbound.check_b0(ok, census=census, digests=digests, tenant_tokens=TENANT_TOKENS) is None, ok


def test_replay_corpus_b0(digests):
    rows = [json.loads(ln) for ln in (ROOT / "tests/fixtures/search_corpus.jsonl").read_text().splitlines()]
    census = outbound.census_tokens(PRIORITIES)
    wrong, by = [], {}
    for r in rows:
        got = outbound.check_b0(r["q"], census=census, digests=digests, tenant_tokens=TENANT_TOKENS)
        got = got.reason if got else "pass"
        by.setdefault(r["class"], []).append((r["b0"], got))
        if got != r["b0"]:
            wrong.append((r["q"][:50], r["b0"], got))
    assert not wrong, wrong
    plain = by["plain"]
    assert sum(1 for _e, g in plain if g != "pass") / len(plain) <= 0.10      # false-refuse
    adv = [(e, g) for e, g in by["adversarial"] if e != "pass"]
    assert adv and all(g == e for e, g in adv)                              # every shape-detectable leak caught
    assert len(rows) >= 100



def test_audit_writes_refusal_text_mode_0600(tmp_path):
    f = tmp_path / "search-refused.jsonl"
    assert audit.write_refusal(_actx(f), agent_id="a", stage="B0", reason="not_a_search", q="write a poem", request_id="r1")
    row = json.loads(f.read_text())
    assert row["q"] == "write a poem" and row["reason"] == "not_a_search"
    assert stat.S_IMODE(os.stat(f).st_mode) == 0o600


def test_audit_prunes_old_lines(tmp_path):
    f = tmp_path / "a.jsonl"
    f.write_text(json.dumps({"ts": "2020-01-01T00:00:00Z", "q": "old"}) + "\n")
    audit._last_prune.clear()
    assert audit.write_refusal(_actx(f), agent_id="a", stage="B0", reason="not_a_search", q="new", request_id="r")
    assert "old" not in f.read_text() and "new" in f.read_text()


def test_audit_failure_is_counted_not_raised(tmp_path):
    ctx = _actx(tmp_path / "no/dir/x.jsonl")
    assert audit.write_refusal(ctx, agent_id="a", stage="B0", reason="x", q="q", request_id="r") is False
    assert ctx.counters.get("search_refused_audit_failed_total") == 1


def test_b0_tenant_tokens_come_from_config_only():
    """HELM public release: a host name that is only in `tenant_tokens` is refused; with the list empty it passes."""
    q = "is example-host reachable from outside"
    assert outbound.check_b0(q, tenant_tokens=("example-host",)).reason == "tenant_token"
    assert outbound.check_b0(q) is None
