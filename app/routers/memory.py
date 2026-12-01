"""/memory -- per-client verbatim session store with raw-text recall (P1).

Every route:
  - is gated by CLIENT_MEMORY_ENABLED (404 when off, see require_client_memory_enabled);
  - per-client routes take the client from resolve_client_scope -- never from the
    path parameter directly -- so a token layer can pin the client server-side by
    replacing that one dependency;
  - answers 404 for a client that does not exist, is deleted, OR belongs to another
    user (same body), and 409 for the owner's own client while it is being deleted.

The owner check uses X-User-Id, which is caller-supplied and falls back to "admin".
It keeps honest callers apart; it is NOT the isolation boundary (design §4: the
token layer is). This router must never be added to frontend/nginx.conf.

No LLM, no query expansion, no web search, no hosted rerank anywhere in P1.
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
    ClientScope, get_client_memory_index, get_current_user, get_db,
    get_settings, require_client_memory_enabled, resolve_client_scope,
)
from app.memory import service as svc
from app.memory.embeddings import (
    MemoryEmbedder, MemoryEmbeddingUnavailable, get_client_memory_embedder,
)
from app.memory.index import EmbeddingModelMismatch, MemoryIndexManager
from app.memory.schemas import (
    ClientCreate, ClientInfo, DeleteResponse, FullTextResponse, RecallHit, RecallRequest,
    RecallResponse,
    SessionCreate, SessionDetail, SessionSummary,
)

_NOT_FOUND = "Client not found"
_CLIENT_ID = re.compile(r"^[0-9a-f]{32}$")


def _unexpected(exc: Exception, route_name: str, client_id: str | None) -> HTTPException:
    """Map an unexpected exception to a generic HTTP error; log class + ids only."""
    cid = client_id if client_id and _CLIENT_ID.match(client_id) else "-"
    if isinstance(exc, svc.EmbeddingFailed):
        svc.log_failure(f"{route_name} (embedding provider)", exc, client_id=cid)
        return HTTPException(status_code=502, detail="Embedding provider error")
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
    dependencies=[Depends(require_client_memory_enabled)],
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
    current_user: str = Depends(get_current_user),
):
    c = await svc.create_client(db, current_user, body.display_name)
    # Commit HERE, inside _MemoryRoute's guard. get_db's own commit runs in the
    # dependency teardown, outside the guard, where a failure would reach the global
    # handler's logger.exception. Every /memory write commits before returning.
    await db.commit()
    return _client_info(c)


@router.get("/clients", response_model=list[ClientInfo])
async def list_clients(
    db: AsyncSession = Depends(get_db),
    current_user: str = Depends(get_current_user),
):
    return [_client_info(c) for c in await svc.list_clients(db, current_user)]


@router.get("/clients/{client_id}", response_model=ClientInfo)
async def get_client(
    scope: ClientScope = Depends(resolve_client_scope),
    db: AsyncSession = Depends(get_db),
):
    try:
        return _client_info(await svc.get_owned_client(db, scope.client_id, scope.user_id))
    except Exception as e:
        raise _http(e) from None


@router.post("/clients/{client_id}/sessions", response_model=SessionSummary, status_code=201)
async def add_session(
    body: SessionCreate,
    scope: ClientScope = Depends(resolve_client_scope),
    settings: Settings = Depends(get_settings),
    db: AsyncSession = Depends(get_db),
    embedder: MemoryEmbedder = Depends(get_client_memory_embedder),
    index: MemoryIndexManager = Depends(get_client_memory_index),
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
    return SessionSummary(session_id=session.session_id, occurred_at=session.occurred_at,
                          source=session.source, source_type=session.source_type,
                          char_count=len(session.text), chunk_count=n)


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
