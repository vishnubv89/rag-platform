"""
Notification action tools — send messages to Slack and Microsoft Teams.
"""
import re

import httpx

from rag_chatbot.config import settings
from rag_chatbot.agent.actions.registry import (
    ActionError,
    ActionResult,
    register_action,
    text_param,
)

# Hosts Microsoft issues Teams incoming-webhook / Workflows URLs on.
_WEBHOOK_HOSTS = {"outlook.office.com", "outlook.office365.com"}
_WEBHOOK_SUFFIXES = (".webhook.office.com", ".logic.azure.com", ".api.powerplatform.com")


def validate_webhook_url(url: str) -> str:
    """
    Accept only https URLs on Microsoft webhook hosts, so a chat message cannot
    make the backend call internal or arbitrary servers (SSRF / data exfiltration).
    """
    error = ActionError(
        "webhook_url must be an https Microsoft Teams webhook URL "
        "(webhook.office.com, outlook.office.com, logic.azure.com or api.powerplatform.com)."
    )
    # Printable ASCII only, no backslashes: avoids URL-parser ambiguities.
    if not isinstance(url, str) or len(url) > 2048 or not re.fullmatch(r"[!-\[\]-~]+", url):
        raise error
    try:
        # Parsed with the same library that sends the request.
        parsed = httpx.URL(url)
        host = parsed.host
        ok = (
            parsed.scheme == "https"
            and not parsed.userinfo
            and parsed.port in (None, 443)
            and re.fullmatch(r"[a-z0-9.-]+", host) is not None
            and (host in _WEBHOOK_HOSTS or host.endswith(_WEBHOOK_SUFFIXES))
        )
    except (httpx.InvalidURL, ValueError):
        raise error
    if not ok:
        raise error
    return url


def redact_url(url) -> str:
    """Scheme and host only — webhook paths and query strings are secrets."""
    try:
        parsed = httpx.URL(str(url))
        return f"{parsed.scheme}://{parsed.host}/…"
    except (httpx.InvalidURL, ValueError):
        return "(invalid URL)"


async def _prepare_slack(params: dict, state) -> tuple[dict, str]:
    if not settings.slack_bot_token:
        raise ActionError("Slack bot token not configured.")
    clean = {
        "channel": text_param(
            params, "channel", required=True, pattern=r"[#@]?[A-Za-z0-9._-]{1,80}"),
        "text": text_param(params, "text", required=True),
    }
    thread_ts = text_param(params, "thread_ts", pattern=r"\d+\.\d+")
    if thread_ts:
        clean["thread_ts"] = thread_ts
    return clean, "https://slack.com"


async def _prepare_teams(params: dict, state) -> tuple[dict, str]:
    url = validate_webhook_url(text_param(params, "webhook_url", required=True, max_len=2048))
    return {
        "webhook_url": url,
        "title": text_param(params, "title", "Notification", max_len=200),
        "text": text_param(params, "text", required=True),
    }, f"https://{httpx.URL(url).host}"


@register_action("slack_send_message", label="Send a Slack message", prepare=_prepare_slack)
async def send_slack_message(params: dict, state) -> ActionResult:
    """
    Send a message to a Slack channel.
    params: {channel, text, thread_ts? (optional, for threading)}
    """
    token = settings.slack_bot_token
    if not token:
        return ActionResult(success=False, message="Slack bot token not configured.")

    channel = params.get("channel", "")
    text = params.get("text", "")
    if not channel or not text:
        return ActionResult(success=False, message="channel and text are required.")

    payload: dict = {"channel": channel, "text": text}
    if params.get("thread_ts"):
        payload["thread_ts"] = params["thread_ts"]

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(
                "https://slack.com/api/chat.postMessage",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                json=payload,
            )
        data = r.json()
        if not data.get("ok"):
            return ActionResult(success=False, message=f"Slack error: {data.get('error', 'unknown')}")
        return ActionResult(
            success=True,
            message=f"Message sent to {channel}.",
            data={"ts": data.get("ts"), "channel": data.get("channel")},
        )
    except Exception as e:
        return ActionResult(success=False, message=f"Failed to send Slack message: {e}")


@register_action(
    "teams_send_message", label="Send a Microsoft Teams message", prepare=_prepare_teams
)
async def send_teams_message(params: dict, state) -> ActionResult:
    """
    Send a message to a Microsoft Teams channel via incoming webhook.
    params: {webhook_url, text, title?}
    """
    webhook_url = params.get("webhook_url", "")
    text = params.get("text", "")
    if not webhook_url or not text:
        return ActionResult(success=False, message="webhook_url and text are required.")

    try:
        validate_webhook_url(webhook_url)
    except ActionError as e:
        return ActionResult(success=False, message=str(e))

    payload = {
        "@type": "MessageCard",
        "@context": "http://schema.org/extensions",
        "themeColor": "0076D7",
        "summary": params.get("title", "RAG Agent Notification"),
        "sections": [{"activityTitle": params.get("title", "Notification"), "activityText": text}],
    }

    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
            r = await client.post(webhook_url, json=payload)
            r.raise_for_status()
        return ActionResult(success=True, message="Teams message sent.", data={})
    except httpx.HTTPStatusError as e:
        # str(e) would echo the secret webhook URL
        return ActionResult(
            success=False, message=f"Teams webhook returned HTTP {e.response.status_code}.")
    except Exception as e:
        return ActionResult(
            success=False, message=f"Failed to send Teams message: {type(e).__name__}")
