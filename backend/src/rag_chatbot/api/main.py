import asyncio
from contextlib import asynccontextmanager
import json
import logging
from pathlib import Path
import tempfile
import time
from uuid import UUID, uuid4

import httpx

_rag_log = logging.getLogger("rag_chatbot")
_rag_log.setLevel(logging.INFO)
if not _rag_log.handlers:
    _h = logging.StreamHandler()
    _h.setFormatter(logging.Formatter("%(levelname)s:%(name)s:%(message)s"))
    _rag_log.addHandler(_h)

from fastapi import FastAPI, Header, HTTPException, Query, Request, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from slowapi.errors import RateLimitExceeded

from rag_chatbot.api.rate_limit import limiter, rate_limit_exceeded_handler
from pydantic import BaseModel

from rag_chatbot.config import settings
from rag_chatbot.db.connection import run_schema, close_pool, get_pool
from rag_chatbot.agent.graph import rag_graph
from rag_chatbot.ingestion.pipeline import ingest_file, ingest_text
from rag_chatbot.api.admin_router import router as admin_router
from rag_chatbot.api.zitadel_enrich import router as enrich_router
from rag_chatbot.api.deps import assert_org_access, require_user, extract_zitadel_token
from rag_chatbot.auth.router import router as auth_router
from rag_chatbot.connectors.sync_engine import start_scheduler, stop_scheduler
from rag_chatbot.retrieval.vector_store import hybrid_search
from rag_chatbot.llm.client import generate as llm_generate
from rag_chatbot.observability import get_langfuse, init_datadog, init_otel


def _is_valid_uuid(value: str) -> bool:
    try:
        UUID(value)
        return True
    except (ValueError, AttributeError):
        return False


async def _effective_org_id(conn, user: dict, requested: int | None) -> int | None:
    """
    The org a request runs against.  Only superadmins may choose it; everyone
    else gets their own org, or the default org if they have none.
    """
    is_superadmin = user.get("role") == "superadmin"
    org_id = (
        (requested if is_superadmin else None)
        or user.get("org_id")
        or await conn.fetchval("SELECT id FROM organizations WHERE slug='default'")
    )
    # A missing org means "no tenant filter" downstream, so fail closed.
    if org_id is None and not is_superadmin:
        raise HTTPException(status_code=403, detail="No organisation available for this user")
    return org_id


async def _authorize_ingest(request: Request, requested: int | None) -> int | None:
    """Authenticate an ingestion request and return the org to store the document in."""
    user = await require_user(request)
    if user.get("id") is None:  # widget embed tokens are public, so read-only
        raise HTTPException(status_code=403, detail="Widget tokens cannot ingest documents")
    assert_org_access(user, requested or user.get("org_id"))
    pool = await get_pool()
    async with pool.acquire() as conn:
        return await _effective_org_id(conn, user, requested)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await run_schema()
    init_datadog()
    init_otel()
    start_scheduler()
    yield
    stop_scheduler()
    await close_pool()


app = FastAPI(
    title="Agentic RAG Chatbot",
    description="LangGraph + FastMCP + pgvector + Gemini",
    version="0.1.0",
    lifespan=lifespan,
)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, rate_limit_exceeded_handler)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth_router, prefix="/auth", tags=["auth"])
app.include_router(admin_router, prefix="/admin", tags=["admin"])
app.include_router(enrich_router)  # /internal/zitadel/enrich — internal only


# ---------------------------------------------------------------------------
# Request / Response schemas
# ---------------------------------------------------------------------------


class ChatRequest(BaseModel):
    message: str
    history: list[dict] = []
    org_id: int | None = None
    session_id: str | None = None


class ChatResponse(BaseModel):
    answer: str
    source_chunk_ids: list[int]
    sources: list[dict]
    loop_count: int
    session_id: str


class SuggestRequest(BaseModel):
    context: str
    org_id: int | None = None


class SuggestResponse(BaseModel):
    suggestion: str
    sources: list[dict]


class FollowUpRequest(BaseModel):
    messages: list[dict]
    org_id: int | None = None


class FollowUpResponse(BaseModel):
    suggestions: list[str]


class SpeakRequest(BaseModel):
    text: str


