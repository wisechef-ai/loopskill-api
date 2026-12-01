"""tests/test_feedback_dedup_db_replay.py — t_8f172d29.

The dedup replay link used to come from feedback_ratelimit's in-process dict:
correct only while exactly one uvicorn worker serves every hit — and on main,
empty even then, because the GitHub workflow PATCHes the real issue URL into
the DB row (PATCH /api/internal/{table}/{id}/issue-url) and nothing ever wrote
it back to the dict. These tests pin the fixed contract:

  1.  a dedup replay resolves the link from the PATCHed DB row, not the dict
  2.  a repeat that lands after the dict is gone (other worker / restart) is
      still deduped — replaying the DB row instead of double-filing an issue
  3.  a pending (not yet PATCHed) row still yields its id so the caller can
      poll GET /api/feedback/{id}
  4.  a row whose dispatch failed does not anchor — the reporter may retry
  5.  a row older than the 7d dedup window does not anchor
  6.  the MCP tools (feedback, recipify) get the same contract
  7.  federation's dedupe branch prefers the DB's real URL over the dict's
      "proposal:{id}" pseudo-link
  8.  structural: every DB-capable consumer actually calls the resolver
  9.  the flows that CANNOT be DB-backed (skill-error, publish-request) log
      the empty replay instead of staying silent
"""

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

import app.feedback_ratelimit as rl_module
from app.config import settings
from app.database import get_db
from app.feedback_v1_routes import router as feedback_v1_router
from app.feedback_status_routes import router as feedback_status_router
from app.models import FeedbackSubmission, RecipifyRequest

PATCHED_URL = "https://github.com/wisechef-ai/loopskill-api/issues/499"


@pytest.fixture(autouse=True)
def reset_ratelimit():
    """Reset all in-process rate-limit buckets between tests.

    Also resets the public status endpoint's per-IP limiter so poll-heavy
    test runs cannot 429 themselves.
    """
    from app import feedback_status_routes

    rl_module.reset_all()
    with feedback_status_routes._status_limit_lock:
        feedback_status_routes._status_hits.clear()
    yield
    rl_module.reset_all()
    with feedback_status_routes._status_limit_lock:
        feedback_status_routes._status_hits.clear()


@pytest.fixture()
def feedback_client(db_session: Session):
    """TestClient with the feedback_v1 + status routers and a db override."""
    test_app = FastAPI()

    def override_get_db():
        yield db_session

    test_app.include_router(feedback_v1_router)
    test_app.include_router(feedback_status_router)
    test_app.dependency_overrides[get_db] = override_get_db

    with TestClient(
        test_app,
        headers={"x-api-key": settings.API_KEY},
        raise_server_exceptions=True,
    ) as c:
        yield c


def _patch_row_url(db_session: Session, model, url: str):
    """Simulate the GitHub workflow's PATCH: write the real issue URL onto the row."""
    row = db_session.query(model).order_by(model.created_at.desc()).first()
    assert row is not None, "expected a persisted row to PATCH"
    row.issue_url = url
    db_session.commit()
    return row


# ── 1. Same-worker dedup hit: the replayed link is the PATCHed DB value ─────


def test_dedup_replay_resolves_url_from_db_not_dict(feedback_client, db_session):
    """RED pre-fix: the dict never learned the PATCHed URL, so the replay
    answered "" even single-worker."""
    payload = {"category": "ux", "message": "DB replay test: search pagination broken."}
    with patch("app.feedback_v1_routes.github_dispatch.dispatch_event", return_value=True):
        r1 = feedback_client.post("/api/v1/feedback", json=payload)
    assert r1.status_code == 201, r1.text
    row = _patch_row_url(db_session, FeedbackSubmission, PATCHED_URL)

    with patch("app.feedback_v1_routes.github_dispatch.dispatch_event", return_value=True) as mock2:
        r2 = feedback_client.post("/api/v1/feedback", json=payload)

    assert r2.status_code == 201, r2.text
    data2 = r2.json()
    assert data2["deduped"] is True
    assert data2["issue_url"] == PATCHED_URL, (
        "replay must resolve the PATCHed DB link, not the empty dict entry"
    )
    assert data2["id"] == str(row.id)
    mock2.assert_not_called()
    assert db_session.query(FeedbackSubmission).count() == 1


# ── 2. Dict loss (other worker / restart): replay the DB row ────────────────


