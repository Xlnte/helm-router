"""
HELM Monitor — report builder.
Formats plain-text reports for Telegram. No markdown. No HTML. No JSON dumps.
"""

import os
import pwd
from typing import Optional

from .config import cfg
from .models import SpendThresholdEvent, DailyState


def build_spend_alert(event: SpendThresholdEvent,
                      top_contributors: list[tuple[str, float]],
                      total_requests: int,
                      web_search_enabled: int,
                      web_search_invoked: int) -> str:
    """Format a spend milestone alert message."""
    lines = [
        "HELM SPEND ALERT",
        "",
        f"OpenRouter spend crossed ${event.threshold_usd:.2f} today.",
        "",
        f"Current Spend: ${event.total_spend_usd:.2f}",
        f"Next Alert: ${event.threshold_usd + 5:.2f}",
        "",
        "Requests:",
        f"- Total OR: {total_requests}",
        f"- Web Search Enabled: {web_search_enabled}",
        f"- Web Search Invoked: {web_search_invoked}",
    ]

    if top_contributors:
        lines.append("")
        lines.append("Top Contributors:")
        for i, (agent, cost) in enumerate(top_contributors, 1):
            lines.append(f"{i}. {agent} — ${cost:.2f}")

    rec = event.triggering_record
    if rec:
        lines.append("")
        lines.append("Trigger:")
        lines.append(f"- Agent: {rec.agent_name}")
        lines.append(f"- Model: {rec.model_name}")
        lines.append(f"- Route: {rec.route_level}")
        lines.append(f"- Cost: ${rec.cost_usd:.2f}")
        lines.append(f"- Web Search: {'Yes' if rec.web_search_invoked else 'No'}")

    return "\n".join(lines)


def build_helm_status(state: DailyState,
                      top_contributors: list[tuple[str, float]],
                      last_request: Optional[dict]) -> str:
    """Format the /helm status response."""
    lines = [
        "HELM STATUS",
        "",
        "Mode: ACTIVE",
        f"OR Spend Today: ${state.total_spend_usd:.2f}",
        f"Next Alert: ${state.next_alert_usd:.2f}",
        "",
        f"Requests: {state.total_requests}",
        "",
        "Web Search:",
        f"- Enabled: {state.web_search_enabled_requests}",
        f"- Invoked: {state.web_search_invoked_requests}",
    ]

    if top_contributors:
        lines.append("")
        lines.append("Top Spend:")
        for i, (agent, cost) in enumerate(top_contributors, 1):
            lines.append(f"{i}. {agent} — ${cost:.2f}")

    if last_request:
        lines.append("")
        lines.append("Last Request:")
        lines.append(f"- Agent: {last_request.get('agent_name', 'unknown')}")
        lines.append(f"- Model: {last_request.get('model_name', 'unknown')}")
        lines.append(f"- Cost: ${last_request.get('cost_usd', 0):.2f}")
        ws = "Yes" if last_request.get("web_search_invoked") else "No"
        lines.append(f"- Web Search: {ws}")

    if state.credits_remaining_usd is not None:
        lines.append("")
        lines.append(f"Credits Remaining: ${state.credits_remaining_usd:.2f}")

    return "\n".join(lines)


def build_db_write_warning(problem: str) -> str:
    """HELM-258: appended to /helm status when the monitor DB rejects writes
    for the running user. Names the process identity and the file so the fix
    (owner/mode) is derivable from the message alone."""
    uid = os.geteuid()
    try:
        user = pwd.getpwuid(uid).pw_name
    except KeyError:
        user = "?"
    return "\n".join([
        "MONITOR DB NOT WRITABLE",
        f"- as: {user} (uid {uid})",
        f"- path: {cfg.db_path}",
        f"- error: {problem}",
        "- effect: OpenRouter spend tracking and $ alerts are OFF for this process (HELM-258)",
    ])
