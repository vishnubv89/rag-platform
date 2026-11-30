"""
Authentication and tenant isolation for the public API in api/main.py.

Real routing and real require_user (local JWTs and embed tokens) against a
fake DB. The graph, LLM, retrieval and ingestion are stubbed, so nothing
leaves the process.
"""

import hashlib
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest

from rag_chatbot.api import main
from rag_chatbot.api.rate_limit import limiter
from rag_chatbot.auth.tokens import create_access_token
from rag_chatbot.config import settings
from rag_chatbot.db import connection

DEFAULT_ORG, ORG_A, ORG_B = 1, 2, 3

# id -> (role, org_id)
USERS = {
    10: ("member", ORG_A),
    11: ("member", ORG_A),
    12: ("admin", ORG_A),
    20: ("member", ORG_B),
    30: ("member", None),
    40: ("superadmin", None),
    41: ("superadmin", ORG_A),
}
EMBED_TOKENS = {"widget-a": ORG_A, "widget-no-org": None}


class FakeDB:
    def __init__(self):
        self.default_org = DEFAULT_ORG
        # log id -> owner; log 103 was written through the widget (no user)
        self.logs = {
            100: {"user_id": 10, "feedback": None},
            101: {"user_id": 20, "feedback": None},
            103: {"user_id": None, "feedback": None},
        }
        # doc id -> org
        self.docs = {1: ORG_A, 2: ORG_B, 3: None}
        self.topic_writes: list[int] = []
        self.config_reads: list[int] = []
        self.config: dict[int, dict[str, str]] = {}

    @asynccontextmanager
    async def acquire(self):
        yield self

    async def fetchrow(self, sql, *args):
        if "FROM users" in sql:
            role, org = USERS[args[0]]
            return {
                "id": args[0],
                "email": f"u{args[0]}@x.test",
                "name": "u",
                "role": role,
                "org_id": org,
                "is_active": True,
            }
        if "FROM chatbots" in sql:
            for token, org in EMBED_TOKENS.items():
                if args[0] == hashlib.sha256(token.encode()).hexdigest():
                    return {"id": 1, "org_id": org, "name": "bot", "system_instruction": ""}
            return None
        if "FROM api_keys" in sql:
            return None
        if "FROM documents" in sql:
            if args[0] not in self.docs:
                return None
            return {
                "id": args[0],
                "title": f"doc{args[0]}",
                "topics": None,
                "org_id": self.docs[args[0]],
            }
        raise AssertionError(sql)

    async def fetchval(self, sql, *args):
        if "FROM organizations" in sql:
            return self.default_org
        if sql.lstrip().startswith("UPDATE chat_logs"):
            value, log_id, *rest = args
            log = self.logs.get(log_id)
            if log is None:
                return None
            if "user_id" in sql:
                is_superadmin, user_id = rest
                # SQL semantics: NULL = NULL is not true
                owns = user_id is not None and log["user_id"] == user_id
                if not (is_superadmin or owns):
                    return None
            log["feedback"] = value
            return log_id
        if "INSERT INTO chat_logs" in sql:
            return 999
        raise AssertionError(sql)

    async def fetch(self, sql, *args):
        if "FROM app_config" in sql:
            self.config_reads.append(args[0])
            return [{"key": k, "value": v} for k, v in self.config.get(args[0], {}).items()]
        if "FROM chunks" in sql:
            return [{"text": "incident response runbook escalation incident response"}]
        raise AssertionError(sql)

    async def execute(self, sql, *args):
        if sql.lstrip().startswith("UPDATE documents"):
            self.topic_writes.append(args[1])


