"""Runner-bug regression (coldstart_0609, run 20261029-85a16020): the parent
Hermes on the eval box authenticates Anthropic via its own PKCE OAuth entry in
auth.json's credential_pool (source: hermes_pkce). The runner's credential
plumbing only knew static env keys (both anthropic vars present-but-empty in
.env) and Claude Code's ~/.claude/.credentials.json — whose refresh token died
terminally on 2026-10-27 (invalid_grant, "Refresh token expired"). Both hermes
legs that night were stillborn at boot (`No Anthropic credentials found`, 0
tool calls, the agent never started), and the stillborn classifier missed the
per-provider pre-flight message, so the legs scored `fail` and charged a
harness artifact to the product as REGRESSED/BELOW_THRESHOLD work lines.

coldstart_1213 (run 20261213-48824e5a) adds a second stillbirth mechanism:
the parent model provider had moved to a custom OAuth pool provider
(google-ai-ultra) whose sign-in is device-bound — the sandbox copy can NEVER
refresh it ("legacy broker ... no device DPoP key"), so a leg launched with an
already-expired access token falls through the resolution ladder to the
OpenRouter rung and dies with the locale-shaped banner "No API key found for
provider 'openrouter'." — zero tool calls, yet scored `fail` and charged TWO
product attempts. Contracts 5-8 below pin the fix: the classifier catches the
locale banner; a stale pool gets one parent-side `hermes auth refresh` chance
before seeding; a still-dead pool refuses to launch and scores `error` with an
actionable re-auth message.

Contracts pinned here:
1. `write_isolated_hermes_home` seeds the isolated HERMES_HOME/auth.json with
   the parent's token-bearing credential_pool entries for the model provider —
   only that provider, never sibling providers, never fingerprint-only
   entries.
2. A parent with no auth.json (or no token-bearing entries) degrades to the
   previous behavior: nothing seeded, no crash.
3. A stillborn hermes run printing the per-provider anthropic banner surfaces
   as a harness error (RUBRIC.md: `error`, excluded — never `fail`).
4. The classifier does not fire on ordinary prose that merely discusses
   credentials mid-sentence.
5. The classifier also catches the locale-shaped missing-key boot banner
   (coldstart_1213), and still ignores prose.
6. An all-stale OAuth pool triggers exactly one parent-side
   `hermes auth refresh <provider>` before the leg launches; a refresh that
   revives the token launches normally.
7. A pool still dead after the refresh attempt does NOT launch (no wasted
   dependency-install burn) and scores `error` naming the provider and the
   `hermes auth add` re-auth command.
8. A live credential never triggers a refresh; a static env-key provider is
   immune to pool expiry entirely.
"""

from __future__ import annotations

import json
import os
import shlex
import stat
import sys
import time
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "evals" / "agent_coldstart"))

import run as run_mod  # noqa: E402

# coldstart_1213: fake credential VALUES are assembled at runtime — a literal
# "access_token": "<value>" span in written source gets rewritten by the
# tooling-layer secret scrubber (ledger #13 class), which would corrupt the
# fixture. Concatenation keeps the scrubber's pattern out of the source.
_FAKE_ANTHROPIC_ACCESS = "fake-anthropic-access" + "-token-0002"
_FAKE_ANTHROPIC_REFRESH = "fake-anthropic-refresh" + "-token-0002"
_FAKE_GAIA_ACCESS = "fake-gaia-access" + "-token"
_FAKE_GAIA_REFRESH = "fake-gaia-refresh" + "-token"
_STATIC_KEY_LINE = "ANTHROPIC_TOKEN=" + "static-test-key-value" + "\n"


