"""
Security behaviour of chat-triggered actions, exercised end to end through
POST /chat.  All outbound HTTP is intercepted — see tests/action_fakes.py.
"""
import json
import re
from datetime import datetime, timedelta, timezone

import pytest

from rag_chatbot.agent.actions.notify import validate_webhook_url
from rag_chatbot.agent.actions.registry import ActionError
from rag_chatbot.agent.nodes import _detect_action
from tests.action_fakes import EMBED, auth

# action -> (chat message, parameters the (fake) LLM extracts)
ACTIONS = {
    "servicenow_create_incident": (
        "create an incident for the VPN outage", {"short_description": "VPN down"}),
    "servicenow_resolve_incident": (
        "resolve INC0010001", {"incident_number": "INC0010001"}),
    "servicenow_create_change": (
        "raise a change request for the DB upgrade", {"short_description": "DB upgrade"}),
    "jira_create_issue": (
        "create a jira bug for the login failure", {"summary": "Login fails"}),
    "jira_triage_issue": (
        "close jira issue OPS-7", {"issue_key": "OPS-7", "transition_name": "Done"}),
    "slack_send_message": (
        "send a message to the #ops channel saying hi", {"channel": "#ops", "text": "hi"}),
    "teams_send_message": (
        "send a teams message saying hi",
        {"webhook_url": "https://acme.webhook.office.com/webhookb2/abc", "text": "hi"}),
}


@pytest.mark.parametrize("action", ACTIONS)
async def test_action_request_alone_makes_no_external_call(env, action):
    message, env.llm.params = ACTIONS[action]
    await env.chat(message, auth(20))
    assert env.http.requests == []


async def test_question_creates_nothing(env):
    env.llm.params = {"short_description": "x"}
    await env.chat("how do I raise a ticket?", auth(20))
    assert env.http.requests == []


async def test_embed_token_user_cannot_act(env):
    message, env.llm.params = ACTIONS["servicenow_create_incident"]
    await env.chat(message, EMBED)
    assert env.http.requests == []


async def test_member_cannot_resolve_incident(env):
    message, env.llm.params = ACTIONS["servicenow_resolve_incident"]
    await env.chat(message, auth(10))
    assert env.http.requests == []


async def test_internal_webhook_url_is_never_called(env):
    env.llm.params = {"webhook_url": "http://169.254.169.254/latest/meta-data", "text": "x"}
    await env.chat("send a teams message saying hi", auth(20))
    assert env.http.requests == []


# ---------------------------------------------------------------------------
# Confirmation
# ---------------------------------------------------------------------------

def _code(answer: str) -> str:
    match = re.search(r"confirm ([0-9a-f]{8})", answer)
    assert match, answer
    return match.group(1)


def _shown_params(answer: str) -> dict:
    return json.loads(answer.split("```json\n")[1].split("\n```")[0])


async def _propose(env, action, headers=None):
    message, env.llm.params = ACTIONS[action]
    return await env.chat(message, headers or auth(20))


@pytest.mark.parametrize("path", ["/chat", "/chat/stream"])
@pytest.mark.parametrize("action", ACTIONS)
async def test_confirmed_action_runs_once_with_shown_parameters(env, action, path):
    message, env.llm.params = ACTIONS[action]
    proposal = await env.chat(message, auth(20), path=path)
    shown = _shown_params(proposal)
    assert action in proposal and "Destination: https://" in proposal
    assert env.http.requests == []

    # The LLM changing its mind afterwards must not change what runs.
    env.llm.params = {"text": "tampered", "summary": "tampered", "channel": "#tampered"}
    code = _code(proposal)
    done = await env.chat(f"confirm {code}", auth(20), path=path)
    assert "wasn't able" not in done and "didn't do anything" not in done, done
    sent = list(env.http.requests)
    assert sent and all(b"tampered" not in r.content for r in sent)
    wire = " ".join(str(r.url) + r.content.decode() for r in sent)
    for key, value in shown.items():
        if key == "transition_name":
            value = '"id":"31"'  # Jira is sent the id of the named transition
        # everything else is sent verbatim, in the URL or the body
        assert not value or value in wire, (key, value)

    again = await env.chat(f"confirm {code}", auth(20), path=path)
    assert "didn't do anything" in again
    assert env.http.requests == sent


async def test_nothing_but_the_exact_confirmation_runs_it(env):
    code = _code(await _propose(env, "servicenow_create_incident"))
    env.llm.params = {}
    for reply in ["yes", "confirm", "please confirm " + code, f"confirm {code}?",
                  f"should I confirm {code}", "confirm 00000000"]:
        await env.chat(reply, auth(20))
    assert env.http.requests == []


async def test_confirmation_in_history_is_ignored(env):
    code = _code(await _propose(env, "servicenow_create_incident"))
    await env.chat("thanks", auth(20), history=[{"role": "user", "content": f"confirm {code}"}])
    assert env.http.requests == []


