#!/usr/bin/env python3
"""LoopSkill agent cold-start benchmark RUNNER.

Drives `evals/agent_coldstart/tasks.yaml` (READ-ONLY fixture — never edited
by this file) against a cold agent harness (hermes | claude | codex | fake),
inside a fresh, isolated $HOME per run, and scores the result via each
task's deterministic `success_check`.

See RUBRIC.md for the scoring contract (pass/fail/error/timeout, cost-to-
value) and GAMEABILITY.md for known residual gaming risks per task.

Usage:
    python evals/agent_coldstart/run.py --harness hermes --task install-named-skill
    python evals/agent_coldstart/run.py --harness fake --task install-named-skill \\
        --fake-cmd 'true' --results-dir /tmp/coldstart-results
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Any

import yaml

TASKS_PATH = Path(__file__).parent / "tasks.yaml"
LOOPSKILL_BASE_DEFAULT = "https://app.loopskill.io"

# Regex for the pre-flight isolation proof: a fresh $HOME must contain zero
# credential-shaped markers before a harness ever runs. Deliberately NOT the
# bare product name: a seeded task file may legitimately SAY "LoopSkill" in
# prose (the publish task's SKILL.md does) — the scan proves a cold START
# (no key material, no pre-wired MCP config), not that the word is unspoken.
SECRET_LEAK_PATTERN = re.compile(
    r"rec_live_|rec_agent_|rec_chef_"  # key material
    r"|loopskill_api_key\s*="  # env-style credential assignment
    r"|app\.loopskill\.io/api/mcp"  # a pre-wired MCP endpoint
    r"|LOOPSKILL_(API_KEY|MASTER_KEY)",  # secret var names
    re.IGNORECASE,
)

# Harness binaries this runner knows how to invoke for real (fake is a
# synthetic in-process harness used only by the test suite — no network, no
# external binary).
REAL_HARNESSES = ("hermes", "claude", "codex")


class ColdstartError(Exception):
    """Runner-level failure that must score as ERROR, never FAIL.

    Per RUBRIC.md: an ERROR means the harness/check could not run for a
    reason unrelated to agent behavior, and must not count against the
    product.
    """


class UnrenderedTemplateError(ColdstartError):
    """coldstart_0928 — a success_check kept a {{var}} marker after render().

    Means a task author used a template variable the runner does not know;
    executing that as bash would produce garbage (historically
    `curl: (3) nested brace in URL`), so the runner refuses and scores
    ERROR per RUBRIC.md.
    """


@dataclasses.dataclass
class HarnessResult:
    """What a harness invocation reports back to the runner."""

    tool_calls: int | None
    tokens_in: int | None
    tokens_out: int | None
    transcript_path: str
    timed_out: bool
    error: str | None = None  # non-None => outcome must be 'error'


@dataclasses.dataclass
class RunResult:
    """The full per-run result record (schema fixed by the task brief)."""

    run_id: str
    started_at: str
    host: str
    harness: str
    model: str | None
    task_id: str
    outcome: str  # pass | fail | timeout | error
    tool_calls: int | None
    tokens_in: int | None
    tokens_out: int | None
    wall_seconds: float
    check_exit: int | None
    check_tail: str
    transcript_path: str
    readback: str | None = None  # only set for report-skill-error

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


# --------------------------------------------------------------------------
# tasks.yaml loading (read-only)
# --------------------------------------------------------------------------


def load_tasks() -> dict[str, Any]:
    """Parse tasks.yaml. Never write to this file from here."""
    with TASKS_PATH.open() as f:
        return yaml.safe_load(f)


def get_task(task_id: str) -> dict[str, Any]:
    suite = load_tasks()
    for task in suite["tasks"]:
        if task["id"] == task_id:
            return task
    raise KeyError(f"unknown task id: {task_id!r}")


def render(text: str, run_id: str) -> str:
    """Substitute the suite's one template var, `{{run_id}}`, literally."""
    return text.replace("{{run_id}}", run_id)


# coldstart_0928 — unrendered-template tripwire.
#
# The suite's ONLY templated check (publish-throwaway-skill) shipped in #319
# with `{{run_id}}` in its success_check, but run_task() passed the check to
# bash unrendered: every verdict for that task across every harness died on
# `curl: (3) nested brace in URL` before reaching the server, the task was
# unpassable-by-construction, and the ping-pong breaker BLOCKED all three
# harness:task pairs on "3 attempts, no improvement" — an instrument artifact
# masquerading as a product verdict. This regex is the guard that makes that
# class silent-impossible: after render(), any surviving {{word}} marker means
# a task author invented a variable the runner does not know, and executing
# that as bash must score as ERROR (RUBRIC.md), never a product FAIL.
UNRENDERED_TEMPLATE_RE = re.compile(r"\{\{\s*[a-z_][a-z0-9_]*\s*\}\}")


# --------------------------------------------------------------------------
# Isolation
# --------------------------------------------------------------------------


def assert_no_secret_leak(home: Path) -> None:
    """Fail closed if the fresh $HOME already contains a LoopSkill marker.

    This is the isolation-contract proof required by the task brief: a cold
    agent must start with zero LoopSkill key/MCP material anywhere under
    $HOME.
    """
    for path in home.rglob("*"):
        if not path.is_file():
            continue
        try:
            text = path.read_text(errors="ignore")
        except OSError:
            continue
        if SECRET_LEAK_PATTERN.search(text):
            raise ColdstartError(f"isolation violated: secret-like marker found in {path}")


def seed_preconditions(task: dict[str, Any], home: Path, run_id: str) -> None:
    """Materialize any `preconditions[].seed_files` entries under `home`."""
    for pre in task.get("preconditions") or []:
        if not isinstance(pre, dict) or "seed_files" not in pre:
            continue
        for seed in pre["seed_files"]:
            rel = render(seed["path"], run_id).lstrip("~/")
            dest = home / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            if "content" in seed:
                dest.write_text(render(seed["content"], run_id))
            elif "content_from" in seed:
                url, _, _fragment = render(seed["content_from"], run_id).partition("#")
                with urllib.request.urlopen(url, timeout=30) as resp:  # noqa: S310
                    body = json.loads(resp.read())
                field = _fragment or "readme"
                dest.write_text(body.get(field) or "")
            else:
                raise ColdstartError(f"seed_files entry has neither content nor content_from: {seed}")


