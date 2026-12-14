import asyncio
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pypdf import PdfWriter

from fit_courses import auth as auth_module
from fit_courses.auth import IDP, ORIGIN, Authentication, CoursesError
from fit_courses.downloads import Downloads, download
from fit_courses.http import Document, Portal, within
from fit_courses.materials import Materials, extract_heading_section, parse
from fit_courses.pdf import extract
from fit_courses.server import create_server

ROOT = ORIGIN + "/BI-DEMO/@B232/"


def test_course_boundaries():
    assert within(ROOT + "lecture/a.html", ROOT)
    assert within(ROOT.rstrip("/"), ROOT)
    for url in (
        ORIGIN + "/BI-DEMO/",
        ROOT + "%2e%2e/file",
        "https://outside.example/a",
        ROOT + "@B241/index.html",
        ROOT + "%252e%252e/secret",
    ):
        assert not within(url, ROOT)
    assert not within(ORIGIN + "/other/", ORIGIN + "/demo")


def test_parse_navigation_and_fallback():
    page = b"""<html><title>Title</title><body><nav id="nav"><ul><li><a href="unit/">Unit</a>
    <ul><li><a href="unit/week.html#top">Week</a></li></ul></li></ul></nav>
    <h1>Overview</h1><p><a href="lab.pdf">Lab</a> <a href="https://example.org/">Moodle</a></p>
    <script>hidden()</script></body></html>"""
    title, nav, links, main = parse(Document(ROOT, page, "text/html", len(page)), ROOT)
    assert title == "Overview"
    assert nav[-1]["breadcrumb"] == ["Unit", "Week"]
    assert nav[-1]["url"].endswith("/week.html")
    assert [r["kind"] for r in links] == ["attachment", "link"]
    assert not main.select("nav,script")


@pytest.mark.asyncio
async def test_catalogue_metadata_and_reference_provenance():
    site = Materials(SimpleNamespace(auth=Authentication({})))
    site.catalogue = AsyncMock(
        return_value={
            "courses": {
                "BI-X.1": {"nameCs": "Přednášky", "homepage": ROOT},
                "BI-Y": {
                    "homepage": "https://moodle.example/",
                    "classesLang": "cs",
                    "active": True,
                },
                "BI-Z": {},
            }
        }
    )
    rows = (await site.find("", "all", None, None, 0))["results"]
    assert [r["homepage_state"] for r in rows] == ["courses", "external", "absent"]
    assert (await site.find("prednasky", "all", None, None, 0))["results"] == [rows[0]]
    assert (await site.find("", "all", True, "cs", 0))["results"] == [rows[1]]
    with pytest.raises(CoursesError, match="UNKNOWN_REFERENCE"):
        await site.reference("all", "BI-X.1", ROOT + "private.pdf", "attachment")


def context(action="accept"):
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


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["accept", "decline", "cancel"])
async def test_cookie_expiry_and_session_consent(monkeypatch, decision):
    config = {"COURSES_OAUTH_ACCESS_TOKEN": "expired"}
    auth = Authentication(config)
    ctx = context(decision)
    login = AsyncMock(side_effect=["fresh1", "fresh2"])
    monkeypatch.setattr(auth_module, "browser_login", login)
    if decision == "accept":
        await asyncio.gather(auth.sign_in(ctx, 0), auth.sign_in(ctx, 0))
        await auth.sign_in(ctx, 1)
        assert login.await_count == 2 and auth.token == "fresh2"
    else:
        for _ in range(2):
            with pytest.raises(CoursesError, match="DECLINED"):
                await auth.sign_in(ctx, 0)
        login.assert_not_awaited()
    ctx.elicit.assert_awaited_once()
    assert Authentication(config).approval == "unasked"


@pytest.mark.asyncio
async def test_failed_login_and_public_read(monkeypatch):
    auth = Authentication({"COURSES_USERNAME": "test", "COURSES_PASSWORD": "fixture"})
    login = AsyncMock(side_effect=CoursesError("AUTH_FAILED: fixture"))
    monkeypatch.setattr(auth_module, "http_login", login)
    for _ in range(2):
        with pytest.raises(CoursesError, match="AUTH_FAILED"):
            await auth.sign_in(context(), 0)
    login.assert_awaited_once()


@pytest.mark.asyncio
async def test_redirect_status_limits_and_cookie_scope():
    auth = Authentication({"COURSES_OAUTH_ACCESS_TOKEN": "fixture"})
    portal = Portal(auth)
    await portal.client.aclose()

    def respond(request):
        assert request.url.host == "courses.fit.cvut.cz"
        cookie = request.headers.get("cookie")
        path = request.url.path
        if path.endswith("/public"):
            assert not cookie
            return httpx.Response(200, text="public")
        if path.endswith("/protected"):
            if not cookie:
                return httpx.Response(303, headers={"location": IDP + "/login.html"})
            assert cookie == "oauth_access_token=fixture"
            return httpx.Response(200, text="protected")
        if path.endswith("/outside"):
            return httpx.Response(302, headers={"location": "https://outside.example/"})
        if path.endswith("/large"):
            return httpx.Response(200, content=b"1234")
        if path.endswith("/missing"):
            return httpx.Response(404)
        return httpx.Response(403)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        portal.client = client
        assert (
            await portal.fetch(ROOT + "protected", ROOT, context())
        ).content == b"protected"
        assert auth.outcome == "verified"
        assert (
            await portal.fetch(ROOT + "public", ROOT, context())
        ).content == b"public"
        for path, error in [
            ("outside", "OUTSIDE_COURSE"),
            ("large", "TOO_LARGE"),
            ("missing", "NOT_FOUND"),
            ("denied", "FORBIDDEN"),
        ]:
            with pytest.raises(CoursesError, match=error):
                await portal.fetch(ROOT + path, ROOT, context(), limit=3)


