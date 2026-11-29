"""
HELM Monitor — OpenRouter response parser.
Parses an OR response into an OpenRouterUsageRecord.
Never crashes. If the response is garbage, logs what it can.
"""

import json
from datetime import datetime, timezone
from typing import Optional

from .models import OpenRouterUsageRecord


def parse(
    response_body: dict,
    response_headers: Optional[dict] = None,
    request_payload: Optional[dict] = None,
    agent_name: str = "unknown",
    endpoint: str = "/v1/chat/completions",
    model_name: str = "",
    success: bool = True,
    error_text: Optional[str] = None,
    tg_chat_id: Optional[str] = None,
    tg_chat_name: Optional[str] = None,
    tg_user: Optional[str] = None,
    route_level: str = "",
) -> OpenRouterUsageRecord:
    """Parse an OpenRouter response into a usage record.

    Args:
        response_body: The parsed JSON response from OpenRouter.
        response_headers: HTTP response headers (for X-Request-Id).
        request_payload: The original request body (for web_search detection + prompt preview).
        agent_name: The calling agent identifier.
        endpoint: The OR endpoint called.
        model_name: The model requested.
        success: Whether the call returned 2xx.
        error_text: Error description if call failed.
    """
    response_headers = response_headers or {}
    request_payload = request_payload or {}

    ts = datetime.now(timezone.utc).isoformat()

    # Generation ID
    generation_id = None
    try:
        generation_id = response_body.get("id")
    except (AttributeError, TypeError):
        pass
    if not generation_id:
        generation_id = response_headers.get("X-Request-Id") or response_headers.get("x-request-id")

    # Usage tokens
    usage = {}
    try:
        usage = response_body.get("usage") or {}
    except (AttributeError, TypeError):
        pass

    prompt_tokens = _int(usage.get("prompt_tokens", 0))
    completion_tokens = _int(usage.get("completion_tokens", 0))
    total_tokens = _int(usage.get("total_tokens", 0))
    if total_tokens == 0 and (prompt_tokens or completion_tokens):
        total_tokens = prompt_tokens + completion_tokens

    # Cost
    cost_usd = 0.0
    cost_source = "estimated"
    try:
        # Some OR responses include cost directly
        if "total_cost" in usage:
            cost_usd = float(usage["total_cost"])
            cost_source = "response"
        elif "cost" in response_body:
            cost_usd = float(response_body["cost"])
            cost_source = "response"
    except (TypeError, ValueError):
        pass

    # Cached
    cached = False
    try:
        cache_discount = usage.get("cache_discount") or usage.get("prompt_tokens_details", {}).get("cached_tokens", 0)
        cached = bool(cache_discount)
    except (AttributeError, TypeError):
        pass

    # Web search detection
    web_search_enabled = False
    web_search_invoked = False
    web_search_requests_count = 0

    # Check if request included web search tool
    try:
        tools = request_payload.get("tools") or []
        for t in tools:
            if isinstance(t, dict) and t.get("type") == "openrouter:web_search":
                web_search_enabled = True
                break
    except (AttributeError, TypeError):
        pass

    # Check response for server_tool_use
    try:
        stu = usage.get("server_tool_use") or {}
        web_search_requests_count = _int(stu.get("web_search_requests", 0))
        if web_search_requests_count > 0:
            web_search_invoked = True
    except (AttributeError, TypeError):
        pass

    # Fallback: inspect response content for web_search tool_use blocks
    if web_search_enabled and not web_search_invoked:
        try:
            choices = response_body.get("choices") or []
            for choice in choices:
                msg = choice.get("message") or {}
                content = msg.get("content")
                tool_calls = msg.get("tool_calls") or []
                # Check tool_calls
                for tc in tool_calls:
                    if isinstance(tc, dict):
                        fn = tc.get("function", {}).get("name", "")
                        if "web_search" in fn:
                            web_search_invoked = True
                            web_search_requests_count = max(web_search_requests_count, 1)
                # Check content blocks (some models return content as list)
                if isinstance(content, list):
                    for block in content:
                        if isinstance(block, dict) and block.get("type") == "tool_use":
                            if "web_search" in block.get("name", ""):
                                web_search_invoked = True
                                web_search_requests_count = max(web_search_requests_count, 1)
        except (AttributeError, TypeError, KeyError):
            pass

    # Prompt preview (first 200 chars of user message)
    prompt_preview = None
    try:
        messages = request_payload.get("messages") or []
        for msg in reversed(messages):
            if isinstance(msg, dict) and msg.get("role") == "user":
                content = msg.get("content", "")
                if isinstance(content, str):
                    prompt_preview = content[:200]
                elif isinstance(content, list):
                    # Multi-part content
                    for part in content:
                        if isinstance(part, dict) and part.get("type") == "text":
                            prompt_preview = part.get("text", "")[:200]
                            break
                break
    except (AttributeError, TypeError):
        pass

    # Model from response (may differ from request)
    actual_model = model_name
    try:
        actual_model = response_body.get("model") or model_name
    except (AttributeError, TypeError):
        pass

    # Provider from response
    provider = "openrouter"

    return OpenRouterUsageRecord(
        ts=ts,
        agent_name=agent_name,
        tg_chat_id=tg_chat_id,
        tg_chat_name=tg_chat_name,
        tg_user=tg_user,
        model_name=actual_model,
        provider=provider,
        endpoint=endpoint,
        generation_id=generation_id,
        route_level=route_level,
        web_search_enabled=web_search_enabled,
        web_search_invoked=web_search_invoked,
        web_search_requests=web_search_requests_count,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        cost_usd=cost_usd,
        cost_source=cost_source,
        cached=cached,
        success=success,
        error_text=error_text,
        prompt_preview=prompt_preview,
    )


def _int(val) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return 0
