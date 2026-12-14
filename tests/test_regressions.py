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
