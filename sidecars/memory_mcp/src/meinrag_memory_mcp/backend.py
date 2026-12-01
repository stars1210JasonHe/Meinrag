"""The only module that talks to the MEINRAG backend. Every request goes to a
/memory/... path and carries the caller's Authorization header byte-for-byte; nothing
else identifies the caller (no X-User-Id: the backend derives the user from the token).

Errors become `BackendError` carrying the HTTP status (or a transport kind) and a
short fixed message. The backend body is never read into an error message, and the
original httpx exception is not chained (its repr carries the request URL)."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

from .config import Settings

# Backend ids are uuid4().hex today. The check exists so a model-chosen id can never
# change the PATH (no '/', '.', '%', '?'), i.e. cannot reach a non-/memory route.
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# status -> message. Fixed strings only: never the backend body, never client text.
_STATUS_MESSAGES: dict[int, str] = {
    400: "Backend rejected the request as malformed (400).",
    401: "Unauthorized: the backend rejected this memory token (401).",
    403: "Forbidden by the backend (403).",
    404: "Not found: no such client or session for this token (404).",
    409: "Conflict (409): the client is being deleted, or its stored embedding model "
         "differs from the server's. Do not retry blindly.",
    413: "Too large (413): the backend refused the payload size.",
    422: "Backend rejected the input (422). Check: source_type is one of the four "
         "values; text is non-empty and within the session size limit; query is "
         "1..2000 chars; k is 1..50; no NUL characters; display_name 1..200 chars.",
    502: "Backend could not reach its embedding provider (502). Try again later.",
    503: "Client memory is unavailable on the backend (503). Try again later.",
}


class BackendError(Exception):
    """`status` is the HTTP status, or one of 'timeout' | 'unreachable' |
    'bad_response' | 'bad_id'."""

    def __init__(self, status: int | str, message: str) -> None:
        super().__init__(message)
        self.status = status


def message_for_status(status: int) -> str:
    if status in _STATUS_MESSAGES:
        return _STATUS_MESSAGES[status]
    if status >= 500:
        return f"Backend error ({status}). Try again later."
    return f"Unexpected backend response ({status})."


def check_id(value: Any, field: str) -> str:
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise BackendError("bad_id", f"`{field}` is not a valid id.")
    return value


@dataclass
class Response:
    status: int
    data: Any


class Backend:
    def __init__(self, settings: Settings,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._settings = settings
        self._transport = transport

    async def request(self, method: str, path: str, *, authorization: bytes,
                      json_body: dict[str, Any] | None = None) -> Response:
        """`path` must be built from `memory_path`; `authorization` is the raw header."""
        if not path.startswith("/memory/"):
            raise AssertionError("backend path must be under /memory/")
        headers: list[tuple[bytes, bytes]] = [(b"authorization", authorization),
                                              (b"accept", b"application/json")]
        try:
            # trust_env=False: no proxy / netrc from the environment -- the only
            # destination is MEINRAG_BACKEND_URL.
            async with httpx.AsyncClient(timeout=self._settings.request_timeout,
                                         transport=self._transport, trust_env=False,
                                         follow_redirects=False) as client:
                resp = await client.request(method, self._settings.url(path),
                                            headers=headers, json=json_body)
        except httpx.TimeoutException:
            raise BackendError("timeout", "Backend timed out.") from None
        except httpx.HTTPError:
            raise BackendError("unreachable", "Backend unreachable.") from None

        if resp.status_code >= 400:
            raise BackendError(resp.status_code, message_for_status(resp.status_code))
        try:
            data = resp.json()
        except (ValueError, json.JSONDecodeError):
            raise BackendError("bad_response",
                               f"Backend returned a non-JSON body ({resp.status_code}).") from None
        return Response(resp.status_code, data)


def memory_path(*parts: str) -> str:
    """'/memory/clients/<id>/...' with every part percent-encoded (belt to check_id's braces)."""
    return "/memory/" + "/".join(quote(p, safe="") for p in parts)
