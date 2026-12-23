"""Client memory P2: extraction write path, fact reads (facts, timeline, open items,
graph) and recall arm C. Rules (quote check, attribution, supersession) live in
app/memory/extraction.py; this module does the I/O around them.

WRITE PATH (extract_sessions), same shape as ingest (service.py):
  read the sessions -> COMMIT (no DB transaction held across remote calls)
  -> extractor call per session + quote check + attribution  (remote, outside the lock)
  -> embed the kept facts' text                              (remote, outside the lock)
  -> [client_write_lock: in-process + PostgreSQL advisory]
       re-read client status == 'active' (+ tombstone), else refuse
       replace the facts of exactly these sessions (facts, fact-entities, runs)
       drop orphan entities; recompute ALL of the client's supersedes links
       rebuild + publish the fact index; COMMIT (releases the advisory lock)
  An index publish that is followed by a failed commit is rolled back to the old index.

Idempotent: extracting a session replaces that session's facts; the supersession plan
is recomputed from all facts, so the same sessions give the same links whatever the
order they were added or extracted in.

Nothing here logs fact text, quotes, subjects or entity names: only ids and counts.
"""
from __future__ import annotations

import hashlib
import json
import logging
from collections import Counter
from datetime import datetime, timezone
from collections.abc import Awaitable, Callable

import numpy as np
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    MemoryChunkModel, MemoryClientModel, MemoryEntityModel, MemoryExtractionRunModel,
    MemoryFactEntityModel, MemoryFactModel, MemoryLinkModel, MemoryLinkRunModel,
    MemorySessionModel,
)
from app.memory import service as svc
from app.memory.embeddings import MemoryEmbedder
from app.memory.extraction import (
    LINKS_PROMPT_VERSION, LINKS_SYSTEM_PROMPT, OPENAI_PROMPT_VERSION, QUOTE_CHECK_REASONS, ExtractionFailed, ExtractionOutput, FactExtractor,
    FactRef, OpenAIFactExtractor, SessionInput, ValidationReport, _ts, base_status, normalise_key,
    parse_links_payload, plan_submitted_links, plan_supersession,
    quote_still_valid, turn_spans, validate_candidates,
)
from app.memory.index import MemoryIndexManager, normalise_vectors
from app.memory.locking import client_write_lock

logger = logging.getLogger(__name__)

FACTS = "facts"     # the fact index's sub-directory (MemoryIndexManager sub=)


# ─── extraction ──────────────────────────────────────────────────────────────
async def _run_extractor(extractor: FactExtractor, s: SessionInput) -> ExtractionOutput:
    try:
        return await extractor.extract(s)
    except Exception as e:
        raise ExtractionFailed(type(e).__name__) from None


async def _known_subjects(db: AsyncSession, client_id: str) -> list[str]:
    rows = await db.execute(
        select(MemoryFactModel.subject).where(MemoryFactModel.client_id == client_id,
                                              MemoryFactModel.subject.is_not(None)).distinct())
    return sorted({r for (r,) in rows if r})


def _utc(dt: datetime) -> datetime:
    """Canonical occurred_at: aware UTC (naive = UTC, as in extraction._ts). The same
    session must give the same prompt (RECORDED AT) whether its row came from the
    request that created it (the caller's offset) or from a later read (the DB's)."""
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _session_input(s: MemorySessionModel, known: list[str]) -> SessionInput:
    return SessionInput(session_id=s.session_id, text=s.text, source_type=s.source_type,
                        occurred_at=_utc(s.occurred_at), turns=turn_spans(s.text),
                        known_subjects=tuple(known))


async def extraction_input(db: AsyncSession, client_id: str, session: MemorySessionModel,
                           max_chars: int) -> dict:
    """The exact chat messages OpenAIFactExtractor would send for this session if it were
    extracted alone right now (same SessionInput, same known subjects as extract_sessions),
    for an outside extractor (provider "submitted"). One source of truth for the prompt.
    A session over max_chars is never sent to an extractor: too_long, no messages."""
    if len(session.text) > max_chars:
        return {"session_id": session.session_id, "prompt_version": OPENAI_PROMPT_VERSION,
                "messages": [], "too_long": True}
    known = await _known_subjects(db, client_id)
    return {"session_id": session.session_id, "prompt_version": OPENAI_PROMPT_VERSION,
            "messages": OpenAIFactExtractor.build_messages(_session_input(session, known)),
            "too_long": False}


