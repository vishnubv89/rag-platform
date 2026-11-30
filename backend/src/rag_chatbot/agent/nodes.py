"""
LangGraph node functions for the Agentic RAG loop.

Flow: contextualize → intent → retriever → grader → generator
                             ↘ rewriter → retriever (loop, max grader_max_loops)
      intent (greeting)      → generator  (skip retrieval entirely)

contextualize_node rewrites follow-up questions into standalone questions using
prior conversation history so that all downstream nodes receive a self-contained query.
"""
import asyncio
import json
import logging
import re

from langchain_core.callbacks import adispatch_custom_event
from langchain_core.runnables import RunnableConfig

from rag_chatbot.db.connection import get_pool
from rag_chatbot.llm.client import (
    generate as _generate,
    generate_with_usage as _generate_with_usage,
    stream_generate as _stream_generate,
)
from rag_chatbot.retrieval.vector_store import hybrid_search
from rag_chatbot.connectors.snow_token_exchange import exchange_for_snow_token, snow_kb_search
from rag_chatbot.agent.state import AgentState

_log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Contextualize — rewrite follow-up questions as standalone questions
# ---------------------------------------------------------------------------

_CONTEXTUALIZE_SYSTEM = (
    "Given a conversation history and a follow-up question, rewrite the follow-up "
    "as a fully standalone question that contains all necessary context from the history. "
    "If the follow-up is already standalone and does not reference anything from prior turns, "
    "return it unchanged. Respond with ONLY the rewritten question — no explanation, "
    "no preamble, no quotes."
)


async def contextualize_node(state: AgentState) -> dict:
    """Rewrite follow-up questions to be standalone using conversation history.

    First turn: no-op — just sets query from the raw message.
    Subsequent turns: uses an LLM to resolve references like 'tell me more about that'
    or 'what does step 2 mean?' into a fully self-contained question.
    """
    messages = state["messages"]
    current_query = messages[-1]["content"].strip()

    # First message — nothing to contextualize against.
    # Action confirmations are matched literally, so never rewrite them.
    if len(messages) <= 1 or _CONFIRM_RE.match(current_query):
        return {"query": current_query}

    # Build history from the last 6 prior messages (up to 3 exchanges)
    prior_messages = messages[:-1][-6:]
    history = "\n".join(
        f"{'User' if m['role'] == 'user' else 'Assistant'}: {m['content']}"
        for m in prior_messages
    )

    prompt = (
        f"Conversation history:\n{history}\n\n"
        f"Follow-up question: {current_query}\n\n"
        "Standalone question:"
    )

    cfg = state.get("llm_config", {})
    loop = asyncio.get_running_loop()
    standalone = await loop.run_in_executor(
        None, lambda: _generate(prompt, _CONTEXTUALIZE_SYSTEM, cfg)
    )
    return {"query": standalone.strip()}


# ---------------------------------------------------------------------------
# Intent — lightweight keyword check, no LLM call
# ---------------------------------------------------------------------------

_KB_OVERVIEW_RE = re.compile(
    r"(summarize|summary|list|overview|what.*(document|topic|know|cover|help)|"
    r"show.*document|what.*knowledge.base|what.*in.*kb|what.*can.*you.*help)",
    re.IGNORECASE,
)

_CHITCHAT_RE = re.compile(
    r"^\s*(hi+|hello+|hey+|howdy|greetings|good\s*(morning|afternoon|evening|day)|"
    r"what'?s\s+up|sup|yo+|hiya|how\s+are\s+you|how\s+do\s+you\s+do|nice\s+to\s+meet\s+you|"
    r"thanks?(\s+you)?|thank\s+you|bye+|goodbye|see\s+you|take\s+care|"
    r"who\s+are\s+you|what\s+are\s+you|what\s+can\s+you\s+do)\W*$",
    re.IGNORECASE,
)

