"""Offline tests for persistent token storage, primary stored-session auth, and CLI commands."""

import io
import json
import os
import stat
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from fit_courses import auth as auth_module
from fit_courses import cli
from fit_courses.auth import IDP, ORIGIN, Authentication, CoursesError
from fit_courses.http import Portal
from fit_courses.server import create_server, main
from fit_courses.token_store import (
    ACCOUNT_NAME,
    SERVICE_NAME,
    TokenStore,
    TokenStoreError,
)

ROOT = ORIGIN + "/BI-DEMO/@B232/"


class FakeBackend:
    priority = 5.0


class FailBackend:
    priority = 0.0


class FakeKeyring:
    def __init__(self, *, backend=None, fail_on_set=False):
        self.backend = backend if backend is not None else FakeBackend()
        self.fail_on_set = fail_on_set
        self.items: dict[tuple[str, str], str] = {}

    def get_keyring(self):
        return self.backend

    def get_password(self, service, account):
        return self.items.get((service, account))

    def set_password(self, service, account, password):
        if self.fail_on_set:
            raise RuntimeError("keyring locked")
        self.items[(service, account)] = password

    def delete_password(self, service, account):
        self.items.pop((service, account), None)


def elicit_context(action="accept"):
    capability = SimpleNamespace(form={}, url=None)
    ctx = SimpleNamespace(
        session=SimpleNamespace(
            client_params=SimpleNamespace(
                capabilities=SimpleNamespace(elicitation=capability)
            )
        )
    )
    ctx.elicit = AsyncMock(
        return_value=SimpleNamespace(action=action, data=SimpleNamespace(approve=True))
    )
    return ctx


def test_token_store_keyring_primary_and_cleans_fallback(tmp_path):
    kr = FakeKeyring()
    token_file = tmp_path / "cfg" / "tokens.json"
    store = TokenStore(path=token_file, keyring_module=kr)

    # Save with force_file first to create fallback file with private permissions.
    assert store.save("acc-file", "ref-file", force_file=True) == "token_file"
    assert token_file.is_file()
    assert token_file.stat().st_mode & 0o077 == 0
    assert token_file.parent.stat().st_mode & 0o077 == 0
    loaded = store.load()
    assert loaded.access_token == "acc-file"
    assert loaded.refresh_token == "ref-file"
    assert loaded.backend == "token_file"

    # Saving to keyring removes stale fallback file.
    assert store.save("acc-kr", "ref-kr") == "keyring"
    assert not token_file.exists()
    loaded = store.load()
    assert loaded.access_token == "acc-kr"
    assert loaded.refresh_token == "ref-kr"
    assert loaded.backend == "keyring"

    # Saving again with force_file clears stale keyring entry.
    assert store.save("acc-file2", "ref-file2", force_file=True) == "token_file"
    assert (SERVICE_NAME, ACCOUNT_NAME) not in kr.items
    assert store.load().access_token == "acc-file2"

    # Clear removes everything.
    assert store.clear() == ["token_file"]
    assert store.load() is None
    assert store.clear() == []


def test_token_store_falls_back_when_keyring_unavailable_or_locked(tmp_path):
    token_file = tmp_path / "tokens.json"

    # Priority-0 backend falls back to file.
    fail_store = TokenStore(
        path=token_file, keyring_module=FakeKeyring(backend=FailBackend())
    )
    assert fail_store.save("acc1", "ref1") == "token_file"
    assert fail_store.load().backend == "token_file"

    # Keyring error during set_password falls back to file.
    locked_kr = FakeKeyring(fail_on_set=True)
    locked_store = TokenStore(path=token_file, keyring_module=locked_kr)
    assert locked_store.save("acc2", "ref2") == "token_file"
    assert locked_store.load().access_token == "acc2"