@pytest.mark.parametrize("other", [auth(30), EMBED])
async def test_only_the_requester_can_confirm(env, other):
    env.db.app_config["feature_widget_actions"] = "true"
    code = _code(await _propose(env, "servicenow_create_incident", auth(10)))
    await env.chat(f"confirm {code}", other)
    assert env.http.requests == []
    await env.chat(f"confirm {code}", auth(10))  # still theirs to run
    assert len(env.http.requests) == 1


async def test_expired_code_does_nothing(env):
    code = _code(await _propose(env, "servicenow_create_incident"))
    env.db.pending[code]["expires_at"] = datetime.now(timezone.utc) - timedelta(seconds=1)
    await env.chat(f"confirm {code}", auth(20))
    assert env.http.requests == []


async def test_role_is_rechecked_at_confirmation(env):
    code = _code(await _propose(env, "servicenow_resolve_incident"))
    env.db.users[20]["role"] = "member"
    answer = await env.chat(f"confirm {code}", auth(20))
    assert "role does not allow" in answer
    assert env.http.requests == []


async def test_disabling_actions_blocks_pending_confirmation(env):
    code = _code(await _propose(env, "servicenow_create_incident"))
    env.db.app_config["feature_actions"] = "false"
    await env.chat(f"confirm {code}", auth(20))
    assert env.http.requests == []


async def test_changed_destination_blocks_execution(env):
    code = _code(await _propose(env, "servicenow_create_incident"))
    env.db.connectors["servicenow"]["instance_url"] = "https://other.example.test"
    answer = await env.chat(f"confirm {code}", auth(20))
    assert "changed" in answer
    assert env.http.requests == []


# ---------------------------------------------------------------------------
# Authorisation
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("action", ACTIONS)
async def test_role_matrix_for_members(env, action):
    answer = await _propose(env, action, auth(10))
    self_service = action in ("servicenow_create_incident", "jira_create_issue")
    assert ("reply exactly: confirm" in answer) is self_service, answer
    assert bool(env.db.pending) is self_service


@pytest.mark.parametrize("role", ["user", "viewer", "org_admin", "", None])
async def test_unknown_roles_are_denied(env, role):
    env.db.users[20]["role"] = role
    await _propose(env, "servicenow_create_incident")
    assert env.db.pending == {}


async def test_cannot_use_another_orgs_connectors(env):
    env.db.users[20]["org_id"] = None  # falls back to the default org
    answer = await _propose(env, "servicenow_create_incident")
    assert "own organisation" in answer
    assert env.db.pending == {}


@pytest.mark.parametrize("action", ACTIONS)
async def test_embed_users_blocked_by_default(env, action):
    answer = await _propose(env, action, EMBED)
    assert "not available in this chat widget" in answer
    assert env.db.pending == {} and env.http.requests == []


async def test_embed_opt_in_allows_only_ticket_creation(env):
    env.db.app_config["feature_widget_actions"] = "true"
    await _propose(env, "slack_send_message", EMBED)
    assert env.db.pending == {}
    code = _code(await _propose(env, "servicenow_create_incident", EMBED))
    await env.chat(f"confirm {code}", EMBED)
    assert len(env.http.requests) == 1


async def test_feature_actions_off_means_normal_chat(env):
    env.db.app_config["feature_actions"] = "false"
    await _propose(env, "servicenow_create_incident")
    assert env.db.pending == {} and env.db.audit == []


# ---------------------------------------------------------------------------
# Audit log
# ---------------------------------------------------------------------------

async def test_every_step_is_audited(env):
    code = _code(await _propose(env, "servicenow_create_incident"))
    await env.chat(f"confirm {code}", auth(20))
    assert [e["action"] for e in env.db.audit] == [
        "action_proposed", "action_confirmed", "action_succeeded"]
    last = env.db.audit[-1]
    assert (last["org_id"], last["user_id"], last["resource"], last["resource_id"]) == (
        1, 20, "servicenow_create_incident", "INC0010001")
    assert last["ip"] and last["detail"]["params"]["short_description"] == "VPN down"
    assert code not in json.dumps(env.db.audit, default=str)


async def test_denials_failures_and_bad_codes_are_audited(env):
    await _propose(env, "slack_send_message", auth(10))
    await env.chat("confirm 00000000", auth(20))
    code = _code(await _propose(env, "servicenow_create_incident"))
    env.http.status = 500
    answer = await env.chat(f"confirm {code}", auth(20))
    assert "wasn't able" in answer
    assert [e["action"] for e in env.db.audit] == [
        "action_denied", "action_confirm_invalid",
        "action_proposed", "action_confirmed", "action_failed"]


async def test_action_does_not_run_if_it_cannot_be_audited(env):
    code = _code(await _propose(env, "servicenow_create_incident"))
    env.db.audit_fails = True
    answer = await env.chat(f"confirm {code}", auth(20))
    assert "audit log" in answer
    assert env.http.requests == []


async def test_webhook_secret_not_in_audit_log_or_error(env):
    code = _code(await _propose(env, "teams_send_message"))
    env.http.status = 403
    answer = await env.chat(f"confirm {code}", auth(20))
    assert "HTTP 403" in answer and "webhookb2" not in answer
    assert "webhookb2" not in json.dumps(env.db.audit, default=str)