@pytest.fixture
def api(monkeypatch):
    db = FakeDB()
    calls = SimpleNamespace(graph=[], search=[], llm=[], ingest=[])

    monkeypatch.setattr(connection, "_pool", db)
    monkeypatch.setattr(limiter, "enabled", False)
    monkeypatch.setattr(main, "get_langfuse", lambda: None)
    monkeypatch.setattr(settings, "zitadel_issuer", "")

    final = {"answer": "ok", "source_chunk_ids": [], "sources": [], "loop_count": 0}

    class Graph:
        async def ainvoke(self, state):
            calls.graph.append(state)
            return final

        async def astream_events(self, state, version):
            calls.graph.append(state)
            yield {"event": "on_chain_end", "name": "LangGraph", "data": {"output": final}}

    async def search(query, top_k=5, org_id=None):
        calls.search.append(org_id)
        return []

    def generate(prompt, system, config):
        calls.llm.append(config)
        return '["q1", "q2", "q3"]'

    async def ingest_text(**kw):
        calls.ingest.append(kw)
        return {"doc_id": 7, "title": kw["title"], "chunks": 1}

    async def ingest_file(path, **kw):
        calls.ingest.append(kw)
        return {"doc_id": 8, "title": kw["title"], "chunks": 1}

    monkeypatch.setattr(main, "rag_graph", Graph())
    monkeypatch.setattr(main, "hybrid_search", search)
    monkeypatch.setattr(main, "llm_generate", generate)
    monkeypatch.setattr(main, "ingest_text", ingest_text)
    monkeypatch.setattr(main, "ingest_file", ingest_file)

    async def request(method, path, who=None, **kw):
        headers = {}
        if isinstance(who, int):
            role, org = USERS[who]
            headers["Authorization"] = f"Bearer {create_access_token(who, role, org)}"
        elif who:
            headers["X-Embed-Token"] = who
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        ) as client:
            return await client.request(method, path, headers=headers, **kw)

    return SimpleNamespace(db=db, calls=calls, request=request)


def _ingest_text(api, who, **extra):
    return api.request("POST", "/ingest/text", who, json={"title": "t", "text": "x"} | extra)


def _ingest_file(api, who, query=""):
    return api.request(
        "POST", f"/ingest/file{query}", who, files={"file": ("a.txt", b"hello", "text/plain")}
    )


INGEST = [_ingest_text, _ingest_file]


# ── (1) ingestion ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("ingest", INGEST)
async def test_ingest_requires_authentication(api, ingest):
    r = await ingest(api, None)
    assert r.status_code == 401
    assert api.calls.ingest == []


@pytest.mark.parametrize("ingest", INGEST)
@pytest.mark.parametrize("token", ["widget-a", "widget-no-org"])
async def test_ingest_rejects_widget_tokens(api, ingest, token):
    r = await ingest(api, token)
    assert r.status_code == 403
    assert api.calls.ingest == []


@pytest.mark.parametrize("ingest", INGEST)
async def test_ingest_stores_into_callers_org(api, ingest):
    r = await ingest(api, 10)
    assert r.status_code == 200, r.text
    assert api.calls.ingest[0]["org_id"] == ORG_A


async def test_ingest_cannot_target_another_org(api):
    for r in (
        await _ingest_text(api, 12, org_id=ORG_B),
        await _ingest_file(api, 12, f"?org_id={ORG_B}"),
    ):
        assert r.status_code == 403
    assert api.calls.ingest == []


async def test_ingest_denies_user_without_org(api):
    for ingest in INGEST:
        assert (await ingest(api, 30)).status_code == 403
    assert api.calls.ingest == []


@pytest.mark.parametrize("who", [40, 41])
async def test_superadmin_can_ingest_into_any_org(api, who):
    assert (await _ingest_text(api, who, org_id=ORG_B)).status_code == 200
    assert (await _ingest_file(api, who, f"?org_id={ORG_B}")).status_code == 200
    assert [c["org_id"] for c in api.calls.ingest] == [ORG_B, ORG_B]


async def test_superadmin_without_org_ingests_into_default(api):
    assert (await _ingest_file(api, 40)).status_code == 200
    assert api.calls.ingest[0]["org_id"] == DEFAULT_ORG


# ── (2) org_id on chat, suggest and follow-up ────────────────────────────────


async def _org_used(api, path, who, requested):
    """Call an org-scoped endpoint and return the org it actually worked on."""
    if path.startswith("/chat/") and path.endswith("followup"):
        body = {"messages": [{"role": "user", "content": "hi"}]}
    elif path == "/suggest":
        body = {"context": "draft"}
    else:
        body = {"message": "hi"}
    api.db.config_reads.clear()
    r = await api.request("POST", path, who, json=body | {"org_id": requested})
    assert r.status_code == 200, r.text
    used = set(api.db.config_reads)
    if path == "/suggest":
        used.add(api.calls.search[-1])
    elif path in ("/chat", "/chat/stream"):
        used.add(api.calls.graph[-1]["org_id"])
    assert len(used) == 1, used
    return used.pop()