def test_repeat_after_dict_loss_replays_db_row_and_url(feedback_client, db_session):
    """RED pre-fix: the dict-missed repeat was filed as a brand-new issue."""
    payload = {"category": "billing", "message": "Dict-loss replay test: double charge."}
    with patch("app.feedback_v1_routes.github_dispatch.dispatch_event", return_value=True):
        r1 = feedback_client.post("/api/v1/feedback", json=payload)
    assert r1.status_code == 201, r1.text
    row = _patch_row_url(db_session, FeedbackSubmission, PATCHED_URL)

    # Simulate the repeat landing on a different worker (or after a restart):
    # the in-process dedup dict is empty on that process.
    rl_module.reset_all()

    with patch("app.feedback_v1_routes.github_dispatch.dispatch_event", return_value=True) as mock2:
        r2 = feedback_client.post("/api/v1/feedback", json=payload)

    assert r2.status_code == 201, r2.text
    data2 = r2.json()
    assert data2["deduped"] is True, "dict-missed repeat must still dedupe via the DB anchor"
    assert data2["issue_url"] == PATCHED_URL
    assert data2["id"] == str(row.id)
    mock2.assert_not_called()
    assert db_session.query(FeedbackSubmission).count() == 1


# ── 3. Pending row: no URL yet, but the id makes it pollable ────────────────


def test_repeat_after_dict_loss_pending_row_is_pollable(feedback_client, db_session):
    """The workflow has not PATCHed yet: the repeat still dedupes, gets the
    original row's id back, and can poll the status endpoint for the URL."""
    payload = {"category": "docs", "message": "Pending replay test: install docs stale."}
    with patch("app.feedback_v1_routes.github_dispatch.dispatch_event", return_value=True):
        r1 = feedback_client.post("/api/v1/feedback", json=payload)
    assert r1.status_code == 201, r1.text
    first_id = r1.json()["id"]

    rl_module.reset_all()

    with patch("app.feedback_v1_routes.github_dispatch.dispatch_event", return_value=True) as mock2:
        r2 = feedback_client.post("/api/v1/feedback", json=payload)

    assert r2.status_code == 201, r2.text
    data2 = r2.json()
    assert data2["deduped"] is True
    assert data2["issue_url"] == ""  # still pending — but no longer silent
    assert data2["id"] == first_id, "the replay must hand back the ORIGINAL row id to poll"
    mock2.assert_not_called()
    assert db_session.query(FeedbackSubmission).count() == 1

    # The poll endpoint closes the loop: PATCH the row, then the id resolves.
    row = db_session.query(FeedbackSubmission).filter(FeedbackSubmission.id == UUID(first_id)).first()
    row.issue_url = PATCHED_URL
    db_session.commit()
    poll = feedback_client.get(f"/api/feedback/{first_id}")
    assert poll.status_code == 200, poll.text
    assert poll.json()["issue_url"] == PATCHED_URL


# ── 4. A failed dispatch must not wedge the reporter out of retrying ───────


def test_failed_dispatch_row_does_not_anchor(feedback_client, db_session):
    payload = {"category": "install", "message": "Failed anchor test: silent Debian failure."}
    with patch("app.feedback_v1_routes.github_dispatch.dispatch_event", return_value=None):
        r1 = feedback_client.post("/api/v1/feedback", json=payload)
    assert r1.status_code == 201, r1.text
    assert db_session.query(FeedbackSubmission).count() == 1

    rl_module.reset_all()

    with patch("app.feedback_v1_routes.github_dispatch.dispatch_event", return_value=True) as mock2:
        r2 = feedback_client.post("/api/v1/feedback", json=payload)

    assert r2.status_code == 201, r2.text
    assert r2.json()["deduped"] is False, "a failed dispatch must not block a retry"
    mock2.assert_called_once()
    assert db_session.query(FeedbackSubmission).count() == 2


# ── 5. The durable anchor honours the 7d dedup window ──────────────────────


