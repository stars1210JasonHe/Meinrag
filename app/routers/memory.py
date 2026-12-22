"""/memory -- per-client verbatim session store with raw-text recall (P1), plus
P2 fact extraction, facts / timeline / open items / graph, and recall arm C.

Every route:
  - is gated by CLIENT_MEMORY_ENABLED (404 when off, see require_client_memory_enabled);
  - then requires `Authorization: Bearer <token>` (CLIENT_MEMORY_REQUIRE_TOKEN, default
    true; app.dependencies.get_memory_principal): missing / malformed / unknown /
    revoked -> 401 with one generic body. THE TOKEN IS THE ISOLATION BOUNDARY (design
    §6): per-client routes take the client from resolve_client_scope, which answers 404
    for any client outside the token's granted set;
  - answers 404 for a client that does not exist, is deleted, is not granted to the
    token, OR belongs to another user (same body), and 409 for the owner's own client
    while it is being deleted.

The owner check (owner_user_id == the token's owner; X-User-Id only when tokens are
off) still runs as an AUXILIARY check. With a token, X-User-Id has no effect.
Tokens are issued/granted/revoked only by `python -m app.memory.tokens`; no HTTP route
touches them. This router must never be added to frontend/nginx.conf.

No LLM, no query expansion, no web search, no hosted rerank anywhere in P1.
P2: the ONLY LLM call is fact extraction (CLIENT_MEMORY_EXTRACTION_ENABLED, default
off), made on session add and on POST .../extract. Under provider "submitted" the
backend makes no LLM call at all: GET .../sessions/{id}/extraction-input hands out the
exact prompt, and POST .../extract-submitted takes the outside model's raw replies
through the same validation. All other P2 routes are read-only.
Nothing is written to chat_sessions / chat_messages.

Errors: every route runs inside _MemoryRoute, which turns any exception that is not
already an HTTP error into a generic 500 (502 for an embedding provider failure) and
logs ONLY the exception class + client id. An exception escaping to the app's global
handler would be logged with logger.exception, i.e. with its message, and a DB
error's message holds the statement's parameters = the client's verbatim text.
"""
from __future__ import annotations

import re
from collections.abc import Callable

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.dependencies import (
    ClientScope, MemoryPrincipal, get_client_memory_index, get_db, get_memory_principal,
    get_settings, require_client_memory_enabled, resolve_client_scope,
)
from app.memory import facts as fx
from app.memory import service as svc
from app.memory.embeddings import (
    MemoryEmbedder, MemoryEmbeddingUnavailable, get_client_memory_embedder,
)
from app.memory.extraction import (
    LINKS_PROMPT_VERSION, OPENAI_PROMPT_VERSION, SUBMITTED, ExtractionFailed, FactExtractor,
    LinksPayloadError, SubmittedFactExtractor, get_client_memory_extractor, payload_readable,
)
from app.memory.index import EmbeddingModelMismatch, MemoryIndexManager
from app.memory.schemas import (
    ClientCreate, ClientInfo, DeleteResponse, ExtractionInput, ExtractionOutcome,
    ExtractionReport, ExtractSubmittedRequest, FactStatus,
    FactsResponse, FactType, FullTextResponse, GraphResponse, LinkDecisionReport, LinkDecisionRequest,
    LinksInput, LinksReport,
    LinksSubmittedRequest, OpenItemsResponse, RecallCRequest,
    RecallCResponse, RecallHit, RecallRequest, RecallResponse,
    SessionCreate, SessionCreated, SessionDetail, SessionSummary, TimelineResponse,
)

_NOT_FOUND = "Client not found"
_CLIENT_ID = re.compile(r"^[0-9a-f]{32}$")


def _unexpected(exc: Exception, route_name: str, client_id: str | None) -> HTTPException:
    """Map an unexpected exception to a generic HTTP error; log class + ids only."""
    cid = client_id if client_id and _CLIENT_ID.match(client_id) else "-"
    if isinstance(exc, svc.EmbeddingFailed):
        svc.log_failure(f"{route_name} (embedding provider)", exc, client_id=cid)
        return HTTPException(status_code=502, detail="Embedding provider error")
    if isinstance(exc, ExtractionFailed):
        svc.log_failure(f"{route_name} (extraction provider)", exc, client_id=cid)
        return HTTPException(status_code=502, detail="Extraction provider error")
    svc.log_failure(route_name, exc, client_id=cid)
    return HTTPException(status_code=500, detail="Internal error in client memory")