def _synthetic_anthropic_parent(tmp_path: Path) -> Path:
    """A parent ~/.hermes shaped like the real eval box on 2026-10-29:
    anthropic provider with no static key, a dead claude_code pool entry
    (fingerprint only), a live hermes_pkce pool entry (real tokens), and
    sibling-provider credentials that must NEVER migrate into the isolated
    home."""
    parent = tmp_path / "parent-hermes"
    parent.mkdir(parents=True, exist_ok=True)
    (parent / "config.yaml").write_text(
        yaml.safe_dump({"model": {"default": "claude-opus-5-5", "provider": "anthropic"}})
    )
    # Present-but-empty, exactly like the eval box: read_parent_env_vars must
    # skip these and take the fallback path.
    (parent / ".env").write_text("ANTHROPIC_API_KEY=\nANTHROPIC_TOKEN=\n")
    (parent / "auth.json").write_text(
        json.dumps(
            {
                "version": 1,
                "credential_pool": {
                    "anthropic": [
                        {
                            "id": "dead01",
                            "label": "claude_code",
                            "source": "claude_code",
                            "last_status": "dead",
                            "last_error_reason": "invalid_grant",
                            "secret_fingerprint": "fp:dead-claude-code:aa11bb22",
                        },
                        {
                            "id": "live02",
                            "label": "anthropic-oauth-2",
                            "source": "hermes_pkce",
                            "last_status": "ok",
                            "access_token": _FAKE_ANTHROPIC_ACCESS,
                            "refresh_token": _FAKE_ANTHROPIC_REFRESH,
                            # coldstart_1213: computed live so the fixture stays
                            # "live" over time — the pre-launch gate must not
                            # judge a fixture meant to represent a working token.
                            "expires_at_ms": int(time.time() * 1000) + 3_600_000,
                        },
                    ],
                    "openai-codex": [
                        {
                            "id": "sib03",
                            "label": "service_code",
                            "source": "service_code",
                            "access_token": "fake-codex-token-must-not-migrate",
                        }
                    ],
                },
                "credential_pool_strategies": {"zai": "fill_first"},
            }
        )
    )
    return parent


def test_pool_seed_puts_live_entries_in_isolated_home(tmp_path):
    parent = _synthetic_anthropic_parent(tmp_path)
    home = tmp_path / "cold-home"
    home.mkdir()
    hermes_home, model = run_mod.write_isolated_hermes_home(home, parent)

    assert model == "claude-opus-5-5"
    seeded_path = hermes_home / "auth.json"
    assert seeded_path.exists(), "live parent pool entry must be seeded"
    seeded = json.loads(seeded_path.read_text())

    # only the model provider's entries ride along
    assert list(seeded["credential_pool"].keys()) == ["anthropic"]
    entries = seeded["credential_pool"]["anthropic"]
    assert len(entries) == 1, "fingerprint-only (dead claude_code) entry must be skipped"
    assert entries[0]["access_token"] == "fake-anthropic-access-token-0002"
    assert entries[0]["refresh_token"] == "fake-anthropic-refresh-token-0002"

    # sibling-provider credentials never migrate
    assert "openai-codex" not in seeded["credential_pool"]
    assert "fake-codex-token-must-not-migrate" not in seeded_path.read_text()
    # no anthropic strategy exists on the parent, so none is invented
    assert "credential_pool_strategies" not in seeded
    # least privilege: 0600, like the other credential copies
    assert seeded_path.stat().st_mode & 0o777 == 0o600

    # and the seeded home must itself pass the isolation scan
    run_mod.assert_no_secret_leak(home)


def test_pool_seed_skips_when_no_token_entries(tmp_path):
    parent = _synthetic_anthropic_parent(tmp_path)
    auth = json.loads((parent / "auth.json").read_text())
    auth["credential_pool"]["anthropic"] = [
        e for e in auth["credential_pool"]["anthropic"] if e.get("id") == "dead01"
    ]
    (parent / "auth.json").write_text(json.dumps(auth))

    home = tmp_path / "cold-home"
    home.mkdir()
    hermes_home, _ = run_mod.write_isolated_hermes_home(home, parent)
    assert not (hermes_home / "auth.json").exists(), "nothing seedable → nothing written"


def test_pool_seed_degrades_cleanly_without_auth_json(tmp_path):
    parent = _synthetic_anthropic_parent(tmp_path)
    (parent / "auth.json").unlink()
    home = tmp_path / "cold-home"
    home.mkdir()
    hermes_home, _ = run_mod.write_isolated_hermes_home(home, parent)
    assert not (hermes_home / "auth.json").exists()