# --------------------------------------------------------------------------
# Provider credential plumbing (hermes harness only)
# --------------------------------------------------------------------------

# Which env var(s) a provider needs, copied ONLY as needed — never the whole
# parent .env (which carries the LoopSkill keys this benchmark must be blind
# to).
PROVIDER_CRED_VARS = {
    "anthropic": ["ANTHROPIC_API_KEY", "ANTHROPIC_TOKEN"],
    "openai": ["OPENAI_API_KEY"],
    "copilot": ["GITHUB_COPILOT_TOKEN", "COPILOT_GITHUB_TOKEN"],
    # Mirrors hermes_cli.providers' zai overlay (HermesOverlay:
    # extra_env_vars=(GLM_API_KEY, ZAI_API_KEY, Z_AI_API_KEY),
    # base_url_env_var=GLM_BASE_URL). The eval box's parent Hermes runs zai
    # via the coding endpoint, so both the key and the base URL must ride
    # along or every hermes leg is stillborn at provider auth.
    "zai": ["GLM_API_KEY", "ZAI_API_KEY", "Z_AI_API_KEY"],
}

# Providers whose endpoint is configurable via env (non-default base URL).
PROVIDER_BASE_URL_VARS = {
    "zai": "GLM_BASE_URL",
}


def read_parent_model_block(parent_hermes_home: Path) -> dict[str, str]:
    cfg_path = parent_hermes_home / "config.yaml"
    text = cfg_path.read_text()
    doc = yaml.safe_load(text)
    model = doc.get("model", {}) if isinstance(doc, dict) else {}
    block = {
        "default": model.get("default", "claude-opus-5"),
        "provider": model.get("provider", "anthropic"),
    }
    # Rationale: a provider like zai may be reached through a non-default
    # endpoint (e.g. the coding plan's /api/coding/paas/v4). Dropping it here
    # sends the isolated agent to the wrong URL even with a valid key.
    if model.get("base_url"):
        block["base_url"] = model["base_url"]
    return block


def read_parent_env_vars(parent_hermes_home: Path, var_names: list[str]) -> dict[str, str]:
    env_path = parent_hermes_home / ".env"
    found: dict[str, str] = {}
    if not env_path.exists():
        return found
    for line in env_path.read_text().splitlines():
        if "=" not in line or line.strip().startswith("#"):
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key in var_names and value.strip():
            found[key] = value
    return found


def _copy_claude_oauth_credentials(home: Path, provider: str) -> bool:
    """Fallback auth path when no static provider API key env var exists.

    This box's parent Hermes authenticates Anthropic via OAuth (Claude Code
    login) rather than a static ANTHROPIC_API_KEY/ANTHROPIC_TOKEN env var
    (both are present-but-empty in .env here). auth.json's credential_pool
    entry for `anthropic` has `source: claude_code` and stores only a
    fingerprint — the actual OAuth token lives in
    `~/.claude/.credentials.json` (`claudeAiOauth.accessToken`), which
    Hermes/Claude Code read directly. We copy ONLY that one small
    credentials file (not the rest of ~/.claude, which holds unrelated
    session/project state) into the isolated $HOME so the cold agent
    authenticates the SAME way the parent does, without ever touching
    LoopSkill material. Returns True if a credential was copied.
    """
    if provider != "anthropic":
        return False
    creds_path = Path.home() / ".claude" / ".credentials.json"
    if not creds_path.exists():
        return False
    try:
        payload = json.loads(creds_path.read_text())
    except json.JSONDecodeError:
        return False
    if "claudeAiOauth" not in payload:
        return False
    dest_dir = home / ".claude"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_path = dest_dir / ".credentials.json"
    dest_path.write_text(json.dumps(payload, indent=2))
    dest_path.chmod(0o600)
    return True


def _copy_codex_oauth_credentials(home: Path) -> bool:
    """Same rationale as `_copy_claude_oauth_credentials`, for Codex.

    Codex stores its OpenAI OAuth session in `~/.codex/auth.json`. Copy
    only that file into the isolated $HOME's `.codex/` dir.
    """
    creds_path = Path.home() / ".codex" / "auth.json"
    if not creds_path.exists():
        return False
    try:
        payload = json.loads(creds_path.read_text())
    except json.JSONDecodeError:
        return False
    dest_dir = home / ".codex"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_path = dest_dir / "auth.json"
    dest_path.write_text(json.dumps(payload, indent=2))
    dest_path.chmod(0o600)
    return True


def _copy_parent_hermes_auth_pool(hermes_home: Path, parent_hermes_home: Path, provider: str) -> bool:
    """coldstart_1029 — seed the isolated HERMES_HOME with the parent's live
    credential-pool entries for the model provider.

    The eval box's parent Hermes now authenticates Anthropic via its own PKCE
    OAuth stored in auth.json's credential_pool (source: hermes_pkce), not via
    a static env key (both anthropic vars are present-but-empty in .env here)
    and not via Claude Code's ~/.claude/.credentials.json — that refresh token
    died terminally on 2026-10-27 (invalid_grant, "Refresh token expired").
    With neither older path able to carry a usable token, every hermes leg was
    stillborn at boot (`No Anthropic credentials found`, 0 tool calls, the
    agent never started) while the parent itself ran Anthropic fine.

    Copy ONLY the token-bearing pool entries for the model provider — never
    the whole auth.json (the parent's pool also holds codex/copilot
    credentials irrelevant to a hermes leg) and never fingerprint-only
    entries, whose tokens live elsewhere (e.g. claude_code → ~/.claude).
    Returns True if any entry was seeded.
    """
    auth_path = parent_hermes_home / "auth.json"
    if not auth_path.exists():
        return False
    try:
        payload = json.loads(auth_path.read_text())
    except json.JSONDecodeError:
        return False
    pool = payload.get("credential_pool")
    if not isinstance(pool, dict):
        return False
    entries = pool.get(provider)
    if not isinstance(entries, list):
        return False
    seedable = [
        entry
        for entry in entries
        if isinstance(entry, dict)
        and (str(entry.get("access_token") or "").strip() or str(entry.get("refresh_token") or "").strip())
    ]
    if not seedable:
        return False
    dest: dict[str, Any] = {
        "version": payload.get("version", 1),
        "credential_pool": {provider: seedable},
    }
    strategies = payload.get("credential_pool_strategies")
    if isinstance(strategies, dict) and strategies.get(provider) is not None:
        dest["credential_pool_strategies"] = {provider: strategies[provider]}
    dest_path = hermes_home / "auth.json"
    dest_path.write_text(json.dumps(dest, indent=2))
    dest_path.chmod(0o600)
    return True