async def extract_sessions(
    db: AsyncSession,
    index: MemoryIndexManager,
    embedder: MemoryEmbedder,
    extractor: FactExtractor,
    *,
    client_id: str,
    user_id: str,
    session_ids: list[str] | None,
    min_quote_chars: int,
    max_chars: int,
    lawyer_labels: list[str],
    assistant_labels: list[str],
    link_source: str = "subject",
    _inside_lock: Callable[[], Awaitable[None]] | None = None,
) -> dict:
    """(Re)extract the given sessions (None = all of the client's). Returns a report of
    counts. Raises ClientNotFound / ClientDeleting / ExtractionFailed / EmbeddingFailed."""
    await svc.get_active_client(db, client_id, user_id)
    sessions = await svc.list_sessions(db, client_id)
    if session_ids is not None:
        wanted = set(session_ids)
        sessions = [s for s in sessions if s.session_id in wanted]
    known = await _known_subjects(db, client_id)
    index.load(client_id, embedder.provider, embedder.model, sub=FACTS)   # mismatch -> fail early
    await db.commit()

    results: list[tuple[MemorySessionModel, ValidationReport]] = []
    for s in sessions:
        if len(s.text) > max_chars:
            rep = ValidationReport(candidates=0)
            rep.dropped["session_too_long"] += 1
        else:
            out = await _run_extractor(extractor, _session_input(s, known))
            rep = validate_candidates(_session_input(s, known), out, min_quote_chars=min_quote_chars,
                                      lawyer_labels=lawyer_labels, assistant_labels=assistant_labels)
            for f in rep.kept:
                if f.subject and f.subject not in known:
                    known.append(f.subject)
        results.append((s, rep))

    texts = [f.text for _, rep in results for f in rep.kept]
    vectors = normalise_vectors(await svc._embed_documents(embedder, texts)) if texts else None

    async with client_write_lock(db, index, client_id):
        status = (await db.execute(
            select(MemoryClientModel.status).where(MemoryClientModel.client_id == client_id,
                                                   MemoryClientModel.owner_user_id == user_id)
        )).scalar_one_or_none()
        if status != "active" or index.is_tombstoned(client_id):
            index.refused_writes += 1
            logger.warning("memory extraction write refused for client %s: status=%s", client_id, status)
            await db.rollback()
            if status in (None, "deleted"):
                raise svc.ClientNotFound(client_id)
            raise svc.ClientDeleting(client_id)
        if _inside_lock is not None:
            await _inside_lock()
        old_index = index.load(client_id, embedder.provider, embedder.model, sub=FACTS)
        try:
            new_index, totals = await _write(db, index, embedder, extractor, client_id,
                                             results, vectors, old_index, link_source)
            index.publish(client_id, new_index, sub=FACTS)
            await db.commit()
        except Exception as e:
            svc.log_failure("extraction write (fact index rolled back)", e, client_id=client_id)
            await db.rollback()
            if not index.is_tombstoned(client_id):
                index.publish(client_id, old_index, sub=FACTS)
            raise

    dropped = Counter()
    for _, rep in results:
        dropped.update(rep.dropped)
    report = {
        "sessions": len(results),
        "candidates": sum(r.candidates for _, r in results),
        "kept": sum(len(r.kept) for _, r in results),
        "dropped": dict(dropped),
        "dropped_by_quote_check": sum(dropped.get(k, 0) for k in QUOTE_CHECK_REASONS),
        "entities_dropped": sum(r.entities_dropped for _, r in results),
        **totals,
    }
    logger.info("memory extraction client=%s sessions=%d candidates=%d kept=%d dropped=%d links=%d",
                client_id, report["sessions"], report["candidates"], report["kept"],
                sum(dropped.values()), report["links_total"])
    return report


async def _ordered_facts(db: AsyncSession, client_id: str) -> list[MemoryFactModel]:
    return list((await db.execute(
        select(MemoryFactModel).where(MemoryFactModel.client_id == client_id)
        .order_by(MemoryFactModel.stated_at, MemoryFactModel.session_id, MemoryFactModel.quote_start,
                  MemoryFactModel.fact_id)
    )).scalars())


def _ref(f: MemoryFactModel) -> FactRef:
    return FactRef(f.fact_id, f.session_id, f.fact_type, f.speaker_role, f.subject_key, f.exclusive,
                   f.stated_at, f.quote_start, f.quote, f.due_date)


def _set_superseded(facts, links) -> None:
    superseded = {lk.to_fact_id for lk in links if lk.relation == "supersedes"}
    for f in facts:
        if f.fact_id in superseded:
            f.status = "superseded"
        elif f.status == "superseded":
            f.status = base_status(f.fact_type)      # the link that said so went away


def _add_links(db, client_id, facts, links, decided=()) -> None:
    _set_superseded(facts, [*decided, *links])
    for lk in links:
        db.add(MemoryLinkModel(link_id=svc.new_id(), client_id=client_id, from_fact_id=lk.from_fact_id,
                               to_fact_id=lk.to_fact_id, relation=lk.relation, reason=lk.reason,
                               changed=lk.changed, still_holds=lk.still_holds,
                               old_date=lk.old_date, new_date=lk.new_date))


async def _require_active_in_lock(db, index, client_id, user_id) -> None:
    status = (await db.execute(
        select(MemoryClientModel.status).where(MemoryClientModel.client_id == client_id,
                                               MemoryClientModel.owner_user_id == user_id)
    )).scalar_one_or_none()
    if status != "active" or index.is_tombstoned(client_id):
        index.refused_writes += 1
        await db.rollback()
        if status in (None, "deleted"):
            raise svc.ClientNotFound(client_id)
        raise svc.ClientDeleting(client_id)


class LinkNotFound(Exception):
    """No such link for this client (or it was replaced by a newer submission)."""


async def decide_link(db: AsyncSession, index: MemoryIndexManager, *, client_id: str, user_id: str,
                      link_id: str, decision: str, by: str, words: str, whole: bool | None) -> dict:
    """The lawyer settles one link. confirm: the newer statement stands (the older one is
    superseded, or only amended when part of it still holds); reject: this
    change is not adopted (this pair only, other links of either statement stay); unrelated: no note at all; reopen: back to the state before the decision.
    Decided links survive later submissions; re-extracting either session removes them."""
    async with client_write_lock(db, index, client_id):
        await _require_active_in_lock(db, index, client_id, user_id)
        lk = (await db.execute(select(MemoryLinkModel).where(
            MemoryLinkModel.client_id == client_id, MemoryLinkModel.link_id == link_id))).scalar_one_or_none()
        if lk is None or (decision == "reopen" and lk.relation_before is None):
            await db.rollback()
            raise LinkNotFound(link_id)
        if decision == "reopen":
            lk.relation, lk.relation_before = lk.relation_before, None
            lk.decided_by = lk.decided_words = lk.decided_at = None
        else:
            if whole is None:
                whole = not lk.still_holds
            lk.relation_before = lk.relation_before or lk.relation
            lk.relation = {"confirm": "supersedes" if whole else "amends", "reject": "rejected",
                           "unrelated": "unrelated"}[decision]
            lk.decided_by, lk.decided_words, lk.decided_at = by, words, datetime.now(timezone.utc)
        await db.flush()
        facts, links = await _ordered_facts(db, client_id), await _links(db, client_id)
        _set_superseded(facts, links)
        status = {f.fact_id: f.status for f in facts}
        out = {"link_id": link_id, "relation": lk.relation, "decided": lk.decided_at is not None,
               "old_fact_id": lk.to_fact_id, "old_status": status[lk.to_fact_id],
               "new_fact_id": lk.from_fact_id, "new_status": status[lk.from_fact_id]}
        await db.commit()
    logger.info("memory link decision client=%s link=%s decision=%s", client_id, link_id, decision)
    return out