_ACTION_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("servicenow_create_incident", re.compile(
        r"(create|file|open|raise|log)\s+(an?\s+)?(incident|ticket|case|outage|p[1-4])",
        re.IGNORECASE
    )),
    ("servicenow_resolve_incident", re.compile(
        r"(res[lo]{1,2}ve|close|fix|mark.{0,10}resolved|mark.{0,10}fixed)\s+(the\s+)?(incident|ticket|case|INC\d+)",
        re.IGNORECASE
    )),
    ("servicenow_resolve_incident", re.compile(
        r"(res[lo]{1,2}ve|close)\s+INC\d+",
        re.IGNORECASE
    )),
    ("servicenow_create_change", re.compile(
        r"(create|submit|raise|open)\s+(an?\s+)?(change\s+request|change\s+ticket|RFC|CHG)",
        re.IGNORECASE
    )),
    ("jira_create_issue", re.compile(
        r"(create|file|open|add|log)\s+(an?\s+)?(jira\s+)?(issue|bug|story|task|ticket)",
        re.IGNORECASE
    )),
    ("jira_triage_issue", re.compile(
        r"(triage|transition|update|move|close|resolve)\s+(jira\s+)?(issue|ticket|bug)\s+([A-Z]+-\d+)",
        re.IGNORECASE
    )),
    ("slack_send_message", re.compile(
        r"(send|post|notify|message|alert)\s+.{0,40}(slack|channel|#[a-z])",
        re.IGNORECASE
    )),
    ("teams_send_message", re.compile(
        r"(send|post|notify|message|alert)\s+.{0,40}(teams|ms\s+teams)",
        re.IGNORECASE
    )),
]


# The only message that runs a proposed action.
_CONFIRM_RE = re.compile(r"^\s*confirm\s+([0-9a-f]{8})\s*[.!]?\s*$", re.IGNORECASE)

_GREETING = r"(?:(?:hi|hey|hello|ok|okay|yes|so|also|and|then|now|thanks)\b[\s,!]*)*"
_POLITE = r"(?:(?:please|pls|kindly)\b[\s,]*|(?:can|could|would|will)\s+you\s+(?:also\s+)?)"
_WISH = (
    r"(?:(?:i\s+(?:need|want)|i(?:'d|\s+would)\s+like)\s+(?:you\s+)?to\s+|"
    r"let'?s\s+|go\s+ahead\s+and\s+)"
)
_REQUEST_PREFIX_RE = re.compile(
    rf"^\W*{_GREETING}(?P<polite>{_POLITE}*){_WISH}?(?:(?:please|just)\s+)?",
    re.IGNORECASE,
)
_CLAUSE_SPLIT_RE = re.compile(
    r"(?<=[.!?;])\s+|\n+|,\s+(?=(?:please|pls|kindly|can\s+you|could\s+you)\b)",
    re.IGNORECASE,
)


def _detect_action(message: str) -> str | None:
    """
    Match only requests — a clause that *starts* with the action verb, optionally
    after a polite lead-in.  Questions and mentions ("how do I raise a ticket?",
    "the guide says to open a case") are not requests.
    """
    for clause in _CLAUSE_SPLIT_RE.split(message):
        prefix = _REQUEST_PREFIX_RE.match(clause)
        rest = clause[prefix.end():] if prefix else clause
        if clause.rstrip().endswith("?") and not (prefix and prefix.group("polite")):
            continue
        for action_name, pattern in _ACTION_PATTERNS:
            if pattern.match(rest):
                return action_name
    return None


async def intent_node(state: AgentState) -> dict:
    # Use the (possibly contextualized) query set by contextualize_node
    query = state["query"].strip()
    is_chitchat = bool(_CHITCHAT_RE.match(query))
    is_overview = bool(_KB_OVERVIEW_RE.search(query)) and not is_chitchat

    cfg = state.get("llm_config", {})
    action_intent = None
    confirm_code = None
    if cfg.get("feature_actions") != "false":
        # Actions are decided from what the user actually typed, never from the
        # LLM-rewritten query.
        typed = state["messages"][-1]["content"]
        confirmation = _CONFIRM_RE.match(typed)
        if confirmation:
            confirm_code = confirmation.group(1).lower()
        else:
            action_intent = _detect_action(typed)

    skip = is_chitchat or is_overview or bool(action_intent or confirm_code)
    _log.info(
        "intent_node | query=%r chitchat=%s overview=%s action=%s confirm=%s",
        query[:80], is_chitchat, is_overview, action_intent, confirm_code is not None,
    )
    return {
        "skip_retrieval": skip,
        "kb_overview": is_overview,
        "action_intent": action_intent,
        "action_confirm_code": confirm_code,
        "action_params": {},
    }