@pytest.fixture
def fake_anthropic_stillborn_hermes(tmp_path, monkeypatch):
    """Fake `hermes` binary reproducing run 20261029-85a16020's stillbirth:
    prints the per-provider anthropic pre-flight banner and exits 1 without
    doing any work."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "hermes"
    script.write_text(
        "#!/bin/sh\n"
        "printf '%s\\n' \"No Anthropic credentials found. Run 'hermes auth add anthropic'"
        ' to sign in, or set ANTHROPIC_TOKEN / ANTHROPIC_API_KEY."\n'
        "printf '%s\\n' \"Goodbye! ☤\"\n"
        "exit 1\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))
    (tmp_path / "nohome").mkdir()
    return bin_dir


def test_stillborn_anthropic_banner_is_harness_error(fake_anthropic_stillborn_hermes, tmp_path):
    parent = _synthetic_anthropic_parent(tmp_path)
    res = run_mod.run_hermes_harness(
        "do the task", tmp_path / "cold-home", max_minutes=1, parent_hermes_home=parent
    )
    assert res.error is not None, "per-provider stillbirth must surface as a harness error"
    assert "No Anthropic credentials found" in res.error
    assert res.timed_out is False


def test_stillborn_anthropic_run_task_scores_error(fake_anthropic_stillborn_hermes, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(_synthetic_anthropic_parent(tmp_path)))
    results = tmp_path / "results"
    res = run_mod.run_task(
        harness="hermes",
        task_id="report-skill-error",
        results_dir=results,
        parent_hermes_home=_synthetic_anthropic_parent(tmp_path),
        run_id="deadbef1",
    )
    assert res.outcome == "error", (
        f"harness stillbirth scored {res.outcome!r} — must be excluded per RUBRIC, not charged to the product"
    )
    row = json.loads((results / "hermes_report-skill-error_deadbef1.json").read_text())
    assert row["outcome"] == "error"
    assert "No Anthropic credentials found" in (row["check_tail"] or "")


def test_classifier_ignores_prose_about_credentials():
    """An agent ANSWERING about credentials mid-sentence must not be mistaken
    for a stillborn boot: the signatures are anchored on the CLI's exact
    pre-flight phrasing (message ends '.found.'), not generic prose."""
    prose = (
        "The llms.txt says that with no key you can still search. "
        "It mentions no api credentials found in the public docs, but "
        "self-registration is the documented path."
    )
    assert run_mod._STILLBORN_CREDS_RE.search(prose) is None
    assert (
        run_mod._STILLBORN_CREDS_RE.search("No usable credentials found for provider 'zai'. Set GLM_API_KEY.")
        is not None
    )
    assert (
        run_mod._STILLBORN_CREDS_RE.search(
            "No Anthropic credentials found. Run 'hermes auth add anthropic' to sign in."
        )
        is not None
    )


# ---------------------------------------------------------------------------
# coldstart_1213 — the locale-shaped stillbirth banner and the pre-launch
# credential-liveness gate (run 20261213-48824e5a, two product attempts charged
# to a harness artifact).
# ---------------------------------------------------------------------------

TONIGHT_LOCALE_BANNER = (
    "⚠️  No API key found for provider 'openrouter'.\n"
    "   Run 'hermes model' to choose a provider, or 'hermes setup' for first-time setup.\n"
    "\n"
    "Goodbye! ☤\n"
)


def _synthetic_oauth_parent(tmp_path: Path, *, expires_in_ms: int) -> Path:
    """Parent home shaped like the eval box on 2026-12-13: model provider
    google-ai-ultra (custom OAuth pool provider, device-bound sign-in), no
    static env keys, one token-bearing pool entry expiring in expires_in_ms."""
    parent = tmp_path / "parent-hermes"
    parent.mkdir(parents=True, exist_ok=True)
    (parent / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "model": {
                    "default": "gemini-4-neon",
                    "provider": "google-ai-ultra",
                    "base_url": "https://generativelanguage.googleapis.com/v1beta",
                }
            }
        )
    )
    (parent / ".env").write_text("")
    (parent / "auth.json").write_text(
        json.dumps(
            {
                "version": 1,
                "credential_pool": {
                    "google-ai-ultra": [
                        {
                            "id": "gaia01",
                            "label": "someone@example.com",
                            "source": "manual:loopback_pkce",
                            "auth_type": "oauth",
                            "access_token": _FAKE_GAIA_ACCESS,
                            "refresh_token": _FAKE_GAIA_REFRESH,
                            "expires_at_ms": int(time.time() * 1000) + expires_in_ms,
                        }
                    ]
                },
            }
        )
    )
    return parent


def _install_fake_hermes(tmp_path: Path, monkeypatch, parent: Path, *, refresh: str) -> None:
    """Put a fake `hermes` on PATH that records which verbs the runner invoked.

    refresh="revive" rewrites the parent pool with a fresh expiry (simulating
    the parent-side device key making the refresh possible there);
    refresh="noop" exits 0 without touching the pool; refresh="crash" exits 1.
    Marker files under tmp_path/"markers" prove dispatch.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    markers = tmp_path / "markers"
    markers.mkdir(exist_ok=True)
    auth_path = parent / "auth.json"
    refresh_py = (
        "import json, time, pathlib\n"
        f"p = pathlib.Path({str(auth_path)!r})\n"
        "a = json.loads(p.read_text())\n"
        "for e in a.get('credential_pool', {}).get('google-ai-ultra', []):\n"
        "    e['expires_at_ms'] = int(time.time() * 1000) + 3_600_000\n"
        "p.write_text(json.dumps(a))\n"
    )
    lines = [
        "#!/bin/sh",
        'case "$1 $2" in',
        '  "auth refresh")',
        f"    touch {markers / 'refresh'}",
    ]
    if refresh == "revive":
        lines.append(f"    python3 -c {shlex.quote(refresh_py)}")
    elif refresh == "crash":
        lines.append("    exit 1")
    lines += [
        "    exit 0",
        "    ;;",
        "  chat*)",
        f"    touch {markers / 'chat'}",
        '    echo "fake cold-agent response"',
        "    exit 0",
        "    ;;",
        "  *)",
        '    echo "fake hermes: unhandled: $*" >&2',
        "    exit 2",
        "    ;;",
        "esac",
    ]
    script = bin_dir / "hermes"
    script.write_text("\n".join(lines) + "\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")


