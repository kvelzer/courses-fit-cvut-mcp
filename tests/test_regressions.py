"""Regression tests for session ownership, crawling, and attachment handling."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from fit_courses import auth
from fit_courses.attachment_search import AttachmentIndex
from fit_courses.auth import ORIGIN, Authentication, CoursesError
from fit_courses.cli import run_logout
from fit_courses.http import Document, Portal, within
from fit_courses.materials import MAX_TEXT_FILE, Materials
from fit_courses.token_store import TokenStore, TokenStoreError

ROOT = ORIGIN + "/DEMO/"
CTX = object()


class MemoryKeyring:
    value = None
    locked = False

    def get_keyring(self):
        return SimpleNamespace(priority=1)

    def get_password(self, *args):
        return self.value

    def set_password(self, service, account, value):
        if self.locked:
            raise RuntimeError("write unavailable")
        self.value = value

    def delete_password(self, *args):
        if self.locked:
            raise RuntimeError("delete unavailable")
        self.value = None


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "display_available", lambda: False)
    saved = TokenStore(path=tmp_path / "tokens.json", use_keyring=False)
    saved.save("original", "first-refresh")
    return saved


@pytest.mark.asyncio
async def test_logout_stays_logged_out(store, monkeypatch):
    session = Authentication({}, token_store=store)
    refresh = AsyncMock(return_value=("renewed", "second-refresh"))
    monkeypatch.setattr(auth, "http_refresh", refresh)
    assert run_logout(token_store=store) == 0
    assert store.load() is None
    try:
        await session.sign_in(CTX, 0, target_url=ROOT)
    except CoursesError:
        pass
    assert store.load() is None
    refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_later_login_wins_over_pending_refresh(store, monkeypatch):
    session = Authentication({}, token_store=store)

    async def delayed(*args):
        store.save("next-account", "different-refresh")
        return "rotated-original", "second-refresh"

    monkeypatch.setattr(auth, "http_refresh", delayed)
    await session.sign_in(CTX, 0, target_url=ROOT)
    assert store.load().access_token == "next-account"


def test_successful_save_selects_new_session(tmp_path):
    kr = MemoryKeyring()
    saved = TokenStore(path=tmp_path / "tokens.json", keyring_module=kr)
    saved.save("previous")
    kr.locked = True
    try:
        saved.save("current")
    except TokenStoreError:
        return  # Reporting a conflict is also safe.
    assert saved.load().access_token == "current"


def test_logout_reports_delete_failure(tmp_path):
    kr = MemoryKeyring()
    saved = TokenStore(path=tmp_path / "tokens.json", keyring_module=kr)
    saved.save("previous")
    kr.locked = True
    assert run_logout(token_store=saved) != 0


@pytest.mark.asyncio
async def test_transient_refresh_failure_allows_retry(store, monkeypatch):
    session = Authentication({}, token_store=store)

    async def timeout(request):
        raise httpx.ReadTimeout("temporary", request=request)

    original = auth.http_refresh
    async with httpx.AsyncClient(transport=httpx.MockTransport(timeout)) as client:

        async def offline(token, url):
            return await original(token, url, client=client)

        monkeypatch.setattr(auth, "http_refresh", offline)
        with pytest.raises(CoursesError):
            await session.sign_in(CTX, 0, target_url=ROOT)
    monkeypatch.setattr(auth, "http_refresh", AsyncMock(return_value=("new", "next")))
    await session.sign_in(CTX, session.generation, target_url=ROOT)
    assert session.token == "new"


@pytest.mark.asyncio
async def test_no_mixed_identity_in_html_search():
    session = Authentication({})

    async def fetch(url, *args, **kwargs):
        if url == ROOT:
            body = b'<main><a href="notes">notes</a>first account</main>'
        else:
            session.generation += 1
            body = b"<main>second account</main>"
        return Document(url, body, "text/html", len(body))

    m = Materials(SimpleNamespace(auth=session, fetch=fetch))
    m.home = AsyncMock(return_value=ROOT)
    try:
        result = await m.search_content("X", "all", "account", 0, CTX)
    except CoursesError as exc:
        assert "IDENTITY_CHANGED" in str(exc)
    else:
        assert not any("first account" in r["snippet"] for r in result["results"])
    assert "first account" not in repr(m.page_cache)


@pytest.mark.asyncio
async def test_attachment_continuation_after_refresh(store, monkeypatch):
    def respond(request):
        if str(request.url) == ROOT:
            return httpx.Response(
                200,
                headers={"content-type": "text/html"},
                text='<main><a href="notes.txt">Notes</a></main>',
            )
        if request.headers.get("cookie") == "oauth_access_token=new":
            return httpx.Response(200, text="a" * 20000)
        return httpx.Response(401)

    monkeypatch.setattr(auth, "http_refresh", AsyncMock(return_value=("new", "next")))
    portal = Portal(Authentication({}, token_store=store))
    await portal.client.aclose()
    m = Materials(portal)
    m.home = AsyncMock(return_value=ROOT)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond)
    ) as portal.client:
        page = await m.read("X", "all", "", "", 0, CTX)
        url = page["links"][0]["url"]
        first = await m.attachment("X", "all", url, 1, None, 0, CTX)
        second = await m.attachment("X", "all", url, 1, None, first["next_offset"], CTX)
        assert len(first["text"] + second["text"]) == 20000


@pytest.mark.asyncio
async def test_retry_after_crawl_cooldown():
    import asyncio

    seen = []

    def respond(request):
        seen.append(str(request.url))
        if str(request.url) == ROOT:
            body = '<main><a href="week">Week</a></main>'
        elif seen.count(ROOT + "week") == 1:
            return httpx.Response(429, headers={"retry-after": "1"})
        else:
            body = "<main>lecture</main>"
        return httpx.Response(200, headers={"content-type": "text/html"}, text=body)

    portal = Portal(Authentication({}))
    await portal.client.aclose()
    m = Materials(portal)
    m.home = AsyncMock(return_value=ROOT)
    index = AttachmentIndex(m)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond)
    ) as portal.client:
        first = await index.search("X", "all", "lecture", "", 0, CTX)
        assert first["rate_limited"]
        await asyncio.sleep(first["retry_after_seconds"] + 0.05)
        second = await index.search("X", "all", "lecture", "", 0, CTX)
        assert second["complete"]


@pytest.mark.asyncio
async def test_read_limit_does_not_depend_on_download():
    url = ROOT + "notes.txt"
    data = b"x" * (MAX_TEXT_FILE + 1)
    head = Document(url, b"", "text/plain", len(data))
    doc = Document(url, data, "text/plain", len(data))
    portal = SimpleNamespace(
        auth=Authentication({}), fetch=AsyncMock(side_effect=[head, doc, head, doc])
    )
    m = Materials(portal)
    m.home = AsyncMock(return_value=ROOT)
    m.refs[ROOT] = {url: "attachment"}
    before = await m.attachment("X", "all", url, 1, None, 0, CTX)
    await m.fetch_download(ROOT, url, CTX)
    after = await m.attachment("X", "all", url, 1, None, 0, CTX)
    assert ("text" in before) == ("text" in after)


@pytest.mark.asyncio
async def test_heading_id_with_underscore():
    body = b'<main><h2 id="identifier">my_name</h2>body<h2>Next</h2>other</main>'
    doc = Document(ROOT, body, "text/html", len(body))
    m = Materials(
        SimpleNamespace(auth=Authentication({}), fetch=AsyncMock(return_value=doc))
    )
    m.home = AsyncMock(return_value=ROOT)
    result = await m.read("X", "all", "", "identifier", 0, CTX)
    assert "body" in result["text"] and "other" not in result["text"]


def test_versioned_home_without_slash_stays_scoped():
    assert not within(ORIGIN + "/BI-Y.1/", ORIGIN + "/BI-X.1")


@pytest.mark.asyncio
async def test_logout_invalidates_cached_page_and_attachment(store):
    session = Authentication({}, token_store=store)
    portal = SimpleNamespace(
        auth=session, fetch=AsyncMock(side_effect=CoursesError("AUTH_REQUIRED"))
    )
    m = Materials(portal)
    m.catalogue = AsyncMock(return_value={"courses": {"X": {"homepage": ROOT}}})
    m.page_cache[ROOT] = (float("inf"), [("private", ROOT, "private text")], True)
    url = ROOT + "private.txt"
    m._put_cached_attachment(ROOT, url, Document(url, b"private", "text/plain", 7))
    assert (await m.search_content("X", "all", "private", 0, CTX))["results"]
    store.clear()
    with pytest.raises(CoursesError, match="AUTH_REQUIRED"):
        await m.search_content("X", "all", "private", 0, CTX)
    with pytest.raises(CoursesError, match="UNKNOWN_REFERENCE"):
        await m.attachment("X", "all", url, 1, None, 0, CTX)
    assert not m.attachments and not m.refs and not session.token


@pytest.mark.asyncio
async def test_logout_during_response(store):
    async def respond(request):
        if request.headers.get("cookie"):
            store.clear()
            return httpx.Response(200, text="old account")
        return httpx.Response(401)

    portal = Portal(Authentication({}, token_store=store))
    await portal.client.aclose()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond)
    ) as portal.client:
        with pytest.raises(CoursesError, match="IDENTITY_CHANGED"):
            await portal.fetch(ROOT, ROOT, CTX)
    assert portal.auth.token is None


@pytest.mark.asyncio
async def test_two_clients_share_one_rotation(store, monkeypatch):
    import asyncio

    other = TokenStore(path=store.path, use_keyring=False)
    clients = [Authentication({}, token_store=s) for s in (store, other)]

    async def rotate(token, url):
        await asyncio.sleep(0.075)
        return ("new", "second-refresh")

    refresh = AsyncMock(side_effect=rotate)
    monkeypatch.setattr(auth, "http_refresh", refresh)
    await asyncio.gather(
        *(client.sign_in(CTX, 0, target_url=ROOT) for client in clients)
    )
    refresh.assert_awaited_once()
    assert all(c.token == "new" for c in clients)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [307, 308])
@pytest.mark.parametrize("same_origin", [True, False])
async def test_password_redirect_policy(status, same_origin):
    calls = []

    def respond(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(
                status,
                headers={"location": (auth.IDP if same_origin else ORIGIN) + "/next"},
            )
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        attempt = auth._follow_auth_redirects(
            client,
            {"auth.fit.cvut.cz": {}},
            "POST",
            auth.IDP + "/login",
            data={"field": "sample"},
        )
        if same_origin:
            await attempt
            assert len(calls) == 2 and calls[1].method == "POST"
        else:
            with pytest.raises(CoursesError, match="AUTH_FAILED"):
                await attempt
            assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("error", ["bundle", "oversize", "probe", "budget"])
async def test_semesters_preserve_partial_results(error, monkeypatch):
    monkeypatch.setattr(auth, "MAX_BUNDLE_BYTES", 128)
    if error == "budget":
        monkeypatch.setattr(auth, "MAX_SEMESTER_PROBES", 1)

    def respond(request):
        if request.url.path == "/":
            return httpx.Response(200, text='B232<script src="/main.js"></script>')
        if request.url.path == "/main.js":
            if error == "bundle":
                return httpx.Response(503)
            return httpx.Response(
                200, content=b"x" * (129 if error == "oversize" else 10)
            )
        return httpx.Response(429 if error == "probe" else 404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        site = Materials(SimpleNamespace(client=client))
        site.catalogue = AsyncMock(return_value={"semester": "B251"})
        snapshots = await site.snapshots()
    assert snapshots["archives"] == ["B232"] and not snapshots["complete"]


@pytest.mark.asyncio
async def test_download_stream_abort_removes_staging(tmp_path, monkeypatch):
    from fit_courses.downloads import Downloads, download

    class Parts(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"x" * 65536
            (part,) = tmp_path.glob("*.part")
            assert part.stat().st_size == 65536
            yield b"y" * 100

    monkeypatch.setattr("fit_courses.materials.MAX_DOWNLOAD", 65540)

    def respond(request):
        return httpx.Response(200, stream=Parts())

    portal = Portal(Authentication({}))
    await portal.client.aclose()
    site = Materials(portal)
    site.home = AsyncMock(return_value=ROOT)
    url = ROOT + "file.zip"
    site.refs[ROOT] = {url: "attachment"}
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond)
    ) as portal.client:
        with pytest.raises(CoursesError, match="TOO_LARGE"):
            await download(
                site, Downloads(tmp_path), "X", "all", url, "", "", False, CTX
            )
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_pdf_worker_uses_installed_package_and_render_limit(
    tmp_path, monkeypatch
):
    import io

    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=200, height=100)
    buf = io.BytesIO()
    writer.write(buf)
    (tmp_path / "fit_courses.py").write_text('raise RuntimeError("unrelated package")')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    monkeypatch.setattr("fit_courses.materials.MAX_RENDER_BYTES", 16)
    site = Materials(SimpleNamespace(auth=Authentication({})))
    site.home = AsyncMock(return_value=ROOT)
    url = ROOT + "doc.pdf"
    site._put_cached_attachment(
        ROOT, url, Document(url, buf.getvalue(), "application/pdf", buf.tell())
    )
    with pytest.raises(CoursesError, match="TOO_LARGE"):
        await site.attachment_image("X", "all", url, 1, 100, CTX)


@pytest.mark.asyncio
async def test_oversized_crawl_still_returns_files_without_retaining_rows(monkeypatch):
    monkeypatch.setattr("fit_courses.materials.MAX_HTML_CACHE", 10)
    body = b'<main><a href="notes.txt">Notes</a></main>'
    doc = Document(ROOT, body, "text/html", len(body))
    site = Materials(
        SimpleNamespace(auth=Authentication({}), fetch=AsyncMock(return_value=doc))
    )
    site.home = AsyncMock(return_value=ROOT)
    result = await site.list_attachments("X", "all", "", "", 0, CTX)
    assert result["results"][0]["url"] == ROOT + "notes.txt"
    assert not site.page_cache and not site.indexes and not site.html_sizes


def test_crawl_cache_budget_and_expiry(monkeypatch):
    site = Materials(SimpleNamespace(auth=Authentication({})))

    def add(root):
        site._cache_crawl(root, [], [], [("title", root, "body")], True)

    add("a")
    monkeypatch.setattr("fit_courses.materials.MAX_HTML_CACHE", site.html_sizes["a"])
    add("b")
    assert list(site.indexes) == list(site.page_cache) == ["b"]
    site.indexes["b"] = (0, [], [], True)
    add("c")
    assert list(site.indexes) == list(site.page_cache) == ["c"]


@pytest.mark.asyncio
async def test_refresh_throttle_blocks_requests_until_retry(store, monkeypatch):
    calls = []

    def respond(request):
        calls.append(request)
        if request.method == "HEAD":
            return httpx.Response(429, headers={"retry-after": "30"})
        return httpx.Response(401)

    portal = Portal(Authentication({}, token_store=store))
    await portal.client.aclose()
    original = auth.http_refresh
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond)
    ) as portal.client:

        async def refresh(token, url):
            return await original(token, url, client=portal.client)

        monkeypatch.setattr(auth, "http_refresh", refresh)
        for _ in range(2):
            with pytest.raises(CoursesError, match="RATE_LIMITED"):
                await portal.fetch(ROOT, ROOT, CTX)
    assert [r.method for r in calls] == ["GET", "GET", "HEAD"]
    assert portal.auth.refresh_token == "first-refresh"


@pytest.mark.asyncio
async def test_refresh_storage_failure_is_reported(store, monkeypatch):
    session = Authentication({}, token_store=store)
    monkeypatch.setattr(
        auth, "http_refresh", AsyncMock(return_value=("rotated", "next"))
    )

    def fail(*args):
        raise TokenStoreError("Unable to persist session.")

    monkeypatch.setattr(store, "replace_if_current", fail)
    with pytest.raises(CoursesError, match="SESSION_ERROR"):
        await session.sign_in(CTX, 0, target_url=ROOT)
    assert session.outcome != "signed_in"


def test_logout_file_error_and_retry(store, monkeypatch):
    from pathlib import Path

    original = Path.unlink

    def locked(path, *args, **kwargs):
        if path == store.path:
            raise PermissionError
        return original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", locked)
        assert run_logout(token_store=store) == 1
    assert store.path.exists() and store.load() is None
    assert run_logout(token_store=store) == 0 and not store.path.exists()


@pytest.mark.asyncio
async def test_http_refresh_redirects_cookies_and_cycles():
    seen = []

    def respond(request):
        seen.append((request.method, str(request.url), request.headers.get("cookie")))
        path = request.url.path
        if path == "/DEMO/":
            # Relative redirect (no leading slash) with no cookies.
            return httpx.Response(302, headers={"location": "index.html"})
        if path == "/DEMO/index.html":
            return httpx.Response(
                200,
                headers=[
                    ("set-cookie", "oauth_access_token=fresh-acc; Path=/; Secure"),
                    ("set-cookie", "oauth_refresh_token=fresh-ref; Path=/; Secure"),
                ],
            )
        if path == "/DEMO/unrotated":
            return httpx.Response(
                200,
                headers=[("set-cookie", "oauth_access_token=acc-only; Path=/; Secure")],
            )
        if path == "/DEMO/clear-refresh":
            return httpx.Response(
                200,
                headers=[
                    ("set-cookie", "oauth_access_token=last-acc; Path=/; Secure"),
                    (
                        "set-cookie",
                        "oauth_refresh_token=stale; Path=/; Max-Age=0; Secure",
                    ),
                ],
            )
        if path == "/DEMO/clear-expires":
            return httpx.Response(
                200,
                headers=[
                    ("set-cookie", "oauth_access_token=exp-acc; Path=/; Secure"),
                    (
                        "set-cookie",
                        "oauth_refresh_token=stale; Path=/; Expires=Thu, 01 Jan 1970 00:00:00 GMT",
                    ),
                ],
            )
        if path == "/DEMO/mid-clear":
            return httpx.Response(
                302,
                headers=[
                    ("location", "index.html"),
                    ("set-cookie", "oauth_refresh_token=; Path=/; Max-Age=-1"),
                ],
            )
        if path == "/DEMO/offorigin":
            return httpx.Response(
                303, headers={"location": auth.IDP + "/oauth/authorize"}
            )
        if path == "/DEMO/cycle-a":
            return httpx.Response(302, headers={"location": "cycle-b"})
        if path == "/DEMO/cycle-b":
            return httpx.Response(302, headers={"location": "cycle-a"})
        if path == "/DEMO/frag":
            return httpx.Response(302, headers={"location": "frag#section"})
        raise AssertionError(f"unexpected request: {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        # Relative redirect preserves refresh cookie across hops and rotates both.
        assert await auth.http_refresh("old-ref", ROOT, client=client) == (
            "fresh-acc",
            "fresh-ref",
        )
        assert seen == [
            ("HEAD", ROOT, "oauth_refresh_token=old-ref"),
            ("HEAD", ROOT + "index.html", "oauth_refresh_token=old-ref"),
        ]

        # Unrotated refresh token is preserved.
        assert await auth.http_refresh(
            "old-ref", ROOT + "unrotated", client=client
        ) == ("acc-only", "old-ref")

        # Max-Age=0 and past Expires clear refresh_token instead of resurrecting it.
        assert await auth.http_refresh(
            "old-ref", ROOT + "clear-refresh", client=client
        ) == ("last-acc", None)
        assert await auth.http_refresh(
            "old-ref", ROOT + "clear-expires", client=client
        ) == ("exp-acc", None)

        # Mid-redirect clear stops immediately before hop 2.
        seen.clear()
        assert await auth.http_refresh(
            "old-ref", ROOT + "mid-clear", client=client
        ) == (None, None)
        assert [u for _, u, _ in seen] == [ROOT + "mid-clear"]

        # Off-origin redirect never forwards refresh token to IDP.
        seen.clear()
        assert await auth.http_refresh(
            "old-ref", ROOT + "offorigin", client=client
        ) == (None, None)
        assert [u for _, u, _ in seen] == [ROOT + "offorigin"]

        # 2-step cycle and fragment loop break without burning all 7 hops.
        seen.clear()
        assert await auth.http_refresh(
            "old-ref", ROOT + "cycle-a", client=client
        ) == (None, None)
        assert [u for _, u, _ in seen] == [ROOT + "cycle-a", ROOT + "cycle-b"]

        seen.clear()
        assert await auth.http_refresh("old-ref", ROOT + "frag", client=client) == (
            None,
            None,
        )
        assert [u for _, u, _ in seen] == [ROOT + "frag"]


@pytest.mark.asyncio
async def test_portal_fetch_refreshes_after_homepage_redirect(store, monkeypatch):
    seen = []
    active_access = "refreshed-1"

    def respond(request):
        seen.append((request.method, str(request.url), request.headers.get("cookie")))
        if str(request.url) == ROOT:
            return httpx.Response(302, headers={"location": ROOT + "index.html"})
        if request.method == "HEAD" and str(request.url) == ROOT + "index.html":
            cookie = request.headers.get("cookie")
            if cookie == "oauth_refresh_token=first-refresh":
                return httpx.Response(
                    200,
                    headers=[
                        (
                            "set-cookie",
                            "oauth_access_token=refreshed-1; Path=/; Secure",
                        ),
                        ("set-cookie", "oauth_refresh_token=rotated-1; Path=/; Secure"),
                    ],
                )
            if cookie == "oauth_refresh_token=rotated-1":
                return httpx.Response(
                    200,
                    headers=[
                        (
                            "set-cookie",
                            "oauth_access_token=refreshed-2; Path=/; Secure",
                        ),
                        ("set-cookie", "oauth_refresh_token=rotated-2; Path=/; Secure"),
                    ],
                )
            return httpx.Response(403)
        if str(request.url) == ROOT + "index.html":
            if request.headers.get("cookie") == f"oauth_access_token={active_access}":
                return httpx.Response(
                    200, headers={"content-type": "text/html"}, text="<main>ok</main>"
                )
            return httpx.Response(303, headers={"location": auth.IDP + "/login.html"})
        raise AssertionError(f"unexpected {request.method} {request.url}")

    original = auth.http_refresh
    portal = Portal(Authentication({}, token_store=store))
    await portal.client.aclose()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond)
    ) as portal.client:

        async def refresh(token, url):
            return await original(token, url, client=portal.client)

        monkeypatch.setattr(auth, "http_refresh", refresh)
        # First call: URL not yet in protected_urls.
        doc = await portal.fetch(ROOT, ROOT, CTX)
        assert doc.content == b"<main>ok</main>"
        assert store.load().access_token == "refreshed-1"
        assert store.load().refresh_token == "rotated-1"

        # Second call: URL already in protected_urls and access token expired again.
        seen.clear()
        active_access = "refreshed-2"
        doc2 = await portal.fetch(ROOT, ROOT, CTX)
        assert doc2.content == b"<main>ok</main>"
        assert store.load().access_token == "refreshed-2"
        assert store.load().refresh_token == "rotated-2"

    assert [u for m, u, _ in seen if m == "HEAD"] == [ROOT + "index.html"]
    assert all(c is not None for m, _, c in seen if m == "GET")


@pytest.mark.asyncio
async def test_ask_renewal_mcp_error_timeout_and_downloads_mcp_error(
    store, tmp_path, monkeypatch
):
    from mcp.shared.exceptions import McpError
    from mcp.types import ErrorData

    from fit_courses.downloads import Downloads

    class FakeBrowserError(Exception):
        pass

    class FakeTimeoutError(FakeBrowserError):
        pass

    mcp_err = McpError(ErrorData(code=-32601, message="elicitation unsupported"))
    bad_elicit_ctx = SimpleNamespace(
        session=SimpleNamespace(
            client_params=SimpleNamespace(
                capabilities=SimpleNamespace(
                    elicitation=SimpleNamespace(form={}, url=None)
                )
            )
        ),
        elicit=AsyncMock(side_effect=mcp_err),
    )
    monkeypatch.setattr(auth, "http_refresh", AsyncMock(return_value=(None, None)))
    monkeypatch.setattr(auth, "display_available", lambda: True)
    monkeypatch.setattr(auth, "_load_playwright", lambda: (object(), FakeBrowserError))

    # Real McpError in ask_renewal -> INTERACTION_REQUIRED, approval stays unasked.
    session = Authentication({}, token_store=store)
    with pytest.raises(CoursesError, match="INTERACTION_REQUIRED"):
        await session.sign_in(bad_elicit_ctx, 0, target_url=ROOT + "index.html")
    assert session.approval == "unasked"

    # Real McpError in Downloads.approve / confirm_overwrite -> NOT_APPROVED, not declined.
    dl = Downloads()
    with pytest.raises(CoursesError, match="DOWNLOAD_NOT_APPROVED"):
        await dl.approve(tmp_path, bad_elicit_ctx)
    assert tmp_path not in dl.declined
    with pytest.raises(CoursesError, match="OVERWRITE_NOT_APPROVED"):
        await dl.confirm_overwrite(tmp_path / "file.pdf", bad_elicit_ctx)

    # accept with data=None returns False safely without AttributeError.
    none_data_ctx = SimpleNamespace(
        session=bad_elicit_ctx.session,
        elicit=AsyncMock(return_value=SimpleNamespace(action="accept", data=None)),
    )
    assert await auth.ask_renewal(none_data_ctx) is False

    # Post-launch Playwright TimeoutError -> INTERACTION_REQUIRED, approval stays unasked.
    class TimeoutDriver:
        async def __aenter__(self):
            page = SimpleNamespace(
                set_content=AsyncMock(),
                wait_for_function=AsyncMock(side_effect=FakeTimeoutError("timeout")),
            )
            browser = SimpleNamespace(
                new_page=AsyncMock(return_value=page),
                close=AsyncMock(),
            )
            return SimpleNamespace(
                chromium=SimpleNamespace(launch=AsyncMock(return_value=browser))
            )

        async def __aexit__(self, *args):
            return False

    no_elicit_ctx = SimpleNamespace(
        session=SimpleNamespace(
            client_params=SimpleNamespace(
                capabilities=SimpleNamespace(elicitation=None)
            )
        )
    )
    monkeypatch.setattr(
        auth, "_load_playwright", lambda: (lambda: TimeoutDriver(), FakeBrowserError)
    )
    session2 = Authentication({}, token_store=store)
    with pytest.raises(CoursesError, match="INTERACTION_REQUIRED"):
        await session2.sign_in(no_elicit_ctx, 0, target_url=ROOT + "index.html")
    assert session2.approval == "unasked"


def test_display_available_skips_ssh_local_display_unless_explicit_cli(monkeypatch):
    monkeypatch.setattr(auth.os, "name", "posix")
    monkeypatch.setattr(auth.sys, "platform", "linux")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setenv("DISPLAY", ":1")
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 55555 10.0.0.2 22")
    monkeypatch.delenv("SSH_TTY", raising=False)

    # Background MCP calls skip unattended local VNC display over SSH.
    assert auth.display_available() is False

    # Explicit CLI --browser context overrides the SSH local-display guard.
    token = auth._ALLOW_SSH_LOCAL_DISPLAY.set(True)
    try:
        assert auth.display_available() is True
    finally:
        auth._ALLOW_SSH_LOCAL_DISPLAY.reset(token)

    # SSH X11 forwarding (localhost:10.0) remains available.
    monkeypatch.setenv("DISPLAY", "localhost:10.0")
    assert auth.display_available() is True


def test_login_command_prefers_path_and_handles_spaces_and_missing_binary(
    tmp_path, monkeypatch
):
    real_which = auth.shutil.which

    # On PATH -> bare command.
    monkeypatch.setattr(
        auth.shutil, "which", lambda name, path=None: "/usr/local/bin/fit-courses-mcp"
    )
    assert auth.login_command() == "fit-courses-mcp login"

    # Not on PATH, executable in venv with spaces -> shell-quoted without nested single quotes.
    venv_dir = tmp_path / "my venv"
    venv_dir.mkdir()
    fake_bin = venv_dir / "fit-courses-mcp"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    monkeypatch.setattr(
        auth.shutil,
        "which",
        lambda name, path=None: real_which(name, path=path) if path else None,
    )
    monkeypatch.setattr(auth.sys, "executable", str(venv_dir / "python"))
    cmd = auth.login_command()
    assert cmd == f"'{fake_bin}' login"
    # Verify backtick formatting avoids broken nested single quotes.
    err_msg = f"Run `{cmd}` in a terminal."
    assert "''" not in err_msg

    # Non-executable file falls back to bare command.
    fake_bin.chmod(0o644)
    assert auth.login_command() == "fit-courses-mcp login"
