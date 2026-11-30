"""
Two-step action flow: propose (show exactly what would happen) then, on the
user's explicit confirmation, execute.  Every step is written to the audit log.
"""
import hashlib
import json
import logging

from rag_chatbot.agent.actions import (  # noqa: F401 — importing registers the actions
    jira_actions,
    notify,
    pending,
    servicenow_actions,
)
from rag_chatbot.agent.actions.policy import denial_reason, user_ref
from rag_chatbot.agent.actions.registry import ActionError, ActionResult, dispatch, get_action
from rag_chatbot.api.audit import log_action

_log = logging.getLogger(__name__)


def _redact(params: dict) -> dict:
    """Webhook URLs embed a secret — keep only the host in the audit log."""
    if "webhook_url" not in params:
        return params
    return params | {"webhook_url": notify.redact_url(params["webhook_url"])}


async def _audit(
    state, event: str, action: str, *, resource_id: str | None = None, **detail
) -> None:
    actor = state.get("actor") or {}
    uid = actor.get("id")
    if "params" in detail:
        detail["params"] = _redact(detail["params"])
    await log_action(
        org_id=state.get("org_id"),
        user_id=uid if isinstance(uid, int) else None,
        action=event,
        resource=action,
        resource_id=resource_id,
        detail={
            "actor": actor.get("email"),
            "actor_ref": user_ref(actor),
            "role": actor.get("role"),
            "embed": actor.get("is_embed", False),
            **detail,
        },
        ip=actor.get("ip"),
    )


def _ref(code: str) -> str:
    """Correlates a proposal with its outcome without logging the code itself."""
    return hashlib.sha256(code.encode()).hexdigest()[:12]


async def check_allowed(action: str, state) -> str | None:
    """Return a refusal message (and audit it) if the user may not run the action."""
    reason = denial_reason(
        action, state.get("actor"), state.get("org_id"), state.get("llm_config", {})
    )
    if reason:
        await _audit(state, "action_denied", action, reason=reason)
        return f"I didn't do anything. {reason}"
    return None


async def propose(action: str, params: dict, state) -> str:
    """Store the action and describe it; nothing external is changed here."""
    spec = get_action(action)
    try:
        clean, target = await spec.prepare(params, state)
    except ActionError as e:
        await _audit(state, "action_rejected", action, params=params, reason=str(e))
        return f"I didn't do anything. {e}"

    code = await pending.create(
        state["org_id"], user_ref(state["actor"]), action, clean, target
    )
    await _audit(
        state, "action_proposed", action, params=clean, target=target, request=_ref(code)
    )
    shown = json.dumps(clean, indent=2, ensure_ascii=False)
    return (
        "Nothing has been done yet. Please check this action:\n\n"
        f"Action: {spec.label} ({action})\n"
        f"Destination: {target}\n"
        f"Parameters:\n```json\n{shown}\n```\n\n"
        f"To run it, reply exactly: confirm {code}\n"
        f"The code works once and expires in {pending.TTL_SECONDS // 60} minutes. "
        "To cancel, ignore this message."
    )


async def confirm(code: str, state) -> tuple[str, ActionResult | None]:
    """Run a previously proposed action after re-checking permission and destination."""
    actor, org_id = state.get("actor"), state.get("org_id")
    ref = user_ref(actor) if actor else None
    item = await pending.consume(code, ref, org_id) if ref and org_id is not None else None
    if item is None:
        await _audit(state, "action_confirm_invalid", "unknown", request=_ref(code))
        return (
            "I didn't do anything. That confirmation code is invalid, expired or "
            "already used. Ask for the action again to get a new one.",
            None,
        )

    action, params = item["action"], item["params"]
    if refusal := await check_allowed(action, state):
        return refusal, None

    # Re-validate: the connector may have changed since the user saw the proposal.
    try:
        clean, target = await get_action(action).prepare(params, state)
    except ActionError as e:
        await _audit(state, "action_rejected", action, params=params, reason=str(e))
        return f"I didn't do anything. {e}", None
    if clean != params or target != item["target"]:
        await _audit(state, "action_rejected", action, params=params,
                     reason="destination or parameters changed")
        return (
            "I didn't do anything. The destination or parameters changed since you "
            "reviewed them. Please ask for the action again.",
            None,
        )

    # Record intent first: if it can't be audited, it doesn't run.
    try:
        await _audit(state, "action_confirmed", action, params=params, target=target,
                     request=_ref(code))
    except Exception:
        _log.exception("audit write failed; action %s not run", action)
        return "I didn't do anything. The action could not be written to the audit log.", None

    try:
        result = await dispatch(action, params, state)
    except Exception as e:
        _log.error("action %s raised %s", action, type(e).__name__)
        result = ActionResult(
            success=False,
            message=f"{type(e).__name__} while running the action; check the target system.",
        )

    try:
        await _audit(
            state,
            "action_succeeded" if result.success else "action_failed",
            action,
            resource_id=result.data.get("number") or result.data.get("key")
            or result.data.get("issue_key"),
            params=params, target=target, message=result.message, request=_ref(code),
        )
    except Exception:
        _log.exception("audit write failed after running action %s", action)

    if not result.success:
        return f"I wasn't able to complete that action: {result.message}", result
    link = result.data.get("link")
    return result.message + (f"\n\nLink: {link}" if link else ""), result