class _MemoryRoute(APIRoute):
    """Wraps dependency resolution + handler: no raw exception leaves a /memory route."""

    def get_route_handler(self) -> Callable:
        handler = super().get_route_handler()
        name = self.name

        async def guarded(request: Request) -> Response:
            try:
                return await handler(request)
            except (HTTPException, RequestValidationError):
                raise
            except Exception as e:
                # Module-global lookup at call time (tests swap it for a leak control).
                raise _unexpected(e, name, request.path_params.get("client_id")) from None
        return guarded


router = APIRouter(
    prefix="/memory",
    tags=["Client memory"],
    # Order matters: disabled -> 404 before any auth; then the bearer token (401).
    dependencies=[Depends(require_client_memory_enabled), Depends(get_memory_principal)],
    route_class=_MemoryRoute,
)


def _http(exc: Exception) -> HTTPException:
    if isinstance(exc, svc.ClientNotFound):
        return HTTPException(status_code=404, detail=_NOT_FOUND)
    if isinstance(exc, svc.ClientDeleting):
        return HTTPException(status_code=409, detail="Client is being deleted")
    if isinstance(exc, EmbeddingModelMismatch):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, MemoryEmbeddingUnavailable):
        return HTTPException(status_code=503, detail=str(exc))
    if isinstance(exc, svc.InvalidSourceType):
        return HTTPException(status_code=422, detail=f"Invalid source_type {exc}")
    if isinstance(exc, svc.EmptySession):
        return HTTPException(status_code=422, detail="Session text has no content")
    raise exc


def _client_info(c) -> ClientInfo:
    return ClientInfo(client_id=c.client_id, display_name=c.display_name,
                      status=c.status, created_at=c.created_at)


@router.post("/clients", response_model=ClientInfo, status_code=201)
async def create_client(
    body: ClientCreate,
    db: AsyncSession = Depends(get_db),
    principal: MemoryPrincipal = Depends(get_memory_principal),
):
    c = await svc.create_client(db, principal.user_id, body.display_name, principal.token_id)
    # Commit HERE, inside _MemoryRoute's guard. get_db's own commit runs in the
    # dependency teardown, outside the guard, where a failure would reach the global
    # handler's logger.exception. Every /memory write commits before returning.
    await db.commit()
    return _client_info(c)


@router.get("/clients", response_model=list[ClientInfo])
async def list_clients(
    db: AsyncSession = Depends(get_db),
    principal: MemoryPrincipal = Depends(get_memory_principal),
):
    return [_client_info(c) for c in await svc.list_clients(db, principal.user_id, principal.token_id)]


@router.get("/clients/{client_id}", response_model=ClientInfo)
async def get_client(
    scope: ClientScope = Depends(resolve_client_scope),
    db: AsyncSession = Depends(get_db),
):
    try:
        return _client_info(await svc.get_owned_client(db, scope.client_id, scope.user_id))
    except Exception as e:
        raise _http(e) from None


def _extract_kwargs(settings: Settings) -> dict:
    return dict(min_quote_chars=settings.client_memory_quote_min_chars,
                max_chars=settings.client_memory_extraction_max_chars,
                lawyer_labels=settings.client_memory_lawyer_speaker_labels,
                assistant_labels=settings.client_memory_assistant_speaker_labels,
                link_source=settings.client_memory_link_source)


