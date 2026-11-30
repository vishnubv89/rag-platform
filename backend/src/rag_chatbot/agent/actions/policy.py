"""
Who may run which chat action.  Deny by default.
"""
# Raising a ticket is self-service; changing existing records or messaging
# shared channels is for admins.
_SELF_SERVICE = {"servicenow_create_incident", "jira_create_issue"}
_ADMIN_ONLY = {
    "servicenow_resolve_incident",
    "servicenow_create_change",
    "jira_triage_issue",
    "slack_send_message",
    "teams_send_message",
}
_ADMIN_ROLES = {"admin", "superadmin"}


def actor_from_user(user: dict, ip: str | None = None) -> dict:
    """Reduce a require_user() dict to what action checks and auditing need."""
    return {
        "id": user.get("id"),
        "email": user.get("email"),
        "role": user.get("role"),
        "org_id": user.get("org_id"),
        "is_embed": bool(user.get("is_embed")),
        "embed_key_id": user.get("embed_key_id"),
        "ip": ip,
    }


def user_ref(actor: dict) -> str | None:
    """Stable identity a pending action is bound to; None if there is none."""
    if actor.get("is_embed"):
        key = actor.get("embed_key_id")
        return f"embed:{key}" if key else None
    uid = actor.get("id")
    if uid is None or uid == "":
        return None
    # Local users have integer ids; SSO users carry the string "sub" claim.
    return f"user:{uid}" if isinstance(uid, int) else f"sso:{uid}"


def denial_reason(action: str, actor: dict | None, org_id: int | None, cfg: dict) -> str | None:
    """Return why the actor may not run the action, or None if they may."""
    if cfg.get("feature_actions") == "false":
        return "Actions are disabled for this organisation."
    if not actor or user_ref(actor) is None:
        return "Actions require a signed-in user."
    if action not in _SELF_SERVICE | _ADMIN_ONLY:
        return "Unknown action."

    if actor.get("is_embed"):
        if cfg.get("feature_widget_actions") != "true":
            return "Actions are not available in this chat widget."
        if action not in _SELF_SERVICE:
            return "This action is not available in the chat widget."
    else:
        allowed = _ADMIN_ROLES | ({"member"} if action in _SELF_SERVICE else set())
        if actor.get("role") not in allowed:
            return "Your role does not allow this action."

    if org_id is None:
        return "Actions require an organisation."
    if actor.get("role") != "superadmin" and actor.get("org_id") != org_id:
        return "You can only run actions for your own organisation."
    return None