# ---------------------------------------------------------------------------
# Retriever
# ---------------------------------------------------------------------------

async def retriever_node(state: AgentState) -> dict:
    """
    Retrieve relevant chunks for the current query.

    Primary path: hybrid (vector + BM25) search against pgvector.

    OBO path (when user authenticated via Zitadel):
      1. Fetch the connector configs for the org that have OBO configured.
      2. Exchange the user's Zitadel token for a per-connector ServiceNow token.
      3. Run a live KB search against ServiceNow using that token.
      4. Merge live results with pgvector results, deduplicating by external_id.

    If OBO exchange fails (unconfigured or SN error), falls back to pgvector only.
    """
    org_id = state.get("org_id")
    query = state["query"]
    zitadel_token = state.get("user_zitadel_token")
    cfg = state.get("llm_config", {})

    acl_uid: int | None = None
    if cfg.get("feature_doc_acls") == "true":
        acl_uid = state.get("local_user_id")

    # Always run the pgvector search
    docs = await hybrid_search(query, org_id=org_id, acl_user_id=acl_uid)

    # OBO supplement — only when user has a Zitadel token
    if zitadel_token and org_id:
        obo_docs = await _obo_search(query, zitadel_token, org_id)
        if obo_docs:
            docs = _merge_docs(docs, obo_docs)

    return {"retrieved_docs": docs}


async def _obo_search(query: str, zitadel_token: str, org_id: int) -> list[dict]:
    """
    Fetch OBO-capable connector configs for the org, exchange tokens, and
    run live ServiceNow KB searches.  Returns [] on any failure.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT config
               FROM connectors
               WHERE org_id = $1
                 AND connector_type = 'servicenow'
                 AND is_active = TRUE
                 AND (config->>'obo_client_id') IS NOT NULL
                 AND (config->>'obo_client_id') != ''""",
            org_id,
        )

    if not rows:
        return []

    import json as _json
    obo_docs: list[dict] = []
    for row in rows:
        cfg = row["config"] if isinstance(row["config"], dict) else _json.loads(row["config"])
        snow_token = await exchange_for_snow_token(zitadel_token, cfg)
        if not snow_token:
            continue
        live = await snow_kb_search(
            query,
            snow_token,
            cfg["instance_url"],
            kb_sys_id=cfg.get("kb_sys_id"),
        )
        obo_docs.extend(live)

    return obo_docs


def _merge_docs(pgvector_docs: list[dict], obo_docs: list[dict]) -> list[dict]:
    """
    Merge OBO live results into pgvector results, deduplicating by external_id.
    pgvector results take precedence (they are already ranked); OBO results are
    appended for articles not already present.
    """
    seen: set[str] = {
        d["external_id"] for d in pgvector_docs if d.get("external_id")
    }
    merged = list(pgvector_docs)
    for doc in obo_docs:
        ext_id = doc.get("external_id")
        if ext_id and ext_id in seen:
            continue
        if ext_id:
            seen.add(ext_id)
        merged.append(doc)
    return merged


# ---------------------------------------------------------------------------
# Grader — single batch LLM call instead of N parallel calls
# ---------------------------------------------------------------------------

_GRADER_SYSTEM = (
    "You are a relevance grader. Given a query and numbered document chunks, "
    "respond with ONLY a JSON array of integer indices (0-based) of chunks that "
    "directly address the query topic or contain facts needed to answer it. "
    "Include a chunk if it is on the same topic as the query. "
    "Exclude a chunk if it is about a different subject — even if it shares some words. "
    "Examples: query 'reset password' → include chunks about passwords/accounts, "
    "exclude chunks about Excel or cookies. "
    "[] means no chunks are relevant. "
    "No explanation — just the JSON integer array."
)


def _parse_indices(text: str, n_docs: int) -> list[int]:
    """Extract relevant indices from the LLM response, handling multiple formats."""
    # Try pure integer array first: [0, 2]
    m = re.search(r"\[[\d,\s]*\]", text)
    if m:
        try:
            indices = json.loads(m.group())
            valid = [i for i in indices if isinstance(i, int) and 0 <= i < n_docs]
            if valid or m.group().strip() == "[]":
                return valid
        except json.JSONDecodeError:
            pass

    # Fallback: extract any standalone integers that look like indices
    numbers = [int(x) for x in re.findall(r"\b(\d+)\b", text) if int(x) < n_docs]
    return list(dict.fromkeys(numbers))  # deduplicate, preserve order


