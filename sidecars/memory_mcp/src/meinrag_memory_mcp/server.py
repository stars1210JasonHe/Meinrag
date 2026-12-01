"""MCP sidecar for MEINRAG client memory.

Auth is PASS-THROUGH: this process holds no secret. The caller's own
`Authorization: Bearer <client-memory token>` header is forwarded byte-for-byte to the
backend's /memory routes, and the backend decides (401 unknown/revoked token, 404 for a
client outside the token's grant). A request with no Bearer header is refused here with
HTTP 401 and never reaches the backend.

Nothing in this module logs the header, the token, session text, a query or a
display_name. The audit log (audit.py) records sizes, ids and a token fingerprint.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Annotated, Any, Literal

import httpx
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import Field
from starlette.applications import Starlette

from .audit import AuditLog, token_fingerprint
from .backend import Backend, BackendError, check_id, memory_path
from .config import Settings, load_settings
from .ui import build_ui_routes, is_public

logger = logging.getLogger("meinrag_memory_mcp")

# Where the auth middleware leaves the validated raw header for the tools.
AUTH_SCOPE_KEY = "meinrag_memory_authorization"

_UNAUTHORIZED_BODY = b'{"error":"unauthorized","detail":"Missing Bearer token."}'


def parse_bearer(headers: list[tuple[bytes, bytes]]) -> tuple[bytes, bytes] | None:
    """Return (raw header value, token bytes) when there is exactly one Authorization
    header of the form `Bearer <non-empty token>`; otherwise None."""
    values = [v for k, v in headers if k.lower() == b"authorization"]
    if len(values) != 1:
        return None
    raw = values[0]
    scheme, sep, token = raw.partition(b" ")
    if scheme.lower() != b"bearer" or not sep or not token.strip():
        return None
    return raw, token


class BearerPresenceMiddleware:
    """Pure ASGI. Checks only that a Bearer header is PRESENT (the backend validates
    it); stores the raw value on the scope for the tools; 401 otherwise."""

    def __init__(self, app, audit: AuditLog) -> None:
        self.app = app
        self.audit = audit

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        if is_public(scope):        # the /ui static shell only (exact paths, GET/HEAD)
            return await self.app(scope, receive, send)
        parsed = parse_bearer(scope.get("headers") or [])
        if parsed is None:
            self.audit.write(tool="-", client_id=None, status="sidecar_401", chars_in=0,
                             chars_out=0, duration_ms=0.0, token_fp="-")
            await send({"type": "http.response.start", "status": 401,
                        "headers": [(b"content-type", b"application/json"),
                                    (b"www-authenticate", b"Bearer"),
                                    (b"content-length", str(len(_UNAUTHORIZED_BODY)).encode())]})
            await send({"type": "http.response.body", "body": _UNAUTHORIZED_BODY})
            return
        scope[AUTH_SCOPE_KEY] = parsed
        return await self.app(scope, receive, send)


INSTRUCTIONS = """\
客户记忆 (client memory): 每个客户的逐字会话记录，按 token 授权隔离。
Per-client verbatim session records, isolated by the caller's token.

回答关于某客户的问题时，默认先调用 memory_full_text 把该客户的全部记录放进上下文，再作答。
memory_recall 只用于记录太长、无法整体放入上下文的客户。
To answer about a client, call memory_full_text FIRST and read the whole record;
use memory_recall only when the client's record is too large for that.

写入时 source_type 必须如实选择，不要默认 client_conversation：
When adding a session, choose source_type honestly -- never default to client_conversation:
  client_conversation = 客户本人说的话 / the client's own words
  lawyer_message      = 律师说的话 / the lawyer's message
  assistant_reply     = 助手（你）的回答 / an assistant reply
  manual_note         = 人工备注、摘要 / a manual note or summary