class IngestTextRequest(BaseModel):
    title: str
    text: str
    source: str = ""
    org_id: int | None = None


class IngestResponse(BaseModel):
    doc_id: int
    title: str
    chunks: int


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@app.post("/chat", response_model=ChatResponse)
@limiter.limit("20/minute")
async def chat(req: ChatRequest, request: Request):
    user = await require_user(request)
    try:
        session_id = str(UUID(req.session_id)) if req.session_id else str(uuid4())
    except ValueError:
        session_id = str(uuid4())
    messages = req.history + [{"role": "user", "content": req.message}]
    initial_state = {
        "messages": messages,
        "query": req.message,
        "retrieved_docs": [],
        "grading_passed": False,
        "loop_count": 0,
        "answer": "",
        "source_chunk_ids": [],
        "sources": [],
        "skip_retrieval": False,
        "kb_overview": False,
        "llm_config": {},
        "org_id": None,
        "user_zitadel_token": extract_zitadel_token(request),
        "action_intent": None,
        "action_params": {},
        "action_result": None,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "answer_type": "generator",
        "local_user_id": None,
        "system_instruction": user.get("system_instruction", ""),
    }
    pool = await get_pool()
    async with pool.acquire() as conn:
        org_id = await _effective_org_id(conn, user, req.org_id)
        rows = (
            await conn.fetch("SELECT key, value FROM app_config WHERE org_id=$1", org_id)
            if org_id
            else []
        )
    llm_config = {r["key"]: r["value"] for r in rows}

    lf = get_langfuse()

    t0 = time.monotonic()
    try:
        from langfuse._client.propagation import _propagate_attributes

        _state = initial_state | {
            "llm_config": llm_config,
            "org_id": org_id,
            "local_user_id": user.get("id"),
        }
        if lf:
            with _propagate_attributes(
                user_id=str(user.get("id")),
                session_id=session_id,
                tags=[f"org:{org_id}"] if org_id else [],
                metadata={"org_id": str(org_id)} if org_id else {},
            ):
                with lf.start_as_current_observation(
                    name="rag-chat",
                    as_type="chain",
                    input={"query": req.message},
                ) as trace:
                    final_state = await rag_graph.ainvoke(_state)
                    trace.update(output={"answer": final_state.get("answer", "")})
        else:
            final_state = await rag_graph.ainvoke(_state)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    latency_ms = int((time.monotonic() - t0) * 1000)

    async with pool.acquire() as conn:
        if org_id is not None:
            await conn.execute(
                """
                INSERT INTO chat_logs
                    (org_id, session_id, user_message, assistant_response,
                     source_chunk_ids, loop_count, latency_ms, user_id,
                     prompt_tokens, completion_tokens, answer_type)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)
                """,
                org_id,
                UUID(session_id),
                req.message,
                final_state["answer"],
                final_state["source_chunk_ids"],
                final_state["loop_count"],
                latency_ms,
                user["id"],
                final_state.get("prompt_tokens", 0),
                final_state.get("completion_tokens", 0),
                final_state.get("answer_type", "generator"),
            )

    return ChatResponse(
        answer=final_state["answer"],
        source_chunk_ids=final_state["source_chunk_ids"],
        sources=final_state.get("sources", []),
        loop_count=final_state["loop_count"],
        session_id=session_id,
    )


