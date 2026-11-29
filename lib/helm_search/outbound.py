"""Outbound confirmation (design s5). THIS FILE: B0 deterministic rules (HELM-342) and the
SEAM for the model guards B1/B2 (later tickets).

Nothing is sent to any provider until B0, B1 and B2 all pass. B0 is a pure function: no I/O, no
model, < 5 ms, and its refusal ``detail`` text is fixed per reason - it NEVER echoes the query."""
from __future__ import annotations

import re
import unicodedata
from typing import Optional

from . import denylist as _denylist
from .classify import looks_like_chat_request
from .contract import Refusal

# ---- rule tables (each rule has one positive + one negative case in tests/test_helm207_search.py)
_CTRL = re.compile(r"[\x00-\x1f\x7f]")
_QUOTED_LONG = re.compile(r"[\"“][^\"”]{121,}[\"”]")
_SENT_END = re.compile(r"[.!?](?:\s|$)")
# Code markers. Deviation from the design text (recorded in the build log): a bare "import " /
# "def " / "SELECT " anywhere refuses real lookups ("import duty on cars"), so these match only
# real statement shapes at the START of q (def f(, import a[, b][;|end|as], from a import, SELECT);
# braces, "};" and a shebang are matched anywhere.
_CODE_ANCHORED = re.compile(
    r"^(?:def\s+\w+\s*\(|import\s+[\w.]+(?:\s*,\s*[\w.]+)*\s*(?:;|$|\s+as\s)|from\s+[\w.]+\s+import\s|SELECT\s)")
_CODE_ANYWHERE = re.compile(r"\{|\};|#!/")

_SECRET = re.compile(
    r"\bsk-[A-Za-z0-9_-]{6,}|\bAKIA[0-9A-Z]{8,}|\bghp_[A-Za-z0-9]{6,}|\bxox[bp]-[A-Za-z0-9-]{6,}"
    r"|\beyJ[A-Za-z0-9_-]{10,}|(?-i:\bBearer\s)|\b[0-9a-fA-F]{32,}\b|-----BEGIN"
    r"|\b(?:password|passwd|token|api[_ ]?key)\s*[:=]", re.I)
_URL = re.compile(r"https?://\S+", re.I)
_URL_PAIR = re.compile(r"[^&;#?\s=]+=[^&;#\s]+")

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PHONE = re.compile(r"(?<!\w)\+\d{8,15}\b|(?<!\d)\(?\d{3}\)?[-. ]\d{3}[-. ]\d{4}(?!\d)")
_IPV4 = re.compile(r"(?<![\d.])((?:\d{1,3}\.){3}\d{1,3})(?![\d.])")
_IPV6 = re.compile(r"(?<![\w:])(?:[0-9a-fA-F]{1,4}:){4,7}[0-9a-fA-F]{0,4}(?![\w:])|(?<![\w:])(?:[0-9a-fA-F]{0,4}:){2,7}:[0-9a-fA-F]{0,4}(?![\w:])")
_UUID = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_CARD = re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)")
_SSN = re.compile(r"(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)")
_STREET = re.compile(r"\b\d{1,5}\s+(?:[\w.'-]+\s+){1,3}(?:street|st|avenue|ave|road|rd|boulevard|blvd|lane|ln|drive|dr|court|ct|way|place|pl)\b", re.I)

# Deployment-specific host / tailnet / address tokens are NOT hard-coded: the operator lists them in
# routes `search.guard.tenant_tokens` (HELM-207 public release); the generic path and system-name tokens stay here.
# HELM-408: the application names a deployment wants refused are config too: every id in the priorities map is
# already a tenant token (census_tokens), and `search.guard.tenant_tokens` lists the rest.
_TENANT_FIXED = ("/srv/", "/home/", "helm-proxy")
_TENANT_PORT = re.compile(r"(?<![\d.])(?:localhost|127\.0\.0\.1|0\.0\.0\.0)\b|:(?:18\d{3}|9\d{3}|8090|8443|5432|11434|3100)\b", re.I)
_HELM_WORD = re.compile(r"\bhelm\b", re.I)
_HELM_INTERNAL = re.compile(r"\b(?:proxy|tier|priority|ollama|waiting room|thermal|lounge|dgx|spark)\b", re.I)

_DETAIL = {
    "q_too_long": "query exceeds the length or word limit",
    "q_shape": "query is not a single plain line (newline/control characters or pasted-document shape)",
    "secret_pattern": "query matches a secret/credential or signed-URL pattern",
    "pii_pattern": "query matches a personal-data pattern (email, phone, address, IP, id number)",
    "tenant_token": "query names internal infrastructure or a tenant system",
    "private_name": "query names a person on the private-name denylist",
    "not_a_search": "query reads as a chat/instruction request, not a lookup",
}


def _r(reason: str, spans: tuple = ()) -> Refusal:
    return Refusal("B0", reason, _DETAIL[reason], spans)