ORG_ENDPOINTS = ["/chat", "/chat/stream", "/suggest", "/chat/followup"]


@pytest.mark.parametrize("path", ORG_ENDPOINTS)
@pytest.mark.parametrize(
    "who,expected",
    [
        (10, ORG_A),
        (12, ORG_A),  # org admins do not cross orgs either
        (30, DEFAULT_ORG),
        ("widget-a", ORG_A),
        ("widget-no-org", DEFAULT_ORG),
    ],
)
async def test_requested_org_is_ignored_for_non_superadmins(api, path, who, expected):
    assert await _org_used(api, path, who, ORG_B) == expected


@pytest.mark.parametrize("path", ORG_ENDPOINTS)
@pytest.mark.parametrize("who", [40, 41])
async def test_superadmin_can_select_org(api, path, who):
    assert await _org_used(api, path, who, ORG_B) == ORG_B


@pytest.mark.parametrize("path", ORG_ENDPOINTS)
async def test_superadmin_without_selection_uses_own_or_default_org(api, path):
    assert await _org_used(api, path, 40, None) == DEFAULT_ORG
    assert await _org_used(api, path, 41, None) == ORG_A


@pytest.mark.parametrize("path", ORG_ENDPOINTS)
async def test_no_resolvable_org_fails_closed(api, path):
    """With no org at all, retrieval would be unfiltered across every tenant."""
    api.db.default_org = None
    body = {"message": "hi", "context": "draft", "messages": [], "org_id": ORG_B}
    r = await api.request("POST", path, 30, json=body)
    assert r.status_code == 403
    assert api.calls.graph == api.calls.search == api.calls.llm == []


async def test_followup_feature_flag_cannot_be_bypassed(api):
    api.db.config[ORG_A] = {"feature_followup": "false"}
    for requested in (None, ORG_B):
        r = await api.request(
            "POST", "/chat/followup", 10, json={"messages": [], "org_id": requested}
        )
        assert r.json() == {"suggestions": []}
    assert api.calls.llm == []


# ── (3) feedback and topics ──────────────────────────────────────────────────


def _feedback(api, who, log_id):
    return api.request("POST", f"/chat/{log_id}/feedback", who, json={"value": -1})


async def test_feedback_on_own_log(api):
    assert (await _feedback(api, 10, 100)).status_code == 204
    assert api.db.logs[100]["feedback"] == -1


@pytest.mark.parametrize(
    "who,log_id",
    [
        (10, 101),  # other org
        (11, 100),  # same org, other user
        (12, 100),  # org admin, other user
        (10, 103),  # widget log has no owner
        ("widget-a", 100),
        ("widget-a", 103),
    ],
)
async def test_feedback_on_someone_elses_log_is_not_found(api, who, log_id):
    assert (await _feedback(api, who, log_id)).status_code == 404
    assert api.db.logs[log_id]["feedback"] is None


async def test_superadmin_can_give_feedback_on_any_log(api):
    for log_id in (101, 103):
        assert (await _feedback(api, 40, log_id)).status_code == 204


async def test_feedback_unknown_log(api):
    assert (await _feedback(api, 40, 12345)).status_code == 404


def _topics(api, who, doc_id):
    return api.request("GET", f"/docs/{doc_id}/topics", who)


@pytest.mark.parametrize("who,doc_id", [(10, 1), (20, 2), ("widget-a", 1), (40, 2), (40, 3)])
async def test_topics_allowed(api, who, doc_id):
    r = await _topics(api, who, doc_id)
    assert r.status_code == 200, r.text
    assert r.json()["title"] == f"doc{doc_id}"


@pytest.mark.parametrize(
    "who,doc_id",
    [(10, 2), (12, 2), (10, 3), (30, 1), (30, 3), ("widget-a", 2), ("widget-no-org", 3)],
)
async def test_topics_denied_across_orgs(api, who, doc_id):
    r = await _topics(api, who, doc_id)
    assert r.status_code == 403
    assert f"doc{doc_id}" not in r.text
    assert api.db.topic_writes == []


@pytest.mark.parametrize("path", ["/docs/1/topics"])
async def test_topics_requires_authentication(api, path):
    assert (await api.request("GET", path)).status_code == 401
