from collections.abc import AsyncGenerator
from dataclasses import dataclass

from fastapi import Depends, Header, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.db.repositories import DocumentRepository, UserRepository, ChatSessionRepository, EdgeRepository
from app.vectorstore.base import VectorStoreManager
from langchain_core.language_models import BaseChatModel
from langchain_core.embeddings import Embeddings


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_vector_store(request: Request) -> VectorStoreManager:
    return request.app.state.vector_store


def get_summary_store(request: Request) -> VectorStoreManager | None:
    return getattr(request.app.state, "summary_store", None)


def get_llm(request: Request) -> BaseChatModel:
    return request.app.state.llm


def get_embeddings(request: Request) -> Embeddings:
    return request.app.state.embeddings


async def get_db(request: Request) -> AsyncGenerator[AsyncSession, None]:
    """Yield a request-scoped database session with auto commit/rollback."""
    session_factory = request.app.state.db_session_factory
    async with session_factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def get_registry(db: AsyncSession = Depends(get_db)) -> DocumentRepository:
    return DocumentRepository(db)


async def get_memory_manager(
    settings: Settings = Depends(get_settings),
    db: AsyncSession = Depends(get_db),
) -> ChatSessionRepository:
    return ChatSessionRepository(
        db,
        max_messages=settings.memory_max_messages,
        session_ttl=settings.memory_session_ttl,
    )


async def get_user_registry(db: AsyncSession = Depends(get_db)) -> UserRepository:
    return UserRepository(db)


async def get_current_user(
    settings: Settings = Depends(get_settings),
    user_registry: UserRepository = Depends(get_user_registry),
    x_user_id: str | None = Header(default=None),
) -> str:
    """Resolve current user from X-User-Id header, fallback to default.
    Auto-creates user if they don't exist yet."""
    user_id = x_user_id if x_user_id else settings.default_user
    await user_registry.ensure_exists(user_id, user_id.capitalize())
    return user_id


def require_client_memory_enabled(settings: Settings = Depends(get_settings)) -> None:
    """Gate for every /memory route: 404 when CLIENT_MEMORY_ENABLED is off, the same answer
    as for a path that does not exist, so a disabled deployment exposes nothing."""
    from fastapi import HTTPException

    if getattr(settings, "client_memory_enabled", False) is not True:
        raise HTTPException(status_code=404, detail="Not Found")


def get_client_memory_index(request: Request):
    """The per-client memory index manager (app/memory/index.py). Deliberately not a
    VectorStoreManager and never returned by get_vector_store / get_summary_store."""
    from fastapi import HTTPException

    index = getattr(request.app.state, "memory_index", None)
    if index is None:
        raise HTTPException(status_code=503, detail="Client memory index is not initialised")
    return index


@dataclass(frozen=True)
class MemoryPrincipal:
    """Who is calling /memory.

    token_id is None only when CLIENT_MEMORY_REQUIRE_TOKEN=false; user_id is then
    X-User-Id. With a token, user_id is the TOKEN's owner and X-User-Id has no effect.
    allowed_client_ids is the token's client set (None = no token, no set).
    """
    user_id: str
    token_id: str | None
    allowed_client_ids: frozenset[str] | None


_UNAUTHORIZED = "Unauthorized"


def _unauthorized():
    from fastapi import HTTPException

    # One body for missing, malformed, unknown and revoked: the caller learns nothing.
    return HTTPException(status_code=401, detail=_UNAUTHORIZED,
                         headers={"WWW-Authenticate": "Bearer"})


async def get_memory_principal(
    request: Request,
    settings: Settings = Depends(get_settings),
    db: AsyncSession = Depends(get_db),
    authorization: str | None = Header(default=None),
    x_user_id: str | None = Header(default=None),
) -> MemoryPrincipal:
    """Authenticate a /memory request (router-level dependency, after the enabled gate).

    CLIENT_MEMORY_REQUIRE_TOKEN=true (default): `Authorization: Bearer <token>` is
    required; the token is looked up by sha256 (the raw value is never stored or
    logged) and must not be revoked. X-User-Id is read but ignored -- the token's
    owner is the user, so a spoofed header changes nothing.
    """
    from sqlalchemy import select
    from app.db.models import MemoryTokenClientModel, MemoryTokenModel

    if not settings.client_memory_require_token:
        user_id = x_user_id if x_user_id else settings.default_user
        await UserRepository(db).ensure_exists(user_id, user_id.capitalize())
        return MemoryPrincipal(user_id=user_id, token_id=None, allowed_client_ids=None)

    scheme, _, raw = (authorization or "").partition(" ")
    raw = raw.strip()
    if scheme.lower() != "bearer" or not raw:
        raise _unauthorized()
    token = (await db.execute(
        select(MemoryTokenModel).where(MemoryTokenModel.token_hash == MemoryTokenModel.hash_raw(raw))
    )).scalar_one_or_none()
    if token is None or token.revoked_at is not None:
        raise _unauthorized()
    allowed = frozenset((await db.execute(
        select(MemoryTokenClientModel.client_id)
        .where(MemoryTokenClientModel.token_id == token.token_id)
    )).scalars())
    return MemoryPrincipal(user_id=token.owner_user_id, token_id=token.token_id,
                           allowed_client_ids=allowed)


@dataclass(frozen=True)
class ClientScope:
    """Which client a /memory request acts on, as which user, under which token."""
    client_id: str
    user_id: str
    token_id: str | None = None
    allowed_client_ids: frozenset[str] | None = None


