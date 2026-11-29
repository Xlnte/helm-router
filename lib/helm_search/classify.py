"""Deterministic half of the 'real search' classifier (design s6). The model half is the
``real_search``/``kind`` field of B1 (SEAM, later ticket)."""
from __future__ import annotations

import re

_IMPERATIVE = re.compile(r"^(?:write|summari[sz]e|translate|rewrite|fix|please|can you|tell me a)\b", re.I)
_EXPLAIN = re.compile(r"^explain\b", re.I)


def looks_like_chat_request(q: str) -> bool:
    """True when q reads as an instruction to a chat model, not a lookup. 'explain X' is a
    lookup when it is at most 8 words."""
    s = q.strip()
    if _IMPERATIVE.match(s):
        return True
    return bool(_EXPLAIN.match(s)) and len(s.split()) > 8
