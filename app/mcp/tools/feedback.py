"""MCP tool: loopskill_feedback.

Send user feedback about LoopSkill (app.loopskill.io). Reuses the same
signature/ratelimit/dispatch helpers as POST /api/v1/feedback.

Phase J (loopclose_3005): if the caller's cookbook has a configured
``feedback_repo``, the feedback is dispatched as a GitHub issue to THEIR
repo instead of wisechef-ai/loopskill-api.  The default path (no custom
routing) is unchanged.
"""

from __future__ import annotations

import hashlib
import logging
from typing import Any

from sqlalchemy.orm import Session

from app import feedback_ratelimit, github_dispatch
from app.auth_ctx import AuthContext
from app.feedback_dedup import resolve_replay
from app.models import FeedbackSubmission

logger = logging.getLogger(__name__)


def _sha256(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode()).hexdigest()


def _resolve_feedback_target(
    db: Session,
    api_key_id: str | None,
    ctx: AuthContext | None,
    provenance_id: str | None = None,
) -> tuple[str | None, str | None, str | None]:
    """Resolve the feedback routing target for the caller.

    Returns (repo, mode, encrypted_pat):
      - repo=None  → use the default dispatch_event path (wisechef-ai/loopskill-api)
      - repo set   → route to user's repo via dispatch_issue with decrypted PAT

    spotify_0608 Ph E — DETERMINISTIC provenance routing REPLACES the old
    "first cookbook the user owns with a repo set" guess. When a ``provenance_id``
    is supplied, resolve it server-side to the EXACT cookbook the install came
    from and route to THAT cookbook's curator repo. The provenance path is the
    only routing path now — without a provenance_id we fall back to the default
    repo (no more guessing which of a user's cookbooks a report belongs to).
    """
    if not provenance_id:
        return None, None, None

    from app.services.provenance import route_targets_for_provenance

    targets = route_targets_for_provenance(db, provenance_id)
    if not targets:
        return None, None, None
    # Route to the first resolved target (curator repo for the bundle used).
    t = targets[0]
    return t.repo, t.mode, t.pat_enc


