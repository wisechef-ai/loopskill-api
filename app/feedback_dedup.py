"""DB-backed resolution of dedup replay links for the feedback family.

Why this module exists (t_8f172d29, 2026-12-01). The dedup replay link used
to be served from ``app.feedback_ratelimit``'s in-process dict, which is
correct only while the process that recorded the first hit is the same
process that serves the repeat — i.e. exactly one uvicorn worker and no
restarts. On main it was worse than that: in the default dispatch path the
GitHub workflow PATCHes the real issue URL into the DB row
(``PATCH /api/internal/{table}/{id}/issue-url``) and nothing ever wrote it
back to the dict, so a repeat reporter got ``"already reported"`` with an
EMPTY link even single-worker. The DB rows are the source of truth
(verified 2026-12-01: 12/12 filed feedback rows carry their issue URL);
resolve from them and keep the dict only as a fallback.

Two modes, one resolver:

* **Replay mode** (``skip_failed=False``) — the in-process dict already
  deduped the hit; resolve the LINK from the DB, preferring the most recent
  row that carries a real ``issue_url`` (the PATCH handler's write).
* **Durable-anchor mode** (``skip_failed=True``) — the dict MISSED (the
  repeat landed on another uvicorn worker, or after any restart). A
  same-signature row inside the dedup window whose dispatch did not fail
  anchors the replay, so the repeat is answered with the already-filed
  issue instead of silently double-filing a new one.

What this deliberately does NOT fix: the per-tool / cross-tool / loop
windows in ``feedback_ratelimit`` remain per-process (a multi-worker deploy
multiplies those ceilings) — that is the pre-existing "swap to a shared
backend" item, unchanged by this module.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import Session

from app.feedback_ratelimit import DEDUP_WINDOW_S

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DedupReplay:
    """What a repeat reporter is shown for an already-filed signature."""

    row_id: str
    issue_url: str
    status: str = ""


def _as_utc(ts: datetime | None) -> datetime | None:
    """Normalise naive SQLite ``CURRENT_TIMESTAMP`` (UTC) to aware datetimes."""
    if ts is None:
        return None
    if ts.tzinfo is None:
        return ts.replace(tzinfo=UTC)
    return ts


def _within_window(row, lookback_s: float) -> bool:
    ts = _as_utc(getattr(row, "created_at", None))
    if ts is None:
        # No timestamp to reason about: treat as in-window. The durable side
        # of the dedup design prefers replaying over double-filing.
        return True
    return datetime.now(UTC) - ts <= timedelta(seconds=lookback_s)


def _row_status(row) -> str:
    """feedback_submissions/recipify_requests use feedback_status; federation uses status."""
    return getattr(row, "feedback_status", None) or getattr(row, "status", None) or ""


def resolve_replay(
    db: Session,
    model,
    signature: str,
    *,
    skip_failed: bool = False,
    lookback_s: float = float(DEDUP_WINDOW_S),
) -> DedupReplay | None:
    """Resolve the dedup replay for ``signature`` from the DB.

    Prefers the most recent row that carries a real ``issue_url`` (the PATCH
    handler's write — the authoritative link), within the dedup window.
    Falls back to the most recent row of any kind so callers can still hand
    out the row id for ``GET /api/feedback/{id}`` polling while the workflow
    has not PATCHed the URL yet.

    ``skip_failed=True`` (durable-anchor mode) additionally ignores rows
    outside the window and rows whose dispatch definitively failed (no
    issue_url and ``feedback_status == 'failed'``) — a dead dispatch must
    never wedge a reporter out of retrying.
    """
    url_row = (
        db.query(model)
        .filter(
            model.signature == signature,
            model.issue_url.isnot(None),
            model.issue_url != "",
        )
        .order_by(model.created_at.desc())
        .first()
    )
    if url_row is not None and _within_window(url_row, lookback_s):
        return DedupReplay(str(url_row.id), url_row.issue_url or "", _row_status(url_row))

    latest = db.query(model).filter(model.signature == signature).order_by(model.created_at.desc()).first()
    if latest is None:
        return None
    if not _within_window(latest, lookback_s):
        return None
    if skip_failed and not (latest.issue_url or "") and _row_status(latest) == "failed":
        return None
    return DedupReplay(str(latest.id), latest.issue_url or "", _row_status(latest))
