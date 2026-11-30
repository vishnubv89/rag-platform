"""
Pytest configuration for the unit-test suite.

Sets required environment variables before any module-level code runs so
that pydantic-settings' Settings() construction succeeds without a real
.env file or live credentials.  These dummy values are overridden by the
autouse fixtures in individual test modules where needed.
"""
import os

import pytest

# Set required fields before any rag_chatbot module is imported
os.environ.setdefault("GEMINI_API_KEY", "test-gemini-key")
os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost/test")



@pytest.fixture
def env(monkeypatch):
    """Full /chat stack with fake DB, fake LLM and intercepted outbound HTTP."""
    import json
    from types import SimpleNamespace

    import httpx

    from rag_chatbot.agent import nodes
    from rag_chatbot.api.main import app
    from rag_chatbot.api.rate_limit import limiter
    from rag_chatbot.config import settings
    from rag_chatbot.db import connection
    from tests.action_fakes import FakeDB, HTTPRecorder

    db, http, llm = FakeDB(), HTTPRecorder(), SimpleNamespace(params={}, rewrite=None)

    monkeypatch.setattr(connection, "_pool", db)
    monkeypatch.setattr(limiter, "enabled", False)
    monkeypatch.setattr(settings, "slack_bot_token", "xoxb-test")
    monkeypatch.setattr(settings, "langfuse_secret_key", "")

    async def _send(_transport, request):
        return await http.handle(request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _send)

    async def _search(*a, **k):
        return []

    monkeypatch.setattr(nodes, "hybrid_search", _search)
    monkeypatch.setattr(
        nodes, "_generate", lambda *a, **k: llm.rewrite or json.dumps(llm.params))
    monkeypatch.setattr(nodes, "_generate_with_usage", lambda *a, **k: ("[]", 0, 0))
    monkeypatch.setattr(nodes, "_stream_generate", lambda *a, **k: iter(["ok"]))

    async def chat(message, headers, path="/chat", history=None):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            r = await client.post(
                path, json={"message": message, "history": history or []}, headers=headers
            )
        r.raise_for_status()
        if path == "/chat":
            return r.json()["answer"]
        events = [json.loads(f[6:]) for f in r.text.split("\n\n") if f.startswith("data: ")]
        assert events[-1]["type"] == "done", events
        streamed = "".join(e["content"] for e in events if e["type"] == "token")
        assert streamed == events[-1]["answer"]
        return streamed

    return SimpleNamespace(db=db, http=http, llm=llm, chat=chat)