@app.post("/chat/stream")
@limiter.limit("20/minute")
async def chat_stream(req: ChatRequest, request: Request):
    user = await require_user(request)
    try:
        session_id = str(UUID(req.session_id)) if req.session_id else str(uuid4())
    except ValueError:
        session_id = str(uuid4())
    messages = req.history + [{"role": "user", "content": req.message}]

    pool = await get_pool()
    async with pool.acquire() as conn:
        org_id = await _effective_org_id(conn, user, req.org_id)
        rows = (
            await conn.fetch("SELECT key, value FROM app_config WHERE org_id=$1", org_id)
            if org_id
            else []
        )
    llm_config = {r["key"]: r["value"] for r in rows}

    initial_state = {
        "messages": messages,
        "query": req.message,
        "retrieved_docs": [],
        "grading_passed": False,
        "loop_count": 0,
        "answer": "",
        "source_chunk_ids": [],
        "sources": [],
        "skip_retrieval": False,
        "kb_overview": False,
        "llm_config": llm_config,
        "org_id": org_id,
        "user_zitadel_token": extract_zitadel_token(request),
        "action_intent": None,
        "action_params": {},
        "action_result": None,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "answer_type": "generator",
        "local_user_id": user.get("id"),
        "system_instruction": user.get("system_instruction", ""),
    }

    lf = get_langfuse()

    async def event_generator():
        from langfuse._client.propagation import _propagate_attributes

        t0 = time.monotonic()
        final_state: dict = {}
        lf_trace = None
        _prop_ctx = None
        if lf:
            _prop_ctx = _propagate_attributes(
                user_id=str(user.get("id")),
                session_id=session_id,
                tags=[f"org:{org_id}"] if org_id else [],
                metadata={"org_id": str(org_id)} if org_id else {},
            )
            _prop_ctx.__enter__()
            lf_trace = lf.start_observation(
                name="rag-chat-stream",
                as_type="chain",
                input={"query": req.message},
            )
        try:
            async for event in rag_graph.astream_events(initial_state, version="v2"):
                if event["event"] == "on_custom_event" and event["name"] == "stream_token":
                    token = event["data"].get("token", "")
                    if token:
                        yield f"data: {json.dumps({'type': 'token', 'content': token})}\n\n"
                elif event["event"] == "on_chain_end" and event["name"] == "LangGraph":
                    final_state = event["data"].get("output", {})
        except Exception as e:
            if lf_trace:
                lf_trace.end()
            if _prop_ctx:
                _prop_ctx.__exit__(None, None, None)
            yield f"data: {json.dumps({'type': 'error', 'message': str(e)})}\n\n"
            return

        if lf_trace:
            lf_trace.update(output={"answer": final_state.get("answer", "")})
            lf_trace.end()
        if _prop_ctx:
            _prop_ctx.__exit__(None, None, None)

        latency_ms = int((time.monotonic() - t0) * 1000)

        log_id: int | None = None
        async with pool.acquire() as conn:
            if org_id is not None:
                log_id = await conn.fetchval(
                    """
                    INSERT INTO chat_logs
                        (org_id, session_id, user_message, assistant_response,
                         source_chunk_ids, loop_count, latency_ms, user_id,
                         prompt_tokens, completion_tokens, answer_type)
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)
                    RETURNING id
                    """,
                    org_id,
                    UUID(session_id),
                    req.message,
                    final_state.get("answer", ""),
                    final_state.get("source_chunk_ids", []),
                    final_state.get("loop_count", 0),
                    latency_ms,
                    user["id"],
                    final_state.get("prompt_tokens", 0),
                    final_state.get("completion_tokens", 0),
                    final_state.get("answer_type", "generator"),
                )

        yield f"data: {json.dumps({'type': 'done', 'log_id': log_id, 'answer': final_state.get('answer', ''), 'source_chunk_ids': final_state.get('source_chunk_ids', []), 'sources': final_state.get('sources', []), 'loop_count': final_state.get('loop_count', 0), 'session_id': session_id})}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


class FeedbackRequest(BaseModel):
    value: int  # 1 = thumbs up, -1 = thumbs down


@app.post("/chat/{log_id}/feedback", status_code=204)
@limiter.limit("60/minute")
async def submit_feedback(log_id: int, req: FeedbackRequest, request: Request):
    user = await require_user(request)
    if req.value not in (1, -1):
        raise HTTPException(status_code=422, detail="value must be 1 or -1")
    pool = await get_pool()
    async with pool.acquire() as conn:
        # Users may rate only their own replies.  Someone else's log is
        # reported as missing so that ids cannot be probed.
        user_id = user.get("id")
        updated = await conn.fetchval(
            "UPDATE chat_logs SET feedback=$1 WHERE id=$2 AND ($3::boolean OR user_id=$4) "
            "RETURNING id",
            req.value,
            log_id,
            user.get("role") == "superadmin",
            user_id if isinstance(user_id, int) else None,
        )
    if updated is None:
        raise HTTPException(status_code=404, detail="Log not found")


_SUGGEST_SYSTEM = (
    "You are a writing assistant helping a user draft a document. "
    "Based on the writing context and the reference document chunks provided, "
    "suggest the next paragraph or section that naturally continues the document. "
    "Write in the same tone and style as the existing content. "
    "Use only facts from the reference chunks — do not invent information. "
    "Output only the suggested text, no preamble or explanation."
)