class StaleFacts(Exception):
    """The client's facts changed after the links-input the reply was made from."""


def _facts_digest(facts) -> str:
    return hashlib.sha256("\n".join(f.fact_id for f in facts).encode()).hexdigest()


async def links_input(db: AsyncSession, client_id: str) -> dict:
    """Everything an outside model needs to say which statement replaces which: all facts,
    oldest first, numbered from 1. facts_digest ties its reply to exactly this list."""
    facts = await _ordered_facts(db, client_id)
    lines = [json.dumps({"no": i, "date": f"{_ts(f.stated_at):%Y-%m-%d}", "who": f.speaker_role,
                         "text": f.text, "quote": f.quote}, ensure_ascii=False)
             for i, f in enumerate(facts, 1)]
    return {"client_id": client_id, "prompt_version": LINKS_PROMPT_VERSION,
            "facts_digest": _facts_digest(facts), "facts": len(facts),
            "messages": [{"role": "system", "content": LINKS_SYSTEM_PROMPT},
                         {"role": "user", "content": "\n".join(lines)}] if facts else []}


async def links_current(db: AsyncSession, client_id: str, link_source: str) -> bool:
    """False = facts were added or re-extracted after the last submitted links (or none were
    submitted yet), so a statement shown as valid may already have been replaced."""
    if link_source != "submitted":
        return True                 # recomputed on every write
    facts = await _ordered_facts(db, client_id)
    run = await db.get(MemoryLinkRunModel, client_id)
    return not facts or (run is not None and run.facts_digest == _facts_digest(facts))


async def submit_links(db: AsyncSession, index: MemoryIndexManager, *, client_id: str, user_id: str,
                       facts_digest: str, model: str, payload: str) -> dict:
    """Replace the client's links by the ones in one outside reply. Links the lawyer has
    decided stay as decided."""
    pairs = parse_links_payload(payload)
    async with client_write_lock(db, index, client_id):
        await _require_active_in_lock(db, index, client_id, user_id)
        facts = await _ordered_facts(db, client_id)
        if _facts_digest(facts) != facts_digest:
            await db.rollback()
            raise StaleFacts(client_id)
        links, dropped = plan_submitted_links([_ref(f) for f in facts], pairs)
        await db.execute(delete(MemoryLinkModel).where(MemoryLinkModel.client_id == client_id,
                                                       MemoryLinkModel.decided_at.is_(None)))
        decided = await _links(db, client_id)
        done = {(lk.from_fact_id, lk.to_fact_id) for lk in decided}
        links = [lk for lk in links if (lk.from_fact_id, lk.to_fact_id) not in done]
        _add_links(db, client_id, facts, links, decided)
        kinds = Counter(lk.relation for lk in [*decided, *links])
        await db.execute(delete(MemoryLinkRunModel).where(MemoryLinkRunModel.client_id == client_id))
        db.add(MemoryLinkRunModel(client_id=client_id, facts_digest=facts_digest, model=model,
                                  prompt_version=LINKS_PROMPT_VERSION, links=sum(kinds.values()),
                                  dropped=dict(dropped)))
        await db.commit()
    logger.info("memory links client=%s submitted=%d links=%d dropped=%d", client_id, len(pairs),
                sum(kinds.values()), sum(dropped.values()))
    return {"facts": len(facts), "submitted": len(pairs), "links_total": sum(kinds.values()),
            "by_relation": dict(kinds), "kept_decisions": len(decided), "dropped": dict(dropped)}