async def grader_node(state: AgentState) -> dict:
    query = state["query"]
    docs = state["retrieved_docs"]
    cfg = state.get("llm_config", {})

    if not docs:
        return {"grading_passed": False, "loop_count": state["loop_count"] + 1}

    doc_list = "\n".join(f"[{i}] {d['text'][:600]}" for i, d in enumerate(docs))
    prompt = f"Query: {query}\n\nDocuments:\n{doc_list}"

    loop = asyncio.get_running_loop()
    response, pt, ct = await loop.run_in_executor(
        None, lambda: _generate_with_usage(prompt, _GRADER_SYSTEM, cfg)
    )

    relevant_indices = _parse_indices(response, len(docs))
    relevant_docs = [docs[i] for i in relevant_indices] if relevant_indices else []
    passed = len(relevant_docs) > 0

    return {
        "retrieved_docs": relevant_docs if passed else [],
        "grading_passed": passed,
        "loop_count": state["loop_count"] + 1,
        "prompt_tokens": pt,
        "completion_tokens": ct,
    }


# ---------------------------------------------------------------------------
# Rewriter
# ---------------------------------------------------------------------------

_REWRITER_SYSTEM = (
    "You are a query rewriting assistant. The initial query failed to retrieve "
    "useful documents. Rewrite it to be more specific or use different keywords. "
    "Respond with ONLY the rewritten query."
)


async def rewriter_node(state: AgentState) -> dict:
    cfg = state.get("llm_config", {})
    loop = asyncio.get_running_loop()
    new_query, pt, ct = await loop.run_in_executor(
        None,
        lambda: _generate_with_usage(f"Original query: {state['query']}", _REWRITER_SYSTEM, cfg),
    )
    return {"query": new_query, "prompt_tokens": pt, "completion_tokens": ct}


# ---------------------------------------------------------------------------
# Generator
# ---------------------------------------------------------------------------

async def _stream_llm(
    prompt: str, system: str, cfg: dict, config: RunnableConfig
) -> tuple[str, int, int]:
    """Run stream_generate in a thread, dispatch each token as a custom event,
    and return (full_text, prompt_tokens, completion_tokens).

    usage_out is populated by stream_generate after the stream is exhausted —
    safe to read once `await fut` returns.
    """
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[str | None] = asyncio.Queue()
    chunks: list[str] = []
    usage_out: dict = {}

    def _run() -> None:
        try:
            for chunk in _stream_generate(prompt, system, cfg, usage_out=usage_out):
                chunks.append(chunk)
                loop.call_soon_threadsafe(queue.put_nowait, chunk)
        finally:
            loop.call_soon_threadsafe(queue.put_nowait, None)

    fut = loop.run_in_executor(None, _run)

    while True:
        chunk = await queue.get()
        if chunk is None:
            break
        await adispatch_custom_event("stream_token", {"token": chunk}, config=config)

    await fut
    return (
        "".join(chunks),
        usage_out.get("prompt_tokens", 0),
        usage_out.get("completion_tokens", 0),
    )


# ---------------------------------------------------------------------------
# KB Overview — fires when user asks what's in the knowledge base
# ---------------------------------------------------------------------------

_KB_OVERVIEW_SYSTEM = (
    "You are a helpful assistant. The user wants to know what topics their "
    "knowledge base covers. Based ONLY on the document titles listed below, "
    "write a concise, friendly overview that groups related documents into "
    "themes. Use bullet points for the themes. Do not invent topics not "
    "reflected in the titles. End with a one-line offer to answer specific questions."
)


