# meinrag-memory-mcp

An MCP server (streamable HTTP, `/mcp`) that exposes MEINRAG's client memory API
(`/memory/...`) to an agent. It is a thin proxy with an audit log. It does not
reimplement any memory logic.

## Auth: pass-through, no secret held here

- The caller sends `Authorization: Bearer <client-memory token>`. The token is issued
  with `python -m app.memory.tokens issue ...` on the backend.
- The sidecar forwards that header **byte for byte** to the backend and sends no other
  identity: no `X-User-Id`, no cookies, no forwarded-for. The backend decides the result:
  - 401: the token is unknown or revoked.
  - 404: the client is outside the token's grant.
- No header, an empty one, a non-Bearer one, or two `Authorization` headers → **401 at
  the sidecar**, with **no backend call**.
- The sidecar has no token setting and no token check of its own. Revoking a token on the
  backend takes effect at once.
- Ids passed by the model (`client_id`, `session_id`) must match `[A-Za-z0-9_-]{1,64}`,
  and each one is percent-encoded into the path. A model-chosen id therefore cannot
  change the route; every call stays under `/memory/`.

## Tools

| Tool | Backend call |
|---|---|
| `memory_list_clients()` | `GET /memory/clients` → `{"clients": [...]}` |
| `memory_create_client(display_name)` | `POST /memory/clients` |
| `memory_add_session(client_id, text, source_type, occurred_at?, source?)` | `POST /memory/clients/{id}/sessions` |
| `memory_list_sessions(client_id)` | `GET /memory/clients/{id}/sessions` → `{"sessions": [...]}` |
| `memory_get_session(client_id, session_id)` | `GET /memory/clients/{id}/sessions/{sid}` |
| `memory_full_text(client_id)` | `GET /memory/clients/{id}/full_text` |
| `memory_recall(client_id, query, k=5)` | `POST /memory/clients/{id}/recall` |
| `memory_delete_client(client_id, confirm_display_name)` | `GET /memory/clients/{id}`, then `DELETE` only if the name matches exactly |

- **`source_type` has no default.** Its value is one of:
  - `client_conversation`: the client's own words;
  - `lawyer_message`;
  - `assistant_reply`;
  - `manual_note`.

  The tool description tells the model to choose honestly.
- **`memory_full_text` is the default way to answer** (design arm A: put the whole record
  in context). `memory_recall` is for clients whose record is too large for that.
- **Delete** reads the stored `display_name` and compares it with `confirm_display_name`
  by exact string equality: no trimming, no case folding. On a mismatch it refuses and
  issues no `DELETE`.

Tool descriptions and the server instructions are in Chinese and English.

## Viewer (`/ui`, read-only)

A browser page on the same port: `http://<host>:8770/ui`. It is Chinese, works on a
phone, and follows the system light/dark setting.

- **Token.** The page asks for the client-memory token and keeps it in
  `sessionStorage` only: no cookies, no `localStorage`, never in a URL. Closing the tab
  clears it. A 401 from the backend clears it as well.
- **Auth.** `/ui`, `/ui/app.js` and `/ui/app.css` are public and contain no data. Every
  data call goes to `/ui/api/...` with `Authorization: Bearer`. Those calls pass the same
  Bearer-presence middleware as `/mcp` (no Bearer → 401, no backend call), and the header
  is forwarded to the backend byte for byte. The sidecar still holds no secret.