def test_pdf_range_and_scan():
    writer = PdfWriter()
    for _ in range(35):
        writer.add_blank_page(width=100, height=100)
    buf = io.BytesIO()
    writer.write(buf)
    data = buf.getvalue()
    result = extract(data, 1, 35, 0)
    assert len(result["pages"]) == 30 and result["next_page"] == 31
    assert result["pages"][0]["has_text"] is False
    assert result["pages"][0]["image_count"] == 0
    assert extract(data, 36, 36, 0)["error"].startswith("INVALID_RANGE")


@pytest.mark.asyncio
async def test_retry_after_blocks_immediate_retry():
    portal = Portal(Authentication({}))
    await portal.client.aclose()
    calls = []

    def cooldown(request):
        calls.append(request.url)
        return httpx.Response(429, headers={"Retry-After": "30"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(cooldown)) as client:
        portal.client = client
        for _ in range(2):
            with pytest.raises(CoursesError, match="RATE_LIMITED"):
                await portal.fetch(ROOT, ROOT)
        assert len(calls) == 1


@pytest.mark.asyncio
async def test_heading_and_page_continuation():
    raw = (
        "<title>Syllabus</title><main><h1>Start</h1><h2 id='week'>Week 1</h2>"
        "<p>" + "a" * 16500 + "</p><h2>Week 2</h2><p>Stop</p></main>"
    ).encode()
    doc = Document(ROOT + "index.html", raw, "text/html", len(raw))
    site = Materials(
        SimpleNamespace(auth=Authentication({}), fetch=AsyncMock(return_value=doc))
    )
    site.home = AsyncMock(return_value=ROOT)
    first = await site.read("X", "B232", "", "week", 0, None)
    second = await site.read(
        "X", "B232", first["source"], "week", first["next_offset"], None
    )
    assert first["source"] == doc.url and first["text"].startswith("## Week 1")
    assert second["next_offset"] is None and second["text"].rstrip().endswith("a")


@pytest.mark.asyncio
async def test_course_search_finds_page_text_after_inaccessible_links(monkeypatch):
    auth = Authentication({"COURSES_OAUTH_ACCESS_TOKEN": "fixture"})
    portal = Portal(auth)
    await portal.client.aclose()
    sign_in = AsyncMock()
    monkeypatch.setattr(auth, "sign_in", sign_in)
    calls = []

    def respond(request):
        calls.append(str(request.url))
        path = request.url.path
        if path.endswith("/old.html"):
            return httpx.Response(404)
        if path.endswith("/restricted.html"):
            return httpx.Response(303, headers={"Location": IDP + "/login.html"})
        if path.endswith("/week/"):
            return httpx.Response(302, headers={"Location": "index.html"})
        if path.endswith("/week/index.html"):
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html"},
                text="<main><h1>Week 1</h1><p>Počítačová grafika</p></main>",
            )
        assert str(request.url) == ROOT
        return httpx.Response(
            200,
            headers={"Content-Type": "text/html"},
            text="""<header><nav><a href="other/">Other</a></nav></header>
            <div id="sidebar"><a href="old.html">Old</a>
            <a href="restricted.html">Restricted</a>
            <a href="week/">Week 1</a><a href="week/index.html">Week 1</a></div>
            <div id="content"><h1>Overview</h1><a href="https://example.org/">External</a></div>""",
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        portal.client = client
        site = Materials(portal)
        site.home = AsyncMock(return_value=ROOT)
        result = await site.search_content(
            "BI-DEMO", "B232", "  pocitacova  grafika ", 0, context()
        )
        assert result["complete"] is False
        assert result["results"] == [
            {
                "title": "Week 1",
                "url": ROOT + "week/index.html",
                "snippet": "Week 1 Počítačová grafika",
            }
        ]
        sign_in.assert_not_awaited()
        assert calls.count(ROOT + "week/index.html") == 1
        assert ROOT + "other/" not in calls
        page = await site.read(
            "BI-DEMO", "B232", result["results"][0]["url"], "", 0, context()
        )
        assert "Počítačová grafika" in page["text"]
        with pytest.raises(CoursesError, match="INVALID_QUERY"):
            await site.search_content("BI-DEMO", "B232", " ", 0, context())


def test_heading_extraction_ignores_code_block_comments():
    md = (
        "# Top\n\n## Setup\n\n```python\n# not a heading\nx = 1\n```\n\n"
        "Still inside setup.\n\n## Next\n\nDone.\n"
    )
    section = extract_heading_section(md, "Setup")
    assert section is not None
    assert "# not a heading" in section
    assert "Still inside setup." in section
    assert "## Next" not in section


@pytest.mark.asyncio
async def test_szz_portal_entries_in_all_catalogue():
    portal = SimpleNamespace(
        auth=Authentication({}),
        fetch=AsyncMock(
            return_value=Document(
                ORIGIN + "/data/courses-all.json",
                b'{"semester": "B261", "courses": {"BI-X": {"nameCs": "Test", "homepage": "https://courses.fit.cvut.cz/BI-X/"}}}',
                "application/json",
                120,
            )
        ),
    )
    site = Materials(portal)
    found = await site.find("SZZ", "all", None, None, 0)
    assert found["results"][0]["code"] == "SZZ"
    assert found["results"][0]["homepage"] == ORIGIN + "/SZZ/"
    assert await site.home("all", "SFE") == ORIGIN + "/SFE/"


@pytest.mark.asyncio
async def test_protected_url_skips_redundant_anonymous_fetch_while_public_stays_anonymous():
    auth = Authentication({"COURSES_OAUTH_ACCESS_TOKEN": "fixture"})
    portal = Portal(auth)
    await portal.client.aclose()
    seen = []

    def respond(request):
        cookie = request.headers.get("cookie")
        seen.append((request.method, request.url.path, bool(cookie)))
        if request.url.path.endswith("/public.html"):
            return httpx.Response(200, text="public")
        if not cookie:
            return httpx.Response(303, headers={"location": IDP + "/login.html"})
        return httpx.Response(200, text="ok")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        portal.client = client
        await portal.fetch(ROOT + "a.html", ROOT, context(), method="HEAD")
        await portal.fetch(ROOT + "a.html", ROOT, context(), method="GET")
        await portal.fetch(ROOT + "public.html", ROOT, context(), method="GET")
    # First fetch tried anonymous then cookie; second fetch of same URL went straight with cookie;
    # sibling public URL still went anonymously without leaking the cookie.
    assert seen == [
        ("HEAD", "/BI-DEMO/@B232/a.html", False),
        ("HEAD", "/BI-DEMO/@B232/a.html", True),
        ("GET", "/BI-DEMO/@B232/a.html", True),
        ("GET", "/BI-DEMO/@B232/public.html", False),
    ]


@pytest.mark.asyncio
async def test_search_pagination_reuses_crawl_cache():
    calls = 0

    def respond(request):
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            headers={"Content-Type": "text/html"},
            text="<main><h1>Intro</h1><p>Security topic</p></main>",
        )

    portal = Portal(Authentication({}))
    await portal.client.aclose()
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        portal.client = client
        site = Materials(portal)
        site.home = AsyncMock(return_value=ROOT)
        r1 = await site.search_content("BI-DEMO", "B232", "security", 0, context())
        r2 = await site.search_content("BI-DEMO", "B232", "intro", 0, context())
        assert len(r1["results"]) == 1 and len(r2["results"]) == 1
        assert calls == 1