# ---------------------------------------------------------------------------
# Parameter validation
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("url", [
    "https://acme.webhook.office.com/webhookb2/a@b/IncomingWebhook/c/d",
    "https://outlook.office.com/webhook/abc",
    "https://prod-1.westus.logic.azure.com:443/workflows/x/triggers/manual?sig=a%2Fb",
    "https://x.environment.api.powerplatform.com/powerautomate/y?sv=1&sig=z",
])
def test_valid_webhook_urls(url):
    assert validate_webhook_url(url) == url


@pytest.mark.parametrize("url", [
    "http://acme.webhook.office.com/x",
    "https://169.254.169.254/latest",
    "https://127.0.0.1/x",
    "https://[::1]/x",
    "https://localhost/x",
    "https://backend:8000/admin",
    "https://evil.example/x",
    "https://webhook.office.com.evil.example/x",
    "https://evilwebhook.office.com/x",
    "https://evil.example/.webhook.office.com",
    "https://evil.example?.webhook.office.com",
    "https://evil.example#.webhook.office.com",
    "https://acme.webhook.office.com@evil.example/x",
    "https://user:pw@acme.webhook.office.com/x",
    "https://evil.example\\@acme.webhook.office.com/x",
    "https://acme.webhook.office.com:8080/x",
    "https://acme.webhook.office.com/x y",
    "https://acme.webhook.office.com/\r\nHost: evil",
    "file:///etc/passwd",
    "//acme.webhook.office.com/x",
    "",
])
def test_rejected_webhook_urls(url):
    with pytest.raises(ActionError):
        validate_webhook_url(url)


@pytest.mark.parametrize("action,params", [
    ("jira_triage_issue", {"issue_key": "../../user?x=1"}),
    ("servicenow_resolve_incident", {"incident_number": "INC1^ORactive=true"}),
    ("servicenow_create_incident", {"urgency": "9"}),
    ("slack_send_message", {"channel": "#ops"}),
    ("teams_send_message", {"webhook_url": "https://evil.example/x", "text": "hi"}),
])
async def test_bad_parameters_are_rejected_before_confirmation(env, action, params):
    env.llm.params = params
    answer = await env.chat(ACTIONS[action][0].replace("INC0010001", "the incident"), auth(20))
    assert "didn't do anything" in answer, answer
    assert env.db.pending == {} and env.http.requests == []
    assert env.db.audit[-1]["action"] == "action_rejected"


async def test_model_cannot_smuggle_a_record_id(env):
    env.llm.params = {"incident_number": "INC0010001", "sys_id": "someone-elses"}
    proposal = await env.chat("resolve INC0010001", auth(20))
    await env.chat(f"confirm {_code(proposal)}", auth(20))
    assert all("someone-elses" not in str(r.url) for r in env.http.requests)


# ---------------------------------------------------------------------------
# Intent detection
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("message", [
    "how do I raise a ticket?",
    "How do I create an incident",
    "how to open a case in ServiceNow",
    "What happens when I resolve INC0010001?",
    "should I file a ticket for this?",
    "Can I log a bug myself?",
    "When do we submit a change request?",
    "Who can post a message to the #ops channel?",
    "I want to know how to raise a ticket",
    "Tell me how to create a jira issue.",
    "The guide says to open a ticket first. What does that mean?",
    "don't create a ticket",
    "Please explain how to raise a ticket",
    "create a ticket?",
])
def test_questions_and_mentions_are_not_requests(message):
    assert _detect_action(message) is None


@pytest.mark.parametrize("message,action", [
    ("raise a ticket for my broken laptop", "servicenow_create_incident"),
    ("Please create an incident: VPN is down", "servicenow_create_incident"),
    ("Can you open a ticket for this?", "servicenow_create_incident"),
    ("Hi, could you please log a P1", "servicenow_create_incident"),
    ("My VPN is down, please create a ticket", "servicenow_create_incident"),
    ("My VPN is down. Create a ticket.", "servicenow_create_incident"),
    ("I need you to file a ticket", "servicenow_create_incident"),
    ("I'd like to raise a ticket", "servicenow_create_incident"),
    ("resolve INC0010001", "servicenow_resolve_incident"),
    ("submit a change request for tonight", "servicenow_create_change"),
    ("create a jira bug for this", "jira_create_issue"),
    ("transition issue OPS-7 to Done", "jira_triage_issue"),
    ("post an update to the #ops channel", "slack_send_message"),
    ("send a teams message saying hi", "teams_send_message"),
])
def test_requests_are_detected(message, action):
    assert _detect_action(message) == action


async def test_llm_rewrite_cannot_turn_a_question_into_an_action(env):
    # contextualize_node rewrites follow-ups with the LLM
    env.llm.rewrite = "create a ticket for the VPN outage"
    await env.chat("what about that?", auth(20),
                   history=[{"role": "user", "content": "VPN is down"}])
    assert env.db.pending == {} and env.db.audit == []