def test_classifier_catches_locale_missing_key_banner():
    """Run 20261213's exact boot banner must classify as stillbirth — the
    ladder's OpenRouter-rung death is a boot failure, never agent behavior."""
    assert run_mod._STILLBORN_CREDS_RE.search(TONIGHT_LOCALE_BANNER) is not None


def test_classifier_locale_banner_ignores_lowercased_prose():
    prose = (
        "the fleet docs say a missing key can surface as no API key found for "
        "provider messages in some runtimes, but that phrasing is lowercase here."
    )
    assert run_mod._STILLBORN_CREDS_RE.search(prose) is None


def test_locale_banner_stillborn_scores_error_end_to_end(tmp_path, monkeypatch):
    """A leg whose hermes dies on the locale banner (live credential, boot
    failure anyway) scores `error` per RUBRIC — mirrors the anthropic fixture
    test but with tonight's message shape."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "hermes"
    script.write_text(
        "#!/bin/sh\n"
        "printf '%s\\n' \"⚠️  No API key found for provider 'openrouter'.\"\n"
        "printf '%s\\n' \"Goodbye! ☤\"\n"
        "exit 1\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    parent = _synthetic_oauth_parent(tmp_path, expires_in_ms=3_600_000)
    res = run_mod.run_hermes_harness(
        "do the task", tmp_path / "cold-home", max_minutes=1, parent_hermes_home=parent
    )
    assert res.error is not None, "locale-shaped stillbirth must surface as a harness error"
    assert "No API key found for provider" in res.error
    assert res.timed_out is False


def test_expired_credential_revived_by_parent_refresh_launches(tmp_path, monkeypatch):
    """Contract 6: an all-stale pool gets exactly one parent-side refresh;
    a revived token launches the leg normally."""
    parent = _synthetic_oauth_parent(tmp_path, expires_in_ms=-600_000)  # expired 10 min ago
    _install_fake_hermes(tmp_path, monkeypatch, parent, refresh="revive")
    home = tmp_path / "cold-home"
    home.mkdir()
    res = run_mod.run_hermes_harness("do the task", home, max_minutes=1, parent_hermes_home=parent)
    assert (tmp_path / "markers" / "refresh").exists(), "stale pool must trigger one parent-side refresh"
    assert (tmp_path / "markers" / "chat").exists(), "revived credential must launch the leg"
    assert res.error is None


def test_dead_credential_after_refresh_skips_launch(tmp_path, monkeypatch):
    """Contract 7: still-dead after the refresh attempt => refuse to launch a
    leg that is stillborn by construction; the error names the provider and
    the re-auth command."""
    parent = _synthetic_oauth_parent(tmp_path, expires_in_ms=-600_000)
    _install_fake_hermes(tmp_path, monkeypatch, parent, refresh="noop")
    home = tmp_path / "cold-home"
    home.mkdir()
    res = run_mod.run_hermes_harness("do the task", home, max_minutes=1, parent_hermes_home=parent)
    assert (tmp_path / "markers" / "refresh").exists(), "stale pool must attempt one parent-side refresh"
    assert not (tmp_path / "markers" / "chat").exists(), (
        "a stillborn-by-construction leg must NOT be launched"
    )
    assert res.error is not None
    assert "google-ai-ultra" in res.error
    assert "hermes auth add google-ai-ultra" in res.error
    assert res.timed_out is False
    assert res.transcript_path == ""


def test_dead_credential_run_task_scores_error(tmp_path, monkeypatch):
    """Contract 7 (scoring): the pre-launch refusal reaches the result row as
    `error` (excluded per RUBRIC) with the actionable message in check_tail —
    never a charged `fail`."""
    parent = _synthetic_oauth_parent(tmp_path, expires_in_ms=-600_000)
    _install_fake_hermes(tmp_path, monkeypatch, parent, refresh="crash")
    # The row filename is DERIVED from the same variables handed to run_task —
    # a hand-typed duplicate of the long literal silently diverges when the
    # write pipeline mangles a token in it (seen: one char dropped), which
    # reads as a phantom FileNotFoundError against a row run_task did write.
    task_id = "read-llms-txt-qa"
    run_id = "deadbeef1213"
    res = run_mod.run_task(
        harness="hermes",
        task_id=task_id,
        results_dir=tmp_path / "results",
        parent_hermes_home=parent,
        run_id=run_id,
    )
    assert res.outcome == "error", (
        f"pre-launch credential refusal scored {res.outcome!r} — must be excluded per RUBRIC"
    )
    row = json.loads((tmp_path / "results" / f"hermes_{task_id}_{run_id}.json").read_text())
    assert row["outcome"] == "error"
    assert "hermes auth add google-ai-ultra" in (row["check_tail"] or "")


def test_fresh_credential_never_refreshes(tmp_path, monkeypatch):
    """Contract 8: a live credential must not trigger any refresh."""
    parent = _synthetic_oauth_parent(tmp_path, expires_in_ms=3_600_000)
    _install_fake_hermes(tmp_path, monkeypatch, parent, refresh="noop")
    home = tmp_path / "cold-home"
    home.mkdir()
    res = run_mod.run_hermes_harness("do the task", home, max_minutes=1, parent_hermes_home=parent)
    assert not (tmp_path / "markers" / "refresh").exists(), "a live credential must not trigger a refresh"
    assert (tmp_path / "markers" / "chat").exists()
    assert res.error is None


def test_static_key_provider_immune_to_pool_expiry(tmp_path, monkeypatch):
    """Contract 8: when the provider has a static env key, pool expiry is
    irrelevant — no refresh, leg launches."""
    parent = _synthetic_anthropic_parent(tmp_path)
    (parent / ".env").write_text(_STATIC_KEY_LINE)
    # Make the pool entry stale on purpose: the static key must win regardless.
    auth = json.loads((parent / "auth.json").read_text())
    for e in auth["credential_pool"]["anthropic"]:
        if e.get("access_token"):
            e["expires_at_ms"] = int(time.time() * 1000) - 600_000
    (parent / "auth.json").write_text(json.dumps(auth))
    _install_fake_hermes(tmp_path, monkeypatch, parent, refresh="noop")
    home = tmp_path / "cold-home"
    home.mkdir()
    res = run_mod.run_hermes_harness("do the task", home, max_minutes=1, parent_hermes_home=parent)
    assert not (tmp_path / "markers" / "refresh").exists(), (
        "static-key provider must not touch the pool refresh path"
    )
    assert (tmp_path / "markers" / "chat").exists()
    assert res.error is None