async def _write(db, index, embedder, extractor, client_id, results, vectors, old_index,
                 link_source="subject"):
    sids = [s.session_id for s, _ in results]
    # Sessions must still exist (they are only removed with the whole client).
    present = set((await db.execute(
        select(MemorySessionModel.session_id).where(MemorySessionModel.client_id == client_id,
                                                    MemorySessionModel.session_id.in_(sids)))).scalars())
    if present != set(sids):
        raise svc.ClientNotFound(client_id)

    # 1. Remove the previous extraction of these sessions. Links: all go ("subject": they
    #    are recomputed below) or those that touch a removed fact ("submitted"). Children first.
    old_fact_ids = list((await db.execute(
        select(MemoryFactModel.fact_id).where(MemoryFactModel.client_id == client_id,
                                              MemoryFactModel.session_id.in_(sids)))).scalars())
    drop_links = delete(MemoryLinkModel).where(MemoryLinkModel.client_id == client_id)
    if link_source == "submitted":
        drop_links = drop_links.where(MemoryLinkModel.from_fact_id.in_(old_fact_ids)
                                      | MemoryLinkModel.to_fact_id.in_(old_fact_ids))
    await db.execute(drop_links)
    if old_fact_ids:
        await db.execute(delete(MemoryFactEntityModel).where(
            MemoryFactEntityModel.fact_id.in_(old_fact_ids)))
        await db.execute(delete(MemoryFactModel).where(MemoryFactModel.fact_id.in_(old_fact_ids)))
    await db.execute(delete(MemoryExtractionRunModel).where(
        MemoryExtractionRunModel.client_id == client_id,
        MemoryExtractionRunModel.session_id.in_(sids)))
    await db.flush()

    # 2. New facts (parents), then entities, then fact-entity rows, then runs.
    new_vec: dict[str, np.ndarray] = {}
    pending_mentions = []
    vi = 0
    for s, rep in results:
        for f in rep.kept:
            fid = svc.new_id()
            db.add(MemoryFactModel(
                fact_id=fid, client_id=client_id, session_id=s.session_id, fact_type=f.fact_type,
                text=f.text, speaker=f.speaker, speaker_role=f.speaker_role, stated_at=f.stated_at,
                event_date=f.event_date, due_date=f.due_date, status=base_status(f.fact_type),
                subject=f.subject, subject_key=f.subject_key, exclusive=f.exclusive,
                quote=f.quote, quote_start=f.quote_start, quote_end=f.quote_end,
                extractor_provider=extractor.provider, extractor_model=extractor.model,
                extractor_version=extractor.version))
            new_vec[fid] = vectors[vi]
            vi += 1
            pending_mentions.extend((fid, m) for m in f.entities)
    await db.flush()

    keys = sorted({m.name_key for _, m in pending_mentions})
    ents = {}
    if keys:
        ents = {e.name_key: e for e in (await db.execute(
            select(MemoryEntityModel).where(MemoryEntityModel.client_id == client_id,
                                            MemoryEntityModel.name_key.in_(keys)))).scalars()}
    for _, m in pending_mentions:
        e = ents.get(m.name_key)
        if e is None:
            e = ents[m.name_key] = MemoryEntityModel(
                entity_id=svc.new_id(), client_id=client_id, name=m.name, name_key=m.name_key,
                aliases=[m.name])
            db.add(e)
        elif m.name not in (e.aliases or []):
            e.aliases = [*(e.aliases or []), m.name]
    await db.flush()
    for fid, m in pending_mentions:
        db.add(MemoryFactEntityModel(fact_id=fid, entity_id=ents[m.name_key].entity_id,
                                     client_id=client_id, mention_start=m.start, mention_end=m.end))
    for s, rep in results:
        db.add(MemoryExtractionRunModel(
            run_id=svc.new_id(), client_id=client_id, session_id=s.session_id,
            extractor_provider=extractor.provider, extractor_model=extractor.model,
            extractor_version=extractor.version, candidates=rep.candidates, kept=len(rep.kept),
            dropped=dict(rep.dropped)))
    await db.flush()

    # 3. Orphan entities (their facts were re-extracted away).
    used = select(MemoryFactEntityModel.entity_id).where(MemoryFactEntityModel.client_id == client_id)
    await db.execute(delete(MemoryEntityModel).where(MemoryEntityModel.client_id == client_id,
                                                     MemoryEntityModel.entity_id.not_in(used)))
    await db.flush()

    # 4. Supersession over ALL of the client's facts (order-independent).
    facts = await _ordered_facts(db, client_id)
    if link_source == "submitted":
        links = await _links(db, client_id)
        _set_superseded(facts, links)
    else:
        links = plan_supersession([_ref(f) for f in facts])
        _add_links(db, client_id, facts, links)
    await db.flush()

    # 5. The fact index: every fact of the client, old vectors reused.
    old_vec = {}
    if old_index is not None and old_index.vectors is not None:
        old_vec = {r["fact_id"]: old_index.vectors[i] for i, r in enumerate(old_index.rows)}
    rows, vecs, missing = [], [], 0
    for f in facts:
        v = new_vec.get(f.fact_id)
        if v is None:
            v = old_vec.get(f.fact_id)
        if v is None:
            missing += 1
            continue
        rows.append({"fact_id": f.fact_id, "session_id": f.session_id, "text": f.text})
        vecs.append(v)
    if missing:
        logger.warning("memory fact index for client %s: %d fact(s) without a vector were left out; "
                       "POST .../extract rebuilds it", client_id, missing)
    if rows:
        dim = int(len(vecs[0]))
        new_index = index.new_index(embedder.provider, embedder.model, dim).with_added(
            rows, np.asarray(vecs, dtype="float32"))
    else:
        new_index = None
    return new_index, {"facts_total": len(facts), "links_total": len(links),
                       "facts_without_vector": missing}


# ─── reads ───────────────────────────────────────────────────────────────────
async def _session_map(db: AsyncSession, client_id: str) -> dict[str, MemorySessionModel]:
    return {s.session_id: s for s in await svc.list_sessions(db, client_id)}


async def _verified_facts(db: AsyncSession, client_id: str, *, fact_type=None, status=None):
    """The client's facts whose stored quote is still exactly its session's slice.
    Returns (facts, sessions, dropped_at_read)."""
    stmt = select(MemoryFactModel).where(MemoryFactModel.client_id == client_id)
    if fact_type:
        stmt = stmt.where(MemoryFactModel.fact_type == fact_type)
    if status:
        stmt = stmt.where(MemoryFactModel.status == status)
    stmt = stmt.order_by(MemoryFactModel.stated_at, MemoryFactModel.session_id, MemoryFactModel.quote_start)
    facts = list((await db.execute(stmt)).scalars())
    sessions = await _session_map(db, client_id)
    ok, dropped = [], 0
    for f in facts:
        s = sessions.get(f.session_id)
        if s is None or not quote_still_valid(s.text, f.quote, f.quote_start, f.quote_end):
            dropped += 1
            continue
        ok.append(f)
    if dropped:
        logger.warning("memory read: %d fact(s) of client %s failed the quote re-check", dropped, client_id)
    return ok, sessions, dropped


