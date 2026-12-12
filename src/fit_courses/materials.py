import asyncio
import json
import mimetypes
import posixpath
import re
import shutil
import sys
import time
import unicodedata
from collections import OrderedDict, deque
from urllib.parse import unquote, urldefrag, urljoin, urlsplit

from bs4 import BeautifulSoup
from markdownify import markdownify

from .auth import ORIGIN, CoursesError, semesters
from .http import DOWNLOAD_SECONDS, MAX_DOWNLOAD, MAX_FILE, local, within
from .pdf import MAX_PAGES_PER_CALL, apply_limits

MAX_TEXT_FILE = 1 * 1024**2
MAX_ATTACHMENT_CACHE = 32 * 1024**2
MAX_RENDER_BYTES = 5 * 1024**2

PORTAL_SITES = {
    "SZZ": {
        "nameCs": "Státní závěrečné zkoušky",
        "nameEn": "State Final Examinations (Czech)",
        "classesLang": "cs",
        "department": None,
        "season": None,
        "programmeType": None,
        "active": True,
        "homepage": f"{ORIGIN}/SZZ/",
    },
    "SFE": {
        "nameCs": "Státní závěrečné zkoušky (anglicky)",
        "nameEn": "State Final Examinations",
        "classesLang": "en",
        "department": None,
        "season": None,
        "programmeType": None,
        "active": True,
        "homepage": f"{ORIGIN}/SFE/",
    },
}

TEXT_MEDIA_TYPES = {
    "application/json",
    "application/xml",
    "application/javascript",
    "application/x-javascript",
    "application/x-sh",
    "application/x-yaml",
    "application/toml",
    "application/sql",
}

TEXT_EXTENSIONS = {
    ".txt",
    ".md",
    ".markdown",
    ".rst",
    ".csv",
    ".tsv",
    ".json",
    ".yaml",
    ".yml",
    ".toml",
    ".xml",
    ".ini",
    ".cfg",
    ".conf",
    ".py",
    ".c",
    ".cc",
    ".cpp",
    ".cxx",
    ".h",
    ".hpp",
    ".java",
    ".js",
    ".ts",
    ".jsx",
    ".tsx",
    ".go",
    ".rs",
    ".sh",
    ".bash",
    ".zsh",
    ".sql",
    ".mk",
    ".cmake",
    ".tex",
    ".bib",
    ".r",
    ".m",
    ".pl",
    ".rb",
    ".php",
    ".css",
    ".scss",
    ".log",
    ".diff",
    ".patch",
}


def fold(text):
    return "".join(
        c
        for c in unicodedata.normalize("NFKD", text.casefold())
        if not unicodedata.combining(c)
    )


def batch(rows, cursor, limit):
    if cursor < 0:
        raise CoursesError("INVALID_CURSOR: Use a nonnegative cursor.")
    return {
        "results": rows[cursor : cursor + limit],
        "next_cursor": cursor + limit if cursor + limit < len(rows) else None,
    }


def snippet_from_text(text, needle):
    match = fold(text).find(needle)
    if match < 0:
        return None
    # Case folding can expand characters, so locate the match in the original text.
    position = 0
    index = 0
    for index, char in enumerate(text):
        position += len(fold(char))
        if position > match:
            break
    start = max(0, index - 80)
    end = min(len(text), index + 240)
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")


def matching_snippet(main, needle):
    text = " ".join(main.get_text(" ", strip=True).split())
    return snippet_from_text(text, needle)


def extract_heading_section(text, heading):
    """Extract a Markdown heading section while ignoring # comments inside fenced code blocks."""
    lines = text.splitlines(keepends=True)
    target = fold(heading)
    in_fence = None
    start_idx = None
    start_level = None
    end_idx = len(lines)

    for idx, line in enumerate(lines):
        stripped = line.lstrip()
        fence = re.match(r"^(`{3,}|~{3,})", stripped)
        if fence:
            marker = fence.group(1)
            if in_fence is None:
                in_fence = (marker[0], len(marker))
            elif marker[0] == in_fence[0] and len(marker) >= in_fence[1]:
                in_fence = None
            continue
        if in_fence is not None:
            continue
        m = re.match(r"^(#{1,6}) (.+)$", line.rstrip("\r\n"))
        if not m:
            continue
        level = len(m.group(1))
        if start_idx is None:
            if fold(m.group(2).strip()) == target:
                start_idx = idx
                start_level = level
        elif level <= start_level:
            end_idx = idx
            break

    if start_idx is None:
        return None
    return "".join(lines[start_idx:end_idx]).rstrip()