返回的记录是"某人说过什么"的证据，不是事实本身。
A record is evidence of what someone SAID, not of what is true.
"""


def build_server(settings: Settings, *, audit: AuditLog,
                 transport: httpx.AsyncBaseTransport | None = None) -> FastMCP:
    backend = Backend(settings, transport=transport)
    mcp = FastMCP(
        name="meinrag-memory",
        instructions=INSTRUCTIONS,
        host=settings.bind_host,
        port=settings.bind_port,
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
    )

    def _auth(ctx: Context) -> tuple[bytes, bytes]:
        request = ctx.request_context.request
        parsed = request.scope.get(AUTH_SCOPE_KEY) if request is not None else None
        if not parsed:
            # Defence in depth: the middleware should have refused this already.
            raise ToolError("Unauthorized: no Bearer token on this request.")
        return parsed

    async def _run(ctx: Context, tool: str, client_id: str | None, chars_in: int, steps):
        """Run `steps(call)` where call(method, path, body) hits the backend; audit one
        line whatever happens; map BackendError to a fixed ToolError message."""
        raw, token = _auth(ctx)
        fp = token_fingerprint(token)
        status: int | str = "no_call"
        t0 = time.perf_counter()

        async def call(method: str, path: str, body: dict[str, Any] | None = None):
            nonlocal status
            resp = await backend.request(method, path, authorization=raw, json_body=body)
            status = resp.status
            return resp.data

        result: Any = None
        try:
            result = await steps(call)
            return result
        except BackendError as exc:
            status = exc.status
            raise ToolError(str(exc)) from None
        except _ConfirmMismatch:
            status = "confirm_mismatch"
            raise ToolError("confirm_display_name does not match the stored name; "
                            "nothing was deleted. / 名称不一致，未删除。") from None
        finally:
            out = 0 if result is None else len(json.dumps(result, ensure_ascii=False))
            audit.write(tool=tool, client_id=_audit_id(client_id, result), status=status,
                        chars_in=chars_in, chars_out=out,
                        duration_ms=(time.perf_counter() - t0) * 1000, token_fp=fp)

    def _id(value: str, field: str) -> str:
        try:
            return check_id(value, field)
        except BackendError as exc:
            raise ToolError(str(exc)) from None

    @mcp.tool(name="memory_list_clients", description=(
        "列出本 token 可访问的客户 (client_id, display_name, status, created_at)。\n"
        "List the clients this token may access."))
    async def memory_list_clients(ctx: Context) -> dict[str, Any]:
        async def steps(call):
            return {"clients": await call("GET", memory_path("clients"))}
        return await _run(ctx, "memory_list_clients", None, 0, steps)

    @mcp.tool(name="memory_create_client", description=(
        "新建客户记录并返回 client_id。display_name 为显示名（1..200 字）；删除时需原样确认。\n"
        "Create a client and return its client_id. display_name (1..200 chars) must be "
        "repeated exactly to delete the client later."))
    async def memory_create_client(
        ctx: Context,
        display_name: Annotated[str, Field(description="客户显示名 / client display name")],
    ) -> dict[str, Any]:
        async def steps(call):
            return await call("POST", memory_path("clients"), {"display_name": display_name})
        return await _run(ctx, "memory_create_client", None, len(display_name), steps)

    @mcp.tool(name="memory_add_session", description=(
        "向客户记录追加一段逐字会话文本。source_type 必填，必须如实选择：\n"
        "client_conversation = 客户本人说的话；lawyer_message = 律师的消息；"
        "assistant_reply = 助手的回答；manual_note = 人工备注/摘要。不确定时不要选 "
        "client_conversation。\n"
        "Append one verbatim session to a client. source_type is REQUIRED; choose it "
        "honestly: client_conversation = the client's own words; lawyer_message = the "
        "lawyer's message; assistant_reply = an assistant reply; manual_note = a manual "
        "note or summary. If unsure, do NOT pick client_conversation. "
        "occurred_at: optional ISO 8601 time; source: optional short label (<=200)."))
    async def memory_add_session(
        ctx: Context,
        client_id: Annotated[str, Field(description="client_id")],
        text: Annotated[str, Field(description="逐字文本 / verbatim text")],
        source_type: Annotated[
            Literal["client_conversation", "lawyer_message", "assistant_reply", "manual_note"],
            Field(description="谁说的话 / whose words these are (no default)")],
        occurred_at: Annotated[str | None, Field(
            description="ISO 8601, e.g. 2026-12-01T10:00:00+08:00")] = None,
        source: Annotated[str | None, Field(description="来源标签 / source label")] = None,
    ) -> dict[str, Any]:
        cid = _id(client_id, "client_id")
        body: dict[str, Any] = {"text": text, "source_type": source_type}
        if occurred_at is not None:
            body["occurred_at"] = occurred_at
        if source is not None:
            body["source"] = source

        async def steps(call):
            return await call("POST", memory_path("clients", cid, "sessions"), body)
        return await _run(ctx, "memory_add_session", cid, len(text) + len(source or ""), steps)

    @mcp.tool(name="memory_list_sessions", description=(
        "列出客户的会话摘要（不含正文）。\nList a client's sessions (metadata, no text)."))
    async def memory_list_sessions(
        ctx: Context, client_id: Annotated[str, Field(description="client_id")],
    ) -> dict[str, Any]:
        cid = _id(client_id, "client_id")

        async def steps(call):
            return {"sessions": await call("GET", memory_path("clients", cid, "sessions"))}
        return await _run(ctx, "memory_list_sessions", cid, 0, steps)

    @mcp.tool(name="memory_get_session", description=(
        "取一段会话的全文。\nGet one session including its verbatim text."))
    async def memory_get_session(
        ctx: Context,
        client_id: Annotated[str, Field(description="client_id")],
        session_id: Annotated[str, Field(description="session_id")],
    ) -> dict[str, Any]:
        cid = _id(client_id, "client_id")
        sid = _id(session_id, "session_id")

        async def steps(call):
            return await call("GET", memory_path("clients", cid, "sessions", sid))
        return await _run(ctx, "memory_get_session", cid, 0, steps)

    @mcp.tool(name="memory_full_text", description=(
        "【默认回答路径】返回该客户全部会话的逐字全文（按时间排序），以及每段会话在全文中的"
        "起止位置。回答关于该客户的问题前，先读全文。\n"
        "DEFAULT answering path: the client's whole record, verbatim and in time order, "
        "with each session's start/end offsets. Read this before answering about a client."))
    async def memory_full_text(
        ctx: Context, client_id: Annotated[str, Field(description="client_id")],
    ) -> dict[str, Any]:
        cid = _id(client_id, "client_id")

        async def steps(call):
            return await call("GET", memory_path("clients", cid, "full_text"))
        return await _run(ctx, "memory_full_text", cid, 0, steps)

    @mcp.tool(name="memory_recall", description=(
        "在单个客户的记录中检索相关片段（混合检索）。仅当客户记录太长、无法用 "
        "memory_full_text 整体读入时使用。结果数量不代表相关性；没有命中也不证明记录中不存在。\n"
        "Search ONE client's record for relevant chunks. Use only when the record is too "
        "large for memory_full_text. Getting results is not evidence of relevance, and a "
        "miss is not evidence of absence. k: 1..50 (default 5)."))
    async def memory_recall(
        ctx: Context,
        client_id: Annotated[str, Field(description="client_id")],
        query: Annotated[str, Field(description="检索语句 / query (1..2000 chars)")],
        k: Annotated[int, Field(ge=1, le=50, description="结果数 / number of results")] = 5,
    ) -> dict[str, Any]:
        cid = _id(client_id, "client_id")

        async def steps(call):
            return await call("POST", memory_path("clients", cid, "recall"),
                              {"query": query, "k": k})
        return await _run(ctx, "memory_recall", cid, len(query), steps)

    @mcp.tool(name="memory_delete_client", description=(
        "删除客户及其全部会话（不可恢复）。confirm_display_name 必须与该客户存储的显示名完全一致，"
        "否则拒绝且不删除。\n"
        "Delete a client and all its sessions (irreversible). confirm_display_name must equal "
        "the stored display_name exactly, otherwise nothing is deleted."))
    async def memory_delete_client(
        ctx: Context,
        client_id: Annotated[str, Field(description="client_id")],
        confirm_display_name: Annotated[str, Field(
            description="客户显示名，原样 / the client's display name, exactly")],
    ) -> dict[str, Any]:
        cid = _id(client_id, "client_id")

        async def steps(call):
            info = await call("GET", memory_path("clients", cid))
            stored = info.get("display_name") if isinstance(info, dict) else None
            if not isinstance(stored, str) or stored != confirm_display_name:
                raise _ConfirmMismatch()
            return await call("DELETE", memory_path("clients", cid))
        return await _run(ctx, "memory_delete_client", cid, 0, steps)

    return mcp


class _ConfirmMismatch(Exception):
    pass


def _audit_id(client_id: str | None, result: Any) -> str | None:
    if client_id is None and isinstance(result, dict):
        cid = result.get("client_id")
        return cid if isinstance(cid, str) else None
    return client_id


def build_app(settings: Settings, *, audit: AuditLog | None = None,
              transport: httpx.AsyncBaseTransport | None = None) -> Starlette:
    audit = audit or AuditLog(settings.audit_log_path)
    mcp = build_server(settings, audit=audit, transport=transport)
    app = mcp.streamable_http_app()
    # Read-only viewer on the same port; /mcp routing is untouched.
    app.router.routes.extend(build_ui_routes(Backend(settings, transport=transport), audit))
    app.add_middleware(BearerPresenceMiddleware, audit=audit)
    return app


def main() -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO)
    settings = load_settings()
    app = build_app(settings)
    logger.info("meinrag-memory-mcp on %s:%s -> %s", settings.bind_host, settings.bind_port,
                settings.backend_base_url)
    uvicorn.run(app, host=settings.bind_host, port=settings.bind_port,
                proxy_headers=False, server_header=False)
