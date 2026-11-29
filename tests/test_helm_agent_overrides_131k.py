"""Example-Chat-37 (20261028): Example-Chat-OC callers must land on the 131k lane.

Defect: Example-Chat-OC (OpenClaw, user example-chat) names model "huihui-e2b-131k" on /v1/chat/completions.
HELM-14 ignores literal model names on the chat paths (_handle_legacy: classify(task_type or
"drafting") -> drafting -> LOCAL_MID -> huihui-e2b-16k @ 16384), so the President's ~87k-token
prompt (system prompt + MCP tool schemas) was truncated by Ollama and the model never saw its
tools (runbook 20261024-chat-mcp-mail: 20 tools offered, 0 called, answers invented).

Fix (config only, helm-routes.yaml agent_overrides): every Example-Chat provider's X-HELM-Agent id maps
`drafting` -> LOCAL_CODER_SMALL (huihui-e2b-131k, context_window 131072). This test pins the
config contract so a routes edit cannot silently drop one of the listed ids or repoint the tier.

"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

_REPO = Path(__file__).resolve().parent.parent
_ROUTES = _REPO / "config" / "helm-routes.yaml.example"  # HELM-320: the shipped template

# The X-HELM-Agent header of every provider in /Example-Chat/openclaw/state/openclaw.json whose model
# list carries the literal "huihui-e2b-131k" (example roster).
CHAT_AGENT_IDS = [
    "example-chat",
    "example-chat-cron",
    "example-chat-admin",
    "example-team-chat:lead",
    "example-team-chat:analyst",
    "example-team-chat:reviewer",
]


@pytest.fixture(scope="module")
def routes() -> dict:
    with _ROUTES.open() as f:
        return yaml.safe_load(f) or {}


@pytest.mark.parametrize("agent_id", CHAT_AGENT_IDS)
def test_chat_agent_drafting_lands_on_131k_tier(routes, agent_id):
    overrides = routes.get("agent_overrides") or {}
    assert agent_id in overrides, f"agent_overrides is missing {agent_id!r} (Example-Chat-37)"
    drafting = (overrides[agent_id] or {}).get("drafting") or {}
    assert drafting.get("local_tier") == "LOCAL_CODER_SMALL", (
        f"{agent_id}: drafting.local_tier must be LOCAL_CODER_SMALL, got {drafting.get('local_tier')!r}")


def test_local_coder_small_is_the_131k_lane(routes):
    tier = (routes.get("tiers") or {}).get("LOCAL_CODER_SMALL") or {}
    assert tier.get("provider") == "ollama"
    assert tier.get("model") == "huihui-e2b-131k"
    assert int(tier.get("context_window") or 0) == 131072


def test_chat_overrides_do_not_touch_semantic_classifications(routes):
    """helm/large (synthesis), helm/small (triage) and helm/cloud stay on their default tiers:
    the override is scoped to `drafting`, the key a literal/bare request resolves to."""
    overrides = routes.get("agent_overrides") or {}
    for agent_id in CHAT_AGENT_IDS:
        keys = set((overrides.get(agent_id) or {}).keys())
        assert keys == {"drafting"}, f"{agent_id}: override keys {sorted(keys)} != ['drafting']"