async def make_download_site(content):
    def respond(request):
        if request.url.path.endswith("/task%201.zip") or request.url.path.endswith(
            "/task 1.zip"
        ):
            return httpx.Response(
                200, headers={"Content-Type": "application/zip"}, content=content
            )
        return httpx.Response(404)

    portal = Portal(Authentication({}))
    await portal.client.aclose()
    portal.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    site = Materials(portal)
    site.home = AsyncMock(return_value=ROOT)
    url = ROOT + "task%201.zip"
    site.refs[ROOT] = {url: "attachment"}
    return site, url


@pytest.mark.asyncio
async def test_download_asks_once_per_folder_and_stays_inside(tmp_path):
    site, url = await make_download_site(b"PK\x03\x04zip")
    downloads = Downloads()
    ctx = context()
    args = (site, downloads, "BI-DEMO", "B232", url)
    try:
        saved = await download(*args, str(tmp_path), "", False, ctx)
        assert saved["filename"] == "task 1.zip" and saved["overwritten"] is False
        assert (tmp_path / "task 1.zip").read_bytes() == b"PK\x03\x04zip"
        # The same folder and its subfolders do not ask again.
        await download(*args, str(tmp_path / "sub" / "deep"), "copy.zip", False, ctx)
        assert (tmp_path / "sub" / "deep" / "copy.zip").exists()
        ctx.elicit.assert_awaited_once()
        assert str(tmp_path) in ctx.elicit.await_args.args[0]

        with pytest.raises(CoursesError, match="FILE_EXISTS"):
            await download(*args, str(tmp_path), "", False, ctx)
        assert (await download(*args, str(tmp_path), "", True, ctx))["overwritten"]
        for bad in ("../escape.zip", "a/b.zip", "..", "a\\b.zip"):
            with pytest.raises(CoursesError, match="INVALID_FILENAME"):
                await download(*args, str(tmp_path), bad, False, ctx)
        (tmp_path / "link.zip").symlink_to(tmp_path.parent / "elsewhere.zip")
        with pytest.raises(CoursesError, match="INVALID_FILENAME"):
            await download(*args, str(tmp_path), "link.zip", True, ctx)
        assert not (tmp_path.parent / "elsewhere.zip").exists()
        with pytest.raises(CoursesError, match="INVALID_DIRECTORY"):
            await download(*args, "relative/folder", "", False, ctx)

        # A symlinked subfolder resolving outside the approved folder asks again.
        outside = tmp_path.parent / (tmp_path.name + "-outside")
        (tmp_path / "jump").symlink_to(outside, target_is_directory=True)
        declining = context("decline")
        for _ in range(2):
            with pytest.raises(CoursesError, match="DOWNLOAD_DECLINED"):
                await download(*args, str(tmp_path / "jump"), "", False, declining)
        declining.elicit.assert_awaited_once()
        assert not outside.exists()
        assert sorted(p.name for p in tmp_path.iterdir()) == [
            "jump",
            "link.zip",
            "sub",
            "task 1.zip",
        ]
    finally:
        await site.portal.client.aclose()