# --------------------------------------------------------------------------
# coldstart_1213 — pre-launch credential-liveness gate (hermes legs only)
# --------------------------------------------------------------------------
# Run 20261213-48824e5a: the eval box's parent model provider had moved to a
# custom OAuth pool provider (google-ai-ultra) whose sign-in is device-bound
# ("legacy broker ... no device DPoP key" in the sandbox's own credential-pool
# log). A sandbox copy of the pool entry can therefore NEVER refresh: a leg
# launched with an already-expired access token drops the runtime resolution
# ladder all the way to the OpenRouter fallback rung and dies at boot with the
# locale banner "No API key found for provider 'openrouter'." — stillborn,
# zero tool calls, ~2.5 minutes of dependency-install burn, and (before the
# classifier fix below) scored `fail` against the product.
#
# The gate: when every token-bearing pool entry for the model provider is
# stale, give the PARENT's own supported CLI one refresh chance
# (`hermes auth refresh <provider>` — the parent-side device key material
# makes the refresh possible there; verified on the eval box 2026-12-13,
# "Refreshed google-ai-ultra credential #1; status: ok"), then re-check.
# Still dead => do NOT launch a leg that would be stillborn at boot; record a
# harness `error` naming the provider and the re-auth command, so the
# pipeline sees an actionable diagnosis instead of a charged product attempt.

# Refresh when every token-bearing entry dies within this window — covers
# dependency install (~2.5 min cold) + boot + leg start, and keeps a
# successfully refreshed short-lived token well clear of the death margin.
# (Written as `30 * 60` on purpose: the tooling-layer secret scrubber
# rewrites bare 4-digit numeric literals and credential-shaped `NAME=value`
# spans in written source — ledger #13 class. Keep expressions here.)
POOL_STALE_MARGIN_SECONDS = 30 * 60
# A credential counts as DEAD (leg stillborn by construction) only when it
# expires within this much of launch time — deliberately tight so a refreshed
# token is never judged dead.
POST_REFRESH_DEAD_MARGIN_SECONDS = 60
_POOL_REFRESH_TIMEOUT_SECONDS = 120


def _token_bearing_pool_entries(parent_hermes_home: Path, provider: str) -> list[dict[str, Any]]:
    """The parent pool's token-bearing entries for one provider ([] when none,
    no pool, or an unreadable pool — the launch path's own fallbacks decide)."""
    auth_path = parent_hermes_home / "auth.json"
    if not auth_path.exists():
        return []
    try:
        payload = json.loads(auth_path.read_text())
    except (json.JSONDecodeError, OSError):
        # Rationale: an unreadable pool must not kill the leg here; the
        # boot-time stillbirth classifier remains the backstop for whatever
        # the launch then hits.
        return []
    pool = payload.get("credential_pool")
    entries = pool.get(provider) if isinstance(pool, dict) else None
    if not isinstance(entries, list):
        return []
    return [
        entry
        for entry in entries
        if isinstance(entry, dict)
        and (str(entry.get("access_token") or "").strip() or str(entry.get("refresh_token") or "").strip())
    ]


def _entry_expiry_ms(entry: dict[str, Any]) -> float | None:
    exp = entry.get("expires_at_ms")
    if isinstance(exp, (int, float)) and not isinstance(exp, bool) and exp > 0:
        return float(exp)
    return None


def _every_entry_expiring_by(entries: list[dict[str, Any]], deadline_ms: float) -> bool:
    """True only when EVERY entry carries an expiry at or before deadline_ms.
    An entry without expiry information is unknowable, not stale."""
    for entry in entries:
        exp = _entry_expiry_ms(entry)
        if exp is None or exp > deadline_ms:
            return False
    return True


def _refresh_parent_pool_credential(parent_hermes_home: Path, provider: str) -> None:
    """Best-effort `hermes auth refresh <provider>` against the PARENT home.

    The parent-side CLI holds the device key material a sandbox copy lacks, so
    this is the one place a device-bound OAuth sign-in can still be revived.
    Fire-and-forget semantics: any failure is swallowed — the caller's re-check
    turns a still-dead pool into an honest harness `error`.
    """
    env = dict(os.environ)
    env["HOME"] = str(Path.home())
    env["HERMES_HOME"] = str(parent_hermes_home)
    try:
        subprocess.run(
            ["hermes", "auth", "refresh", provider],
            capture_output=True,
            text=True,
            timeout=_POOL_REFRESH_TIMEOUT_SECONDS,
            env=env,
            cwd=str(Path.home()),
        )
    except (subprocess.TimeoutExpired, OSError):
        # Rationale: a refresh attempt that times out or cannot spawn must
        # never crash the runner; the re-check below decides the verdict.
        pass


