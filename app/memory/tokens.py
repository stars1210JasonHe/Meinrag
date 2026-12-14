"""Bearer tokens for /memory (design §6) -- issued, granted and revoked HERE ONLY.

No HTTP route creates, lists or revokes tokens. Usage (DATABASE_URL from the env /
.env as for the app, or --database-url):

    python -m app.memory.tokens issue  --label assistant --owner admin
    python -m app.memory.tokens grant  --token-id <id> --client <client_id>
    python -m app.memory.tokens revoke --token-id <id>
    python -m app.memory.tokens list

`issue` prints the raw token ONCE. Only sha256(token) is stored; the raw value is
never written to the DB or to any log. `list` shows ids, labels, owner, dates and
client counts -- never hashes, never tokens.
"""
from __future__ import annotations

import argparse
import asyncio
import secrets
import sys
import uuid
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    MemoryClientModel, MemoryTokenClientModel, MemoryTokenModel, UserModel,
)

TOKEN_BYTES = 32


class TokenError(Exception):
    """A CLI request that cannot be honoured. The message never contains a token."""


async def issue_token(db: AsyncSession, label: str, owner_user_id: str) -> tuple[str, str]:
    """Create a token. Returns (token_id, raw_token); the raw token is not stored."""
    if not label.strip():
        raise TokenError("label must not be empty")
    if await db.get(UserModel, owner_user_id) is None:
        raise TokenError(f"no such user: {owner_user_id}")
    raw = secrets.token_urlsafe(TOKEN_BYTES)
    token_id = uuid.uuid4().hex
    db.add(MemoryTokenModel(token_id=token_id, token_hash=MemoryTokenModel.hash_raw(raw),
                            label=label, owner_user_id=owner_user_id))
    await db.commit()
    return token_id, raw


async def _live_token(db: AsyncSession, token_id: str) -> MemoryTokenModel:
    tok = await db.get(MemoryTokenModel, token_id)
    if tok is None:
        raise TokenError(f"no such token: {token_id}")
    if tok.revoked_at is not None:
        raise TokenError(f"token {token_id} is revoked")
    return tok


async def grant(db: AsyncSession, token_id: str, client_id: str) -> bool:
    """Let a token reach a client. Returns False if it already could.

    Refused when the client is not active, or belongs to a different user than the
    token: the auxiliary owner check would answer 404 for it anyway, so a grant
    across owners could only ever look like a broken grant.
    """
    tok = await _live_token(db, token_id)
    client = await db.get(MemoryClientModel, client_id)
    if client is None or client.status != "active":
        raise TokenError(f"no active client: {client_id}")
    if client.owner_user_id != tok.owner_user_id:
        raise TokenError(f"client {client_id} is owned by another user than token {token_id}")
    if await db.get(MemoryTokenClientModel, (token_id, client_id)) is not None:
        return False
    db.add(MemoryTokenClientModel(token_id=token_id, client_id=client_id))
    await db.commit()
    return True


async def revoke(db: AsyncSession, token_id: str) -> bool:
    """Revoke a token (effective on its next request). Returns False if already revoked."""
    tok = await db.get(MemoryTokenModel, token_id)
    if tok is None:
        raise TokenError(f"no such token: {token_id}")
    if tok.revoked_at is not None:
        return False
    tok.revoked_at = datetime.now(timezone.utc)
    await db.commit()
    return True


async def list_tokens(db: AsyncSession) -> list[dict]:
    counts = dict((await db.execute(
        select(MemoryTokenClientModel.token_id, func.count())
        .group_by(MemoryTokenClientModel.token_id))).all())
    rows = (await db.execute(
        select(MemoryTokenModel.token_id, MemoryTokenModel.label, MemoryTokenModel.owner_user_id,
               MemoryTokenModel.created_at, MemoryTokenModel.revoked_at)
        .order_by(MemoryTokenModel.created_at))).all()
    return [{"token_id": r.token_id, "label": r.label, "owner": r.owner_user_id,
             "created_at": r.created_at, "revoked_at": r.revoked_at,
             "clients": counts.get(r.token_id, 0)} for r in rows]


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m app.memory.tokens",
                                description="Issue, grant, revoke and list /memory bearer tokens.")
    p.add_argument("--database-url", help="default: the app's DATABASE_URL setting")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("issue", help="create a token and print it once")
    s.add_argument("--label", required=True)
    s.add_argument("--owner", required=True, help="user_id that owns the token's clients")
    s = sub.add_parser("grant", help="let a token reach a client")
    s.add_argument("--token-id", required=True)
    s.add_argument("--client", required=True)
    s = sub.add_parser("revoke", help="revoke a token")
    s.add_argument("--token-id", required=True)
    sub.add_parser("list", help="ids, labels, dates and client counts (never tokens)")
    return p


async def _run(args) -> int:
    from app.db.session import create_engine_and_session

    url = args.database_url
    if not url:
        from app.config import Settings
        url = Settings().database_url
    engine, factory = create_engine_and_session(url)
    try:
        async with factory() as db:
            if args.cmd == "issue":
                token_id, raw = await issue_token(db, args.label, args.owner)
                print(f"token_id: {token_id}")
                print(f"token:    {raw}")
                print("The token is shown ONCE and is not stored (only its sha256). "
                      "Put it in the caller's secret store now.")
            elif args.cmd == "grant":
                added = await grant(db, args.token_id, args.client)
                print(f"granted {args.client} to {args.token_id}" if added
                      else f"{args.token_id} already had {args.client}")
            elif args.cmd == "revoke":
                done = await revoke(db, args.token_id)
                print(f"revoked {args.token_id}" if done else f"{args.token_id} was already revoked")
            else:
                for t in await list_tokens(db):
                    revoked = t["revoked_at"].isoformat() if t["revoked_at"] else "-"
                    print(f"{t['token_id']}  label={t['label']}  owner={t['owner']}  "
                          f"created={t['created_at'].isoformat()}  revoked={revoked}  "
                          f"clients={t['clients']}")
        return 0
    except TokenError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(_run(_parser().parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