@pytest.mark.asyncio
async def test_download_allows_larger_files_than_reading_tools(tmp_path, monkeypatch):
    monkeypatch.setattr("fit_courses.materials.MAX_FILE", 4)
    monkeypatch.setattr("fit_courses.materials.MAX_DOWNLOAD", 8)
    site, url = await make_download_site(b"123456")
    args = (site, Downloads(tmp_path), "BI-DEMO", "B232", url, "")
    try:
        saved = await download(*args, "", False, context())
        assert saved["bytes"] == 6
        assert (tmp_path / "task 1.zip").read_bytes() == b"123456"
        # The saved file is not cached, so the reading limit still applies.
        with pytest.raises(CoursesError, match="TOO_LARGE"):
            await site._fetch_attachment_doc(ROOT, url, context(), force_full=True)
        monkeypatch.setattr("fit_courses.materials.MAX_DOWNLOAD", 5)
        with pytest.raises(CoursesError, match="TOO_LARGE"):
            await download(*args, "big.zip", False, context())
        assert not (tmp_path / "big.zip").exists()
    finally:
        await site.portal.client.aclose()


@pytest.mark.asyncio
async def test_download_preapproved_folder_and_clients_without_prompts(tmp_path):
    site, url = await make_download_site(b"data")
    no_prompts = SimpleNamespace(
        session=SimpleNamespace(
            client_params=SimpleNamespace(
                capabilities=SimpleNamespace(elicitation=None)
            )
        )
    )
    try:
        with pytest.raises(CoursesError, match="DOWNLOAD_NOT_APPROVED"):
            await download(
                site,
                Downloads(),
                "BI-DEMO",
                "B232",
                url,
                str(tmp_path),
                "",
                False,
                no_prompts,
            )
        with pytest.raises(CoursesError, match="DOWNLOAD_DIR_REQUIRED"):
            await download(
                site, Downloads(), "BI-DEMO", "B232", url, "", "", False, no_prompts
            )
        preapproved = Downloads(str(tmp_path))
        saved = await download(
            site, preapproved, "BI-DEMO", "B232", url, "", "", False, no_prompts
        )
        assert saved["path"] == str(tmp_path.resolve() / "task 1.zip")
        with pytest.raises(CoursesError, match="UNKNOWN_REFERENCE"):
            await download(
                site,
                preapproved,
                "BI-DEMO",
                "B232",
                ROOT + "other.zip",
                "",
                "",
                False,
                no_prompts,
            )
        with pytest.raises(CoursesError):
            Downloads("relative")
    finally:
        await site.portal.client.aclose()


@pytest.mark.asyncio
async def test_list_attachments_from_crawled_pages():
    pages = {
        ROOT: """<nav id="nav"><a href="week/">Week</a><a href="syllabus.pdf">Syllabus</a></nav>
            <main><h1>Overview</h1><a href="https://example.org/x.pdf">External</a></main>""",
        ROOT + "week/": """<main><h1>Week 1</h1><a href="slides%201.pdf">Slides</a>
            <a href="../task.zip">Task</a><a href="../syllabus.pdf#page=2">Again</a></main>""",
    }

    def respond(request):
        text = pages.get(str(request.url))
        if text is None:
            return httpx.Response(404)
        return httpx.Response(200, headers={"Content-Type": "text/html"}, text=text)

    portal = Portal(Authentication({}))
    await portal.client.aclose()
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        portal.client = client
        site = Materials(portal)
        site.home = AsyncMock(return_value=ROOT)
        result = await site.list_attachments("BI-DEMO", "B232", "", "", 0, context())
        assert result["complete"] is True and result["next_cursor"] is None
        by_url = {row["url"]: row for row in result["results"]}
        assert set(by_url) == {
            ROOT + "syllabus.pdf",
            ROOT + "week/slides%201.pdf",
            ROOT + "task.zip",
        }
        assert by_url[ROOT + "week/slides%201.pdf"] == {
            "title": "Slides",
            "url": ROOT + "week/slides%201.pdf",
            "filename": "slides 1.pdf",
            "found_on": {"title": "Week 1", "url": ROOT + "week/"},
        }
        assert by_url[ROOT + "syllabus.pdf"]["found_on"]["url"] == ROOT
        pdfs = await site.list_attachments("BI-DEMO", "B232", "", ".PDF", 0, context())
        assert {r["filename"] for r in pdfs["results"]} == {
            "syllabus.pdf",
            "slides 1.pdf",
        }
        task = await site.list_attachments("BI-DEMO", "B232", "task", "", 0, context())
        assert [r["filename"] for r in task["results"]] == ["task.zip"]
        # Listed attachments are discovered references, so get_attachment accepts them.
        assert await site.reference(
            "all", "BI-DEMO", ROOT + "task.zip", "attachment"
        ) == (ROOT, ROOT + "task.zip")


def text_pdf(*pages):
    """Build a tiny PDF whose pages contain the given Helvetica text lines."""
    count = len(pages)
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids ["
        + b" ".join(b"%d 0 R" % (4 + 2 * i) for i in range(count))
        + b"] /Count %d >>" % count,
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for i, text in enumerate(pages):
        stream = b"BT /F1 12 Tf 20 100 Td (" + text.encode("latin-1") + b") Tj ET"
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200] "
            b"/Resources << /Font << /F1 3 0 R >> >> /Contents %d 0 R >>" % (5 + 2 * i)
        )
        objects.append(
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream"
        )
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref,
    )
    return bytes(out)