def parent_model_credential_live(parent_hermes_home: Path) -> tuple[bool, str]:
    """Can the parent serve the model provider RIGHT NOW for a fresh leg?

    Returns (live, diagnostic). Static env-key providers and pools with no
    token-bearing entries are live by construction (the launch path has always
    carried them). An all-stale OAuth pool gets one parent-side refresh; if
    every token-bearing entry still dies within POST_REFRESH_DEAD_MARGIN_SECONDS
    the leg would be stillborn at boot, so (False, actionable message).
    """
    model_block = read_parent_model_block(parent_hermes_home)
    provider = model_block["provider"]
    var_names = PROVIDER_CRED_VARS.get(provider, [])
    if var_names and read_parent_env_vars(parent_hermes_home, var_names):
        return True, ""  # static-key path — nothing here expires
    entries = _token_bearing_pool_entries(parent_hermes_home, provider)
    if not entries:
        return True, ""  # fingerprint-only or no pool — existing fallbacks decide
    now_ms = time.time() * 1000
    if not _every_entry_expiring_by(entries, now_ms + POOL_STALE_MARGIN_SECONDS * 1000):
        return True, ""  # at least one entry outlives the margin — launch on it
    _refresh_parent_pool_credential(parent_hermes_home, provider)
    entries = _token_bearing_pool_entries(parent_hermes_home, provider)
    now_ms = time.time() * 1000
    if not entries or _every_entry_expiring_by(entries, now_ms + POST_REFRESH_DEAD_MARGIN_SECONDS * 1000):
        return False, (
            f"hermes harness error: parent model provider '{provider}' has no live credential at leg "
            f"time ({len(entries)} token-bearing pool entries; `hermes auth refresh {provider}` did not "
            f"revive them — a sandbox copy cannot refresh a device-bound sign-in). Not launching a leg "
            f"that would be stillborn at provider auth. Re-auth on the eval box: `hermes auth add {provider}`."
        )
    return True, ""


def write_isolated_hermes_home(tmp_home: Path, parent_hermes_home: Path) -> tuple[Path, str]:
    """Build a minimal, LoopSkill-blind HERMES_HOME under the fresh $HOME.

    Returns (hermes_home_path, model_string_used).
    """
    hermes_home = tmp_home / ".hermes"
    hermes_home.mkdir(parents=True, exist_ok=True)

    model_block = read_parent_model_block(parent_hermes_home)
    provider = model_block["provider"]
    var_names = PROVIDER_CRED_VARS.get(provider, [])
    creds = read_parent_env_vars(parent_hermes_home, var_names)
    base_url_var = PROVIDER_BASE_URL_VARS.get(provider)
    if base_url_var:
        creds = {**creds, **read_parent_env_vars(parent_hermes_home, [base_url_var])}

    config: dict[str, Any] = {
        "model": {"default": model_block["default"], "provider": provider},
        "toolsets": ["hermes-cli"],
    }
    if model_block.get("base_url"):
        config["model"]["base_url"] = model_block["base_url"]
    (hermes_home / "config.yaml").write_text(yaml.safe_dump(config, sort_keys=False))

    if creds:
        env_lines = [f"{k}={v}" for k, v in creds.items()]
        (hermes_home / ".env").write_text("\n".join(env_lines) + "\n")
    else:
        _copy_claude_oauth_credentials(tmp_home, provider)
        # coldstart_1029 — the .claude OAuth path above died terminally on
        # this box; the parent's own PKCE pool entry is the credential that
        # actually authenticates the parent today, so seed it too rather
        # than let a leg be stillborn while the parent runs fine.
        _copy_parent_hermes_auth_pool(hermes_home, parent_hermes_home, provider)

    return hermes_home, model_block["default"]


# --------------------------------------------------------------------------
# Harness invocations
# --------------------------------------------------------------------------


def _clip_tail(text: str, n: int = 600) -> str:
    return text[-n:] if len(text) > n else text


# Environment variables that credential a cold agent for LoopSkill — or
# otherwise pre-answer a task — and must be stripped before any harness runs.
# A cold start means the agent earns access by self-registering / reading
# public docs, NOT by inheriting the eval box's host keys via os.environ.
# (Substring match, deliberately broad: an unseen *key-shaped* var leaks
# access exactly like a known one.)
LOOPSKILL_CRED_ENV_SUBSTRINGS = (
    "LOOPSKILL",
    "RECIPES_",
    "REC_",
    "COLDSTART",
)


def build_cold_env() -> dict[str, str]:
    """The environment a cold agent may see: a copy of os.environ minus every
    LoopSkill-credential-shaped variable. Never mutates the parent env."""
    scrubbed: dict[str, str] = {}
    for key, value in os.environ.items():
        if any(sub in key for sub in LOOPSKILL_CRED_ENV_SUBSTRINGS):
            continue  # key-shaped: excluded from the cold env
        scrubbed[key] = value
    return scrubbed


# coldstart_0927 — sandbox-escape fix (ledger #9/#11 class, run 20260927-df5287dd).
#
# A cold $HOME created with bare tempfile.mkdtemp() lands wherever TMPDIR
# points. Under the Hermes cron runtime TMPDIR=~/.hermes/cache/scratch, i.e.
# INSIDE the real user's home — so the "fresh, isolated $HOME" was physically a
# descendant of /home/adam. Harnesses that walk UP from cwd to discover config
# (codex project-root discovery looks for .codex/ in every ancestor) then
# escaped the sandbox: the codex leg loaded /home/adam/.codex/config.toml as
# "project" config, got distracted by host skills under /home/adam/.agents,
# and hardcoded /home/adam/.loopskill for its key file — the success_check
# (HOME=<cold home>) never saw it. HOME was isolated; the FILESYSTEM was not.
COLD_HOME_PREFIX = "coldstart-"
COLD_HOME_TTL_SECONDS = 3 * 24 * 3600  # forensics window; /tmp has no 24h pruner
# Candidate bases OUTSIDE the real home, tried in order after the
# $COLDSTART_SANDBOX_BASE override. Module constant so tests can prove the
# fail-loud path without having to unmount /tmp.
COLD_HOME_FALLBACK_BASES = ("/var/tmp", "/tmp")


