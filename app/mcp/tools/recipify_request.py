"""MCP tool: loopskill_request_skill.

Request a new recipe (skill) to be added to the marketplace.
Reuses the same signature/ratelimit/dispatch helpers as
POST /api/v1/recipify-request.
"""

from __future__ import annotations

import hashlib
import logging

from sqlalchemy.orm import Session

from app import feedback_ratelimit, github_dispatch
from app.feedback_dedup import resolve_replay
from app.models import RecipifyRequest

logger = logging.getLogger(__name__)


def _sha256(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode()).hexdigest()


def loopskill_request_skill(
    db: Session,
    *,
    target_name: str,
    why_useful: str,
    suggested_sources: list[str] | None = None,
    agent_id: str | None = None,
    api_key_id: str | None = None,
) -> dict:
    """Request a new recipe (skill).

    Use when the user says 'recipify X', 'please add X to recipes',
    'we need a recipe for X'. Creates a GitHub wishlist issue.
    """
    # Public-scope MCP tool: rate-limited wishlist request; no private data or ownership concern.
    if not target_name or len(target_name) > 128:
        return {"ok": False, "error": "target_name must be 1-128 characters"}
    if not why_useful or len(why_useful) > 2048:
        return {"ok": False, "error": "why_useful must be 1-2048 characters"}

    sources = suggested_sources or []
    identity = f"api_key:{api_key_id}" if api_key_id else (f"agent:{agent_id}" if agent_id else "unknown")
    sig = _sha256(target_name, why_useful)

    rl = feedback_ratelimit.check_and_record(
        identity=identity,
        tool="recipify-request",
        signature=sig,
    )

    if not rl.allowed:
        if rl.deduped:
            # t_8f172d29: resolve the replay link from the DB row (the PATCH
            # handler's write), not the in-process dict — see
            # app/feedback_dedup.py.
            replay = resolve_replay(db, RecipifyRequest, sig)
            issue_url = (replay.issue_url if replay else "") or rl.issue_url
            if not issue_url:
                logger.warning(
                    "recipify-request (mcp) dedup replay without issue_url: sig=%s row=%s — "
                    "original dispatch pending or its URL never landed; poll "
                    "GET /api/feedback/%s",
                    sig[:12],
                    (replay.row_id if replay else "unknown"),
                    (replay.row_id if replay else "unknown"),
                )
            return {
                "ok": True,
                "id": replay.row_id if replay else "",
                "issue_url": issue_url,
                "deduped": True,
            }
        if rl.loop_block:
            return {
                "ok": False,
                "error": "loop_detector_cooldown",
                "retry_at": rl.retry_at.isoformat() if rl.retry_at else None,
            }
        return {
            "ok": False,
            "error": "rate_limit_exceeded",
            "force_available": rl.force_available,
        }

    # t_8f172d29 durable dedup: the in-process dict only sees hits recorded by
    # THIS process — a repeat from another worker (or after a restart) would
    # otherwise double-file. The DB row is the durable anchor. See
    # app/feedback_dedup.py.
    durable = resolve_replay(db, RecipifyRequest, sig, skip_failed=True)
    if durable is not None:
        logger.info(
            "recipify-request (mcp) durable dedup hit: sig=%s row=%s url=%s (dict missed — other worker or restart)",
            sig[:12],
            durable.row_id,
            durable.issue_url or "<pending>",
        )
        return {
            "ok": True,
            "id": durable.row_id,
            "issue_url": durable.issue_url,
            "deduped": True,
        }

    row = RecipifyRequest(
        target_name=target_name,
        why_useful=why_useful,
        suggested_sources=sources,
        agent_id=agent_id,
        api_key_id=api_key_id,
        signature=sig,
        issue_url="",
    )
    db.add(row)
    db.commit()
    db.refresh(row)

    gh_url = (
        github_dispatch.dispatch_event(
            "recipify-request",
            {
                "id": str(row.id),
                "target_name": target_name,
                "why_useful": why_useful,
                "suggested_sources": sources,
                "agent_id": agent_id,
                "signature": sig,
            },
        )
        or ""
    )

    if gh_url:
        row.issue_url = gh_url
        db.commit()
        feedback_ratelimit.update_dedup_url(sig, gh_url)

    return {
        "ok": True,
        "id": str(row.id),
        "issue_url": gh_url,
        "deduped": False,
    }