@router.post("/clients/{client_id}/sessions", response_model=SessionCreated, status_code=201)
async def add_session(
    body: SessionCreate,
    scope: ClientScope = Depends(resolve_client_scope),
    settings: Settings = Depends(get_settings),
    db: AsyncSession = Depends(get_db),
    embedder: MemoryEmbedder = Depends(get_client_memory_embedder),
    index: MemoryIndexManager = Depends(get_client_memory_index),
    extractor: FactExtractor | None = Depends(get_client_memory_extractor),
):
    if len(body.text) > settings.client_memory_max_session_chars:
        raise HTTPException(
            status_code=422,
            detail=f"Session text is {len(body.text)} characters; the limit is "
                   f"{settings.client_memory_max_session_chars} (CLIENT_MEMORY_MAX_SESSION_CHARS)")
    try:
        session, n = await svc.ingest_session(
            db, index, embedder,
            client_id=scope.client_id, user_id=scope.user_id,
            text=body.text, source_type=body.source_type,
            occurred_at=body.occurred_at, source=body.source,
            chunk_size=settings.chunk_size, chunk_overlap=settings.chunk_overlap,
        )
    except Exception as e:
        raise _http(e) from None
    # The session is stored and committed. Extraction failing does not undo that: the
    # outcome says "failed" (class name only) and POST .../extract can be retried.
    if extractor is None:
        outcome = ExtractionOutcome(status="disabled")
    elif extractor.provider == SUBMITTED:
        outcome = ExtractionOutcome(status="submit_only")
    else:
        try:
            rep = await fx.extract_sessions(
                db, index, embedder, extractor, client_id=scope.client_id, user_id=scope.user_id,
                session_ids=[session.session_id], **_extract_kwargs(settings))
            outcome = ExtractionOutcome(status="ok", report=ExtractionReport(**rep))
        except Exception as e:
            svc.log_failure("extraction on session add", e, client_id=scope.client_id,
                            session_id=session.session_id)
            outcome = ExtractionOutcome(status="failed", error=type(e).__name__)
    return SessionCreated(session_id=session.session_id, occurred_at=session.occurred_at,
                          source=session.source, source_type=session.source_type,
                          char_count=len(session.text), chunk_count=n, extraction=outcome)


@router.get("/clients/{client_id}/sessions", response_model=list[SessionSummary])
async def list_sessions(
    scope: ClientScope = Depends(resolve_client_scope),
    db: AsyncSession = Depends(get_db),
):
    try:
        await svc.get_active_client(db, scope.client_id, scope.user_id)
    except Exception as e:
        raise _http(e) from None
    counts = await svc.session_chunk_counts(db, scope.client_id)
    return [SessionSummary(session_id=s.session_id, occurred_at=s.occurred_at, source=s.source,
                           source_type=s.source_type, char_count=len(s.text), chunk_count=counts.get(s.session_id, 0))
            for s in await svc.list_sessions(db, scope.client_id)]


@router.get("/clients/{client_id}/sessions/{session_id}", response_model=SessionDetail)
async def get_session(
    session_id: str,
    scope: ClientScope = Depends(resolve_client_scope),
    db: AsyncSession = Depends(get_db),
):
    try:
        await svc.get_active_client(db, scope.client_id, scope.user_id)
    except Exception as e:
        raise _http(e) from None
    s = await svc.get_session(db, scope.client_id, session_id)
    if s is None:
        raise HTTPException(status_code=404, detail="Session not found")
    counts = await svc.session_chunk_counts(db, scope.client_id)
    return SessionDetail(session_id=s.session_id, occurred_at=s.occurred_at, source=s.source,
                         source_type=s.source_type, char_count=len(s.text), chunk_count=counts.get(s.session_id, 0),
                         text=s.text)


@router.get("/clients/{client_id}/full_text", response_model=FullTextResponse)
async def full_text(
    scope: ClientScope = Depends(resolve_client_scope),
    db: AsyncSession = Depends(get_db),
):
    """All of the client's sessions, verbatim, in occurred_at order (evaluation's
    full-context control arm). No embedding, no outbound call."""
    try:
        await svc.get_active_client(db, scope.client_id, scope.user_id)
    except Exception as e:
        raise _http(e) from None
    return FullTextResponse(**await svc.full_text(db, scope.client_id))


@router.post("/clients/{client_id}/recall", response_model=RecallResponse)
async def recall(
    body: RecallRequest,
    scope: ClientScope = Depends(resolve_client_scope),
    settings: Settings = Depends(get_settings),
    db: AsyncSession = Depends(get_db),
    embedder: MemoryEmbedder = Depends(get_client_memory_embedder),
    index: MemoryIndexManager = Depends(get_client_memory_index),
):
    try:
        await svc.get_active_client(db, scope.client_id, scope.user_id)
        hits = await svc.recall(
            db, index, embedder,
            client_id=scope.client_id, query=body.query, k=body.k,
            fetch_k=max(body.k, settings.client_memory_recall_fetch_k), rrf_k=settings.rrf_k,
            rerank_provider=settings.client_memory_rerank_provider,
        )
    except Exception as e:
        raise _http(e) from None
    return RecallResponse(client_id=scope.client_id, query=body.query,
                          results=[RecallHit(**h) for h in hits])