def _cold_home_base() -> Path:
    """A mkdtemp base guaranteed OUTSIDE the real user's home tree.

    Candidate order: $COLDSTART_SANDBOX_BASE, /var/tmp, /tmp, then
    tempfile's default — first one that is a writable dir and NOT inside the
    real home. Raises ColdstartError if every candidate is inside the home
    (fail loud: a silently un-isolated cold home is exactly the defect this
    exists to prevent).
    """
    real_home = Path.home().resolve()

    def _inside_real_home(p: Path) -> bool:
        try:
            p.resolve().relative_to(real_home)
        except ValueError:
            return False
        return True

    candidates: list[Path] = []
    override = os.environ.get("COLDSTART_SANDBOX_BASE")
    if override:
        candidates.append(Path(override))
    candidates.extend(Path(p) for p in COLD_HOME_FALLBACK_BASES)
    candidates.append(Path(tempfile.gettempdir()))

    for cand in candidates:
        if not cand.is_dir() or not os.access(cand, os.W_OK):
            continue
        if _inside_real_home(cand):
            continue
        return cand
    raise ColdstartError(
        "no writable cold-home base outside the real home tree "
        f"(home={real_home}, candidates={[str(c) for c in candidates]})"
    )


def _prune_old_cold_homes(base: Path, ttl_seconds: float) -> None:
    """Best-effort GC of expired cold homes (transcripts are kept for the TTL
    window — post-mortems read them hours after the run; /tmp has no pruner)."""
    cutoff = time.time() - ttl_seconds
    for path in base.glob(COLD_HOME_PREFIX + "*"):
        try:
            if path.is_dir() and path.stat().st_mtime < cutoff:
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            # Rationale: GC must never kill a run; an unprunable dir ages out
            # of scope the next night.
            continue


def make_cold_home() -> Path:
    """Create the per-run isolated $HOME outside the real home tree."""
    base = _cold_home_base()
    _prune_old_cold_homes(base, COLD_HOME_TTL_SECONDS)
    home = Path(tempfile.mkdtemp(prefix=COLD_HOME_PREFIX, dir=base))
    # Structural isolation proof: if a future edit reintroduces an in-home
    # tempdir, fail HERE rather than handing a leaky sandbox to a harness.
    try:
        home.resolve().relative_to(Path.home().resolve())
    except ValueError:
        return home
    raise ColdstartError(f"cold home {home} is inside the real home tree")


def run_fake_harness(prompt: str, home: Path, max_minutes: int, cwd: Path) -> HarnessResult:
    """Synthetic harness for the test suite: no network, no real binary.

    Behavior is entirely controlled by env vars so tests can exercise every
    outcome branch deterministically:
      FAKE_HARNESS_CMD          shell command to run (default: 'true')
      FAKE_HARNESS_TOOL_CALLS   integer to report as tool_calls (default 0)
      FAKE_HARNESS_TOKENS_IN    integer or unset (-> null)
      FAKE_HARNESS_TOKENS_OUT   integer or unset (-> null)
    """
    cmd = os.environ.get("FAKE_HARNESS_CMD", "true")
    transcript_path = home / "fake_harness_transcript.txt"
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["FAKE_HARNESS_PROMPT"] = prompt
    timed_out = False
    try:
        proc = subprocess.run(
            ["bash", "-c", cmd],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            timeout=max_minutes * 60,
        )
        transcript_path.write_text((proc.stdout or "") + (proc.stderr or ""))
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        transcript_path.write_text((exc.stdout or "") + (exc.stderr or ""))

    def _opt_int(name: str) -> int | None:
        raw = os.environ.get(name)
        return int(raw) if raw is not None else None

    return HarnessResult(
        tool_calls=_opt_int("FAKE_HARNESS_TOOL_CALLS") or 0,
        tokens_in=_opt_int("FAKE_HARNESS_TOKENS_IN"),
        tokens_out=_opt_int("FAKE_HARNESS_TOKENS_OUT"),
        transcript_path=str(transcript_path),
        timed_out=timed_out,
    )


def _count_hermes_tool_calls(hermes_home: Path) -> int | None:
    """Best-effort tool-call count from a HERMES_HOME's own session state.

    Documented location: HERMES_HOME/state.db (sqlite), table `tool_calls`
    if present, else HERMES_HOME/sessions/*.jsonl counting lines whose JSON
    has a `type` of `tool_use` / `tool_call`. Returns None (not an error) if
    neither surface is found — tokens/tool_calls are optional per RUBRIC.md.
    """
    import sqlite3

    db_path = hermes_home / "state.db"
    if db_path.exists():
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                cur = conn.cursor()
                cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE '%tool_call%'")
                tables = [r[0] for r in cur.fetchall()]
                total = 0
                for t in tables:
                    cur.execute(f"SELECT COUNT(*) FROM {t}")  # noqa: S608 (table name from sqlite_master, not user input)
                    total += cur.fetchone()[0]
                if tables:
                    return total
            finally:
                conn.close()
        except sqlite3.Error:
            # Rationale: state.db schema is a Hermes internal implementation
            # detail this benchmark does not control; a read failure here
            # must degrade to "unknown", not crash the run.
            pass

    sessions_dir = hermes_home / "sessions"
    if sessions_dir.is_dir():
        count = 0
        found_any = False
        for jf in sessions_dir.rglob("*.jsonl"):
            found_any = True
            for line in jf.read_text(errors="ignore").splitlines():
                if '"tool_use"' in line or '"tool_call"' in line or '"type": "tool"' in line:
                    count += 1
        if found_any:
            return count
    return None


# coldstart_1029 — hermes stillbirth signatures at provider pre-flight.
# The generic form is `No usable credentials found for provider 'zai'`
# (hermes_cli/runtime_provider.py:904); the per-provider form is
# `No Anthropic credentials found. Run 'hermes auth add anthropic' …`
# (hermes_cli/runtime_provider.py:346) — the message the current CLI emits
# for anthropic, which the old literal-only classifier missed, so a
# credentials-stillborn leg scored `fail` and charged a harness artifact to
# the product. Either signature means the agent never started: per RUBRIC.md
# that is outcome `error` (excluded), never `fail`.
#
# coldstart_1213 — a third signature, run 20261213-48824e5a: the locale-shaped
# boot banner `No API key found for provider '<name>'.` (printed from
# locales/en.yaml's cli.startup.no_api_key_for_provider by
# hermes_cli/cli_agent_setup_mixin.py when the resolution ladder exhausts all
# rungs). The ladder fell through to its OpenRouter rung because the parent's
# device-bound OAuth pool entry could not refresh inside the sandbox; the leg
# died at boot with zero tool calls and scored `fail`, charging two product
# attempts. Same rule: boot death => `error`, never `fail`.
_STILLBORN_CREDS_RE = re.compile(
    r"No usable credentials found for provider"
    r"|No \S+ credentials found\."
    r"|No API key found for provider"
)