@pytest.mark.asyncio
async def test_search_attachments_finds_pdf_pages_and_code(monkeypatch):
    from fit_courses import attachment_search

    files = {
        ROOT + "lecture.pdf": (
            "application/pdf",
            text_pdf("Introduction to graphs", "Dijkstra shortest paths", "Summary"),
        ),
        ROOT + "lab/solution.py": ("text/x-python", b"# Dijkstra with a binary heap\n"),
        ROOT + "lab/data.zip": ("application/zip", b"PK\x03\x04 Dijkstra"),
        ROOT + "broken.pdf": ("application/pdf", b"%PDF-1.4 not really"),
    }
    homepage = """<main><h1>Overview</h1><a href="lecture.pdf">Lecture 1</a>
        <a href="lab/">Lab</a><a href="broken.pdf">Broken</a></main>"""
    lab = """<main><h1>Lab</h1><a href="solution.py">Solution</a>
        <a href="data.zip">Data</a></main>"""
    fetched = []

    def respond(request):
        url = str(request.url)
        fetched.append(url)
        if url == ROOT:
            return httpx.Response(
                200, headers={"Content-Type": "text/html"}, text=homepage
            )
        if url == ROOT + "lab/":
            return httpx.Response(200, headers={"Content-Type": "text/html"}, text=lab)
        if url in files:
            media, content = files[url]
            return httpx.Response(200, headers={"Content-Type": media}, content=content)
        return httpx.Response(404)

    portal = Portal(Authentication({}))
    await portal.client.aclose()
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        portal.client = client
        site = Materials(portal)
        site.home = AsyncMock(return_value=ROOT)
        index = attachment_search.AttachmentIndex(site)

        result = await index.search("BI-DEMO", "B232", "  DIJKSTRA ", "", 0, context())
        hits = {(r["filename"], tuple(r["matching_pages"])) for r in result["results"]}
        assert hits == {("lecture.pdf", (2,)), ("solution.py", (None,))}
        assert result["files_searched"] == 2 and result["files_failed"] == 1
        assert result["files_pending"] == 0 and result["complete"] is False
        assert ROOT + "lab/data.zip" not in fetched
        pdf_hit = next(r for r in result["results"] if r["filename"] == "lecture.pdf")
        assert pdf_hit["pages"][0]["label"] == "2"
        assert "Dijkstra shortest paths" in pdf_hit["pages"][0]["snippet"]
        assert pdf_hit["found_on"] == {"title": "Overview", "url": ROOT}

        # The second search reuses extracted text without downloading again.
        before = len(fetched)
        only_pdf = await index.search("BI-DEMO", "B232", "summary", "pdf", 0, context())
        assert [(r["filename"], r["matching_pages"]) for r in only_pdf["results"]] == [
            ("lecture.pdf", [3])
        ]
        assert len(fetched) == before
        # Hits are discovered references that get_attachment accepts.
        page = await site.attachment(
            "BI-DEMO", "B232", pdf_hit["url"], 2, 2, 0, context()
        )
        assert "Dijkstra" in page["pages"][0]["text"]
        with pytest.raises(CoursesError, match="INVALID_QUERY"):
            await index.search("BI-DEMO", "B232", " ", "", 0, context())


@pytest.mark.asyncio
async def test_search_attachments_spreads_work_across_calls(monkeypatch):
    from fit_courses import attachment_search

    monkeypatch.setattr(attachment_search, "MAX_NEW_FILES_PER_CALL", 2)
    links = "".join(f'<a href="n{i}.txt">Note {i}</a>' for i in range(5))

    def respond(request):
        url = str(request.url)
        if url == ROOT:
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html"},
                text=f"<main><h1>H</h1>{links}</main>",
            )
        return httpx.Response(
            200, headers={"Content-Type": "text/plain"}, text="needle " + url
        )

    portal = Portal(Authentication({}))
    await portal.client.aclose()
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        portal.client = client
        site = Materials(portal)
        site.home = AsyncMock(return_value=ROOT)
        index = attachment_search.AttachmentIndex(site)
        pending = []
        for _ in range(3):
            result = await index.search("BI-DEMO", "B232", "needle", "", 0, context())
            pending.append(result["files_pending"])
        assert pending == [3, 1, 0]
        assert result["complete"] is True and len(result["results"]) == 5


@pytest.mark.asyncio
async def test_attachment_pdf_cache_text_file_and_image_render():
    writer = PdfWriter()
    for _ in range(3):
        writer.add_blank_page(width=200, height=150)
    pdf_buf = io.BytesIO()
    writer.write(pdf_buf)
    pdf_bytes = pdf_buf.getvalue()
    json_bytes = b'{"news": ["exam on monday"]}'
    bin_bytes = b"\x89PNG\r\n\x1a\n\x00\x00"
    pdf_fetches = 0

    def respond(request):
        nonlocal pdf_fetches
        path = request.url.path
        if path.endswith("/slides.pdf"):
            pdf_fetches += 1
            return httpx.Response(
                200, headers={"Content-Type": "application/pdf"}, content=pdf_bytes
            )
        if path.endswith("/news.json"):
            if request.method == "HEAD":
                return httpx.Response(
                    200,
                    headers={
                        "Content-Type": "application/json",
                        "Content-Length": str(len(json_bytes)),
                    },
                )
            return httpx.Response(
                200, headers={"Content-Type": "application/json"}, content=json_bytes
            )
        if path.endswith("/archive.zip"):
            return httpx.Response(
                200,
                headers={
                    "Content-Type": "application/zip",
                    "Content-Length": str(len(bin_bytes)),
                },
            )
        return httpx.Response(404)

    portal = Portal(Authentication({}))
    await portal.client.aclose()
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        portal.client = client
        site = Materials(portal)
        site.home = AsyncMock(return_value=ROOT)
        site.refs[ROOT] = {
            ROOT + "slides.pdf": "attachment",
            ROOT + "news.json": "attachment",
            ROOT + "archive.zip": "attachment",
        }
        # Two paginated PDF calls + image render should fetch the PDF only ONCE.
        p1 = await site.attachment(
            "BI-DEMO", "B232", ROOT + "slides.pdf", 1, 1, 0, context()
        )
        p2 = await site.attachment(
            "BI-DEMO", "B232", ROOT + "slides.pdf", 2, 3, 0, context()
        )
        assert p1["total_pages"] == 3 and len(p2["pages"]) == 2
        assert p1["pages"][0]["image_count"] == 0
        meta, jpeg = await site.attachment_image(
            "BI-DEMO", "B232", ROOT + "slides.pdf", 2, 100, context()
        )
        assert meta["page"] == 2 and meta["total_pages"] == 3
        assert jpeg.startswith(b"\xff\xd8")
        assert pdf_fetches == 1

        # Text/JSON attachment returns bounded text content.
        js = await site.attachment(
            "BI-DEMO", "B232", ROOT + "news.json", 1, None, 0, context()
        )
        assert '"exam on monday"' in js["text"] and js["next_offset"] is None

        # Binary non-PDF attachment returns metadata only (no text key).
        zp = await site.attachment(
            "BI-DEMO", "B232", ROOT + "archive.zip", 1, None, 0, context()
        )
        assert "text" not in zp and zp["media_type"] == "application/zip"

        # Out-of-range page for image render fails cleanly.
        with pytest.raises(CoursesError, match="INVALID_RANGE"):
            await site.attachment_image(
                "BI-DEMO", "B232", ROOT + "slides.pdf", 9, 100, context()
            )