@app.post("/suggest", response_model=SuggestResponse)
@limiter.limit("30/minute")
async def suggest(req: SuggestRequest, request: Request):
    user = await require_user(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        org_id = await _effective_org_id(conn, user, req.org_id)
        rows = (
            await conn.fetch("SELECT key, value FROM app_config WHERE org_id=$1", org_id)
            if org_id
            else []
        )
    llm_config = {r["key"]: r["value"] for r in rows}

    if llm_config.get("feature_suggest") == "false":
        raise HTTPException(
            status_code=403, detail="Doc Creator suggestions are disabled for this organisation."
        )

    query = req.context[-800:].strip()
    try:
        docs = await hybrid_search(query, top_k=5, org_id=org_id)
    except Exception:
        docs = []

    if docs:
        context_block = "\n\n".join(f"[{d.get('doc_title', 'Unknown')}]\n{d['text']}" for d in docs)
        prompt = f"Document so far:\n{req.context}\n\nReference material:\n{context_block}"
    else:
        prompt = f"Document so far:\n{req.context}"

    loop = asyncio.get_running_loop()
    try:
        suggestion = await loop.run_in_executor(
            None, lambda: llm_generate(prompt, _SUGGEST_SYSTEM, llm_config)
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    sources = [
        {
            "doc_id": d["doc_id"],
            "doc_title": d.get("doc_title", ""),
            "doc_source": d.get("doc_source", ""),
        }
        for d in docs
    ]
    seen: set[int] = set()
    unique_sources = [s for s in sources if not (s["doc_id"] in seen or seen.add(s["doc_id"]))]  # type: ignore[func-returns-value]

    return SuggestResponse(suggestion=suggestion, sources=unique_sources)


_FOLLOWUP_SYSTEM = (
    "You generate concise follow-up questions for a conversation. "
    "Output ONLY a raw JSON array of exactly 3 short question strings. "
    "No markdown, no explanation, no preamble — just the JSON array."
)


@app.post("/chat/followup", response_model=FollowUpResponse)
@limiter.limit("60/minute")
async def chat_followup(req: FollowUpRequest, request: Request):
    user = await require_user(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        org_id = await _effective_org_id(conn, user, req.org_id)
        rows = await conn.fetch("SELECT key, value FROM app_config WHERE org_id=$1", org_id)
    if {r["key"]: r["value"] for r in rows}.get("feature_followup") == "false":
        return FollowUpResponse(suggestions=[])
    recent = req.messages[-6:]
    history = "\n".join(f"{m['role'].upper()}: {str(m.get('content', ''))[:400]}" for m in recent)
    prompt = (
        f"Conversation so far:\n{history}\n\n"
        "Generate 3 natural follow-up questions the user might want to ask next. "
        "Make them specific to what was discussed, not generic."
    )
    loop = asyncio.get_running_loop()
    try:
        # Always use Gemini for suggestions — fast, lightweight, unaffected
        # by the org's primary LLM provider setting or its credit balance.
        raw = await loop.run_in_executor(
            None, lambda: llm_generate(prompt, _FOLLOWUP_SYSTEM, {"llm_provider": "gemini"})
        )
        start, end = raw.index("["), raw.rindex("]") + 1
        suggestions = json.loads(raw[start:end])[:3]
        suggestions = [s for s in suggestions if isinstance(s, str)]
    except Exception:
        suggestions = []
    return FollowUpResponse(suggestions=suggestions)


@app.get("/chat/sessions")
@limiter.limit("60/minute")
async def list_sessions(request: Request):
    user = await require_user(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT session_id,
                   MIN(user_message)           AS preview,
                   COUNT(*)                    AS message_count,
                   MAX(created_at)             AS last_active
            FROM chat_logs
            WHERE user_id = $1
            GROUP BY session_id
            ORDER BY last_active DESC
            LIMIT 50
            """,
            user["id"],
        )
    return {
        "sessions": [
            {
                "session_id": str(r["session_id"]),
                "preview": (r["preview"] or "")[:80],
                "message_count": r["message_count"],
                "last_active": r["last_active"].isoformat(),
            }
            for r in rows
        ]
    }


@app.get("/chat/sessions/{session_id}")
@limiter.limit("60/minute")
async def get_session(session_id: str, request: Request):
    user = await require_user(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, user_message, assistant_response,
                   source_chunk_ids, feedback, created_at
            FROM chat_logs
            WHERE session_id = $1 AND user_id = $2
            ORDER BY created_at ASC
            """,
            UUID(session_id),
            user["id"],
        )
    messages = []
    for r in rows:
        messages.append(
            {
                "role": "user",
                "content": r["user_message"],
                "log_id": None,
                "source_chunk_ids": [],
                "sources": [],
                "feedback": None,
                "timestamp": r["created_at"].isoformat(),
            }
        )
        messages.append(
            {
                "role": "assistant",
                "content": r["assistant_response"],
                "log_id": r["id"],
                "source_chunk_ids": list(r["source_chunk_ids"] or []),
                "sources": [],
                "feedback": r["feedback"],
                "timestamp": r["created_at"].isoformat(),
            }
        )
    return {"session_id": session_id, "messages": messages}


@app.post("/ingest/text", response_model=IngestResponse)
async def ingest_text_endpoint(req: IngestTextRequest, request: Request):
    org_id = await _authorize_ingest(request, req.org_id)
    try:
        result = await ingest_text(text=req.text, title=req.title, source=req.source, org_id=org_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return IngestResponse(**result)


@app.post("/ingest/file", response_model=IngestResponse)
async def ingest_file_endpoint(
    request: Request,
    file: UploadFile = File(...),
    org_id: int | None = Query(None),
):
    org_id = await _authorize_ingest(request, org_id)
    suffix = Path(file.filename or "upload").suffix or ".txt"
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
        tmp.write(await file.read())
        tmp_path = tmp.name
    try:
        result = await ingest_file(tmp_path, title=file.filename, org_id=org_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        Path(tmp_path).unlink(missing_ok=True)
    return IngestResponse(**result)


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/widget/config")
async def widget_config(
    org_id: int | None = None,
    x_embed_token: str = Header(default="", alias="X-Embed-Token"),
):
    """Public endpoint — returns only display-safe config for the embeddable widget."""
    pool = await get_pool()
    import hashlib as _hl

    if x_embed_token:
        key_hash = _hl.sha256(x_embed_token.encode()).hexdigest()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """SELECT name, welcome_message, accent_color, position, org_id
                   FROM chatbots WHERE key_hash=$1 AND is_active=TRUE""",
                key_hash,
            )
        if row:
            return {
                "chatbot_name": row["name"],
                "welcome_message": row["welcome_message"] or "",
                "accent_color": row["accent_color"],
                "position": row["position"],
                "org_id": row["org_id"],
            }

    async with pool.acquire() as conn:
        if org_id is None:
            org_id = await conn.fetchval("SELECT id FROM organizations WHERE slug='default'")
        rows = await conn.fetch("SELECT key, value FROM app_config WHERE org_id=$1", org_id)
    cfg = {r["key"]: r["value"] for r in rows}
    return {
        "chatbot_name": cfg.get("chatbot_name", "Knowledge Mesh"),
        "welcome_message": "",
        "accent_color": "#D85A30",
        "position": "bottom-right",
        "org_id": org_id,
    }


# ── Voice — thin proxies to the self-hosted STT/TTS services ─────────────────
# No LLM involved on this path: transcribe just returns text for the caller to
# feed into the existing /chat or /chat/stream endpoints, and speak just turns
# a finished answer into audio. Both no-op with a clear error if the voice
# services aren't configured (STT_URL/TTS_URL unset), so voice stays fully
# optional without breaking anything when it's not deployed.


@app.post("/voice/transcribe")
@limiter.limit("30/minute")
async def voice_transcribe(request: Request, file: UploadFile = File(...)):
    await require_user(request)
    if not settings.stt_url:
        raise HTTPException(
            status_code=503, detail="Voice input is not configured for this deployment."
        )

    audio = await file.read()
    upload = (file.filename or "audio.webm", audio, file.content_type or "audio/webm")
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                f"{settings.stt_url}/transcribe",
                files={"file": upload},
            )
        resp.raise_for_status()
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"Transcription service unavailable: {e}")

    return resp.json()


@app.post("/voice/speak")
@limiter.limit("30/minute")
async def voice_speak(request: Request, req: SpeakRequest):
    await require_user(request)
    if not settings.tts_url:
        raise HTTPException(
            status_code=503, detail="Voice output is not configured for this deployment."
        )

    try:
        client = httpx.AsyncClient(timeout=30.0)
        resp = await client.post(f"{settings.tts_url}/speak", json={"text": req.text})
        resp.raise_for_status()
    except httpx.HTTPError as e:
        await client.aclose()
        raise HTTPException(status_code=502, detail=f"Speech service unavailable: {e}")

    async def stream_and_close():
        try:
            async for chunk in resp.aiter_bytes():
                yield chunk
        finally:
            await client.aclose()

    return StreamingResponse(stream_and_close(), media_type="audio/wav")


# ── Document topics (user-facing, cached) ────────────────────────────────────

_TOPIC_COLORS = [
    "#4dabf7",
    "#69db7c",
    "#ffa94d",
    "#da77f2",
    "#ff6b6b",
    "#38d9a9",
    "#ffd43b",
    "#a9e34b",
]

_STOP = frozenset(
    "a an the and or but in on at to of for is are was were be been being "
    "have has had do does did will would could should may might shall can "
    "with by from as into through during before after above below between "
    "this that these those it its we they them their he she him her "
    "i me my you your we our us not no nor so yet both either neither "
    "just also only then than when where which who whom what how "
    "all any each few more most other some such no nor not only own "
    "same so than too very s t can will just don should now d ll m o re ve "
    "figure table section et al e g i e vs".split()
)


def _keyword_topics(chunks: list[str], n_topics: int = 7) -> list[dict]:
    import re
    from collections import Counter

    all_text = " ".join(chunks).lower()
    words = re.findall(r"[a-z][a-z\-]{2,}", all_text)
    words = [w for w in words if w not in _STOP and len(w) > 3]
    uni = Counter(words)
    bi = Counter(
        f"{words[i]} {words[i + 1]}"
        for i in range(len(words) - 1)
        if words[i] not in _STOP and words[i + 1] not in _STOP
    )
    seen: set[str] = set()
    topics: list[dict] = []
    for phrase, _ in bi.most_common(n_topics * 2):
        if len(topics) >= n_topics:
            break
        w1, w2 = phrase.split()
        if w1 in seen or w2 in seen:
            continue
        seen.update([w1, w2])
        subs = [w for w, _ in uni.most_common(50) if w not in seen and w not in {w1, w2}][:3]
        seen.update(subs)
        topics.append({"label": phrase.title(), "subtopics": [s.capitalize() for s in subs]})
    return topics


@app.get("/docs/{doc_id}/topics")
@limiter.limit("30/minute")
async def get_doc_topics(request: Request, doc_id: int):
    """
    Return (or lazily compute) topic clusters for a document.
    Results are cached in documents.topics — keyword extraction runs when
    the column is NULL.  No LLM call is made from this endpoint.
    """
    user = await require_user(request)
    pool = await get_pool()

    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, title, topics, org_id FROM documents WHERE id=$1", doc_id
        )
    if not row:
        raise HTTPException(status_code=404, detail="Document not found")
    assert_org_access(user, row["org_id"])

    if row["topics"] is not None:
        raw = row["topics"] if isinstance(row["topics"], list) else json.loads(row["topics"])
    else:
        # Compute via keyword extraction and cache
        async with pool.acquire() as conn:
            chunks = await conn.fetch(
                "SELECT text FROM chunks WHERE doc_id=$1 ORDER BY chunk_index LIMIT 30",
                doc_id,
            )
        if not chunks:
            return {"doc_id": doc_id, "title": row["title"], "topics": []}

        raw = _keyword_topics([c["text"] for c in chunks])
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE documents SET topics=$1 WHERE id=$2",
                json.dumps(raw),
                doc_id,
            )

    topics = [{**t, "color": _TOPIC_COLORS[i % len(_TOPIC_COLORS)]} for i, t in enumerate(raw)]
    return {"doc_id": doc_id, "title": row["title"], "topics": topics}
