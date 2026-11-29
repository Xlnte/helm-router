"""HELM Forced Model Control — state, scope, validation, token check.

Pure module. No HELM imports, no network calls except an injectable HTTP
function for Ollama presence checks.

State file shape (see spec §5):
{
  "enabled": bool,
  "forced_model_id": "ollama/<model>" | "openrouter/<provider>/<model>",
  "scope": "vp_agents",
  "set_by": str,
  "set_at": ISO8601,
  "reason": str | null,
  "expires_at": ISO8601 | null,
  "fallback_policy": "fail_closed" | "fallback_to_default_if_unavailable",
  "validation": { ... }
}
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

# Lazy-loaded; populated by load_registry() at HELM startup or via SIGHUP.
# None means "load failed" — in_scope() returns False for everything in that case.
_REGISTRY: dict | None = {}


# ---------- state R/W ----------

def read_state(path: str) -> dict:
    """Atomic, fault-tolerant state read.

    Returns {"enabled": False} on any error (missing, corrupt, permissions).
    Logs corrupt-state events to stderr (caller will JSONL them via log_line).
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {"enabled": False}
    except (json.JSONDecodeError, OSError) as e:
        print(f"forced_model_state_corrupt path={path} error={e!r}", file=sys.stderr)
        return {"enabled": False}


def write_state(path: str, state: dict) -> None:
    """Atomic write via tempfile + os.replace.

    The tempfile is created in the same directory as the target so os.replace
    is a true rename (atomic on POSIX). Mode is set explicitly to 0644.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        prefix=".helm-state.", suffix=".tmp", dir=str(target.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, sort_keys=False)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
    except Exception:
        # Cleanup on failure
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---------- registry load ----------

def load_registry(path: str) -> None:
    """Load agent-flags.yaml (path from lib.config_paths, INFRA-464) into _REGISTRY.

    Sets _REGISTRY = None on any failure (in_scope then returns False for all).
    Called at HELM startup and on SIGHUP.
    """
    global _REGISTRY
    try:
        import yaml  # PyYAML is already a HELM soft dep
        with open(path, "r", encoding="utf-8") as f:
            doc = yaml.safe_load(f) or {}
        _REGISTRY = doc.get("agents") or {}
    except Exception as e:
        print(f"forced_model_registry_unreadable path={path} error={e!r}",
              file=sys.stderr)
        _REGISTRY = None


# ---------- scope ----------

def in_scope(calling_agent: str, scope: str) -> bool:
    """Return True iff the agent is subject to forced-model override.

    Fail-closed if registry load failed (None).
    """
    if scope != "vp_agents":
        return False
    if _REGISTRY is None:
        return False
    entry = _REGISTRY.get(calling_agent) or {}
    return entry.get("is_vp") is True


# ---------- build forced chain ----------

def build_forced_chain(state: dict) -> list[tuple[str, dict]]:
    """Convert forced_model_id into a one-entry HELM chain.

    Returns [] for unsupported prefixes — caller falls through per fallback_policy.
    Provider is inferred from the prefix; the model id (everything after the slash)
    is what HELM hands to the provider's API.
    """
    mid: str = (state.get("forced_model_id") or "").strip()
    if mid.startswith("ollama/"):
        return [("FORCED", {"provider": "ollama", "model": mid[len("ollama/"):]})]
    if mid.startswith("openrouter/"):
        return [("FORCED", {"provider": "openrouter", "model": mid[len("openrouter/"):]})]
    return []


# ---------- token ----------

def check_token(authorization_header: str | None) -> bool:
    """Constant-time check of `Authorization: Bearer <token>` against env var.

    Returns False if env var unset, header missing, scheme wrong, or value mismatch.
    """
    expected = os.environ.get("HELM_FORCED_MODEL_TOKEN")
    if not expected:
        return False
    if not authorization_header:
        return False
    parts = authorization_header.split(None, 1)
    if len(parts) != 2 or parts[0] != "Bearer":
        return False
    # Constant-time compare (hmac.compare_digest accepts str)
    import hmac
    return hmac.compare_digest(parts[1], expected)


# ---------- model presence validation ----------

def validate_model_present(model_id: str, *, ollama_host: str = "127.0.0.1",
                           ollama_port: str = "11434",
                           http_timeout_s: float = 3.0) -> dict:
    """Return {"ok": bool, "provider": str, "ollama_present": bool|None,
                "openrouter_key_present": bool|None, "error": str|None}.

    For ollama/* models: GET /api/tags and check the model name is in the list.
    For openrouter/* models: confirm OPENROUTER_API_KEY env var present.
    Anything else: ok=False with error=unsupported_provider.
    """
    if model_id.startswith("ollama/"):
        wanted = model_id[len("ollama/"):]
        try:
            import urllib.request
            with urllib.request.urlopen(
                f"http://{ollama_host}:{ollama_port}/api/tags", timeout=http_timeout_s
            ) as resp:
                payload = json.loads(resp.read() or b"{}")
        except Exception as e:
            return {"ok": False, "provider": "ollama",
                    "ollama_present": None, "openrouter_key_present": None,
                    "error": f"ollama_unreachable: {e!r}"}
        names = [m.get("name") for m in payload.get("models", [])]
        present = wanted in names
        return {"ok": present, "provider": "ollama",
                "ollama_present": present, "openrouter_key_present": None,
                "error": None if present else f"model_not_in_ollama_list: {wanted}"}
    if model_id.startswith("openrouter/"):
        keyed = bool(os.environ.get("OPENROUTER_API_KEY"))
        return {"ok": keyed, "provider": "openrouter",
                "ollama_present": None, "openrouter_key_present": keyed,
                "error": None if keyed else "openrouter_api_key_missing"}
    return {"ok": False, "provider": None,
            "ollama_present": None, "openrouter_key_present": None,
            "error": f"unsupported_provider_prefix: {model_id!r}"}