@pytest.mark.asyncio
async def test_server_exposes_read_only_tool_annotations():
    server = create_server({})
    tools = await server.list_tools()
    by_name = {t.name: t for t in tools}
    assert "get_attachment_image" in by_name
    for tool in tools:
        assert tool.annotations is not None
        if tool.name == "download_attachment":
            assert tool.annotations.readOnlyHint is False
            continue
        assert tool.annotations.readOnlyHint is True
        assert tool.annotations.destructiveHint is False


@pytest.mark.asyncio
async def test_http_semester_discovery_bundle_and_head_gap_fill():
    seen = []

    def respond(request):
        seen.append((request.method, str(request.url)))
        path = request.url.path
        if path == "/":
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html"},
                text=(
                    '<script src="./assets/index-abc.js"></script>'
                    '<script src="https://evil.example/evil.js"></script>'
                ),
            )
        if path == "/assets/index-abc.js":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/javascript"},
                text="const s=[`B222`,`B231`,`B232`];",
            )
        if request.method == "HEAD" and path == "/data/courses-B241.json":
            return httpx.Response(200, headers={"Content-Type": "application/json"})
        if request.method == "HEAD" and path == "/data/courses-B242.json":
            return httpx.Response(200, headers={"Content-Type": "text/html"})
        if request.method == "HEAD" and path == "/data/courses-B251.json":
            return httpx.Response(200, headers={"Content-Type": "application/json"})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        found = await auth_module.http_semesters("B251", client=client)
    assert found == ["B251", "B241", "B232", "B231", "B222"]
    assert all("evil.example" not in url for _, url in seen)


@pytest.mark.asyncio
async def test_semesters_falls_back_to_optional_browser_or_incomplete(monkeypatch):
    monkeypatch.setattr(
        auth_module,
        "http_semesters",
        AsyncMock(side_effect=CoursesError("SNAPSHOTS_UNAVAILABLE: down")),
    )
    monkeypatch.setattr(
        auth_module, "browser_semesters", AsyncMock(return_value=["B232", "B231"])
    )
    assert await auth_module.semesters("B232") == ["B232", "B231"]

    monkeypatch.setattr(
        auth_module,
        "browser_semesters",
        AsyncMock(side_effect=auth_module.BrowserUnavailable("missing")),
    )
    portal = SimpleNamespace(
        auth=Authentication({}),
        client=None,
        fetch=AsyncMock(
            return_value=Document(
                ORIGIN + "/data/courses-all.json",
                b'{"semester": "B261", "courses": {}}',
                "application/json",
                40,
            )
        ),
    )
    site = Materials(portal)
    snap = await site.snapshots()
    assert snap == {
        "default": "all",
        "current_semester": "B261",
        "archives": [],
        "complete": False,
    }


@pytest.mark.asyncio
async def test_http_login_success_and_cookie_isolation():
    def respond(request):
        host = request.url.host
        path = request.url.path
        cookie = request.headers.get("cookie", "")
        if host == "courses.fit.cvut.cz":
            assert "JSESSIONID" not in cookie
            if request.method == "POST" and path == "/_oauth/login":
                return httpx.Response(
                    303,
                    headers={
                        "Location": f"{IDP}/oauth/authorize?client_id=c&state=st1",
                        "Set-Cookie": "oauth_state=st1; Path=/; Secure",
                    },
                )
            if request.method == "GET" and path == "/_oauth/callback":
                assert "oauth_state=st1" in cookie
                return httpx.Response(
                    303,
                    headers=[
                        ("Location", ORIGIN + "/"),
                        (
                            "Set-Cookie",
                            "oauth_access_token=acc-123; Domain=courses.fit.cvut.cz; Path=/; Secure",
                        ),
                        (
                            "Set-Cookie",
                            "oauth_refresh_token=ref-456; Domain=courses.fit.cvut.cz; Path=/; Secure",
                        ),
                    ],
                )
            if request.method == "GET" and path == "/":
                return httpx.Response(200, text="ok")
        elif host == "auth.fit.cvut.cz":
            assert "oauth_state" not in cookie
            assert "oauth_access_token" not in cookie
            if request.method == "GET" and path == "/oauth/authorize":
                if "JSESSIONID=authed" in cookie:
                    return httpx.Response(
                        302,
                        headers={
                            "Location": f"{ORIGIN}/_oauth/callback?code=ok&state=st1"
                        },
                    )
                return httpx.Response(
                    302,
                    headers={
                        "Location": "/login.html",
                        "Set-Cookie": "JSESSIONID=init; Path=/; Secure",
                    },
                )
            if request.method == "GET" and path == "/login.html":
                assert "JSESSIONID=init" in cookie
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/html"},
                    text=(
                        '<form action="/login.do" method="post">'
                        '<input type="hidden" name="csrf" value="tok">'
                        '<input type="text" name="j_username">'
                        '<input type="password" name="j_password">'
                        '<button type="submit">Login</button></form>'
                    ),
                )
            if request.method == "POST" and path == "/login.do":
                assert "JSESSIONID=init" in cookie
                body = request.content.decode()
                assert "j_username=alice" in body and "j_password=secret" in body
                assert "csrf=tok" in body
                return httpx.Response(
                    302,
                    headers={
                        "Location": "/oauth/authorize?client_id=c&state=st1",
                        "Set-Cookie": "JSESSIONID=authed; Path=/; Secure",
                    },
                )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        access, refresh = await auth_module.http_login("alice", "secret", client=client)
    assert access == "acc-123" and refresh == "ref-456"