async def _links(db, client_id):
    return list((await db.execute(select(MemoryLinkModel).where(
        MemoryLinkModel.client_id == client_id).order_by(MemoryLinkModel.from_fact_id,
                                                         MemoryLinkModel.to_fact_id))).scalars())


async def _entity_names(db, client_id) -> dict[str, list[str]]:
    rows = await db.execute(
        select(MemoryFactEntityModel.fact_id, MemoryEntityModel.name)
        .join(MemoryEntityModel, MemoryEntityModel.entity_id == MemoryFactEntityModel.entity_id)
        .where(MemoryFactEntityModel.client_id == client_id, MemoryEntityModel.client_id == client_id))
    out: dict[str, list[str]] = {}
    for fid, name in rows:
        out.setdefault(fid, []).append(name)
    return {k: sorted(v) for k, v in out.items()}


def _date_alert(lk, old) -> str | None:
    """"earlier": the newer statement gives an EARLIER date than the older one, so acting on
    the older date is too late. "unknown": it changes a dated item without a readable date."""
    if lk.relation in ("rejected", "unrelated") or lk.old_date is None:
        return "unknown" if (lk.relation not in ("rejected", "unrelated") and lk.new_date
                             and old.fact_type == "deadline_todo") else None
    if lk.new_date is None:
        return "unknown"
    return "earlier" if lk.new_date < max(lk.old_date, old.due_date or lk.old_date) else None


async def _notes(db, client_id, sessions, links) -> dict[str, dict[str, list[dict]]]:
    """fact_id -> {"changed_by": [...], "changes": [...]}: the other statement of each link,
    text included, so whoever shows one statement can show what became of it."""
    if not links:
        return {}
    facts = {f.fact_id: f for f in (await db.execute(
        select(MemoryFactModel).where(MemoryFactModel.client_id == client_id))).scalars()}
    out: dict[str, dict[str, list[dict]]] = {}
    for lk in links:
        old, new = facts.get(lk.to_fact_id), facts.get(lk.from_fact_id)
        if old is None or new is None or lk.relation == "unrelated":
            continue
        common = {"link_id": lk.link_id, "relation": lk.relation, "changed": lk.changed,
                  "still_holds": lk.still_holds, "old_date": lk.old_date, "new_date": lk.new_date,
                  "date_alert": _date_alert(lk, old), "decided_by": lk.decided_by,
                  "decided_words": lk.decided_words, "decided_at": lk.decided_at}
        for here, other, side in ((old, new, "changed_by"), (new, old, "changes")):
            s = sessions.get(other.session_id)
            ok = s is not None and quote_still_valid(s.text, other.quote, other.quote_start, other.quote_end)
            out.setdefault(here.fact_id, {"changed_by": [], "changes": []})[side].append({
                **common, "fact_id": other.fact_id, "session_id": other.session_id, "text": other.text,
                "quote": other.quote if ok else None, "speaker_role": other.speaker_role,
                "stated_at": other.stated_at, "status": other.status})
    for n in out.values():
        for side in n.values():
            side.sort(key=lambda c: (_ts(c["stated_at"]), c["fact_id"]), reverse=True)     # newest first
    return out


def _fact_dict(f, s, links, ents, notes) -> dict:
    return {
        "fact_id": f.fact_id, "session_id": f.session_id, "fact_type": f.fact_type, "text": f.text,
        "speaker": f.speaker, "speaker_role": f.speaker_role, "source_type": s.source_type,
        "stated_at": f.stated_at, "event_date": f.event_date, "due_date": f.due_date,
        "status": f.status, "subject": f.subject, "exclusive": f.exclusive,
        "quote": f.quote, "quote_start": f.quote_start, "quote_end": f.quote_end,
        "supersedes": [lk.to_fact_id for lk in links
                       if lk.from_fact_id == f.fact_id and lk.relation == "supersedes"],
        "superseded_by": [lk.from_fact_id for lk in links
                          if lk.to_fact_id == f.fact_id and lk.relation == "supersedes"],
        **notes.get(f.fact_id, {"changed_by": [], "changes": []}),
        "entities": ents.get(f.fact_id, []),
        "extractor": {"provider": f.extractor_provider, "model": f.extractor_model,
                      "version": f.extractor_version},
    }


async def extraction_drop_totals(db: AsyncSession, client_id: str) -> tuple[Counter, int]:
    """(dropped-by-reason summed over the client's extraction runs, sessions extracted)."""
    runs = list((await db.execute(select(MemoryExtractionRunModel).where(
        MemoryExtractionRunModel.client_id == client_id))).scalars())
    tot: Counter = Counter()
    for r in runs:
        tot.update({k: int(v) for k, v in (r.dropped or {}).items()})
    return tot, len(runs)


async def list_facts(db: AsyncSession, client_id: str, *, fact_type=None, status=None) -> dict:
    facts, sessions, dropped = await _verified_facts(db, client_id, fact_type=fact_type, status=status)
    links, ents = await _links(db, client_id), await _entity_names(db, client_id)
    notes = await _notes(db, client_id, sessions, links)
    return {"client_id": client_id, "dropped_at_read": dropped,
            "facts": [_fact_dict(f, sessions[f.session_id], links, ents, notes) for f in facts]}