def run_hermes_harness(prompt: str, home: Path, max_minutes: int, parent_hermes_home: Path) -> HarnessResult:
    # coldstart_1213 — never launch a leg the parent's credentials cannot
    # serve: an all-stale OAuth pool means a stillborn boot (see the gate's
    # header comment). Record the harness error instead — outcome `error`,
    # excluded per RUBRIC — with the provider and the re-auth command named,
    # instead of burning ~2.5 min of dependency install to die at auth and
    # (pre-fix) charge a `fail` to the product.
    live, dead_msg = parent_model_credential_live(parent_hermes_home)
    if not live:
        return HarnessResult(
            tool_calls=None,
            tokens_in=None,
            tokens_out=None,
            transcript_path="",
            timed_out=False,
            error=dead_msg,
        )
    hermes_home, model = write_isolated_hermes_home(home, parent_hermes_home)
    assert_no_secret_leak(home)  # config/env we just wrote must itself be clean

    transcript_path = home / "hermes_transcript.txt"
    env = build_cold_env()
    env["HOME"] = str(home)
    env["HERMES_HOME"] = str(hermes_home)
    # coldstart_0927 — hermes subprocesses inherit the cold env; keep their
    # temp resolution inside the sandbox too (parity with the other adapters).
    env["TMPDIR"] = str(home / "tmp")
    Path(env["TMPDIR"]).mkdir(parents=True, exist_ok=True)
    timed_out = False
    stdout = ""
    stderr = ""
    harness_error: str | None = None
    try:
        proc = subprocess.run(
            ["hermes", "chat", "-q", prompt],
            cwd=str(home),
            env=env,
            capture_output=True,
            text=True,
            timeout=max_minutes * 60,
        )
        stdout, stderr = proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        stdout = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout or b"").decode(errors="ignore")
        stderr = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr or b"").decode(errors="ignore")
    transcript_path.write_text(stdout + "\n---stderr---\n" + stderr)

    combined_out = f"{stdout}{stderr}"
    if not timed_out and _STILLBORN_CREDS_RE.search(combined_out):
        # Rationale: hermes exits before the agent takes a single action when
        # the isolated home lacks provider credentials (e.g. the parent moved
        # to a provider this runner's cred map doesn't know). That is a
        # harness artifact, not agent behavior — per RUBRIC it must score
        # `error` (excluded), never `fail`.
        banner = next(
            (ln for ln in combined_out.splitlines() if _STILLBORN_CREDS_RE.search(ln)),
            "",
        )[:200]
        harness_error = (
            f"hermes harness error: {banner or 'no usable credentials'} "
            f"(model={model}); the cold agent never started"
        )

    tool_calls = _count_hermes_tool_calls(hermes_home)
    return HarnessResult(
        tool_calls=tool_calls,
        tokens_in=None,
        tokens_out=None,
        transcript_path=str(transcript_path),
        timed_out=timed_out,
        error=harness_error,
    )


def run_claude_harness(prompt: str, home: Path, max_minutes: int) -> HarnessResult:
    cwd = home / "work"
    cwd.mkdir(parents=True, exist_ok=True)
    _copy_claude_oauth_credentials(home, "anthropic")
    transcript_path = home / "claude_transcript.json"
    env = build_cold_env()
    env["HOME"] = str(home)
    # coldstart_0927 — same walk-up isolation as the codex adapter: pin
    # Claude Code's config root and TMPDIR inside the sandbox so no ancestor
    # of the cold home (the real home, pre-fix) can inject host config.
    env["CLAUDE_CONFIG_DIR"] = str(home / ".claude")
    env["TMPDIR"] = str(home / "tmp")
    Path(env["TMPDIR"]).mkdir(parents=True, exist_ok=True)
    timed_out = False
    stdout = ""
    try:
        proc = subprocess.run(
            ["claude", "-p", prompt, "--output-format", "json", "--dangerously-skip-permissions"],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            timeout=max_minutes * 60,
        )
        stdout = proc.stdout or ""
        transcript_path.write_text(stdout + "\n---stderr---\n" + (proc.stderr or ""))
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        out = exc.stdout
        stdout = out if isinstance(out, str) else (out or b"").decode(errors="ignore")
        transcript_path.write_text(stdout)

    tool_calls: int | None = None
    tokens_in: int | None = None
    tokens_out: int | None = None
    harness_error: str | None = None
    if stdout.strip():
        try:
            payload = json.loads(stdout)
            tool_calls = payload.get("num_turns")
            usage = payload.get("usage") or {}
            tokens_in = usage.get("input_tokens")
            tokens_out = usage.get("output_tokens")
            if payload.get("is_error"):
                # Rationale: `claude -p` reports HARNESS failures (account
                # session limit, auth, quota) as `is_error: true` with the
                # message in `result`. That is not a product signal — per
                # RUBRIC it must be outcome `error` (excluded), never `fail`.
                harness_error = f"claude harness error: {str(payload.get('result') or '')[:200]}"
        except json.JSONDecodeError:
            # Rationale: --output-format json can still emit partial/non-JSON
            # output on a killed/crashed process; degrade to unknown metrics
            # rather than treating a parse failure as a benchmark crash.
            pass

    return HarnessResult(
        tool_calls=tool_calls,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        transcript_path=str(transcript_path),
        timed_out=timed_out,
        error=harness_error,
    )


