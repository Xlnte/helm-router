"""
HELM Monitor — spend threshold tracker.
Detects when cumulative daily OR spend crosses $N increments.
"""

from . import repository
from .config import cfg
from .models import OpenRouterUsageRecord, SpendThresholdEvent


def process_usage(record: OpenRouterUsageRecord) -> list[SpendThresholdEvent]:
    """Update daily state with this record and return any threshold events.

    Critical: the while loop handles multi-threshold jumps.
    If spend goes from $4.70 to $10.30, both $5 and $10 alerts fire.
    """
    state = repository.get_today_state()

    state.total_spend_usd += record.cost_usd
    state.total_requests += 1
    state.total_prompt_tokens += record.prompt_tokens
    state.total_completion_tokens += record.completion_tokens
    state.total_tokens += record.total_tokens

    if record.web_search_enabled:
        state.web_search_enabled_requests += 1
    if record.web_search_invoked:
        state.web_search_invoked_requests += 1

    increment = cfg.alert_increment_usd

    events = []
    while state.total_spend_usd >= state.next_alert_usd:
        events.append(SpendThresholdEvent(
            threshold_usd=state.next_alert_usd,
            total_spend_usd=state.total_spend_usd,
            triggering_record=record,
        ))
        state.next_alert_usd += increment

    repository.upsert_today_state(state)
    return events