async def timeline(db: AsyncSession, client_id: str) -> dict:
    """Facts by event time: event_date when the extractor gave one, else stated_at."""
    facts, sessions, dropped = await _verified_facts(db, client_id)
    links, ents = await _links(db, client_id), await _entity_names(db, client_id)
    notes = await _notes(db, client_id, sessions, links)
    items = []
    for f in facts:
        d = _fact_dict(f, sessions[f.session_id], links, ents, notes)
        when = f.event_date or _ts(f.stated_at).date()
        d["time"] = when
        d["time_basis"] = "event_date" if f.event_date else "stated_at"
        items.append((when, _ts(f.stated_at), f.session_id, f.quote_start, d))
    items.sort(key=lambda t: t[:4])
    return {"client_id": client_id, "dropped_at_read": dropped, "items": [t[4] for t in items]}


_ALERT_RANK = {"earlier": 0, "unknown": 1, None: 2}


_SETTLED = ("supersedes", "amends")


def _given_dates(changes, said) -> set:
    """The new dates of the settled changes a statement makes, from the day it was said on
    (earlier ones are over). Not a date that another of its links still puts to the lawyer, or that the lawyer rejected there, unless the lawyer
    decided this one: one sentence can be settled for one older statement and not for another."""
    held = {c["new_date"] for c in changes if c["relation"] in ("disputed", "rejected")}
    return {c["new_date"] for c in changes if c["relation"] in _SETTLED and c["new_date"]
            and c["new_date"] >= said and (c["new_date"] not in held or c["decided_by"])}


def _coming_events(facts, sessions, links, ents, notes, todo_dates) -> list[dict]:
    """Things said to happen on a day after the one they were said on, which are not to-dos: a
    hearing is often stored as a statement or a document, and would be on no list. Not
    deadlines, and never merged with them: something else may be due on the same day.

    A statement gives a row for its own event_date and for the new date of every SETTLED change
    it makes (event_date may be the day of the phone call, and one sentence can move two dates).
    A date that waits for the lawyer is in to_confirm, not here; one the lawyer rejected is
    nowhere. One of an "unsure" link stays: no other list has it.
    A to-do gives a row only for a date it moves that is not its own ("hand it in by the 15th,
    the hearing is now on the 27th").
    A date that was replaced or moved goes only when the date it moved to is really on a list
    (or on the way there through a later change); else it stays, marked new_date_unknown.
    todo_dates: fact_id -> the dates open_items shows for a to-do."""
    none = {"changed_by": [], "changes": []}
    said = {f.fact_id: _ts(f.stated_at).date() for f in facts}
    dates: dict[str, set] = {}
    for f in facts:
        ch = notes.get(f.fact_id, none)["changes"]
        given = _given_dates(ch, said[f.fact_id])
        if f.fact_type == "deadline_todo":
            dates[f.fact_id] = given - todo_dates[f.fact_id]
            continue
        own = {f.event_date} if f.event_date and f.event_date > said[f.fact_id] else set()
        dates[f.fact_id] = given | (own - {c["new_date"] for c in ch if c["relation"] in ("disputed", "rejected")})

    def moves(fid, day):
        """Of several dates, a replacement moves only the one it names."""
        return [c for c in notes.get(fid, none)["changed_by"]
                if (c["relation"] == "supersedes" and (c["old_date"] == day or len(dates[fid]) == 1))
                or (c["relation"] == "amends" and c["old_date"] == day != c["new_date"])]

    def gone(fid, day) -> bool:
        """In `dates` = it has a row, or is itself gone for a later one that has."""
        return any(c["new_date"] and (c["new_date"] in todo_dates.get(c["fact_id"], ())
                                      or c["new_date"] in dates.get(c["fact_id"], ())) for c in moves(fid, day))

    out = []
    for f in facts:
        for when in dates.get(f.fact_id, ()):
            if gone(f.fact_id, when):
                continue
            d = _fact_dict(f, sessions[f.session_id], links, ents, notes)
            d["when"], d["unverified"] = when, f.speaker_role != "lawyer" or f.fact_type == "client_statement"
            d["new_date_unknown"] = f.status == "superseded" or bool(moves(f.fact_id, when))
            out.append((when, _ts(f.stated_at), f.session_id, f.quote_start, d))
    return [t[4] for t in sorted(out, key=lambda t: t[:4])]