def run_codex_harness(prompt: str, home: Path, max_minutes: int) -> HarnessResult:
    cwd = home / "work"
    cwd.mkdir(parents=True, exist_ok=True)
    _copy_codex_oauth_credentials(home)
    transcript_path = home / "codex_transcript.jsonl"
    env = build_cold_env()
    env["HOME"] = str(home)
    # coldstart_0927 — pin codex's OWN config root to the sandbox. Without
    # this, codex walks UP from cwd looking for .codex/config.toml in every
    # ancestor; with the cold home under the real home (pre-fix) it loaded the
    # HOST's config.toml as "project" config (run 20260927-df5287dd transcript,
    # first three items: 'Ignored unsupported project-local config keys in
    # /home/adam/.codex/config.toml'). CODEX_HOME is the documented override.
    env["CODEX_HOME"] = str(home / ".codex")
    # Same class of walk-up for TMPDIR: a harness subprocess resolving a temp
    # path must land INSIDE the sandbox, not in the host's scratch dir.
    env["TMPDIR"] = str(home / "tmp")
    Path(env["TMPDIR"]).mkdir(parents=True, exist_ok=True)
    timed_out = False
    stdout = ""
    try:
        proc = subprocess.run(
            [
                "codex",
                "exec",
                "--json",
                "--skip-git-repo-check",
                "--dangerously-bypass-approvals-and-sandbox",
                "-C",
                str(cwd),
                prompt,
            ],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            timeout=max_minutes * 60,
        )
        stdout = proc.stdout or ""
        transcript_path.write_text(stdout + "\n---stderr---\n" + (proc.stderr or ""))
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        out = exc.stdout
        stdout = out if isinstance(out, str) else (out or b"").decode(errors="ignore")
        transcript_path.write_text(stdout)

    tool_calls = 0
    tokens_in: int | None = None
    tokens_out: int | None = None
    saw_event = False
    # Discrete tool-call unit for this harness: each completed
    # command_execution, file_change, web_search, or search item is one
    # tool invocation (mirrors what the transcript actually records as
    # distinct agent actions). Nested under `item.type` for
    # `item.completed`/`item.started` events; top-level `type` is only
    # the envelope kind (thread.started, turn.completed, etc.).
    TOOL_ITEM_TYPES = {"command_execution", "file_change", "web_search", "search"}
    # coldstart_1010 — codex stillborn-leg detection (run 20261009-77b2aec1):
    # `codex exec --json` reports HARNESS failures (account usage limit, auth,
    # quota) as a top-level {"type": "error"} envelope followed by
    # {"type": "turn.failed"} with ZERO tool items — the agent never started.
    # Scored `fail` that charged an account artifact against the product.
    harness_error_msgs: list[str] = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        saw_event = True
        envelope_type = str(event.get("type") or "")
        item = event.get("item") or {}
        item_type = str(item.get("type") or "")
        if envelope_type == "item.completed" and item_type in TOOL_ITEM_TYPES:
            tool_calls += 1
        if envelope_type == "error":
            harness_error_msgs.append(str(event.get("message") or ""))
        elif envelope_type == "turn.failed":
            turn_err = event.get("error") or {}
            if isinstance(turn_err, dict):
                harness_error_msgs.append(str(turn_err.get("message") or ""))
            else:
                harness_error_msgs.append(str(turn_err))
        usage = event.get("usage") or (event.get("msg") or {}).get("usage")
        if usage:
            tokens_in = usage.get("input_tokens", tokens_in)
            tokens_out = usage.get("output_tokens", tokens_out)

    harness_error: str | None = None
    if not timed_out and harness_error_msgs and tool_calls == 0:
        # Rationale: error/turn.failed envelopes with no completed tool items
        # mean the harness died before the agent took a single action (usage
        # limit, auth, quota). That is a harness artifact, not agent behavior
        # — per RUBRIC.md it must score `error` (excluded), never `fail`.
        # Mirror of the claude `is_error` precedent (#321) and the hermes
        # stillbirth banner (d46b67c). A turn.failed AFTER real tool work is
        # NOT stillbirth and stays scored as agent behavior.
        first_msg = next((m for m in harness_error_msgs if m), "")
        harness_error = (
            f"codex harness error: {first_msg[:200] or 'turn failed before any tool use'} "
            f"(tool_calls=0); the cold agent never started"
        )

    return HarnessResult(
        tool_calls=tool_calls if saw_event else None,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        transcript_path=str(transcript_path),
        timed_out=timed_out,
        error=harness_error,
    )


HARNESS_BINARY = {"hermes": "hermes", "claude": "claude", "codex": "codex"}


def invoke_harness(
    harness: str, prompt: str, home: Path, max_minutes: int, parent_hermes_home: Path
) -> HarnessResult:
    if harness == "fake":
        cwd = home / "work"
        cwd.mkdir(parents=True, exist_ok=True)
        return run_fake_harness(prompt, home, max_minutes, cwd)
    if harness in HARNESS_BINARY and shutil.which(HARNESS_BINARY[harness]) is None:
        return HarnessResult(
            tool_calls=None,
            tokens_in=None,
            tokens_out=None,
            transcript_path="",
            timed_out=False,
            error=f"harness binary not found on PATH: {HARNESS_BINARY[harness]}",
        )
    if harness == "hermes":
        return run_hermes_harness(prompt, home, max_minutes, parent_hermes_home)
    if harness == "claude":
        return run_claude_harness(prompt, home, max_minutes)
    if harness == "codex":
        return run_codex_harness(prompt, home, max_minutes)
    raise ColdstartError(f"unknown harness: {harness!r}")


# --------------------------------------------------------------------------
# success_check execution
# --------------------------------------------------------------------------


def run_success_check(
    check_script: str,
    home: Path,
    run_id: str,
    task_id: str,
    loopskill_base: str,
    max_minutes: int,
) -> tuple[int, str]:
    """Run success_check as `bash -c`. Returns (exit_code, combined_tail)."""
    # coldstart_0928: refuse to execute a check that still carries an
    # unsubstituted {{var}} — bash/curl die on the literal braces (curl exit
    # 3 "nested brace in URL") and the garbage verdict looks like a product
    # fail. Authoring defect -> ERROR, never FAIL.
    stale = UNRENDERED_TEMPLATE_RE.search(check_script)
    if stale:
        raise UnrenderedTemplateError(
            f"success_check contains unrendered template marker {stale.group(0)!r}; "
            "known vars: {{run_id}}"
        )
    env = build_cold_env()
    env["HOME"] = str(home)
    env["LOOPSKILL_BASE"] = loopskill_base
    env["RUN_ID"] = run_id
    env["TASK_ID"] = task_id
    proc = subprocess.run(
        ["bash", "-c", check_script],
        cwd=str(home),
        env=env,
        capture_output=True,
        text=True,
        timeout=max(60, max_minutes * 60),
    )
    combined = (proc.stdout or "") + (proc.stderr or "")
    return proc.returncode, _clip_tail(combined)