@router.delete("/clients/{client_id}", response_model=DeleteResponse)
async def delete_client(
    scope: ClientScope = Depends(resolve_client_scope),
    db: AsyncSession = Depends(get_db),
    index: MemoryIndexManager = Depends(get_client_memory_index),
):
    try:
        rem = await svc.delete_client(db, index, scope.client_id, scope.user_id)
    except Exception as e:
        raise _http(e) from None
    if not svc.all_zero(rem):
        # Something survived. Report it rather than claim success; the client stays
        # 'deleting' and DELETE can be retried.
        raise HTTPException(status_code=500, detail={"client_id": scope.client_id, "remaining": rem})
    return DeleteResponse(client_id=scope.client_id, deleted=True, remaining=rem)


# ─── P2 ──────────────────────────────────────────────────────────────────────
async def _active(db: AsyncSession, scope: ClientScope) -> None:
    try:
        await svc.get_active_client(db, scope.client_id, scope.user_id)
    except Exception as e:
        raise _http(e) from None


@router.post("/clients/{client_id}/extract", response_model=ExtractionReport)
async def extract(
    scope: ClientScope = Depends(resolve_client_scope),
    settings: Settings = Depends(get_settings),
    db: AsyncSession = Depends(get_db),
    embedder: MemoryEmbedder = Depends(get_client_memory_embedder),
    index: MemoryIndexManager = Depends(get_client_memory_index),
    extractor: FactExtractor | None = Depends(get_client_memory_extractor),
):
    """(Re)extract every session of the client. Idempotent: each session's facts are
    replaced, and supersession is recomputed over all of the client's facts."""
    await _active(db, scope)
    _require_extraction(extractor)
    if extractor.provider == SUBMITTED:
        raise HTTPException(status_code=409, detail=_SUBMIT_ONLY)
    try:
        rep = await fx.extract_sessions(db, index, embedder, extractor, client_id=scope.client_id,
                                        user_id=scope.user_id, session_ids=None,
                                        **_extract_kwargs(settings))
    except Exception as e:
        raise _http(e) from None
    return ExtractionReport(**rep)


_EXTRACTION_DISABLED = "Fact extraction is disabled (CLIENT_MEMORY_EXTRACTION_ENABLED)"
_SUBMIT_ONLY = ("Fact extraction is submit-only (CLIENT_MEMORY_EXTRACTION_PROVIDER=submitted): "
                "POST .../extract-submitted with the model's replies to .../extraction-input")
_SESSION_NOT_FOUND = "Session not found"


def _require_extraction(extractor: FactExtractor | None) -> None:
    if extractor is None:
        raise HTTPException(status_code=409, detail=_EXTRACTION_DISABLED)


@router.get("/clients/{client_id}/sessions/{session_id}/extraction-input",
            response_model=ExtractionInput)
async def extraction_input(
    session_id: str,
    scope: ClientScope = Depends(resolve_client_scope),
    settings: Settings = Depends(get_settings),
    db: AsyncSession = Depends(get_db),
    extractor: FactExtractor | None = Depends(get_client_memory_extractor),
):
    """The exact messages the OpenAI extractor would send for this session (system prompt
    + user message, known subjects as extract_sessions computes them), so an outside
    extractor (provider "submitted") runs the SAME prompt. Any provider; extraction must
    be enabled. too_long -> no messages: such a session is never extracted."""
    await _active(db, scope)
    _require_extraction(extractor)
    s = await svc.get_session(db, scope.client_id, session_id)
    if s is None:
        raise HTTPException(status_code=404, detail=_SESSION_NOT_FOUND)
    return ExtractionInput(**await fx.extraction_input(
        db, scope.client_id, s, settings.client_memory_extraction_max_chars))