async def open_items(db: AsyncSession, client_id: str) -> dict:
    """items: what is due. act_by is the date that counts now; while a change is not settled it
    is the EARLIEST date anyone gives, and an item whose date may be earlier than the one on
    record, or unclear (date_alert), comes first: following the record could be too late.
    changed_items: deadlines replaced as a whole by one that is itself in items. A deadline of
    which only part changed stays, with its date: twice on the list is better than missing.
    to_confirm: what only the lawyer can settle.
    coming_events: dated things ahead that are not deadlines (_coming_events)."""
    every, sessions, dropped = await _verified_facts(db, client_id)
    facts = [f for f in every if f.fact_type == "deadline_todo"]
    links, ents = await _links(db, client_id), await _entity_names(db, client_id)
    notes = await _notes(db, client_id, sessions, links)
    listed = {f.fact_id: f.due_date for f in facts if f.status == "open"}
    items, changed = [], []
    # Links run from later to earlier statements only, so walking them the other way ends.
    by_of = {fid: [c for c in n["changed_by"] if c["relation"] != "rejected"] for fid, n in notes.items()}
    due = {f.fact_id: f.due_date for f in facts}

    def moved_to(c) -> set:
        """The new date of a change, and what became of that date since."""
        if not c["new_date"]:
            return set()
        return {c["new_date"]}.union(*(moved_to(x) for x in by_of.get(c["fact_id"], ())
                                       if x["relation"] == "supersedes" or x["old_date"] in (None, c["new_date"])))

    def replaced_on_list(fid) -> bool:
        """Every change settled, and what replaced it is on the list with its date, or was
        itself replaced by one that is. A replacement that speaks of another date (the hearing
        it also names) does not count: this one's own date would be on no list."""
        by = by_of.get(fid, ())
        return all(c["relation"] in _SETTLED for c in by) and any(
            c["relation"] == "supersedes" and c["fact_id"] in due
            and (not due[fid] or c["old_date"] in (None, due[fid]))
            and ((c["fact_id"] in listed and bool(listed[c["fact_id"]] or not (due[fid] or c["new_date"])))
                 or replaced_on_list(c["fact_id"])) for c in by)

    for f in facts:
        if f.status == "done":
            continue
        d = _fact_dict(f, sessions[f.session_id], links, ents, notes)
        by = [c for c in d["changed_by"] if c["relation"] != "rejected"]
        settled = [c for c in by if c["relation"] in ("supersedes", "amends")]
        d["date_alert"] = min((c["date_alert"] for c in by if c not in settled or c["date_alert"] == "unknown"),
                              key=_ALERT_RANK.get, default=None)
        # a replacement that names another date (the hearing it also spoke of) leaves this one
        replaced = any(c["relation"] == "supersedes" and c["new_date"]
                       and (not f.due_date or c["old_date"] in (None, f.due_date)) for c in settled)
        # its own date; without one, the date it gave an older statement
        own = f.due_date or min(_given_dates(d["changes"], _ts(f.stated_at).date()), default=None)
        d["act_by"] = min([x for x in (None if replaced else own, *(x for c in by for x in moved_to(c))) if x], default=None)
        # It leaves the list only when what replaced it is on the list, with its date, and
        # nobody has said anything else about it that is still unsettled.
        if replaced_on_list(f.fact_id):
            changed.append(d)
        else:
            items.append((_ALERT_RANK[d["date_alert"]], d["act_by"] is None,
                          d["act_by"] or _ts(f.stated_at).date(), _ts(f.stated_at), f.quote_start, d))
    items.sort(key=lambda t: t[:5])
    todo_dates = {f.fact_id: {f.due_date} for f in facts}
    for d in (*(t[5] for t in items), *changed):
        todo_dates[d["fact_id"]].add(d["act_by"])
    old_side = {f.fact_id: f for f in (await db.execute(
        select(MemoryFactModel).where(MemoryFactModel.client_id == client_id))).scalars()}
    confirm = []
    for fid, n in notes.items():
        f = old_side[fid]
        for c in n["changed_by"]:
            if c["relation"] == "disputed":
                confirm.append((_ALERT_RANK[c["date_alert"]], _ts(f.stated_at), f.quote_start, {
                    "old_fact_id": fid, "old_text": f.text, "old_speaker_role": f.speaker_role,
                    "old_stated_at": f.stated_at, "new": c}))
    confirm.sort(key=lambda t: t[:3])
    return {"client_id": client_id, "dropped_at_read": dropped, "items": [t[5] for t in items],
            "changed_items": changed, "to_confirm": [t[3] for t in confirm],
            "coming_events": _coming_events(every, sessions, links, ents, notes, todo_dates)}


async def graph(db: AsyncSession, client_id: str) -> dict:
    """Display only (design §8). Every node carries a verbatim quote that passed the
    read-time re-check; items that fail are dropped and counted."""
    facts, sessions, dropped_read = await _verified_facts(db, client_id)
    by_id = {f.fact_id: f for f in facts}
    nodes = [{
        "id": f"fact:{f.fact_id}", "kind": "fact", "label": f.text, "fact_type": f.fact_type,
        "status": f.status, "speaker": f.speaker, "speaker_role": f.speaker_role,
        "stated_at": f.stated_at, "session_id": f.session_id, "quote": f.quote,
        "quote_start": f.quote_start, "quote_end": f.quote_end,
    } for f in facts]
    edges = [{"source": f"fact:{lk.from_fact_id}", "target": f"fact:{lk.to_fact_id}",
              "kind": lk.relation, "reason": lk.reason}
             for lk in await _links(db, client_id)
             if lk.relation != "unrelated" and lk.from_fact_id in by_id and lk.to_fact_id in by_id]

    rows = (await db.execute(
        select(MemoryFactEntityModel, MemoryEntityModel)
        .join(MemoryEntityModel, MemoryEntityModel.entity_id == MemoryFactEntityModel.entity_id)
        .where(MemoryFactEntityModel.client_id == client_id, MemoryEntityModel.client_id == client_id)
        .order_by(MemoryEntityModel.entity_id, MemoryFactEntityModel.fact_id))).all()
    ent_nodes: dict[str, dict] = {}
    for fe, e in rows:
        f = by_id.get(fe.fact_id)
        if f is None:
            continue
        text = sessions[f.session_id].text
        mention = text[fe.mention_start:fe.mention_end]
        # Same comparison key the entity was merged by (an alias may differ from e.name).
        if normalise_key(mention) != e.name_key:
            dropped_read += 1
            continue
        node = ent_nodes.get(e.entity_id)
        if node is None:
            node = ent_nodes[e.entity_id] = {
                "id": f"entity:{e.entity_id}", "kind": "entity", "label": e.name,
                "aliases": list(e.aliases or []), "session_id": f.session_id, "quote": mention,
                "quote_start": fe.mention_start, "quote_end": fe.mention_end}
        edges.append({"source": f"fact:{fe.fact_id}", "target": f"entity:{e.entity_id}",
                      "kind": "mentions", "reason": None})
    nodes.extend(ent_nodes.values())
    drops, extracted = await extraction_drop_totals(db, client_id)
    return {
        "client_id": client_id, "nodes": nodes, "edges": edges,
        "sessions_extracted": extracted,
        "dropped_by_quote_check": sum(drops.get(k, 0) for k in QUOTE_CHECK_REASONS),
        "dropped_by_reason": dict(drops),
        "dropped_at_read": dropped_read,
    }


