"""
HELM Monitor — data models.
"""

from dataclasses import dataclass, field
from typing import Optional


@dataclass
class OpenRouterUsageRecord:
    ts: str  # ISO 8601 UTC
    agent_name: str
    tg_chat_id: Optional[str] = None
    tg_chat_name: Optional[str] = None
    tg_user: Optional[str] = None
    model_name: str = ""
    provider: Optional[str] = None
    endpoint: str = ""
    generation_id: Optional[str] = None
    route_level: str = ""  # "L2" or "L3"
    web_search_enabled: bool = False
    web_search_invoked: bool = False
    web_search_requests: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float = 0.0
    cost_source: str = "response"  # "response" | "generation_lookup" | "estimated"
    cached: bool = False
    success: bool = True
    error_text: Optional[str] = None
    prompt_preview: Optional[str] = None  # first 200 chars of user message


@dataclass
class DailyState:
    spend_date: str = ""  # YYYY-MM-DD UTC
    total_spend_usd: float = 0.0
    next_alert_usd: float = 5.0
    total_requests: int = 0
    web_search_enabled_requests: int = 0
    web_search_invoked_requests: int = 0
    total_prompt_tokens: int = 0
    total_completion_tokens: int = 0
    total_tokens: int = 0
    credits_remaining_usd: Optional[float] = None
    updated_at: str = ""


@dataclass
class SpendThresholdEvent:
    threshold_usd: float = 0.0
    total_spend_usd: float = 0.0
    triggering_record: Optional[OpenRouterUsageRecord] = None