def test_row_outside_window_does_not_anchor(feedback_client, db_session):
    payload = {"category": "search", "message": "Window test: results ranking regress."}
    with patch("app.feedback_v1_routes.github_dispatch.dispatch_event", return_value=True):
        r1 = feedback_client.post("/api/v1/feedback", json=payload)
    assert r1.status_code == 201, r1.text
    row = _patch_row_url(db_session, FeedbackSubmission, PATCHED_URL)
    row.created_at = datetime.now(UTC) - timedelta(days=8)  # outside the 7d window
    db_session.commit()

    rl_module.reset_all()

    with patch("app.feedback_v1_routes.github_dispatch.dispatch_event", return_value=True) as mock2:
        r2 = feedback_client.post("/api/v1/feedback", json=payload)

    assert r2.status_code == 201, r2.text
    assert r2.json()["deduped"] is False, "a row older than the dedup window must not anchor"
    mock2.assert_called_once()
    assert db_session.query(FeedbackSubmission).count() == 2


# ── 6. MCP tools get the same contract ─────────────────────────────────────


def test_mcp_feedback_tool_dedup_replays_db_url(db_session):
    from app.mcp.tools.feedback import loopskill_feedback

    with patch("app.mcp.tools.feedback.github_dispatch.dispatch_event", return_value=True):
        r1 = loopskill_feedback(
            db_session,
            category="ux",
            message="MCP dedup replay test: tool returns empty link.",
            agent_id="mcp-dedup-agent",
        )
    assert r1["ok"] is True
    assert r1["deduped"] is False
    row = _patch_row_url(db_session, FeedbackSubmission, PATCHED_URL)

    rl_module.reset_all()

    with patch("app.mcp.tools.feedback.github_dispatch.dispatch_event", return_value=True) as mock2:
        r2 = loopskill_feedback(
            db_session,
            category="ux",
            message="MCP dedup replay test: tool returns empty link.",
            agent_id="mcp-dedup-agent",
        )

    assert r2["deduped"] is True
    assert r2["issue_url"] == PATCHED_URL
    assert r2["id"] == str(row.id)
    mock2.assert_not_called()
    assert db_session.query(FeedbackSubmission).count() == 1


def test_mcp_recipify_tool_durable_dedup(db_session):
    from app.mcp.tools.recipify_request import loopskill_request_skill

    args = dict(
        target_name="db-replay-recipify-skill",
        why_useful="Durable dedup for the recipify MCP tool.",
        agent_id="mcp-recipify-agent",
    )
    with patch("app.mcp.tools.recipify_request.github_dispatch.dispatch_event", return_value=True):
        r1 = loopskill_request_skill(db_session, **args)
    assert r1["ok"] is True
    assert r1["deduped"] is False
    row = _patch_row_url(db_session, RecipifyRequest, PATCHED_URL)

    rl_module.reset_all()

    with patch("app.mcp.tools.recipify_request.github_dispatch.dispatch_event", return_value=True) as mock2:
        r2 = loopskill_request_skill(db_session, **args)

    assert r2["deduped"] is True
    assert r2["issue_url"] == PATCHED_URL
    assert r2["id"] == str(row.id)
    mock2.assert_not_called()
    assert db_session.query(RecipifyRequest).count() == 1


def test_recipify_http_repeat_after_dict_loss_replays_db_url(feedback_client, db_session):
    payload = {
        "target_name": "db-replay-recipify-http",
        "why_useful": "HTTP route durable dedup.",
        "agent_id": "http-recipify-agent",
    }
    with patch("app.feedback_v1_routes.github_dispatch.dispatch_event", return_value=True):
        r1 = feedback_client.post("/api/v1/recipify-request", json=payload)
    assert r1.status_code == 201, r1.text
    row = _patch_row_url(db_session, RecipifyRequest, PATCHED_URL)

    rl_module.reset_all()

    with patch("app.feedback_v1_routes.github_dispatch.dispatch_event", return_value=True) as mock2:
        r2 = feedback_client.post("/api/v1/recipify-request", json=payload)

    assert r2.status_code == 201, r2.text
    data2 = r2.json()
    assert data2["deduped"] is True
    assert data2["issue_url"] == PATCHED_URL
    assert data2["id"] == str(row.id)
    mock2.assert_not_called()
    assert db_session.query(RecipifyRequest).count() == 1


# ── 7. Federation: the dedupe branch prefers the real DB URL ───────────────