async def resolve_client_scope(
    client_id: str,
    principal: MemoryPrincipal = Depends(get_memory_principal),
) -> ClientScope:
    """THE seam for client pinning. Every per-client /memory route takes its client_id
    from here, never from the path directly.

    With a token (the isolation boundary, design §6): a client_id outside the token's
    allowed set is 404 with the same body as a client that does not exist. The owner
    check in app.memory.service (user_id = the token's owner) still runs after this,
    as an auxiliary check. Without a token (CLIENT_MEMORY_REQUIRE_TOKEN=false) only
    that owner check applies, on the caller-supplied X-User-Id.
    """
    from fastapi import HTTPException

    if principal.allowed_client_ids is not None and client_id not in principal.allowed_client_ids:
        raise HTTPException(status_code=404, detail="Client not found")
    return ClientScope(client_id=client_id, user_id=principal.user_id,
                       token_id=principal.token_id,
                       allowed_client_ids=principal.allowed_client_ids)


async def get_edge_repository(db: AsyncSession = Depends(get_db)) -> EdgeRepository:
    return EdgeRepository(db)


def get_mapping_crypto(request: Request):
    """Returns the singleton MappingCrypto from app.state, or None when
    ANONYMIZATION_ENABLED=false. Routes that need it must check for None.
    """
    return getattr(request.app.state, "mapping_crypto", None)


async def get_anonymization_mapping_repo(
    db: AsyncSession = Depends(get_db),
    crypto=Depends(get_mapping_crypto),
):
    """Returns the mapping repo wired with the request's session + the
    process-wide crypto. Returns None when anonymization is disabled so
    routes can early-skip without conditional construction.
    """
    if crypto is None:
        return None
    from app.anonymization.repositories import AnonymizationMappingRepository
    return AnonymizationMappingRepository(db, crypto)


async def get_anonymization_audit_repo(
    db: AsyncSession = Depends(get_db),
    crypto=Depends(get_mapping_crypto),
):
    """Same disable gate as get_anonymization_mapping_repo — both
    factories key off whether app.state.mapping_crypto was published
    in the lifespan. Avoids the dual-gate (state vs settings)
    inconsistency that could let one repo go live while the other
    silently returns None.
    """
    if crypto is None:
        return None
    from app.anonymization.repositories import AnonymizationAuditRepository
    return AnonymizationAuditRepository(db)


def get_anonymization_engine(request: Request):
    """Return the singleton AnonymizationEngine, or None when disabled."""
    return getattr(request.app.state, "anonymization_engine", None)


def get_scope_collection(
    x_scope_collection: str | None = Header(default=None),
) -> str | None:
    """The collection a caller declares it is confined to, if it declares one.

    A backend cannot derive this from identity: a deployment can route many
    callers through a single account, and then identity distinguishes nothing.
    So the caller supplies the fact and the backend supplies the decision —
    which is not the same as letting the caller do the filtering. What a caller
    can assert is only ever a NARROWING; it never widens what it may read.

    For a proxy, the useful property is that this is set from its own
    configuration rather than from anything its tool-calling side can reach.
    """
    return x_scope_collection or None


def _collection_denies(doc: dict, scope_collection: str | None) -> bool:
    """True when a declared scope excludes this document."""
    if scope_collection is None:
        return False
    return scope_collection not in (doc.get("collections") or [])


async def resolve_doc_scope(
    doc_id: str,
    registry,
    settings,
    current_user: str,
    scope_collection: str | None = None,
) -> tuple[dict, set[str] | None]:
    """Resolve one doc_id to (document, allowed_doc_ids) for the calling user.

    Returns the document record plus the set to hand to
    ``VectorStoreManager.get_chunks_by_doc(..., allowed_doc_ids=...)``. None
    means the deployment has isolation switched off, i.e. unrestricted by
    configuration rather than by omission.

    Raises 404 for an unknown doc and 403 for one that belongs to someone else.

    This exists once rather than inline per route on purpose: the same six lines
    copied into each handler is how one copy ends up missing, and a missing copy
    looks exactly like a route that never needed one.
    """
    from fastapi import HTTPException

    # `is True`, not truthiness: a fail-closed switch must fire on an explicit
    # True and on nothing else. Anything that merely evaluates truthy — a config
    # object that answers every attribute, the string "false" from an env file
    # that skipped coercion — would otherwise turn the strict posture on by
    # accident, which is the one direction a safety switch must never drift in.
    if scope_collection is None and getattr(
            settings, "scope_collection_required", False) is True:
        raise HTTPException(
            status_code=403,
            detail="This deployment requires a declared collection scope")
    doc = await registry.get(doc_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    if settings.user_isolation != "none" and doc.get("user_id") != current_user:
        raise HTTPException(status_code=403, detail="Not authorized for this document")
    if _collection_denies(doc, scope_collection):
        # Same status as the ownership refusal on purpose: the two are one
        # question from the caller's side — "may I read this document" — and
        # answering them differently would tell a caller which of the two it
        # failed, i.e. that the document exists outside its scope.
        raise HTTPException(status_code=403, detail="Not authorized for this document")
    allowed = None if settings.user_isolation == "none" else {doc_id}
    return doc, allowed


async def resolve_multi_doc_scope(
    doc_ids: list[str],
    registry,
    settings,
    current_user: str,
    scope_collection: str | None = None,
) -> set[str] | None:
    """Allow-list for a request that may reach across several documents.

    Used where a traversal can follow links out of the requested document into
    others: the entry document being owned says nothing about the ones it points
    at, so the set — not a single id — is what the store must be given.
    """
    if settings.user_isolation == "none" and scope_collection is None:
        return None
    user_filter = current_user if settings.user_isolation != "none" else None
    owned = await registry.get_many_by_ids(list(doc_ids), user_id=user_filter)
    return {d["doc_id"] for d in owned
            if not _collection_denies(d, scope_collection)}
