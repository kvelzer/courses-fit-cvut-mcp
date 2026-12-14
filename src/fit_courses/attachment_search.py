"""Search the text of PDF and text attachments linked from one course site."""

import asyncio
import math
import posixpath
import sys
import time
from collections import OrderedDict
from urllib.parse import urlsplit

from .auth import CoursesError
from .http import MAX_FILE
from .materials import MAX_TEXT_FILE, TEXT_EXTENSIONS, batch, fold, snippet_from_text

INDEX_TTL = 900
INDEX_BYTES = 64 * 1024**2
CALL_BUDGET_SECONDS = 40
MAX_NEW_FILES_PER_CALL = 40
WORKERS = 2
PAGES_PER_FILE = 5


def _extension(url):
    return posixpath.splitext(urlsplit(url).path)[1].lower()


def searchable(url):
    ext = _extension(url)
    return ext == ".pdf" or ext in TEXT_EXTENSIONS


class AttachmentIndex:
    """Per-connection cache of extracted attachment text, keyed by course root and URL."""

    def __init__(self, materials):
        self.materials = materials
        self.texts = OrderedDict()
        self.size = 0
        self.lock = asyncio.Lock()
        self.generation = 0

    def clear(self):
        self.texts.clear()
        self.size = 0

    def _sync_identity(self):
        generation = self.materials.portal.auth.generation
        if generation != self.generation:
            self.clear()
            self.generation = generation

    def _expire(self):
        now = time.monotonic()
        for key, (expires, _, size) in list(self.texts.items()):
            if now >= expires:
                del self.texts[key]
                self.size -= size

    def _store(self, key, entry, ttl):
        pages = entry["pages"]
        size = 512 + sum(map(sys.getsizeof, key)) + sys.getsizeof(pages)
        for page in pages:
            size += sys.getsizeof(page) + sum(map(sys.getsizeof, page.values()))
        if size > INDEX_BYTES:
            return
        while self.size + size > INDEX_BYTES:
            _, (_, _, removed) = self.texts.popitem(last=False)
            self.size -= removed
        self.texts[key] = (time.monotonic() + ttl, entry, size)
        self.size += size

    def _check_generation(self, generation):
        if self.materials.portal.auth.generation != generation:
            self._sync_identity()
            raise CoursesError("IDENTITY_CHANGED: Retry the search after sign-in.")

    async def _extract(self, root, url, ctx):
        materials = self.materials
        doc = materials._get_cached_attachment(root, url)
        if doc is None:
            limit = MAX_FILE if _extension(url) == ".pdf" else MAX_TEXT_FILE
            # Never start an interactive sign-in from a bulk search.
            doc = await materials.portal.fetch(
                url, root, ctx, limit=limit, allow_sign_in=False
            )
        if doc.content.startswith(b"%PDF-"):
            extracted = await materials._run_pdf_worker(doc.content, "text")
            return {"pages": extracted["pages"], "truncated": extracted["truncated"]}
        if len(doc.content) > MAX_TEXT_FILE:
            raise CoursesError("TOO_LARGE: Text attachment exceeds the reading limit.")
        if b"\x00" in doc.content or doc.media_type in ("text/html", "application/pdf"):
            raise CoursesError("UNSUPPORTED_FILE: No searchable text format.")
        text = " ".join(doc.content.decode("utf-8", errors="replace").split())
        return {
            "pages": [{"page": None, "label": None, "text": text}],
            "truncated": False,
        }

    async def _index(self, root, pending, ctx, deadline, generation):
        queue = iter(pending)
        limited = False
        processed = 0

        async def worker():
            nonlocal limited, processed
            for url in queue:
                if limited or asyncio.get_running_loop().time() >= deadline:
                    break
                ttl = INDEX_TTL
                try:
                    async with asyncio.timeout_at(deadline):
                        entry = await self._extract(root, url, ctx)
                except TimeoutError:
                    break
                except (CoursesError, ValueError) as error:
                    if str(error).startswith("RATE_LIMITED:"):
                        limited = True
                        break
                    if str(error).startswith(("NETWORK_ERROR:", "UPSTREAM_ERROR:")):
                        ttl = 15
                    entry = {"pages": [], "truncated": False, "failed": True}
                if generation != self.materials.portal.auth.generation:
                    break
                self._store((root, url), entry, ttl)
                processed += 1

        await asyncio.gather(*(worker() for _ in range(WORKERS)))
        return limited, processed

    async def search(self, code, snapshot, query, extension, cursor, ctx):
        async with self.lock:
            return await self._search(code, snapshot, query, extension, cursor, ctx)

    async def _search(self, code, snapshot, query, extension, cursor, ctx):
        deadline = asyncio.get_running_loop().time() + CALL_BUDGET_SECONDS
        needle = fold(" ".join(query.split()))
        if not needle:
            raise CoursesError(
                "INVALID_QUERY: Supply a keyword or phrase to search for."
            )
        if cursor < 0:
            raise CoursesError("INVALID_CURSOR: Use a nonnegative cursor.")
        ext = extension.strip().lower().lstrip(".")
        materials = self.materials
        root = await materials.home(snapshot, code)
        self._sync_identity()
        generation = self.generation
        _, files, complete = await materials.course_index(
            root, ctx, allow_sign_in=False
        )
        self._check_generation(generation)
        self._expire()
        candidates = [
            row
            for row in files
            if searchable(row["url"])
            and (not ext or _extension(row["url"]) == "." + ext)
        ]
        pending = []
        for row in candidates:
            key = (root, row["url"])
            if key in self.texts:
                self.texts.move_to_end(key)
            else:
                pending.append(row["url"])
        attempted = pending[:MAX_NEW_FILES_PER_CALL]
        limited, processed = await self._index(
            root, attempted, ctx, deadline, generation
        )
        self._check_generation(generation)
        # Snapshot references while the search lock prevents concurrent eviction.
        entries = [
            (row, self.texts[(root, row["url"])][1])
            for row in candidates
            if (root, row["url"]) in self.texts
        ]
        remaining = len(candidates) - len(entries)
        # Every processed file should reduce the pending count unless the index overflowed.
        cache_full = remaining > len(pending) - processed
        matches, failed, truncated = await asyncio.to_thread(
            self._match, entries, needle
        )
        await materials.portal.auth.sync_store()
        self._check_generation(generation)
        retry = max(0, math.ceil(materials.portal.retry_at - time.monotonic()))
        return {
            "source": root,
            "complete": complete
            and not (remaining or failed or truncated or limited or retry),
            "files_searched": len(entries) - failed,
            "files_pending": remaining,
            "files_failed": failed,
            "files_truncated": truncated,
            "rate_limited": limited or bool(retry),
            "retry_after_seconds": max(1, retry) if limited or retry else None,
            "cache_limited": cache_full,
            **batch(matches, cursor, 20),
        }

    @staticmethod
    def _match(entries, needle):
        matches = []
        failed = truncated = 0
        for row, entry in entries:
            failed += bool(entry.get("failed"))
            truncated += bool(entry["truncated"])
            hits = []
            for page in entry["pages"]:
                if snippet := snippet_from_text(page["text"], needle):
                    hits.append(
                        {
                            "page": page["page"],
                            "label": page["label"],
                            "snippet": snippet,
                        }
                    )
            if hits:
                matches.append(
                    {
                        "title": row["title"],
                        "url": row["url"],
                        "filename": row["filename"],
                        "found_on": row["found_on"],
                        "matching_pages": [hit["page"] for hit in hits],
                        "pages": hits[:PAGES_PER_FILE],
                    }
                )
        return matches, failed, truncated