@pytest.mark.asyncio
async def test_http_login_bad_credentials_mfa_and_invalid_origins():
    # 1. Bad credentials -> AUTH_FAILED
    def bad_creds(request):
        if request.url.path == "/_oauth/login":
            return httpx.Response(303, headers={"Location": f"{IDP}/login.html"})
        if request.method == "GET" and request.url.path == "/login.html":
            return httpx.Response(
                200,
                text='<form action="/login.do" method="post"><input name="j_username"><input name="j_password"></form>',
            )
        if request.method == "POST" and request.url.path == "/login.do":
            return httpx.Response(
                302, headers={"Location": "/login.html?authentication_error=true"}
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(bad_creds)) as client:
        with pytest.raises(CoursesError, match="AUTH_FAILED"):
            await auth_module.http_login("alice", "wrong", client=client)

    # 2. MFA / unexpected step on auth.fit.cvut.cz -> InteractiveAuthRequired
    def mfa_step(request):
        if request.url.path == "/_oauth/login":
            return httpx.Response(303, headers={"Location": f"{IDP}/login.html"})
        if request.method == "GET" and request.url.path == "/login.html":
            return httpx.Response(
                200,
                text='<form action="/login.do" method="post"><input name="j_username"><input name="j_password"></form>',
            )
        if request.method == "POST" and request.url.path == "/login.do":
            return httpx.Response(302, headers={"Location": "/mfa.html"})
        if request.url.path == "/mfa.html":
            return httpx.Response(
                200, text="<form action='/mfa' method='post'><input name='otp'></form>"
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(mfa_step)) as client:
        with pytest.raises(auth_module.InteractiveAuthRequired):
            await auth_module.http_login("alice", "secret", client=client)

    # 3. Evil redirect or evil form action -> AUTH_FAILED before posting credentials
    def evil_redirect(request):
        return httpx.Response(302, headers={"Location": "https://evil.example/steal"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(evil_redirect)
    ) as client:
        with pytest.raises(CoursesError, match="AUTH_FAILED"):
            await auth_module.http_login("alice", "secret", client=client)

    def evil_form(request):
        if request.url.path == "/_oauth/login":
            return httpx.Response(303, headers={"Location": f"{IDP}/login.html"})
        return httpx.Response(
            200,
            text='<form action="https://evil.example/steal" method="post"><input name="j_username"><input name="j_password"></form>',
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(evil_form)) as client:
        with pytest.raises(CoursesError, match="AUTH_FAILED"):
            await auth_module.http_login("alice", "secret", client=client)


@pytest.mark.asyncio
async def test_in_memory_refresh_respects_renewal_consent(monkeypatch):
    auth = Authentication({"COURSES_USERNAME": "alice", "COURSES_PASSWORD": "secret"})
    ctx = context("accept")
    monkeypatch.setattr(
        auth_module, "http_login", AsyncMock(return_value=("acc1", "ref1"))
    )
    refresh = AsyncMock(return_value=("acc2", "ref2"))
    monkeypatch.setattr(auth_module, "http_refresh", refresh)

    # Initial sign-in uses http_login and captures refresh_token in memory.
    await auth.sign_in(ctx, 0, target_url=ROOT + "index.html")
    assert auth.token == "acc1" and auth.refresh_token == "ref1"
    ctx.elicit.assert_not_awaited()

    # Later expiry asks renewal consent, then uses http_refresh without re-posting credentials.
    await auth.sign_in(ctx, 1, target_url=ROOT + "index.html")
    ctx.elicit.assert_awaited_once()
    refresh.assert_awaited_once_with("ref1", ROOT + "index.html")
    assert auth.token == "acc2" and auth.refresh_token == "ref2"
    assert auth_module.http_login.await_count == 1


@pytest.mark.asyncio
async def test_no_playwright_and_optional_browser_fallback(monkeypatch):
    # Simulate Playwright not installed (ImportError path).
    monkeypatch.setattr(auth_module, "_load_playwright", lambda: (None, None))
    monkeypatch.setattr(auth_module, "display_available", lambda: True)

    with pytest.raises(CoursesError, match=r"INTERACTION_REQUIRED.*\.\[browser\]"):
        await auth_module.browser_login(None, None)

    no_elicit_ctx = SimpleNamespace(
        session=SimpleNamespace(
            client_params=SimpleNamespace(
                capabilities=SimpleNamespace(elicitation=None)
            )
        )
    )
    with pytest.raises(CoursesError, match=r"INTERACTION_REQUIRED.*\.\[browser\]"):
        await auth_module.ask_renewal(no_elicit_ctx)

    # InteractiveAuthRequired without Playwright -> actionable INTERACTION_REQUIRED.
    auth = Authentication({"COURSES_USERNAME": "alice", "COURSES_PASSWORD": "secret"})
    monkeypatch.setattr(
        auth_module,
        "http_login",
        AsyncMock(side_effect=auth_module.InteractiveAuthRequired("MFA required.")),
    )
    with pytest.raises(CoursesError, match=r"INTERACTION_REQUIRED.*\.\[browser\]"):
        await auth.sign_in(context(), 0)

    # With optional Playwright available -> falls back to browser_login.
    auth2 = Authentication({"COURSES_USERNAME": "alice", "COURSES_PASSWORD": "secret"})
    monkeypatch.setattr(auth_module, "_load_playwright", lambda: (object(), Exception))
    fallback = AsyncMock(return_value=("browser-tok", "browser-ref"))
    monkeypatch.setattr(auth_module, "browser_login", fallback)
    await auth2.sign_in(context(), 0)
    fallback.assert_awaited_once_with("alice", "secret")
    assert auth2.token == "browser-tok" and auth2.refresh_token == "browser-ref"


@pytest.mark.asyncio
async def test_search_limits_identity_and_pagination(monkeypatch):
    import time

    from fit_courses import attachment_search as search

    portal = SimpleNamespace(auth=Authentication({}), retry_at=0)
    site = Materials(portal)
    site.home = AsyncMock(return_value=ROOT)
    rows = [
        {
            "url": ROOT + f"{i}.txt",
            "title": "file",
            "filename": f"{i}.txt",
            "found_on": {},
        }
        for i in range(21)
    ]
    site.course_index = AsyncMock(return_value=([], rows, True))
    index = search.AttachmentIndex(site)
    entry = {
        "pages": [{"text": "needle", "page": None, "label": None}],
        "truncated": True,
    }
    index._extract = AsyncMock(return_value=entry)

    async def run(cursor=0):
        return await index.search("BI-DEMO", "B232", "needle", "", cursor, context())

    first = await run()
    assert first["files_truncated"] == 21 and not first["complete"]
    assert first["next_cursor"] == 20
    assert len((await run(20))["results"]) == 1
    assert site.course_index.await_args.kwargs["allow_sign_in"] is False
    monkeypatch.setattr(search, "INDEX_BYTES", index.size // 2)
    index.clear()
    assert (await run())["cache_limited"]
    assert 0 < index.size <= search.INDEX_BYTES
    site.course_index.return_value = ([], [], True)
    monkeypatch.setattr(
        search, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + 901)
    )
    await run()
    assert index.size == 0 and not index.texts
    monkeypatch.setattr(search, "time", time)
    site.course_index.return_value = ([], rows[:1], True)
    portal.retry_at = time.monotonic() + 30
    index._extract.side_effect = CoursesError("RATE_LIMITED: Retry later.")
    result = await run()
    assert result["rate_limited"] and result["retry_after_seconds"] > 0
    assert result["files_pending"] == 1 and not result["complete"]

    async def changed(*args):
        portal.auth.generation += 1
        return entry

    index._extract.side_effect = changed
    with pytest.raises(CoursesError, match="IDENTITY_CHANGED"):
        await run()
    assert not index.texts


@pytest.mark.asyncio
async def test_download_atomic_publish_and_private_unicode_file(tmp_path, monkeypatch):
    import os

    folder = tmp_path.resolve()
    downloads = Downloads(str(folder))
    name = "ě" * 120 + ".pdf"
    target = folder / name
    original = os.link

    def concurrent_create(*args, **kwargs):
        target.write_bytes(b"other writer")
        original(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "link", concurrent_create)
        with pytest.raises(FileExistsError):
            downloads.write(folder, name, b"download", False)
    assert target.read_bytes() == b"other writer"
    assert list(folder.iterdir()) == [target]
    target.unlink()
    downloads.write(folder, name, b"download", False)
    assert target.stat().st_mode & 0o077 == 0
    assert target.read_bytes() == b"download"


def test_download_rechecks_folder_before_creation(tmp_path):
    base = tmp_path.resolve()
    approved = base / "approved"
    approved.mkdir()
    downloads = Downloads(str(approved))
    folder = downloads.folder(str(approved / "sub" / "new"))
    outside = base / "outside"
    outside.mkdir()
    (approved / "sub").symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        downloads.write(folder, "file", b"content", False)
    assert not list(outside.iterdir())


@pytest.mark.asyncio
async def test_download_overwrite_needs_separate_approval(tmp_path):
    site, url = await make_download_site(b"replacement")
    target = tmp_path / "existing.zip"
    target.write_bytes(b"original")
    args = (
        site,
        Downloads(str(tmp_path)),
        "BI-DEMO",
        "B232",
        url,
        "",
        target.name,
        True,
    )
    try:
        with pytest.raises(CoursesError, match="OVERWRITE_DECLINED"):
            await download(*args, context("decline"))
        with pytest.raises(CoursesError, match="OVERWRITE_NOT_APPROVED"):
            await download(*args, None)
        assert target.read_bytes() == b"original"
        ctx = context()
        for _ in range(2):
            assert (await download(*args, ctx))["overwritten"]
        assert ctx.elicit.await_count == 2
        assert target.read_bytes() == b"replacement"
    finally:
        await site.portal.client.aclose()