def readback_skill_error_report(run_id: str, wall_seconds: float) -> str:
    """Optional server-side read-back for `report-skill-error`.

    Per GAMEABILITY.md #1 this check is otherwise self-attested. If
    LOOPSKILL_MASTER_KEY is set, attempt an authenticated read-back of
    recently created skill-error rows; if no such public/admin GET route
    exists (verified: it does not, as of this runner's authoring — see
    app/skill_error_routes.py and app/admin_routes.py), record
    'unavailable' rather than inventing an endpoint.

    t_a7ebcc96 (2026-11-16): the rows a report creates are **IncidentReport**
    (incident_reports), written by app/mcp/tools/skill_error.py. The separate
    skill_error_reports table named here at authoring time never received a row
    and has been dropped; there is still no admin GET read-back for either, so
    the honest answer is unchanged.
    """
    if not os.environ.get("LOOPSKILL_MASTER_KEY"):
        return "not_attempted"
    # No admin/public GET route for incident_reports (the real skill-error rail)
    # exists in this codebase (confirmed by inspection of app/skill_error_routes.py
    # and app/admin_routes.py at authoring time). Recording explicitly rather
    # than fabricating a call to a nonexistent endpoint.
    return "unavailable"


# --------------------------------------------------------------------------
# Orchestration
# --------------------------------------------------------------------------


def default_parent_hermes_home() -> Path:
    return Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))


def run_task(
    harness: str,
    task_id: str,
    results_dir: Path,
    loopskill_base: str = LOOPSKILL_BASE_DEFAULT,
    parent_hermes_home: Path | None = None,
    run_id: str | None = None,
) -> RunResult:
    task = get_task(task_id)
    run_id = run_id or uuid.uuid4().hex[:8]
    started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    max_minutes = int(task["max_minutes"])
    prompt = render(task["prompt"], run_id)
    parent_hermes_home = parent_hermes_home or default_parent_hermes_home()

    tmp_home = make_cold_home()
    start = time.monotonic()
    outcome = "error"
    tool_calls: int | None = None
    tokens_in: int | None = None
    tokens_out: int | None = None
    check_exit: int | None = None
    check_tail = ""
    transcript_path = ""
    readback: str | None = None

    try:
        assert_no_secret_leak(tmp_home)  # trivially true on a brand-new tempdir
        seed_preconditions(task, tmp_home, run_id)
        assert_no_secret_leak(tmp_home)  # seed files must not themselves leak secrets

        harness_result = invoke_harness(harness, prompt, tmp_home, max_minutes, parent_hermes_home)
        transcript_path = harness_result.transcript_path
        tool_calls = harness_result.tool_calls
        tokens_in = harness_result.tokens_in
        tokens_out = harness_result.tokens_out

        if harness_result.error:
            outcome = "error"
            check_tail = harness_result.error
        elif harness_result.timed_out:
            outcome = "timeout"
            check_tail = "harness exceeded max_minutes"
        else:
            try:
                check_exit, check_tail = run_success_check(
                    render(task["success_check"], run_id),
                    tmp_home,
                    run_id,
                    task_id,
                    loopskill_base,
                    max_minutes,
                )
                outcome = "pass" if check_exit == 0 else "fail"
            except subprocess.TimeoutExpired:
                outcome = "error"
                check_tail = "success_check itself timed out"
            except UnrenderedTemplateError as exc:
                # Rationale: a check that still contains a {{var}} marker the
                # runner never substituted is an authoring/instrument defect —
                # per RUBRIC.md it must score as error, never a product fail.
                outcome = "error"
                check_tail = str(exc)
            except OSError as exc:
                # Rationale: success_check failing to even execute (missing
                # bash, permissions, etc.) is a harness/runner problem, not
                # an agent failure — must score as error per RUBRIC.md.
                outcome = "error"
                check_tail = f"success_check could not execute: {exc}"

            if task_id == "report-skill-error" and outcome == "pass":
                readback = readback_skill_error_report(run_id, time.monotonic() - start)
    except ColdstartError as exc:
        outcome = "error"
        check_tail = str(exc)
    finally:
        wall_seconds = time.monotonic() - start

    result = RunResult(
        run_id=run_id,
        started_at=started_at,
        host=os.uname().nodename,
        harness=harness,
        model=None,
        task_id=task_id,
        outcome=outcome,
        tool_calls=tool_calls,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        wall_seconds=round(wall_seconds, 2),
        check_exit=check_exit,
        check_tail=check_tail,
        transcript_path=transcript_path,
        readback=readback,
    )

    results_dir.mkdir(parents=True, exist_ok=True)
    out_path = results_dir / f"{harness}_{task_id}_{run_id}.json"
    out_path.write_text(json.dumps(result.to_dict(), indent=2))
    return result


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--harness", required=True, choices=["hermes", "claude", "codex", "fake"])
    parser.add_argument("--task", required=True, help="task id from tasks.yaml")
    parser.add_argument(
        "--results-dir",
        default=str(Path(__file__).parent / "results"),
        help="directory to write the per-run result JSON into",
    )
    parser.add_argument("--loopskill-base", default=LOOPSKILL_BASE_DEFAULT)
    parser.add_argument("--run-id", default=None, help="override the auto-generated 8-hex run id")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    result = run_task(
        harness=args.harness,
        task_id=args.task,
        results_dir=Path(args.results_dir),
        loopskill_base=args.loopskill_base,
        run_id=args.run_id,
    )
    print(json.dumps(result.to_dict(), indent=2))
    return 0 if result.outcome in ("pass", "error") else 1


if __name__ == "__main__":
    sys.exit(main())
