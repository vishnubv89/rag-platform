"""
In-memory stand-ins for the database, the LLM and outbound HTTP, used by the
action security tests.  Nothing here ever opens a network connection.
"""
import hashlib
import json
from datetime import datetime, timedelta, timezone

import httpx

from rag_chatbot.auth.tokens import create_access_token

ORG_ID = 1
EMBED_TOKEN = "km_test_embed_token"
USERS = {
    10: {"id": 10, "email": "member@example.test", "name": "Member", "role": "member"},
    20: {"id": 20, "email": "admin@example.test", "name": "Admin", "role": "admin"},
    30: {"id": 30, "email": "member2@example.test", "name": "Member Two", "role": "member"},
}
CONNECTORS = {
    "servicenow": {"instance_url": "https://snow.example.test", "username": "u", "password": "p"},
    "jira": {
        "base_url": "https://jira.example.test", "username": "u",
        "api_token": "t", "project_key": "OPS",
    },
}


class FakeDB:
    """Implements the handful of queries the chat + action paths issue."""

    def __init__(self):
        self.app_config: dict[str, str] = {}
        self.pending: dict[str, dict] = {}
        self.audit: list[dict] = []
        self.audit_fails = False
        self.connectors = {k: dict(v) for k, v in CONNECTORS.items()}
        self.users = {k: dict(v, org_id=ORG_ID, is_active=True) for k, v in USERS.items()}

    # asyncpg pool protocol
    def acquire(self):
        db = self

        class _Ctx:
            async def __aenter__(self):
                return db

            async def __aexit__(self, *exc):
                return False

        return _Ctx()

    async def fetch(self, sql, *args):
        if "FROM app_config" in sql:
            return [{"key": k, "value": v} for k, v in self.app_config.items()]
        return []

    async def fetchval(self, sql, *args):
        if "FROM organizations" in sql:
            return ORG_ID
        if "INSERT INTO chat_logs" in sql:
            return 1
        return None

    async def fetchrow(self, sql, *args):
        if "FROM users" in sql:
            return self.users.get(args[0])
        if "FROM chatbots" in sql:
            if args[0] == hashlib.sha256(EMBED_TOKEN.encode()).hexdigest():
                return {"id": 5, "org_id": ORG_ID, "name": "Widget bot", "system_instruction": ""}
            return None
        if "FROM connectors" in sql:
            kind = "jira" if "'jira'" in sql else "servicenow"
            cfg = self.connectors.get(kind)
            return {"config": json.dumps(cfg)} if cfg else None
        if "pending_actions" in sql:
            code, user_ref, org_id = args
            row = self.pending.get(code)
            if (
                row is None or row["user_ref"] != user_ref or row["org_id"] != org_id
                or row["expires_at"] <= datetime.now(timezone.utc)
            ):
                return None
            del self.pending[code]
            return row
        return None

    async def execute(self, sql, *args):
        if "INSERT INTO audit_logs" in sql:
            if self.audit_fails:
                raise RuntimeError("audit table unavailable")
            keys = ("org_id", "user_id", "action", "resource", "resource_id", "detail", "ip")
            entry = dict(zip(keys, args))
            entry["detail"] = json.loads(entry["detail"])
            self.audit.append(entry)
        elif "INSERT INTO pending_actions" in sql:
            code, org_id, user_ref, action_type, params, target, ttl = args
            self.pending[code] = {
                "org_id": org_id, "user_ref": user_ref, "action_type": action_type,
                "params": params, "target": target,
                "expires_at": datetime.now(timezone.utc) + timedelta(seconds=ttl),
            }


class HTTPRecorder:
    """Replaces httpx's real network transport; records requests and fakes replies."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.status = 200

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        host, path = request.url.host, request.url.path
        if self.status >= 400:
            return httpx.Response(self.status, request=request)
        if host == "slack.com":
            body = {"ok": True, "ts": "1.2", "channel": "C1"}
        elif path.endswith("/transitions"):
            body = {"transitions": [{"id": "31", "name": "Done"}]}
        elif "jira" in host:
            body = {"key": "OPS-1", "id": "1000"}
        elif request.method == "GET":
            body = {"result": [{"sys_id": "abc", "number": "INC0010001"}]}
        else:
            body = {"result": {"number": "INC0010001", "sys_id": "abc"}}
        return httpx.Response(200, json=body, request=request)


def auth(user_id: int) -> dict:
    user = USERS[user_id]
    return {"Authorization": f"Bearer {create_access_token(user_id, user['role'], ORG_ID)}"}


EMBED = {"X-Embed-Token": EMBED_TOKEN}