def _luhn(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        alt = not alt
    return total % 10 == 0


def _ipv4_spans(q: str) -> list:
    return [m.span(1) for m in _IPV4.finditer(q) if all(int(p) <= 255 for p in m.group(1).split("."))]


def _has_ipv4(q: str) -> bool:
    return bool(_ipv4_spans(q))


def _card_spans(q: str) -> list:
    out = []
    for m in _CARD.finditer(q):
        digits = re.sub(r"\D", "", m.group(0))
        if 13 <= len(digits) <= 19 and _luhn(digits):
            out.append(m.span())
    return out


def _has_card(q: str) -> bool:
    return bool(_card_spans(q))


def _signed_url_spans(q: str) -> list:
    out = []
    for m in _URL.finditer(q):
        u = m.group(0)
        tail = re.split(r"[?#]", u, maxsplit=1)[1] if re.search(r"[?#]", u) else ""
        if any(len(p.group(0)) > 16 for p in _URL_PAIR.finditer(tail)):
            out.append(m.span())
    return out


def _signed_url(q: str) -> bool:
    return bool(_signed_url_spans(q))


def _secret_spans(q: str) -> tuple:
    """Every span that matches rule 3 (secrets) or rule 6 (signed URLs). Non-empty <=> refuse."""
    return tuple([m.span() for m in _SECRET.finditer(q)] + _signed_url_spans(q))


def _pii_spans(q: str) -> tuple:
    """Every span that matches rule 4 (PII). Non-empty <=> refuse. Same predicates as before
    HELM-322; spans exist only so the refused-query audit can mask them (FIX-NOW-1)."""
    spans = []
    for rx in (_EMAIL, _PHONE, _IPV6, _UUID, _SSN, _STREET):
        spans.extend(m.span() for m in rx.finditer(q))
    spans.extend(_ipv4_spans(q))
    spans.extend(_card_spans(q))
    return tuple(spans)


def redact(q: str, spans, label: str) -> str:
    """``q`` with every span replaced by ``[REDACTED:<label>]`` (overlaps merged). Used by the
    refused-query audit so a secret/PII refusal never writes the matched text (HELM-322 FIX-NOW-1)."""
    merged: list = []
    for a, b in sorted((int(a), int(b)) for a, b in spans):
        if b <= a:
            continue
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    out, pos = [], 0
    for a, b in merged:
        out.append(q[pos:a])
        out.append(f"[REDACTED:{label}]")
        pos = b
    out.append(q[pos:])
    return "".join(out)


def _non_ascii_punct_ratio(q: str) -> float:
    n = sum(1 for c in q if ord(c) > 127 and unicodedata.category(c)[0] in "PS")
    return n / max(1, len(q))


_tok_cache: dict = {"id": None, "tokens": ()}


def census_tokens(priorities) -> tuple:
    """Identity tokens from helm-priorities.yaml (map/cloud_policy keys, never_cloud and
    memory_roster entries), >= 5 chars, lower-case. Cached per priorities object."""
    if _tok_cache["id"] == id(priorities):
        return _tok_cache["tokens"]
    toks = set()
    p = priorities if isinstance(priorities, dict) else {}
    for sect in ("map", "cloud_policy"):
        if isinstance(p.get(sect), dict):
            toks.update(str(k).lower() for k in p[sect])
    for sect in ("never_cloud", "memory_roster"):
        if isinstance(p.get(sect), (list, tuple)):
            toks.update(str(k).lower() for k in p[sect])
    out = tuple(sorted(t for t in toks if len(t) >= 5 and not t.startswith("_")))
    _tok_cache["id"], _tok_cache["tokens"] = id(priorities), out
    return out


def check_b0(q: str, *, max_chars: int = 300, max_words: int = 32, census=(), digests=None,
             tenant_tokens=()) -> Optional[Refusal]:
    """The B0 rules in design order. ``q`` is the stripped query. ``digests``: frozenset of
    private-name hashes or None (rule skipped; the caller counts that). First hit refuses."""
    # 1. length / single plain line
    if len(q) > max_chars or len(q.split()) > max_words:
        return _r("q_too_long")
    if _CTRL.search(q):
        return _r("q_shape")
    # 2. pasted-document shape
    if (_QUOTED_LONG.search(q) or len(_SENT_END.findall(q)) >= 3 or _non_ascii_punct_ratio(q) > 0.4
            or _CODE_ANCHORED.search(q) or _CODE_ANYWHERE.search(q)):
        return _r("q_shape")
    # 3. secrets  /  6. signed URLs   (spans kept so the audit can mask them - HELM-322 FIX-NOW-1)
    spans = _secret_spans(q)
    if spans:
        return _r("secret_pattern", spans)
    # 4. PII
    spans = _pii_spans(q)
    if spans:
        return _r("pii_pattern", spans)
    # 5. tenant tokens
    low = q.lower()
    if (any(t in low for t in _TENANT_FIXED) or any(t in low for t in tenant_tokens) or _TENANT_PORT.search(q)
            or any(t in low for t in census)
            or (_HELM_WORD.search(q) and _HELM_INTERNAL.search(q))):
        return _r("tenant_token")
    # 7. private-name denylist
    if digests and _denylist.hits(q, digests):
        return _r("private_name")
    # deterministic half of the real-search classifier (design s6)
    if looks_like_chat_request(q):
        return _r("not_a_search")
    return None


# ---- SEAM: B1 (helm/small) + B2 (helm/large) model guards -------------------------------------
def run_model_guards(ctx, req, request_id: str) -> Optional[Refusal]:
    """SEAM for the guard tickets. Returns None only when B1 AND B2 passed. While ``ctx.guards``
    is None this FAILS CLOSED (guard_unavailable): no provider call is reachable without them."""
    if ctx.guards is None:
        return Refusal("B1", "guard_unavailable", "model guards B1/B2 are not built; refusing (fail closed)")
    return ctx.guards(ctx, req, request_id)