def loopskill_feedback(
    db: Session,
    *,
    category: str,
    message: str,
    context: dict[str, Any] | None = None,
    agent_id: str | None = None,
    force: bool = False,
    confirmation: str | None = None,
    api_key_id: str | None = None,
    ctx: AuthContext | None = None,
    provenance_id: str | None = None,
) -> dict:
    """Send feedback about LoopSkill (app.loopskill.io).

    Use when the user says 'write feedback that...', 'give feedback...',
    'report that...', or expresses frustration with the platform UX,
    search, billing, or docs. Auto-creates a labelled GitHub issue.
    Rate limited per 24h.

    Phase J: Pro/Pro+ users with a configured feedback_repo will have their
    feedback dispatched as issues to their own GitHub repo.

    spotify_0608 Ph E: when ``provenance_id`` (returned by any install transport)
    is supplied, the report routes DETERMINISTICALLY to the curator repo of the
    cookbook the skill was actually installed from — not a guess.
    """
    # Public-scope MCP tool: rate-limited user feedback submission; no private data exposed.
    valid_categories = {"ux", "search", "billing", "docs", "install", "other"}
    if category not in valid_categories:
        return {"ok": False, "error": f"invalid category; must be one of {sorted(valid_categories)}"}

    if not message or len(message) > 4096:
        return {"ok": False, "error": "message must be 1-4096 characters"}

    ctx_obj = context or {}
    identity = f"api_key:{api_key_id}" if api_key_id else (f"agent:{agent_id}" if agent_id else "unknown")
    sig = _sha256(category, message)

    rl = feedback_ratelimit.check_and_record(
        identity=identity,
        tool="feedback",
        signature=sig,
        force=force,
        confirmation=confirmation,
    )

    if not rl.allowed:
        if rl.deduped:
            # t_8f172d29: resolve the replay link from the DB row (the PATCH
            # handler's write), not the in-process dict — see
            # app/feedback_dedup.py for why the dict link is wrong.
            replay = resolve_replay(db, FeedbackSubmission, sig)
            issue_url = (replay.issue_url if replay else "") or rl.issue_url
            if not issue_url:
                logger.warning(
                    "feedback (mcp) dedup replay without issue_url: sig=%s row=%s — "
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
                "last_submissions": [],
                "force_available": False,
            }
        if rl.loop_block:
            return {
                "ok": False,
                "error": "loop_detector_cooldown",
                "retry_at": rl.retry_at.isoformat() if rl.retry_at else None,
                "force_available": False,
            }
        return {
            "ok": False,
            "error": "rate_limit_exceeded",
            "force_available": rl.force_available,
            "last_submissions": rl.last_submissions,
        }

    # t_8f172d29 durable dedup: the in-process dict only sees hits recorded by
    # THIS process. A repeat landing on another uvicorn worker (or after any
    # restart) would otherwise be filed as a brand-new GitHub issue; the DB row
    # is the durable anchor. See app/feedback_dedup.py.
    durable = resolve_replay(db, FeedbackSubmission, sig, skip_failed=True)
    if durable is not None:
        logger.info(
            "feedback (mcp) durable dedup hit: sig=%s row=%s url=%s (dict missed — other worker or restart)",
            sig[:12],
            durable.row_id,
            durable.issue_url or "<pending>",
        )
        return {
            "ok": True,
            "id": durable.row_id,
            "issue_url": durable.issue_url,
            "deduped": True,
            "last_submissions": [],
            "force_available": False,
        }

    row = FeedbackSubmission(
        category=category,
        message=message,
        context=ctx_obj,
        agent_id=agent_id,
        api_key_id=api_key_id,
        signature=sig,
        issue_url="",
    )
    db.add(row)
    db.commit()
    db.refresh(row)

    # ── Phase J + Ph E: resolve feedback target (provenance-routed) ──────────
    user_repo, user_mode, user_pat_enc = _resolve_feedback_target(db, api_key_id, ctx, provenance_id)

    gh_url: str = ""
    routed_to_user_repo = False

    if user_repo and user_mode == "pat" and user_pat_enc:
        # Decrypt PAT in-memory — never log plaintext
        try:
            from app.feedback_cred_vault import decrypt_pat

            token = decrypt_pat(user_pat_enc)
            title = f"[{category}] {message[:80]}" + ("…" if len(message) > 80 else "")
            body_md = (
                f"**Category:** {category}\n\n"
                f"**Message:**\n{message}\n\n"
                f"**Signature:** `{sig[:16]}…`\n"
                f"**Submission ID:** {row.id}\n"
            )
            if ctx_obj:
                import json

                body_md += f"\n**Context:**\n```json\n{json.dumps(ctx_obj, indent=2)}\n```\n"

            url = github_dispatch.dispatch_issue(
                user_repo,
                token,
                title=title,
                body=body_md,
                labels=["feedback", category],
            )
            if url:
                gh_url = url
                routed_to_user_repo = True
                logger.info(
                    "feedback: routed to user repo=%s issue_url=%s",
                    user_repo,
                    gh_url,
                )
            else:
                logger.warning(
                    "feedback: user repo dispatch failed for repo=%s — falling back to default",
                    user_repo,
                )
        # Rationale: PAT decryption/dispatch errors must not crash the feedback write
        except Exception as exc:  # noqa: BLE001
            logger.warning("feedback: user-repo dispatch raised: %s — falling back to default", exc)

    # Fall back to default dispatch if user-repo routing failed or not configured
    if not routed_to_user_repo:
        result = github_dispatch.dispatch_event(
            "feedback",
            {
                "id": str(row.id),
                "category": category,
                "message": message,
                "context": ctx_obj,
                "agent_id": agent_id,
                "signature": sig,
            },
        )
        gh_url = "" if not result or result is True else str(result)

    if gh_url:
        row.issue_url = gh_url
        db.commit()
        feedback_ratelimit.update_dedup_url(sig, gh_url)

    return {
        "ok": True,
        "id": str(row.id),
        "issue_url": gh_url,
        "deduped": False,
        "last_submissions": [],
        "force_available": False,
    }