async def kb_overview_node(state: AgentState, config: RunnableConfig) -> dict:
    """Fetch all doc titles for the org and summarise them — no retrieval needed."""
    org_id = state.get("org_id")
    cfg = state.get("llm_config", {})

    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT title
               FROM documents
               WHERE ($1::bigint IS NULL OR org_id = $1)
                 AND (SELECT COUNT(*) FROM chunks WHERE doc_id = documents.id) > 0
               ORDER BY title""",
            org_id,
        )

    if not rows:
        answer = (
            "Your knowledge base is currently empty — no documents have been "
            "ingested yet. Upload files or connect a data source to get started."
        )
        return {
            "answer": answer,
            "source_chunk_ids": [],
            "sources": [],
            "messages": [{"role": "assistant", "content": answer}],
            "answer_type": "kb_overview",
        }

    doc_list = "\n".join(f"- {r['title']}" for r in rows)
    prompt = (
        f"Here are the {len(rows)} documents in the knowledge base:\n\n"
        f"{doc_list}\n\n"
        "Provide a concise overview of the topics covered, grouping related documents."
    )

    answer, pt, ct = await _stream_llm(prompt, _KB_OVERVIEW_SYSTEM, cfg, config)

    return {
        "answer": answer,
        "source_chunk_ids": [],
        "sources": [],
        "messages": [{"role": "assistant", "content": answer}],
        "prompt_tokens": pt,
        "completion_tokens": ct,
        "answer_type": "kb_overview",
    }


_GENERATOR_SYSTEM = (
    "You are a knowledgeable assistant. Answer the user's question using ONLY the "
    "context provided. Answer directly and conversationally — never mention that you "
    "are working from documents, chunks, context, or retrieved information. "
    "Do not use phrases like 'based on the provided', 'according to the documents', "
    "'the context states', or anything similar. "
    "When a conversation history is included, use it to understand what the user is "
    "referring to, but still answer only from the provided context. "
    "IMPORTANT: Do NOT use your general knowledge to fill gaps. If the provided context "
    "does not contain the answer, say 'I don't have information about that in my knowledge base.' "
    "Do not invent, guess, or supplement with facts not present in the context."
)

_CHITCHAT_SYSTEM = (
    "You are Knowledge Mesh, an AI assistant grounded in this organization's connected "
    "knowledge base (uploaded documents and connectors such as ServiceNow, Confluence, "
    "SharePoint, and Jira). Respond briefly and naturally to greetings and small talk. "
    "If asked what you can do, describe only this: answering questions using the "
    "organization's connected knowledge sources, and, where enabled, taking actions like "
    "creating tickets or sending notifications. "
    "Never claim to be a general-purpose model, never state or imply a training/knowledge "
    "cutoff date, and never describe capabilities (e.g. translation, generic web knowledge) "
    "that are not part of this product. If you are unsure whether a capability exists, say "
    "you're not sure rather than guessing."
)


def _build_history_block(messages: list[dict]) -> str:
    """Return a formatted string of prior conversation turns (excluding the last user message)."""
    prior = messages[:-1][-6:]  # up to 3 exchanges
    if not prior:
        return ""
    return "\n".join(
        f"{'User' if m['role'] == 'user' else 'Assistant'}: {m['content']}"
        for m in prior
    )


async def generator_node(state: AgentState, config: RunnableConfig) -> dict:
    messages = state["messages"]
    query = messages[-1]["content"]   # original user message (for display)
    docs = state["retrieved_docs"]
    cfg = state.get("llm_config", {})
    skip = state.get("skip_retrieval", False)

    history_block = _build_history_block(messages)

    custom_instruction = (state.get("system_instruction") or "").strip()
    if skip or not docs:
        if history_block:
            prompt = f"Conversation so far:\n{history_block}\n\nUser: {query}"
        else:
            prompt = query
        system = custom_instruction if custom_instruction else _CHITCHAT_SYSTEM
    else:
        context = "\n\n".join(
            f"[Source: {d.get('doc_title') or 'Unknown'} | chunk {d['chunk_id']}]\n{d['text']}"
            for d in docs
        )
        if history_block:
            prompt = (
                f"Conversation so far:\n{history_block}\n\n"
                f"User: {query}\n\nContext:\n{context}"
            )
        else:
            prompt = f"Question: {query}\n\nContext:\n{context}"
        # Custom instruction prepended to base system prompt so RAG grounding rules always apply
        system = (f"{custom_instruction}\n\n{_GENERATOR_SYSTEM}" if custom_instruction
                  else _GENERATOR_SYSTEM)

    answer, pt, ct = await _stream_llm(prompt, system, cfg, config)

    sources = [
        {
            "chunk_id": d["chunk_id"],
            "doc_id": d["doc_id"],
            "doc_title": d.get("doc_title") or "",
            "doc_source": d.get("doc_source") or "",
        }
        for d in docs
    ]

    return {
        "answer": answer,
        "source_chunk_ids": [d["chunk_id"] for d in docs],
        "sources": sources,
        "messages": [{"role": "assistant", "content": answer}],
        "prompt_tokens": pt,
        "completion_tokens": ct,
        "answer_type": "chitchat" if (skip or not docs) else "generator",
    }


# ---------------------------------------------------------------------------
# Clarify — fires when grading exhausted without finding relevant docs
# ---------------------------------------------------------------------------

async def clarify_node(state: AgentState, config: RunnableConfig) -> dict:
    query = state["messages"][-1]["content"]
    cfg = state.get("llm_config", {})
    system = (
        "You are Knowledge Mesh. The user asked a question that isn't covered by the "
        "available knowledge base. Politely let them know you don't have that information "
        "in the knowledge base, and ask a short clarifying question to help narrow down "
        "what they're looking for — perhaps they meant something different, or there's a "
        "related topic in the knowledge base that would help. Keep it brief and friendly. "
        "IMPORTANT: Do NOT answer the question using your own general knowledge, even "
        "partially, even as a preamble before asking the clarifying question. State only "
        "that the information isn't in the knowledge base — never supply facts about the "
        "topic itself from outside the knowledge base."
    )
    answer, pt, ct = await _stream_llm(f"User asked: {query}", system, cfg, config)
    return {
        "answer": answer,
        "source_chunk_ids": [],
        "sources": [],
        "messages": [{"role": "assistant", "content": answer}],
        "prompt_tokens": pt,
        "completion_tokens": ct,
        "answer_type": "clarify",
    }


# ---------------------------------------------------------------------------
# Action node — propose detected actions; run them only once confirmed
# ---------------------------------------------------------------------------

_EXTRACT_SYSTEM = (
    "Extract action parameters from the user query as a JSON object. "
    "For incident creation: {short_description, description, urgency (1/2/3), category}. "
    "For incident resolve/close: {incident_number (e.g. INC0010001), resolution_notes}. "
    "For change requests: {short_description, description, type (normal/standard/emergency)}. "
    "For Jira: {summary, description, project_key, issue_type, priority}. "
    "For Jira triage: {issue_key, transition_name, comment}. "
    "For notifications: {channel, text} or {webhook_url, text, title}. "
    "Return ONLY valid JSON, no explanation."
)


async def _extract_params(query: str, cfg: dict) -> dict:
    loop = asyncio.get_running_loop()
    try:
        raw = await loop.run_in_executor(
            None, lambda: _generate(f"Query: {query}", _EXTRACT_SYSTEM, cfg)
        )
        return json.loads(raw[raw.index("{"):raw.rindex("}") + 1])
    except Exception:
        return {}  # validation will ask for anything that is required


async def action_node(state: AgentState, config: RunnableConfig) -> dict:
    """
    Either describe a detected action and ask for confirmation, or run the action
    the user has just confirmed.  Replies are fixed text, not LLM output, so what
    the user reads is exactly what will happen.
    """
    from rag_chatbot.agent.actions import flow

    action_intent = state.get("action_intent")
    confirm_code = state.get("action_confirm_code")
    _log.info("action_node | intent=%s org_id=%s", action_intent, state.get("org_id"))

    result = None
    if confirm_code:
        answer, result = await flow.confirm(confirm_code, state)
    else:
        answer = await flow.check_allowed(action_intent, state)
        if answer is None:
            params = await _extract_params(state["query"], state.get("llm_config", {}))
            answer = await flow.propose(
                action_intent, {**(state.get("action_params") or {}), **params}, state
            )

    await adispatch_custom_event("stream_token", {"token": answer}, config=config)

    return {
        "answer": answer,
        "action_result": (
            {"success": result.success, "message": result.message, "data": result.data}
            if result else None
        ),
        "source_chunk_ids": [],
        "sources": [],
        "messages": [{"role": "assistant", "content": answer}],
        "answer_type": "action",
    }