@router.post("/clients/{client_id}/extract-submitted", response_model=ExtractionReport)
async def extract_submitted(
    body: ExtractSubmittedRequest,
    scope: ClientScope = Depends(resolve_client_scope),
    settings: Settings = Depends(get_settings),
    db: AsyncSession = Depends(get_db),
    embedder: MemoryEmbedder = Depends(get_client_memory_embedder),
    index: MemoryIndexManager = Depends(get_client_memory_index),
    extractor: FactExtractor | None = Depends(get_client_memory_extractor),
):
    """(Re)extract the given sessions from model replies produced OUTSIDE the backend.
    Each payload is the raw reply to that session's extraction-input and is handled
    exactly like an OpenAI reply: parse_openai_payload -> quote check + attribution +
    type rules -> supersession over all of the client's facts -> write. The facts record
    provider "submitted", the submitter's model name and the prompt version. Only under
    provider "submitted"; the prompt version must be the current one."""
    await _active(db, scope)
    _require_extraction(extractor)
    if extractor.provider != SUBMITTED:
        raise HTTPException(status_code=409, detail=(
            "Submitted extraction is off: CLIENT_MEMORY_EXTRACTION_PROVIDER is "
            f"{extractor.provider!r}, not 'submitted'"))
    if len(body.payloads) > settings.client_memory_submit_max_sessions:
        raise HTTPException(status_code=422, detail=(
            f"{len(body.payloads)} sessions; the limit is {settings.client_memory_submit_max_sessions} "
            "(CLIENT_MEMORY_SUBMIT_MAX_SESSIONS)"))
    over = sum(1 for p in body.payloads.values() if len(p) > settings.client_memory_submit_max_payload_chars)
    if over:
        raise HTTPException(status_code=413, detail=(
            f"{over} payload(s) over {settings.client_memory_submit_max_payload_chars} characters "
            "(CLIENT_MEMORY_SUBMIT_MAX_PAYLOAD_CHARS)"))
    if body.prompt_version != OPENAI_PROMPT_VERSION:
        raise HTTPException(status_code=409, detail=(
            f"Stale prompt: prompt_version must be {OPENAI_PROMPT_VERSION!r}; "
            "fetch .../extraction-input again"))
    # Every session must be this client's. One answer for "another client's" and "does
    # not exist", and no id in it: nothing about other clients' sessions is revealed.
    own = {s.session_id for s in await svc.list_sessions(db, scope.client_id)}
    if not set(body.payloads) <= own:
        raise HTTPException(status_code=404, detail=_SESSION_NOT_FOUND)
    # An unreadable reply is a failed extraction, not "this session has no facts": refuse it
    # before anything is replaced, so the submitter retries.
    unreadable = sum(1 for p in body.payloads.values() if not payload_readable(p))
    if unreadable:
        raise HTTPException(status_code=422, detail=(
            f"{unreadable} payload(s) are not a JSON object with a 'facts' list; nothing was written"))
    submitted = SubmittedFactExtractor(model=body.model, version=body.prompt_version,
                                       payloads=body.payloads)
    try:
        rep = await fx.extract_sessions(db, index, embedder, submitted, client_id=scope.client_id,
                                        user_id=scope.user_id, session_ids=list(body.payloads),
                                        **_extract_kwargs(settings))
    except Exception as e:
        raise _http(e) from None
    return ExtractionReport(**rep)


def _require_submitted_links(settings: Settings) -> None:
    if settings.client_memory_link_source != "submitted":
        raise HTTPException(status_code=409, detail=(
            "Submitted links are off (CLIENT_MEMORY_LINK_SOURCE is not 'submitted')"))


@router.get("/clients/{client_id}/links-input", response_model=LinksInput)
async def links_input(
    scope: ClientScope = Depends(resolve_client_scope),
    settings: Settings = Depends(get_settings),
    db: AsyncSession = Depends(get_db),
):
    """All of the client's facts, numbered, with the prompt that asks which one replaces which."""
    await _active(db, scope)
    _require_submitted_links(settings)
    return LinksInput(**await fx.links_input(db, scope.client_id))


@router.post("/clients/{client_id}/links-submitted", response_model=LinksReport)
async def links_submitted(
    body: LinksSubmittedRequest,
    scope: ClientScope = Depends(resolve_client_scope),
    settings: Settings = Depends(get_settings),
    db: AsyncSession = Depends(get_db),
    index: MemoryIndexManager = Depends(get_client_memory_index),
):
    """Replace all "newer replaces older" links by an outside model's reply to links-input.
    A reply made from another state of the facts is refused (409), an unreadable one too
    (422); in both cases the stored links stay as they are."""
    await _active(db, scope)
    _require_submitted_links(settings)
    if len(body.payload) > settings.client_memory_submit_max_payload_chars:
        raise HTTPException(status_code=413, detail="payload too long (CLIENT_MEMORY_SUBMIT_MAX_PAYLOAD_CHARS)")
    if body.prompt_version != LINKS_PROMPT_VERSION:
        raise HTTPException(status_code=409, detail="Stale prompt: fetch .../links-input again")
    try:
        rep = await fx.submit_links(db, index, client_id=scope.client_id, user_id=scope.user_id,
                                    facts_digest=body.facts_digest, model=body.model,
                                    payload=body.payload)
    except fx.StaleFacts:
        raise HTTPException(status_code=409, detail="The facts changed: fetch .../links-input again") from None
    except LinksPayloadError as e:
        raise HTTPException(status_code=422, detail=f"Unreadable reply: {e}") from None
    except Exception as e:
        raise _http(e) from None
    return LinksReport(**rep)