def test_token_store_rejects_symlinks_and_invalid_tokens(tmp_path):
    target = tmp_path / "elsewhere.json"
    target.write_text('{"oauth_access_token":"stolen"}', encoding="utf-8")
    link = tmp_path / "tokens.json"
    link.symlink_to(target)

    store = TokenStore(path=link, use_keyring=False)
    assert store.load() is None
    with pytest.raises(TokenStoreError):
        store.save("acc1", "ref1")
    assert target.read_text(encoding="utf-8") == '{"oauth_access_token":"stolen"}'

    # Symlinked parent directory is also rejected.
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    link_dir = tmp_path / "link_dir"
    link_dir.symlink_to(real_dir, target_is_directory=True)
    dir_store = TokenStore(path=link_dir / "tokens.json", use_keyring=False)
    with pytest.raises(TokenStoreError):
        dir_store.save("acc1", "ref1")

    # Invalid cookie-header characters are rejected.
    clean_store = TokenStore(path=tmp_path / "clean" / "tokens.json", use_keyring=False)
    with pytest.raises(TokenStoreError):
        clean_store.save("bad;token")
    with pytest.raises(TokenStoreError):
        clean_store.save("good", "bad token")


@pytest.mark.asyncio
async def test_stored_session_auto_refreshes_and_rotates_in_store(
    tmp_path, monkeypatch
):
    kr = FakeKeyring()
    store = TokenStore(path=tmp_path / "tokens.json", keyring_module=kr)
    store.save("acc-expired", "ref-1")

    refresh = AsyncMock(return_value=("acc-fresh", "ref-2"))
    monkeypatch.setattr(auth_module, "http_refresh", refresh)

    auth = Authentication({}, token_store=store)
    assert auth.source == "keyring"
    assert auth.token == "acc-expired"
    assert auth.refresh_token == "ref-1"

    portal = Portal(auth)
    await portal.client.aclose()

    def respond(request):
        cookie = request.headers.get("cookie", "")
        if cookie == "oauth_access_token=acc-fresh":
            return httpx.Response(200, text="protected-body")
        return httpx.Response(303, headers={"location": IDP + "/login.html"})

    # Even with a client that lacks elicitation (headless/Codex/OpenCode/agy),
    # stored refresh tokens renew silently over pure HTTP.
    no_elicit_ctx = SimpleNamespace(
        session=SimpleNamespace(
            client_params=SimpleNamespace(
                capabilities=SimpleNamespace(elicitation=None)
            )
        )
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        portal.client = client
        doc = await portal.fetch(ROOT + "secret.html", ROOT, no_elicit_ctx)

    assert doc.content == b"protected-body"
    assert auth.outcome == "verified"
    refresh.assert_awaited_once_with("ref-1", ROOT + "secret.html")
    # Rotated tokens were persisted back to the keyring.
    persisted = store.load()
    assert persisted.access_token == "acc-fresh"
    assert persisted.refresh_token == "ref-2"
    assert persisted.backend == "keyring"


@pytest.mark.asyncio
async def test_stored_session_picks_up_external_login_without_restart(
    tmp_path, monkeypatch
):
    store = TokenStore(path=tmp_path / "tokens.json", use_keyring=False)
    monkeypatch.setattr(auth_module, "_load_playwright", lambda: (None, None))

    # Server starts anonymous before user runs `fit-courses-mcp login`.
    auth = Authentication({}, token_store=store)
    assert auth.source == "anonymous"

    with pytest.raises(CoursesError, match=r"fit-courses-mcp['\"]? login"):
        await auth.sign_in(elicit_context(), 0, target_url=ROOT + "index.html")

    # User runs `fit-courses-mcp login` in another terminal.
    store.save("acc-new", "ref-new")
    await auth.sign_in(elicit_context(), 0, target_url=ROOT + "index.html")
    assert auth.source == "token_file"
    assert auth.token == "acc-new"
    assert auth.refresh_token == "ref-new"
    assert auth.generation == 1

    # Later refresh failure without Playwright instructs user to run login.
    monkeypatch.setattr(
        auth_module, "http_refresh", AsyncMock(return_value=(None, None))
    )
    with pytest.raises(CoursesError, match=r"fit-courses-mcp['\"]? login"):
        await auth.sign_in(elicit_context(), 1, target_url=ROOT + "index.html")
    assert auth.outcome == "cookie_rejected"

    # Running `fit-courses-mcp login` again unblocks without restart.
    store.save("acc-newer", "ref-newer")
    await auth.sign_in(elicit_context(), 1, target_url=ROOT + "index.html")
    assert auth.token == "acc-newer"
    assert auth.generation == 2


@pytest.mark.asyncio
async def test_stored_session_preserves_token_file_backend_on_rotation(
    tmp_path, monkeypatch
):
    kr = FakeKeyring()
    store = TokenStore(path=tmp_path / "tokens.json", keyring_module=kr)
    # User explicitly saved with --file even though keyring is available.
    store.save("acc-1", "ref-1", force_file=True)

    monkeypatch.setattr(
        auth_module, "http_refresh", AsyncMock(return_value=("acc-2", "ref-2"))
    )
    auth = Authentication({}, token_store=store)
    assert auth.source == "token_file"
    await auth.sign_in(elicit_context(), 0, target_url=ROOT + "index.html")

    # Rotation stays in token_file rather than migrating into keyring unexpectedly.
    assert auth.source == "token_file"
    assert (SERVICE_NAME, ACCOUNT_NAME) not in kr.items
    loaded = store.load()
    assert loaded.backend == "token_file"
    assert loaded.access_token == "acc-2"
    assert loaded.refresh_token == "ref-2"


@pytest.mark.asyncio
async def test_explicit_secondary_config_overrides_and_never_mutates_token_store(
    tmp_path, monkeypatch
):
    kr = FakeKeyring()
    store = TokenStore(path=tmp_path / "tokens.json", keyring_module=kr)
    store.save("stored-acc", "stored-ref")

    # Secondary cookie mode overrides stored session without mixing refresh tokens.
    cookie_auth = Authentication(
        {"COURSES_OAUTH_ACCESS_TOKEN": "env-cookie"}, token_store=store
    )
    assert cookie_auth.source == "cookie"
    assert cookie_auth.token == "env-cookie"
    assert cookie_auth.refresh_token is None

    # Secondary password mode overrides stored session and keeps tokens in memory only.
    pw_auth = Authentication(
        {"COURSES_USERNAME": "alice", "COURSES_PASSWORD": "secret"}, token_store=store
    )
    assert pw_auth.source == "password"
    monkeypatch.setattr(
        auth_module, "http_login", AsyncMock(return_value=("pw-acc", "pw-ref"))
    )
    await pw_auth.sign_in(elicit_context(), 0, target_url=ROOT + "index.html")
    assert pw_auth.token == "pw-acc"
    # Stored keyring session remains untouched.
    assert store.load().access_token == "stored-acc"
    assert store.load().refresh_token == "stored-ref"


@pytest.mark.asyncio
async def test_cli_login_status_logout_never_stores_or_prints_password(
    tmp_path, monkeypatch
):
    kr = FakeKeyring()
    store = TokenStore(path=tmp_path / "tokens.json", keyring_module=kr)
    http_login = AsyncMock(return_value=("acc-secret-123", "ref-secret-456"))
    monkeypatch.setattr(auth_module, "http_login", http_login)

    out, err = io.StringIO(), io.StringIO()
    code = await cli.run_login(
        token_store=store,
        input_fn=lambda _prompt: "alice",
        getpass_fn=lambda _prompt: "super-secret-password",
        isatty_fn=lambda: True,
        out=out,
        err=err,
    )
    assert code == 0
    http_login.assert_awaited_once_with("alice", "super-secret-password")

    combined = out.getvalue() + err.getvalue()
    assert "OS keyring" in out.getvalue()
    assert "super-secret-password" not in combined
    assert "acc-secret-123" not in combined
    assert "ref-secret-456" not in combined

    # Stored payload contains only tokens, never username or password.
    raw_stored = kr.items[(SERVICE_NAME, ACCOUNT_NAME)]
    parsed = json.loads(raw_stored)
    assert parsed == {
        "oauth_access_token": "acc-secret-123",
        "oauth_refresh_token": "ref-secret-456",
    }

    status_out = io.StringIO()
    assert cli.run_status(token_store=store, out=status_out) == 0
    assert "signed in" in status_out.getvalue()
    assert "OS keyring" in status_out.getvalue()
    assert "acc-secret-123" not in status_out.getvalue()

    logout_out = io.StringIO()
    assert cli.run_logout(token_store=store, out=logout_out) == 0
    assert "Cleared" in logout_out.getvalue()
    assert store.load() is None

    after_out = io.StringIO()
    assert cli.run_status(token_store=store, out=after_out) == 0
    assert "not signed in" in after_out.getvalue()


@pytest.mark.asyncio
async def test_cli_login_mfa_fallback_and_browser_mode(tmp_path, monkeypatch):
    store = TokenStore(path=tmp_path / "tokens.json", use_keyring=False)
    monkeypatch.setattr(
        auth_module,
        "http_login",
        AsyncMock(side_effect=auth_module.InteractiveAuthRequired("MFA required.")),
    )
    browser_login = AsyncMock(return_value=("mfa-acc", "mfa-ref"))
    monkeypatch.setattr(auth_module, "browser_login", browser_login)
    monkeypatch.setattr(auth_module, "display_available", lambda: True)
    monkeypatch.setattr(auth_module, "_load_playwright", lambda: (object(), Exception))

    out, err = io.StringIO(), io.StringIO()
    code = await cli.run_login(
        username="alice",
        token_store=store,
        getpass_fn=lambda _p: "pw",
        isatty_fn=lambda: True,
        out=out,
        err=err,
    )
    assert code == 0
    browser_login.assert_awaited_once_with("alice", "pw")
    assert store.load().access_token == "mfa-acc"
    assert os.stat(store.path).st_mode & 0o077 == 0
    assert stat.S_ISREG(os.lstat(store.path).st_mode)

    # Explicit --browser skips HTTP login and terminal password prompts.
    browser_login.reset_mock()
    out2, err2 = io.StringIO(), io.StringIO()
    code2 = await cli.run_login(
        browser=True,
        token_store=store,
        isatty_fn=lambda: False,
        out=out2,
        err=err2,
    )
    assert code2 == 0
    browser_login.assert_awaited_once_with(None, None)


def test_cli_rejects_server_flags_with_subcommand(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        main(["--env-file", str(env_file), "status"])
    assert exc.value.code == 2


@pytest.mark.asyncio
async def test_stored_session_browser_fallback_respects_consent_and_persists(
    tmp_path, monkeypatch
):
    kr = FakeKeyring()
    store = TokenStore(path=tmp_path / "tokens.json", keyring_module=kr)
    store.save("acc-expired", "ref-expired")

    monkeypatch.setattr(
        auth_module, "http_refresh", AsyncMock(return_value=(None, None))
    )
    monkeypatch.setattr(auth_module, "display_available", lambda: True)
    monkeypatch.setattr(auth_module, "_load_playwright", lambda: (object(), Exception))
    browser_login = AsyncMock(return_value=("acc-browser", "ref-browser"))
    monkeypatch.setattr(auth_module, "browser_login", browser_login)

    # Declining renewal blocks browser_login.
    auth_declined = Authentication({}, token_store=store)
    declining_ctx = elicit_context("decline")
    with pytest.raises(CoursesError, match="RENEWAL_DECLINED"):
        await auth_declined.sign_in(declining_ctx, 0, target_url=ROOT + "index.html")
    browser_login.assert_not_awaited()

    # Accepting renewal runs browser_login and persists the new tokens.
    auth_ok = Authentication({}, token_store=store)
    accepting_ctx = elicit_context("accept")
    await auth_ok.sign_in(accepting_ctx, 0, target_url=ROOT + "index.html")
    browser_login.assert_awaited_once_with(None, None)
    assert auth_ok.token == "acc-browser"
    assert store.load().access_token == "acc-browser"
    assert store.load().refresh_token == "ref-browser"


@pytest.mark.asyncio
async def test_cli_login_non_tty_returns_usage_error(tmp_path):
    store = TokenStore(path=tmp_path / "tokens.json", use_keyring=False)
    out, err = io.StringIO(), io.StringIO()
    code = await cli.run_login(
        token_store=store,
        isatty_fn=lambda: False,
        out=out,
        err=err,
    )
    assert code == 2
    assert "terminal" in err.getvalue().lower()


@pytest.mark.asyncio
async def test_create_server_auth_status_reports_stored_backend(tmp_path):
    kr = FakeKeyring()
    store = TokenStore(path=tmp_path / "tokens.json", keyring_module=kr)
    store.save("srv-acc", "srv-ref")
    server = create_server({}, token_store=store)
    _, structured = await server.call_tool("auth_status", {})
    assert structured == {
        "configured_source": "keyring",
        "last_outcome": "untested",
        "renewal_approval": "unasked",
    }