def link_kind(url, root):
    if not within(url, root):
        return "link"
    ext = posixpath.splitext(urlsplit(url).path)[1].lower()
    return "page" if ext in ("", ".html", ".htm", ".xhtml") else "attachment"


def is_text_attachment(url, media_type):
    ext = posixpath.splitext(urlsplit(url).path)[1].lower()
    if media_type and (
        media_type.startswith("text/") or media_type in TEXT_MEDIA_TYPES
    ):
        return True
    return ext in TEXT_EXTENSIONS


def parse(doc, root):
    if doc.media_type not in ("text/html", "application/xhtml+xml"):
        raise CoursesError("UNSUPPORTED_PAGE: The link did not return HTML.")
    soup = BeautifulSoup(doc.content, "html.parser", from_encoding="utf-8")
    title = soup.title.get_text(" ", strip=True) if soup.title else doc.url
    for node in soup.select(
        "script, style, svg, .hidden, [hidden], .anchor, .nav-link, .display-menu"
    ):
        node.decompose()
    nav = (
        soup.select_one("nav#nav, nav.site-nav, nav.md-nav--primary")
        or soup.select_one("#sidebar, .sidebar")
        or soup.select_one("nav")
    )
    main = (
        soup.select_one("article.md-content__inner")
        or soup.select_one("main")
        or soup.select_one("article, #content, .main-content")
        or soup.body
        or soup
    )

    def links(parent, navigation=False):
        result = {}
        for a in parent.select("a[href]"):
            href = a.get("href", "")
            if not href or href.startswith("#"):
                continue
            try:
                url = urljoin(doc.url, href)
                parts = urlsplit(url)
                if (
                    parts.scheme not in ("http", "https")
                    or not parts.hostname
                    or parts.username
                    or parts.password
                ):
                    continue
                url = urldefrag(url).url if navigation else url
                kind = link_kind(url, root)
            except ValueError:
                continue
            label = (
                a.get_text(" ", strip=True)
                or a.get("title")
                or unquote(parts.path.rsplit("/", 1)[-1])
                or url
            )
            row = {"kind": kind, "title": label, "url": url}
            if navigation:
                ancestors = []
                for li in a.find_parents("li")[1:]:
                    group = li.find("a", recursive=False)
                    if group:
                        ancestors.append(group.get_text(" ", strip=True))
                row["breadcrumb"] = [*reversed(ancestors), label]
            result.setdefault(url, row)
            a["href"] = url
        return list(result.values())

    navigation = links(nav, True) if nav else []
    if nav and main in nav.parents:
        nav.decompose()
    for node in main.select("nav, header.site-header, footer.site-footer"):
        node.decompose()
    body_links = links(main)
    for element in main.select("math[alttext]"):
        element.replace_with(element["alttext"])
    title_node = main.find("h1")
    return (
        title_node.get_text(" ", strip=True) if title_node else title,
        navigation,
        body_links,
        main,
    )


