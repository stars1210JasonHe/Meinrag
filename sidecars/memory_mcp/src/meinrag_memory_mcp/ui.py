"""Read-only browser viewer at /ui, on the same port as /mcp.

- **Static files.** `/ui`, `/ui/`, `/ui/app.js` and `/ui/app.css` are public (GET/HEAD)
  and carry no data. All scripts and styles are same-origin files, so the CSP needs no
  'unsafe-inline'.
- **Data.** `/ui/api/...` is JSON. It goes through the same Bearer-presence middleware as
  /mcp (no Bearer gives a 401 with no backend call). The caller's Authorization header is
  forwarded byte-for-byte to the backend's /memory routes. This sidecar holds no secret.
- **Read-only.** Only list/get/recall routes exist. Recall is a POST so the query never
  appears in a URL (and therefore never in an access log).
- **P2 (0.3.0).** GET facts / timeline / open-items / graph and POST recall-c (arm C, a
  read: it takes a query like recall). The backend's POST .../extract is a WRITE (it runs
  the LLM extractor and replaces facts) and has NO route here.
- **Audit.** One line per API call, in the same format as the MCP tools, with tool names
  `ui_*`. It never contains text, query, display_name or token.
- **Client text** is returned only as JSON (nosniff). The page builds its DOM with
  textContent and never parses HTML.
"""
from __future__ import annotations

import json
import time
from importlib import resources
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .audit import AuditLog, token_fingerprint
from .backend import Backend, BackendError, check_id, memory_path

AUTH_SCOPE_KEY = "meinrag_memory_authorization"     # same key server.py stashes
PUBLIC_PATHS = frozenset({"/ui", "/ui/", "/ui/app.js", "/ui/app.css"})
MAX_BODY = 16 * 1024
ALLOWED_K = range(1, 51)

CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
       "img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
SECURITY_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cache-Control": "no-store",
}


def is_public(scope) -> bool:
    """Exact paths only; never a prefix (so /ui/api/... is never public)."""
    return scope.get("method") in ("GET", "HEAD") and scope.get("path") in PUBLIC_PATHS


def _static(name: str) -> bytes:
    return resources.files("meinrag_memory_mcp").joinpath("static", name).read_bytes()


def _err(status: int | str, message: str) -> JSONResponse:
    if isinstance(status, int) and 400 <= status < 500:
        code = status
    elif status in ("bad_id",):
        code = 400
    else:
        code = 502                              # backend 5xx / timeout / unreachable
    return JSONResponse({"error": message}, status_code=code, headers=SECURITY_HEADERS)