def test_federation_dedup_prefers_real_db_url_over_pseudo_link(db_session):
    from app.models import FederationRegistryProposal
    from app.mcp.tools.federation_propose import loopskill_propose_registry
    from tests.test_federation_propose import SAMPLE_REPO, _viable_preflight

    with (
        patch(
            "app.mcp.tools.federation_propose.preflight_repo",
            return_value=_viable_preflight(),
        ),
        patch(
            "app.mcp.tools.federation_propose.github_dispatch.dispatch_event",
            return_value=True,
        ),
    ):
        r1 = loopskill_propose_registry(
            db_session,
            repo_url=SAMPLE_REPO,
            api_key_id="key-dedup-db",
        )
    assert r1["ok"] is True
    assert r1["deduped"] is False
    # The dict now holds the "proposal:{id}" pseudo-link; the workflow PATCHes
    # the real URL into the DB row.
    row = db_session.query(FederationRegistryProposal).first()
    assert row is not None
    row.issue_url = PATCHED_URL
    db_session.commit()

    with (
        patch(
            "app.mcp.tools.federation_propose.preflight_repo",
            return_value=_viable_preflight(),
        ),
        patch(
            "app.mcp.tools.federation_propose.github_dispatch.dispatch_event",
            return_value=True,
        ) as mock2,
    ):
        r2 = loopskill_propose_registry(
            db_session,
            repo_url=SAMPLE_REPO,
            api_key_id="key-dedup-db",
        )

    assert r2["deduped"] is True
    assert r2["issue_url"] == PATCHED_URL, (
        "the dedupe replay must serve the PATCHed DB URL, not the dict pseudo-link"
    )
    assert r2["review_channel_open"] is True
    assert r2["proposal_id"] == str(row.id)
    mock2.assert_not_called()
    assert db_session.query(FederationRegistryProposal).count() == 1


# ── 8. Structural: the consumers actually call the DB resolver ─────────────


def test_consumers_resolve_replay_from_db():
    """AST-based (comment-proof): every DB-capable dedup consumer calls
    app.feedback_dedup.resolve_replay — a refactor cannot silently revert the
    replay to the in-process dict without this going red."""
    root = Path(__file__).resolve().parents[1]
    # Minimum resolve_replay CALL sites per file.
    expected = {
        "app/feedback_v1_routes.py": 4,  # feedback + recipify, replay + durable
        "app/mcp/tools/feedback.py": 2,
        "app/mcp/tools/recipify_request.py": 2,
        "app/mcp/tools/federation_propose.py": 1,  # replay link only
    }
    for rel, minimum in expected.items():
        tree = ast.parse((root / rel).read_text())
        calls = sum(
            1
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "resolve_replay"
        )
        assert calls >= minimum, f"{rel}: expected >= {minimum} resolve_replay call(s), found {calls}"


# ── 9. Flows that cannot be DB-backed log the empty replay ─────────────────


def test_skill_error_empty_replay_is_logged_not_silent(db_session, caplog):
    """incident_reports carries no issue_url column, so a skill-error replay
    whose dict entry lost the link (restart / other worker) has no DB to
    resolve from. The card's complaint was that this failure was SILENT —
    the warning makes it explainable in the logs. RED pre-fix: no warning."""
    import os

    if os.environ.get("RECIPES_REPORT_ERRORS", "").lower() == "false":
        pytest.skip("RECIPES_REPORT_ERRORS=false — error reporting opted out")

    from tests.conftest import make_skill
    from app.mcp.tools.skill_error import loopskill_report_skill_error

    make_skill(db_session, slug="dedup-log-probe-skill")
    args = dict(
        slug="dedup-log-probe-skill",
        signature="cafebabe1234abcd",
        summary="Fails on cold start",
        details="Traceback: ...",
        agent_id="log-agent",
    )
    with patch("app.mcp.tools.skill_error.github_dispatch.dispatch_event", return_value=True):
        r1 = loopskill_report_skill_error(db_session, **args)
    assert r1["ok"] is True

    # Same-process repeat: the dict fires with an empty link (dispatch_event
    # cannot return a URL), so the warning must explain the emptiness.
    with (
        patch("app.mcp.tools.skill_error.github_dispatch.dispatch_event", return_value=True),
        caplog.at_level("WARNING", logger="app.mcp.tools.skill_error"),
    ):
        r2 = loopskill_report_skill_error(db_session, **args)

    assert r2["deduped"] is True
    assert r2["issue_url"] == ""
    assert any(
        "dedup replay without issue_url" in rec.message for rec in caplog.records
    ), "the empty replay must be logged, not silent"