class Materials:
    def __init__(self, portal):
        self.portal = portal
        self.catalogues = {}
        self.archives = None
        self.refs = {}
        self.indexes = {}
        self.page_cache = {}
        self.found_attachments = {}
        self.attachments = OrderedDict()
        self.attachments_bytes = 0
        self.generation = 0

    def clear_session_caches(self):
        self.refs.clear()
        self.indexes.clear()
        self.page_cache.clear()
        self.found_attachments.clear()
        self.attachments.clear()
        self.attachments_bytes = 0

    def sync_identity(self):
        if self.portal.auth.generation != self.generation:
            self.clear_session_caches()
            self.generation = self.portal.auth.generation

    def _get_cached_attachment(self, root, target):
        key = (root, target)
        entry = self.attachments.get(key)
        if not entry:
            return None
        expires, doc = entry
        if time.monotonic() >= expires:
            self.attachments.pop(key, None)
            self.attachments_bytes -= len(doc.content)
            return None
        self.attachments.move_to_end(key)
        return doc

    def _put_cached_attachment(self, root, target, doc):
        size = len(doc.content)
        if size > MAX_ATTACHMENT_CACHE:
            return
        key = (root, target)
        if key in self.attachments:
            _, old = self.attachments.pop(key)
            self.attachments_bytes -= len(old.content)
        while self.attachments and self.attachments_bytes + size > MAX_ATTACHMENT_CACHE:
            _, (_, evicted) = self.attachments.popitem(last=False)
            self.attachments_bytes -= len(evicted.content)
        self.attachments[key] = (time.monotonic() + 300, doc)
        self.attachments_bytes += size

    async def catalogue(self, snapshot):
        if snapshot != "all" and not re.fullmatch(r"B\d{3}", snapshot):
            raise CoursesError("INVALID_SNAPSHOT: Use all or a semester such as B232.")
        url = f"{ORIGIN}/data/courses-{snapshot}.json"
        cached = self.catalogues.get(snapshot)
        if cached and time.monotonic() < cached[0]:
            return cached[1]
        doc = await self.portal.fetch(url, url)
        try:
            data = json.loads(doc.content)
            if not isinstance(data["courses"], dict):
                raise TypeError
        except (ValueError, KeyError, TypeError):
            raise CoursesError(
                "CATALOGUE_ERROR: Courses returned an unfamiliar catalogue."
            ) from None
        if snapshot == "all":
            courses = dict(data["courses"])
            for code, info in PORTAL_SITES.items():
                courses.setdefault(code, info)
            data = dict(data, courses=courses)
        self.catalogues[snapshot] = time.monotonic() + 300, data
        return data

    async def snapshots(self):
        data = await self.catalogue("all")
        if not self.archives or time.monotonic() >= self.archives[0]:
            try:
                choices = await semesters(
                    data.get("semester"), client=self.portal.client
                )
                self.archives = time.monotonic() + 3600, choices
            except CoursesError:
                return {
                    "default": "all",
                    "current_semester": data.get("semester"),
                    "archives": [],
                    "complete": False,
                }
        return {
            "default": "all",
            "current_semester": data.get("semester"),
            "archives": self.archives[1],
            "complete": True,
        }

    async def find(self, query, snapshot, active, language, cursor):
        data = await self.catalogue(snapshot)
        needle = fold(query.strip())
        matches = []
        for code, info in data["courses"].items():
            if active is not None and info.get("active") is not active:
                continue
            if (
                language
                and language.casefold() != (info.get("classesLang") or "").casefold()
            ):
                continue
            name = fold(" ".join(info.get(k) or "" for k in ("nameCs", "nameEn")))
            key = fold(code)
            if needle not in key and needle not in name:
                continue
            home = info.get("homepage")
            item = {
                k: info.get(k)
                for k in (
                    "nameCs",
                    "nameEn",
                    "classesLang",
                    "department",
                    "season",
                    "programmeType",
                    "active",
                )
            }
            item.update(
                code=code,
                snapshot=snapshot,
                homepage=home,
                homepage_state="absent"
                if not home
                else "courses"
                if local(home)
                else "external",
            )
            matches.append(
                (0 if key == needle else 1 if key.startswith(needle) else 2, code, item)
            )
        return {
            "source": f"{ORIGIN}/data/courses-{snapshot}.json",
            **batch([row for _, _, row in sorted(matches)], cursor, 50),
        }

    async def home(self, snapshot, code):
        data = await self.catalogue(snapshot)
        if code not in data["courses"]:
            raise CoursesError(
                "UNKNOWN_COURSE: Select an exact code from find_courses."
            )
        home = data["courses"][code].get("homepage")
        if not home or not local(home):
            raise CoursesError(
                "NO_COURSES_SITE: See the homepage field in find_courses."
            )
        return home

    async def load(self, root, url, ctx, *, allow_sign_in=True):
        doc = await self.portal.fetch(url, root, ctx, allow_sign_in=allow_sign_in)
        title, nav, links, main = parse(doc, root)
        self.sync_identity()
        refs = self.refs.setdefault(root, {})
        refs[urldefrag(doc.url).url] = "page"
        for row in nav + links:
            if row["kind"] != "link":
                refs[urldefrag(row["url"]).url] = row["kind"]
        return title, nav, links, main, doc.url

    async def crawl(self, root, first_page, ctx, *, seconds):
        title, nav, links, main, source = first_page
        rows = {
            source: {
                "url": source,
                "title": title,
                "breadcrumb": [title],
                "kind": "page",
            }
        }
        queue = deque()
        discovered = {root, source}
        fetched = {source}
        page_texts = [(title, source, " ".join(main.get_text(" ", strip=True).split()))]
        attachments = {}

        def collect(links, page_title, page_url):
            for link in links:
                url = urldefrag(link["url"]).url
                if link["kind"] == "attachment" and url not in attachments:
                    attachments[url] = {
                        "title": link["title"],
                        "url": url,
                        "filename": unquote(urlsplit(url).path.rsplit("/", 1)[-1]),
                        "found_on": {"title": page_title, "url": page_url},
                    }

        def enqueue(links, parents):
            for link in links:
                url = urldefrag(link["url"]).url
                if link["kind"] == "page" and url not in discovered:
                    discovered.add(url)
                    rows[url] = dict(
                        link,
                        url=url,
                        breadcrumb=link.get("breadcrumb") or [*parents, link["title"]],
                    )
                    queue.append(url)

        deadline = time.monotonic() + seconds
        collect(links + nav, title, source)
        enqueue(nav, [])
        enqueue(links, [title])
        partial = False
        attempts = 1
        while queue and attempts < 100 and time.monotonic() < deadline:
            url = queue.popleft()
            if url in fetched:
                continue
            attempts += 1
            try:
                async with asyncio.timeout(max(0.01, deadline - time.monotonic())):
                    title, nav, links, main, source = await self.load(
                        root, url, ctx, allow_sign_in=False
                    )
            except TimeoutError:
                partial = True
                break
            except CoursesError as error:
                partial = True
                if str(error).startswith("RATE_LIMITED:"):
                    break
                continue
            if source in fetched:
                rows.pop(url)
                continue
            fetched.add(source)
            discovered.add(source)
            row = rows[url]
            if url != source:
                rows.pop(url)
                rows[source] = dict(row, url=source)
            page_texts.append(
                (title, source, " ".join(main.get_text(" ", strip=True).split()))
            )
            collect(links + nav, title, source)
            enqueue(nav, [])
            enqueue(links, row["breadcrumb"])

        self.found_attachments[root] = list(attachments.values())
        return list(rows.values()), page_texts, not (partial or queue)

    async def pages(self, code, snapshot, query, cursor, ctx, *, allow_sign_in=True):
        root = await self.home(snapshot, code)
        self.sync_identity()
        cache = self.indexes.get(root)
        if not cache or time.monotonic() >= cache[0]:
            first_page = await self.load(root, root, ctx, allow_sign_in=allow_sign_in)
            rows, page_texts, complete = await self.crawl(
                root, first_page, ctx, seconds=8
            )
            expires = time.monotonic() + 120
            cache = expires, rows, complete
            self.indexes[root] = cache
            if complete:
                self.page_cache[root] = (expires, page_texts, True)
        needle = fold(query)
        matches = [row for row in cache[1] if needle in fold(row["title"])]
        return {"source": root, "complete": cache[2], **batch(matches, cursor, 50)}

    async def list_attachments(self, code, snapshot, query, extension, cursor, ctx):
        """List attachments linked from the pages that list_pages discovers."""
        ext = extension.strip().lower().lstrip(".")
        root = await self.home(snapshot, code)
        index = await self.pages(code, snapshot, "", 0, ctx)
        needle = fold(query)
        matches = [
            row
            for row in self.found_attachments.get(root, [])
            if (needle in fold(row["title"]) or needle in fold(row["filename"]))
            and (not ext or posixpath.splitext(row["filename"])[1].lower() == "." + ext)
        ]
        return {
            "source": root,
            "complete": index["complete"],
            **batch(matches, cursor, 50),
        }

    async def search_content(self, code, snapshot, query, cursor, ctx):
        needle = fold(" ".join(query.split()))
        if not needle:
            raise CoursesError(
                "INVALID_QUERY: Supply a keyword or phrase to search for."
            )
        root = await self.home(snapshot, code)
        self.sync_identity()
        cached = self.page_cache.get(root)
        if cached and time.monotonic() < cached[0]:
            _, page_texts, complete = cached
        else:
            first_page = await self.load(root, root, ctx)
            rows, page_texts, complete = await self.crawl(
                root, first_page, ctx, seconds=20
            )
            expires = time.monotonic() + 120
            self.page_cache[root] = (expires, page_texts, complete)
            self.indexes[root] = (expires, rows, complete)
        matches = []
        for title, source, text in page_texts:
            if snippet := snippet_from_text(text, needle):
                matches.append({"title": title, "url": source, "snippet": snippet})
        return {"source": root, "complete": complete, **batch(matches, cursor, 20)}

    async def reference(self, snapshot, code, url, kind):
        root = await self.home(snapshot, code)
        target = urldefrag(url or root).url
        if (
            not (kind == "page" and target == root)
            and self.refs.get(root, {}).get(target) != kind
        ):
            raise CoursesError(
                "UNKNOWN_REFERENCE: First discover this URL with a course search, list_pages or read_page in this session."
            )
        return root, target

    async def read(self, code, snapshot, url, heading, offset, ctx):
        root, target = await self.reference(snapshot, code, url, "page")
        title, nav, links, main, source = await self.load(root, target, ctx)
        text = markdownify(str(main), heading_style="ATX", bullets="-").strip()
        heading = heading or unquote(urlsplit(url or "").fragment)
        if heading:
            node = main.find(id=heading)
            if node and node.name in {f"h{i}" for i in range(1, 7)}:
                heading = node.get_text(" ", strip=True)
            section = extract_heading_section(text, heading)
            if section is None:
                raise CoursesError(
                    "UNKNOWN_HEADING: Read the page without a fragment to see available headings."
                )
            text = section
        if offset < 0 or offset > len(text):
            raise CoursesError("INVALID_OFFSET: Offset is outside the page.")
        return {
            "source": source,
            "title": title,
            "text": text[offset : offset + 16000],
            "next_offset": offset + 16000 if offset + 16000 < len(text) else None,
            "links": links if offset == 0 else [],
            "navigation": nav if offset == 0 else [],
        }

    async def _run_pdf_worker(self, content, *args):
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "fit_courses.pdf",
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(20):
                out, _ = await proc.communicate(content)
        except TimeoutError:
            raise CoursesError("PDF_ERROR: PDF extraction timed out.") from None
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        if proc.returncode:
            raise CoursesError(
                "PDF_ERROR: Unable to extract this PDF within the worker limits."
            )
        extracted = json.loads(out)
        if "error" in extracted:
            raise CoursesError(extracted["error"])
        return extracted

    async def _fetch_attachment_doc(self, root, target, ctx, *, force_full=False):
        self.sync_identity()
        cached = self._get_cached_attachment(root, target)
        if cached is not None:
            return cached
        is_pdf_path = urlsplit(target).path.lower().endswith(".pdf")
        if is_pdf_path or force_full:
            doc = await self.portal.fetch(target, root, ctx, limit=MAX_FILE)
            self.sync_identity()
            self._put_cached_attachment(root, target, doc)
            return doc
        doc = await self.portal.fetch(target, root, ctx, method="HEAD")
        self.sync_identity()
        if doc.media_type == "application/pdf":
            doc = await self.portal.fetch(target, root, ctx, limit=MAX_FILE)
            self.sync_identity()
            self._put_cached_attachment(root, target, doc)
            return doc
        if is_text_attachment(doc.url, doc.media_type) and (
            doc.size is None or doc.size <= MAX_TEXT_FILE
        ):
            doc = await self.portal.fetch(target, root, ctx, limit=MAX_TEXT_FILE)
            self.sync_identity()
            self._put_cached_attachment(root, target, doc)
            return doc
        return doc

    async def fetch_download(self, root, target, ctx):
        """Fetch a file that is only saved to disk, so larger files are allowed."""
        self.sync_identity()
        cached = self._get_cached_attachment(root, target)
        if cached is not None:
            return cached
        doc = await self.portal.fetch(
            target, root, ctx, limit=MAX_DOWNLOAD, seconds=DOWNLOAD_SECONDS
        )
        self.sync_identity()
        # Reading tools share this cache, so their smaller limit still applies.
        if len(doc.content) <= MAX_FILE:
            self._put_cached_attachment(root, target, doc)
        return doc

    async def attachment(self, code, snapshot, url, start, end, offset, ctx):
        root, target = await self.reference(snapshot, code, url, "attachment")
        if start < 1 or (end is not None and end < start) or offset < 0:
            raise CoursesError(
                "INVALID_RANGE: Use one-based page numbers and a nonnegative text offset."
            )
        doc = await self._fetch_attachment_doc(root, target, ctx)
        name = unquote(urlsplit(doc.url).path.split("/")[-1])
        media_type = doc.media_type or mimetypes.guess_type(name)[0]
        result = {
            "source": doc.url,
            "filename": name,
            "media_type": media_type,
            "bytes": doc.size if doc.size is not None else len(doc.content) or None,
        }
        if doc.content.startswith(b"%PDF-"):
            extracted = await self._run_pdf_worker(
                doc.content,
                str(start),
                str(end or start + MAX_PAGES_PER_CALL - 1),
                str(offset),
            )
            result.update(extracted)
        elif doc.media_type == "application/pdf" or name.lower().endswith(".pdf"):
            raise CoursesError("PDF_ERROR: Missing PDF header.")
        elif (
            doc.content
            and is_text_attachment(doc.url, media_type)
            and b"\x00" not in doc.content
        ):
            text = doc.content.decode("utf-8", errors="replace")
            if offset > len(text):
                raise CoursesError("INVALID_OFFSET: Offset is outside the file.")
            result["text"] = text[offset : offset + 16000]
            result["next_offset"] = (
                offset + 16000 if offset + 16000 < len(text) else None
            )
        return result

    async def attachment_image(self, code, snapshot, url, page, dpi, ctx):
        root, target = await self.reference(snapshot, code, url, "attachment")
        if page < 1:
            raise CoursesError("INVALID_RANGE: Use a one-based page number.")
        if not 72 <= dpi <= 200:
            raise CoursesError("INVALID_DPI: Use a DPI between 72 and 200.")
        pdftoppm = shutil.which("pdftoppm")
        if not pdftoppm:
            raise CoursesError(
                "RENDER_UNAVAILABLE: Install poppler-utils (pdftoppm) to render PDF page images."
            )
        doc = await self._fetch_attachment_doc(root, target, ctx, force_full=True)
        if not doc.content.startswith(b"%PDF-"):
            raise CoursesError("PDF_ERROR: The selected attachment is not a PDF.")
        info = await self._run_pdf_worker(doc.content, "info", str(page))
        proc = await asyncio.create_subprocess_exec(
            pdftoppm,
            "-jpeg",
            "-r",
            str(dpi),
            "-f",
            str(page),
            "-l",
            str(page),
            "-singlefile",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            preexec_fn=apply_limits if sys.platform != "win32" else None,
        )
        try:
            async with asyncio.timeout(20):
                out, _ = await proc.communicate(doc.content)
        except TimeoutError:
            raise CoursesError("PDF_ERROR: PDF page rendering timed out.") from None
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        if proc.returncode or not out.startswith(b"\xff\xd8"):
            raise CoursesError("PDF_ERROR: Unable to render this PDF page.")
        if len(out) > MAX_RENDER_BYTES:
            raise CoursesError("TOO_LARGE: Rendered image exceeds size limit.")
        name = unquote(urlsplit(doc.url).path.split("/")[-1])
        meta = {
            "source": doc.url,
            "filename": name,
            "page": info["page"],
            "label": info["label"],
            "total_pages": info["total_pages"],
            "dpi": dpi,
            "media_type": "image/jpeg",
            "bytes": len(out),
        }
        return meta, out