def build_ui_routes(backend: Backend, audit: AuditLog) -> list[Route]:
    files = {"index.html": ("text/html; charset=utf-8", _static("index.html")),
             "app.js": ("text/javascript; charset=utf-8", _static("app.js")),
             "app.css": ("text/css; charset=utf-8", _static("app.css"))}

    def static(name):
        ctype, body = files[name]

        async def handler(request: Request) -> Response:
            return Response(body, media_type=ctype, headers=SECURITY_HEADERS)
        return handler

    async def run(request: Request, tool: str, client_id: str | None, chars_in: int,
                  steps) -> Response:
        parsed = request.scope.get(AUTH_SCOPE_KEY)
        if not parsed:                      # defence in depth: middleware refuses first
            return _err(401, "Unauthorized")
        raw, token = parsed
        status: int | str = "no_call"
        result: Any = None
        t0 = time.perf_counter()

        async def call(method, path, body=None):
            nonlocal status
            resp = await backend.request(method, path, authorization=raw, json_body=body)
            status = resp.status
            return resp.data

        try:
            result = await steps(call)
            return JSONResponse(result, headers=SECURITY_HEADERS)
        except BackendError as exc:
            status = exc.status
            return _err(exc.status, str(exc))
        finally:
            out = 0 if result is None else len(json.dumps(result, ensure_ascii=False))
            audit.write(tool=tool, client_id=client_id, status=status, chars_in=chars_in,
                        chars_out=out, duration_ms=(time.perf_counter() - t0) * 1000,
                        token_fp=token_fingerprint(token))

    def ids(request: Request, *names: str) -> list[str]:
        return [check_id(request.path_params[n], n) for n in names]

    async def list_clients(request: Request) -> Response:
        async def steps(call):
            return {"clients": await call("GET", memory_path("clients"))}
        return await run(request, "ui_list_clients", None, 0, steps)

    async def list_sessions(request: Request) -> Response:
        try:
            (cid,) = ids(request, "client_id")
        except BackendError as exc:
            return _err(exc.status, str(exc))

        async def steps(call):
            info = await call("GET", memory_path("clients", cid))
            sessions = await call("GET", memory_path("clients", cid, "sessions"))
            return {"client": info, "sessions": sessions}
        return await run(request, "ui_list_sessions", cid, 0, steps)

    async def get_session(request: Request) -> Response:
        try:
            cid, sid = ids(request, "client_id", "session_id")
        except BackendError as exc:
            return _err(exc.status, str(exc))

        async def steps(call):
            return await call("GET", memory_path("clients", cid, "sessions", sid))
        return await run(request, "ui_get_session", cid, 0, steps)

    async def recall(request: Request) -> Response:
        try:
            (cid,) = ids(request, "client_id")
        except BackendError as exc:
            return _err(exc.status, str(exc))
        body = await request.body()
        if len(body) > MAX_BODY:
            return _err(413, "Request too large.")
        try:
            data = json.loads(body or b"{}")
        except (ValueError, UnicodeDecodeError):
            return _err(400, "Body must be JSON.")
        query, k = (data.get("query"), data.get("k", 10)) if isinstance(data, dict) else (None, None)
        if not isinstance(query, str) or not query.strip():
            return _err(422, "query must be a non-empty string.")
        if not isinstance(k, int) or isinstance(k, bool) or k not in ALLOWED_K:
            return _err(422, "k must be an integer 1..50.")

        async def steps(call):
            return await call("POST", memory_path("clients", cid, "recall"),
                              {"query": query, "k": k})
        return await run(request, "ui_recall", cid, len(query), steps)

    # ── P2: read-only views over the extracted facts ────────────────────────────
    def p2_get(tool: str, leaf: str):
        """GET /ui/api/clients/{client_id}/<leaf> -> GET /memory/clients/<id>/<leaf>.
        No query parameters are forwarded (the page never sends any)."""
        async def handler(request: Request) -> Response:
            try:
                (cid,) = ids(request, "client_id")
            except BackendError as exc:
                return _err(exc.status, str(exc))

            async def steps(call):
                return await call("GET", memory_path("clients", cid, leaf))
            return await run(request, tool, cid, 0, steps)
        return handler

    async def recall_c(request: Request) -> Response:
        try:
            (cid,) = ids(request, "client_id")
        except BackendError as exc:
            return _err(exc.status, str(exc))
        body = await request.body()
        if len(body) > MAX_BODY:
            return _err(413, "Request too large.")
        try:
            data = json.loads(body or b"{}")
        except (ValueError, UnicodeDecodeError):
            return _err(400, "Body must be JSON.")
        if not isinstance(data, dict):
            return _err(422, "Body must be a JSON object.")
        query, k = data.get("query"), data.get("k")
        if not isinstance(query, str) or not query.strip():
            return _err(422, "query must be a non-empty string.")
        # k is optional here: absent = the backend's CLIENT_MEMORY_RECALL_C_K.
        if k is not None and (not isinstance(k, int) or isinstance(k, bool)
                              or k not in ALLOWED_K):
            return _err(422, "k must be an integer 1..50.")
        payload: dict[str, Any] = {"query": query}
        if k is not None:
            payload["k"] = k

        async def steps(call):
            return await call("POST", memory_path("clients", cid, "recall-c"), payload)
        return await run(request, "ui_recall_c", cid, len(query), steps)

    return [
        Route("/ui", static("index.html"), methods=["GET", "HEAD"]),
        Route("/ui/", static("index.html"), methods=["GET", "HEAD"]),
        Route("/ui/app.js", static("app.js"), methods=["GET", "HEAD"]),
        Route("/ui/app.css", static("app.css"), methods=["GET", "HEAD"]),
        Route("/ui/api/clients", list_clients, methods=["GET"]),
        Route("/ui/api/clients/{client_id}/sessions", list_sessions, methods=["GET"]),
        Route("/ui/api/clients/{client_id}/sessions/{session_id}", get_session,
              methods=["GET"]),
        Route("/ui/api/clients/{client_id}/recall", recall, methods=["POST"]),
        Route("/ui/api/clients/{client_id}/facts", p2_get("ui_facts", "facts"),
              methods=["GET"]),
        Route("/ui/api/clients/{client_id}/timeline", p2_get("ui_timeline", "timeline"),
              methods=["GET"]),
        Route("/ui/api/clients/{client_id}/open-items",
              p2_get("ui_open_items", "open-items"), methods=["GET"]),
        Route("/ui/api/clients/{client_id}/graph", p2_get("ui_graph", "graph"),
              methods=["GET"]),
        Route("/ui/api/clients/{client_id}/recall-c", recall_c, methods=["POST"]),
    ]