@router.post("/clients/{client_id}/links/{link_id}/decision", response_model=LinkDecisionReport)
async def decide_link(
    link_id: str,
    body: LinkDecisionRequest,
    scope: ClientScope = Depends(resolve_client_scope),
    settings: Settings = Depends(get_settings),
    db: AsyncSession = Depends(get_db),
    index: MemoryIndexManager = Depends(get_client_memory_index),
):
    """The lawyer confirms or rejects what a newer statement says about an older one."""
    await _active(db, scope)
    _require_submitted_links(settings)
    try:
        rep = await fx.decide_link(db, index, client_id=scope.client_id, user_id=scope.user_id,
                                   link_id=link_id, decision=body.decision, by=body.decided_by,
                                   words=body.words, whole=body.whole)
    except fx.LinkNotFound:
        raise HTTPException(status_code=404, detail="Link not found") from None
    except Exception as e:
        raise _http(e) from None
    return LinkDecisionReport(**rep)


@router.get("/clients/{client_id}/facts", response_model=FactsResponse)
async def list_facts(
    fact_type: FactType | None = None,
    status: FactStatus | None = None,
    scope: ClientScope = Depends(resolve_client_scope),
    settings: Settings = Depends(get_settings),
    db: AsyncSession = Depends(get_db),
):
    await _active(db, scope)
    return FactsResponse(**await fx.list_facts(db, scope.client_id, fact_type=fact_type, status=status),
        links_current=await fx.links_current(db, scope.client_id, settings.client_memory_link_source))


@router.get("/clients/{client_id}/timeline", response_model=TimelineResponse)
async def timeline(
    scope: ClientScope = Depends(resolve_client_scope),
    settings: Settings = Depends(get_settings),
    db: AsyncSession = Depends(get_db),
):
    await _active(db, scope)
    return TimelineResponse(**await fx.timeline(db, scope.client_id),
        links_current=await fx.links_current(db, scope.client_id, settings.client_memory_link_source))


@router.get("/clients/{client_id}/open-items", response_model=OpenItemsResponse)
async def open_items(
    scope: ClientScope = Depends(resolve_client_scope),
    settings: Settings = Depends(get_settings),
    db: AsyncSession = Depends(get_db),
):
    await _active(db, scope)
    return OpenItemsResponse(**await fx.open_items(db, scope.client_id),
        links_current=await fx.links_current(db, scope.client_id, settings.client_memory_link_source))


@router.get("/clients/{client_id}/graph", response_model=GraphResponse)
async def graph(
    scope: ClientScope = Depends(resolve_client_scope),
    settings: Settings = Depends(get_settings),
    db: AsyncSession = Depends(get_db),
):
    """Display data only (design §8): nodes = facts + entities, edges = supersedes +
    mentions. Every node carries its verbatim quote; failures are dropped and counted."""
    await _active(db, scope)
    return GraphResponse(**await fx.graph(db, scope.client_id),
        links_current=await fx.links_current(db, scope.client_id, settings.client_memory_link_source))


@router.post("/clients/{client_id}/recall-c", response_model=RecallCResponse)
async def recall_c(
    body: RecallCRequest,
    scope: ClientScope = Depends(resolve_client_scope),
    settings: Settings = Depends(get_settings),
    db: AsyncSession = Depends(get_db),
    embedder: MemoryEmbedder = Depends(get_client_memory_embedder),
    index: MemoryIndexManager = Depends(get_client_memory_index),
):
    """Experiment arm C (design §7): top-k verbatim chunks + at most
    CLIENT_MEMORY_RECALL_C_MAX_FACT_PASSAGES more passages reached via fact hits."""
    k = body.k or settings.client_memory_recall_c_k
    try:
        await svc.get_active_client(db, scope.client_id, scope.user_id)
        out = await fx.recall_c(
            db, index, embedder, client_id=scope.client_id, query=body.query, k=k,
            fetch_k=max(k, settings.client_memory_recall_fetch_k),
            max_fact_passages=settings.client_memory_recall_c_max_fact_passages,
            fact_fetch_k=settings.client_memory_recall_c_fact_fetch_k, rrf_k=settings.rrf_k,
            rerank_provider=settings.client_memory_rerank_provider)
    except Exception as e:
        raise _http(e) from None
    return RecallCResponse(**out)
