"""
Server-side store of actions awaiting confirmation.

The client only ever holds the code, so it cannot alter what will be run.
"""
import json
import secrets

from rag_chatbot.db.connection import get_pool

TTL_SECONDS = 600


async def create(org_id: int, user_ref: str, action: str, params: dict, target: str) -> str:
    code = secrets.token_hex(4)
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM pending_actions WHERE expires_at <= now()")
        await conn.execute(
            """INSERT INTO pending_actions
                   (code, org_id, user_ref, action_type, params, target, expires_at)
               VALUES ($1, $2, $3, $4, $5::jsonb, $6, now() + make_interval(secs => $7))""",
            code, org_id, user_ref, action, json.dumps(params), target, TTL_SECONDS,
        )
    return code


async def consume(code: str, user_ref: str, org_id: int) -> dict | None:
    """Atomically claim a pending action, so a code works at most once."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """DELETE FROM pending_actions
               WHERE code = $1 AND user_ref = $2 AND org_id = $3 AND expires_at > now()
               RETURNING action_type, params, target""",
            code, user_ref, org_id,
        )
    if row is None:
        return None
    params = row["params"]
    return {
        "action": row["action_type"],
        "params": params if isinstance(params, dict) else json.loads(params),
        "target": row["target"],
    }