- **Read-only.** The page can:
  - list clients;
  - show a client's session timeline (time, a coloured label 客户/律师/助手/备注,
    source, character count);
  - open a session's full verbatim text;
  - run a recall search with k = 5/10/30. The hit is highlighted in its session, using
    the chunk's `start_char`/`end_char` when they check out, otherwise a substring
    search.

  From 0.3.0 (backend P2, PR #36) each client also has tabs:
  - **事实** (facts): type, speaker role, stated date, status (active / superseded / open /
    done). Supersession is shown as a chain, newest first, with the stored reason (taken
    from the graph's `supersedes` edges). Clicking a fact opens its session with the
    verbatim quote highlighted (same offset conversion and substring fallback as recall).
  - **时间线** (fact timeline): ordered as the backend orders it, with the date basis the
    backend reports (`event_date` or `stated_at`).
  - **待办** (open items): open to-dos and their due dates.
  - **关系图** (graph): an SVG built with `createElementNS` from the `<svg>` element's own
    namespace; facts on an inner ring, entities on an outer ring with radial labels. No
    library, no iteration. Clicking a node shows its facts.
  - A recall mode switch: 原文检索 (`/recall`) or 检索 C (`/recall-c`, arm C).

  No facts yet (extraction not run, or switched off), or a 404 from a P2 route (memory or
  P2 not enabled on the backend), shows 尚未抽取事实 instead of an error.

  There are no create, add, delete or extract routes: the backend's `POST .../extract` is a
  write (it runs the LLM extractor) and the viewer has no route to it. Recall and recall-c
  are POSTs, so the query never appears in a URL or an access log.
- **Data routes.**

  | Route | Audit tool name |
  |---|---|
  | `GET /ui/api/clients` | `ui_list_clients` |
  | `GET /ui/api/clients/{id}/sessions` | `ui_list_sessions` (returns the client and its sessions) |
  | `GET /ui/api/clients/{id}/sessions/{sid}` | `ui_get_session` |
  | `POST /ui/api/clients/{id}/recall` `{"query", "k"}` | `ui_recall` |
  | `GET /ui/api/clients/{id}/facts` | `ui_facts` |
  | `GET /ui/api/clients/{id}/timeline` | `ui_timeline` |
  | `GET /ui/api/clients/{id}/open-items` | `ui_open_items` |
  | `GET /ui/api/clients/{id}/graph` | `ui_graph` |
  | `POST /ui/api/clients/{id}/recall-c` `{"query", "k"?}` | `ui_recall_c` (no `k` = backend default) |

  The P2 GETs forward no query parameters.

  The audit line format is the same as for the MCP tools, with no text, query, name or
  token.
- **Browser hardening.**
  - Every response carries a strict CSP: `default-src 'none'`; script, style, connect
    and img are `'self'` only; no `unsafe-inline`, no external hosts; `frame-ancestors
    'none'`.
  - It also carries `nosniff`, `Referrer-Policy: no-referrer` and `Cache-Control:
    no-store`.
  - Client text is untrusted. It reaches the DOM only through `textContent` /
    `createTextNode`, and `app.js` contains no HTML sink. The tests run the renderers in
    a fake DOM that throws on `innerHTML`, using `<script>` / `<img onerror>` payloads.

## Errors

Backend failures become short, fixed `ToolError` messages. A message never contains the
backend body, the caller's text, or the httpx exception (which would carry the URL).

| Backend result | Message |
|---|---|
| 401 | Unauthorized |
| 404 | Not found |
| 409 | Conflict (the client is being deleted, or the embedding model differs) |
| 413 | Too large |
| 422 | A fixed checklist of the input limits |
| 502 | Embedding provider |
| 503 | Unavailable |
| other 5xx | Backend error |
| timeout | Timed out |
| connection failure | Unreachable |
| non-JSON body | Non-JSON |

## Audit log

The log (`MEINRAG_AUDIT_LOG`) has one JSON line per tool call, and one per 401 refused
here. It rotates at 5 MB × 5 files.

```json
{"ts": "...", "tool": "memory_recall", "client_id": "…", "status": 200,
 "chars_in": 42, "chars_out": 3120, "duration_ms": 87.3, "token_fp": "1a2b3c4d"}
```

- `token_fp` is `sha256(token)[:8]`: the first 8 hex digits of `memory_tokens.token_hash`,
  so a line can be matched to a token row.
- `status` is the HTTP status of the last backend call, or one of these:
  - `sidecar_401`
  - `confirm_mismatch`
  - `timeout`
  - `unreachable`
  - `bad_response`
  - `no_call`
- The log **never** contains the token, session text, a query, a display_name or a
  backend body.
- A call with a malformed id, or one that fails the MCP argument schema (for example a `k` out of range or a missing
  `source_type`) is rejected by the MCP layer before the tool runs. It is not audited, and
  it never reaches the backend.

The process logs nothing else that contains caller data. The uvicorn access log prints
only the method, path, status and peer address.

## Configuration (environment)

| Variable | Default |
|---|---|
| `MEINRAG_BACKEND_URL` | `http://backend:8000` |
| `MEINRAG_MCP_HOST` / `MEINRAG_MCP_PORT` | `0.0.0.0` / `8770` |
| `MEINRAG_REQUEST_TIMEOUT` | `60` (seconds) |
| `MEINRAG_AUDIT_LOG` | `/data/meinrag_mcp_memory_audit.log` |

A bad value (a non-number, a port out of range, a URL that is not http(s)) fails at
startup. If the audit file cannot be opened, startup also fails.

## Tests (offline)

```bash
cd sidecars/memory_mcp
uv sync --group dev
uv run pytest -q
```

The real ASGI app runs (auth middleware + FastMCP streamable HTTP) with an
`httpx.MockTransport` fake backend. Covered:

- the header is forwarded byte-exact;
- a missing header gives a 401 with 0 backend calls;
- each tool's method, path and JSON;
- the error mapping;
- a delete-name mismatch makes 0 `DELETE` calls;
- bad ids make 0 calls;
- the audit fields;
- a leak sweep with token and text markers over the audit file, all loggers at DEBUG,
  stdout and stderr, each with a positive control.
- viewer (`tests/test_ui.py`):
  - `/ui` is served with no token and the CSP present;
  - `/ui/api/*` gives a 401 with 0 backend calls;
  - the header is passed through byte-exact;
  - there are no write routes;
  - the audit format matches;
  - a leak sweep with a positive control;
  - the XSS payloads are rendered through `tests/ui_dom_check.js` (needs `node`; the test
    is skipped without it locally and required under `CI`), with a positive control.
- viewer P2 (`tests/test_ui_p2.py`, `tests/ui_dom_check_p2.js`):
  - the exact route table (no `extract`, nothing new public), no write methods;
  - 401 with 0 backend calls, byte-exact header pass-through, bad ids refused with 0 calls,
    a foreign client's 404 passed on as the fixed message;
  - one audit line per call with no fact text, quote, entity name, reason, query or token
    (positive control included);
  - payloads in fact text, quotes, entity names and aliases, reasons, dates and enum fields
    rendered as text in a fake DOM that throws on `innerHTML`;
  - the fact highlight picks the right copy of a repeated quote after astral characters;
  - the graph layout for 0, 1, 100 and 60 + 30 nodes: every node and label inside the
    viewBox, no two nodes overlapping.

## Docker

```bash
docker build -t meinrag-memory-mcp:0.1.0 sidecars/memory_mcp
docker run -d --name meinrag-memory-mcp --restart unless-stopped \
  --network meinrag-deploy_default \
  -p 127.0.0.1:8770:8770 \
  -v meinrag-deploy_mcp_audit:/data \
  -e MEINRAG_BACKEND_URL=http://backend:8000 \
  meinrag-memory-mcp:0.1.0
```

- The image runs as uid 10001 (`mcp`), and `/data` must be writable by that user.
- A **new**, empty named volume inherits the image's `/data` ownership. An existing volume
  keeps its own ownership, so check it first with
  `docker run --rm -v meinrag-deploy_mcp_audit:/data python:3.13-slim ls -ln /data`.
- At runtime the image makes no network call other than to `MEINRAG_BACKEND_URL`. It has
  no uv, and httpx runs with `trust_env=False`.

## Client config (Claude Code)

```json
{"mcpServers": {"meinrag-memory": {
  "type": "http",
  "url": "http://<host>:8770/mcp",
  "headers": {"Authorization": "Bearer ${MEINRAG_MEMORY_TOKEN}"}}}}
```

Keep the token in the client's environment or `.env`, never in this file.
