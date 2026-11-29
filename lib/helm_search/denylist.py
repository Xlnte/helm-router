"""Private-name denylist (B0-7). A file of lowercase SHA-256 hex digests, one per line
(``#`` comments), PRODUCED by the CRM lane; HELM only reads it. Hashes, never names, so the file
is not itself a leak. Absent/unreadable file => ``None`` (rule skipped, counted by the caller)."""
from __future__ import annotations

import os
import threading
import unicodedata
import hashlib

_cache: dict = {}   # path -> (mtime_ns, size, frozenset)
_lock = threading.Lock()


def load(path: str):
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (st.st_mtime_ns, st.st_size)
    with _lock:
        hit = _cache.get(path)
        if hit and hit[0] == key:
            return hit[1]
    try:
        with open(path, encoding="utf-8") as f:
            digests = frozenset(ln.strip().lower() for ln in f
                                if ln.strip() and not ln.lstrip().startswith("#"))
    except OSError:
        return None
    with _lock:
        _cache[path] = (key, digests)
    return digests


def norm_hash(gram: str) -> str:
    return hashlib.sha256(unicodedata.normalize("NFKC", gram).lower().strip().encode("utf-8")).hexdigest()


def candidate_grams(q: str):
    """Every adjacent 2- and 3-gram of words. Deviation from the design text (build log): the
    design hashes only CAPITALISED runs; a lower-case 'orion testperson' would evade it, and the
    cost of hashing every n-gram is <= ~62 SHA-256 per <=32-word query."""
    words = [w for w in (t.strip(".,;:!?()[]\"'\u201c\u201d") for t in q.split()) if w]
    for size in (2, 3):
        for i in range(len(words) - size + 1):
            yield " ".join(words[i:i + size])


def hits(q: str, digests) -> bool:
    return any(norm_hash(g) in digests for g in candidate_grams(q))