# ─── recall arm C ────────────────────────────────────────────────────────────
def _fuse_facts(vec_hits, bm_hits, rrf_k: int) -> list[tuple[str, float]]:
    score: dict[str, float] = {}
    for hits in (vec_hits, bm_hits):
        for rank, (row, _) in enumerate(hits, start=1):
            score[row["fact_id"]] = score.get(row["fact_id"], 0.0) + 1.0 / (rrf_k + rank)
    return sorted(score.items(), key=lambda kv: (-kv[1], kv[0]))


async def _note_passages(db: AsyncSession, client_id: str, results: list[dict]) -> int:
    """A passage is the conversation's own words: an old date in it looks current. Put next
    to each passage every statement in it that was changed later, or that changed another
    one, with the other statement's text. Returns the facts dropped by the quote re-check."""
    links = await _links(db, client_id)
    for r in results:
        r["notes"] = []
    if not links or not results:
        return 0
    linked = {i for lk in links for i in (lk.from_fact_id, lk.to_fact_id)}
    facts, sessions, _ = await _verified_facts(db, client_id)
    notes = await _notes(db, client_id, sessions, links)
    for r in results:
        r["notes"] = [{"fact_id": f.fact_id, "text": f.text, "status": f.status, **notes[f.fact_id]}
                      for f in facts if f.fact_id in notes and f.session_id == r["session_id"]
                      and f.quote_start < r["end_char"] and f.quote_end > r["start_char"]]
    return len(linked - {f.fact_id for f in facts})


async def recall_c(
    db: AsyncSession,
    index: MemoryIndexManager,
    embedder: MemoryEmbedder,
    *,
    client_id: str,
    query: str,
    k: int,
    fetch_k: int,
    max_fact_passages: int,
    fact_fetch_k: int,
    rrf_k: int,
    rerank_provider: str = "none",
) -> dict:
    """Arm C (design §7): the top-k verbatim chunks (exactly arm B), plus at most
    `max_fact_passages` MORE chunks reached through the top fact hits by their quote
    offsets (a quote across two chunks takes both), deduplicated. One query embedding."""
    qvec = normalise_vectors([await svc._embed_query(embedder, query)])[0]
    base = await svc.recall(db, index, embedder, client_id=client_id, query=query, k=k,
                            fetch_k=fetch_k, rrf_k=rrf_k, rerank_provider=rerank_provider,
                            query_vector=qvec)
    results = [{**h, "via": "recall", "fact_ids": []} for h in base]
    seen = {h["chunk_id"]: h for h in results}
    fact_hits: list[dict] = []
    dropped_read = 0
    fi = index.load(client_id, embedder.provider, embedder.model, sub=FACTS)
    if fi is not None and fi.rows and max_fact_passages > 0:
        vec = [(r, s) for r, s in fi.vector_search(np.asarray(qvec), fact_fetch_k) if s > 0.0]
        fused = _fuse_facts(vec, fi.bm25_search(query, fact_fetch_k), rrf_k)[:fact_fetch_k]
        ids = [fid for fid, _ in fused]
        facts = {f.fact_id: f for f in (await db.execute(select(MemoryFactModel).where(
            MemoryFactModel.client_id == client_id, MemoryFactModel.fact_id.in_(ids)))).scalars()}
        sessions = await _session_map(db, client_id) if facts else {}
        added = 0
        for fid, score in fused:
            if added >= max_fact_passages:
                break
            f = facts.get(fid)
            s = sessions.get(f.session_id) if f else None
            if f is None or s is None or not quote_still_valid(s.text, f.quote, f.quote_start, f.quote_end):
                dropped_read += 1
                continue
            chunks = list((await db.execute(
                select(MemoryChunkModel).where(
                    MemoryChunkModel.client_id == client_id,
                    MemoryChunkModel.session_id == f.session_id,
                    MemoryChunkModel.start_char < f.quote_end,
                    MemoryChunkModel.end_char > f.quote_start)
                .order_by(MemoryChunkModel.chunk_index))).scalars())
            reached = []
            for ch in chunks:
                if ch.chunk_id in seen:
                    if fid not in seen[ch.chunk_id]["fact_ids"]:
                        seen[ch.chunk_id]["fact_ids"].append(fid)
                    reached.append(ch.chunk_id)
                    continue
                if added >= max_fact_passages:
                    break
                p = {"chunk_id": ch.chunk_id, "session_id": ch.session_id, "chunk_index": ch.chunk_index,
                     "start_char": ch.start_char, "end_char": ch.end_char, "speaker": ch.speaker,
                     "text": ch.text, "occurred_at": s.occurred_at, "source": s.source,
                     "source_type": s.source_type, "score": None, "vector_rank": None,
                     "vector_score": None, "bm25_rank": None, "bm25_score": None,
                     "via": "fact", "fact_ids": [fid]}
                results.append(p)
                seen[ch.chunk_id] = p
                reached.append(ch.chunk_id)
                added += 1
            fact_hits.append({"fact_id": fid, "score": score, "chunk_ids": reached})
    dropped_read += await _note_passages(db, client_id, results)
    return {"client_id": client_id, "query": query, "k": k, "max_fact_passages": max_fact_passages,
            "results": results, "fact_hits": fact_hits,
            "added_via_facts": sum(1 for r in results if r["via"] == "fact"),
            "dropped_at_read": dropped_read}
