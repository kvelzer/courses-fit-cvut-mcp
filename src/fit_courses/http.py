import asyncio
import math
import time
from dataclasses import dataclass
from urllib.parse import unquote, urljoin, urlsplit

import httpx

from .auth import COOKIE, IDP, CoursesError, RateLimited

MAX_FILE = 20 * 1024**2  # files read into tool results (PDF text, page images)
MAX_DOWNLOAD = 200 * 1024**2  # files only saved to disk
FETCH_SECONDS = 40
DOWNLOAD_SECONDS = 300


def local(url):
    try:
        u = urlsplit(url)
        return (
            u.scheme == "https"
            and u.netloc == "courses.fit.cvut.cz"
            and "\\" not in url
        )
    except ValueError:
        return False


def within(url, root):
    if not local(url) or not local(root):
        return False
    path = urlsplit(url).path
    decoded = unquote(path)
    if (
        "%" in decoded
        or "\\" in decoded
        or any(s in (".", "..") for s in decoded.split("/"))
    ):
        return False
    root_path = urlsplit(root).path
    if not root_path.endswith("/") and not root_path.lower().endswith(
        (".html", ".htm", ".xhtml")
    ):
        prefix = root_path + "/"
        if decoded == root_path:
            return True
    else:
        prefix = urlsplit(urljoin(root, ".")).path
        if root_path.endswith("/") and decoded == root_path.rstrip("/"):
            return True
    return decoded.startswith(unquote(prefix)) and not any(
        s.startswith("@") for s in decoded[len(unquote(prefix)) :].split("/")
    )


@dataclass
class Document:
    url: str
    content: bytes
    media_type: str
    size: int | None


class LoginNeeded(Exception):
    def __init__(self, url=None):
        super().__init__()
        self.url = url


class Portal:
    def __init__(self, auth):
        self.auth = auth
        self.client = httpx.AsyncClient(timeout=15)
        self.slots = asyncio.Semaphore(2)
        self.retry_at = 0.0
        self.protected_urls = set()
        self._generation = 0

    def check_cooldown(self):
        remaining = math.ceil(self.retry_at - time.monotonic())
        if remaining > 0:
            raise CoursesError(f"RATE_LIMITED: Retry in {remaining} seconds.")

    async def _fetch(self, url, root, token, method, limit, seconds, sink):
        async with self.slots, asyncio.timeout(seconds):
            for _ in range(7):
                self.check_cooldown()
                if not within(url, root):
                    raise CoursesError(
                        "OUTSIDE_COURSE: Redirect left the course website."
                    )
                headers = {"User-Agent": "fit-courses-mcp/0.1"}
                if token:
                    headers["Cookie"] = f"{COOKIE}={token}"
                request = httpx.Request(
                    method,
                    url,
                    headers=headers,
                    extensions={"timeout": self.client.timeout.as_dict()},
                )
                response = await self.client.send(request, stream=True)
                try:
                    status = response.status_code
                    if response.is_redirect:
                        target = urljoin(url, response.headers.get("location", ""))
                        if target.startswith(IDP + "/"):
                            raise LoginNeeded(url)
                        url = target
                        continue
                    if status == 401:
                        raise LoginNeeded(url)
                    if status == 429 or (
                        status == 503 and "retry-after" in response.headers
                    ):
                        raise RateLimited(response.headers.get("retry-after", "1"))
                    if status >= 400:
                        label = {403: "FORBIDDEN", 404: "NOT_FOUND"}.get(
                            status, "UPSTREAM_ERROR"
                        )
                        raise CoursesError(f"{label}: Courses returned HTTP {status}.")
                    length = response.headers.get("content-length", "")
                    size = int(length) if length.isdecimal() else None
                    media = (
                        response.headers.get("content-type", "").split(";")[0].lower()
                    )
                    data = bytearray()
                    if method != "HEAD":
                        if size and size > limit:
                            raise CoursesError(
                                f"TOO_LARGE: The file exceeds the {limit / 1024**2:g} MB limit."
                            )
                        total = 0
                        markers = {b"j_password", b"j_username", b"<form"}
                        tail = b""
                        if sink is not None:
                            sink.seek(0)
                            sink.truncate()
                        async for chunk in response.aiter_bytes(65536):
                            total += len(chunk)
                            if total > limit:
                                raise CoursesError(
                                    f"TOO_LARGE: The file exceeds the {limit / 1024**2:g} MB limit."
                                )
                            if media == "text/html":
                                block = tail + chunk
                                markers = {
                                    item for item in markers if item not in block
                                }
                                if not markers:
                                    raise LoginNeeded(url)
                                tail = block[-10:]
                            if sink is None:
                                data.extend(chunk)
                            else:
                                await asyncio.to_thread(sink.write, chunk)
                        if sink is not None:
                            size = total
                    return Document(url, bytes(data), media, size)
                finally:
                    await response.aclose()
            raise CoursesError("UPSTREAM_ERROR: Too many redirects.")

    async def fetch(
        self,
        url,
        root,
        ctx=None,
        method="GET",
        limit=4 * 1024**2,
        *,
        allow_sign_in=True,
        seconds=FETCH_SECONDS,
        sink=None,
    ):
        auth = self.auth
        previous = auth.generation
        await auth.sync_store()
        if previous != auth.generation and ctx is not None:
            raise CoursesError("IDENTITY_CHANGED: Retry after session change.")
        generation = auth.generation
        external_changes = auth.external_changes
        if generation != self._generation:
            self.protected_urls.clear()
            self._generation = generation

        async def check_generation():
            await auth.sync_store()
            if auth.generation != generation:
                raise CoursesError("IDENTITY_CHANGED: Retry after session change.")

        async def attempt(token):
            # Reject an in-flight response if a concurrent call or CLI changed
            # credentials. The caller must never cache it under the new session.
            try:
                doc = await self._fetch(url, root, token, method, limit, seconds, sink)
            except LoginNeeded:
                await check_generation()
                raise
            await check_generation()
            if token:
                auth.outcome = "verified"
            return doc

        refresh_url = url
        try:
            if url not in self.protected_urls or not auth.token:
                try:
                    return await attempt(None)
                except LoginNeeded as needed:
                    refresh_url = needed.url or refresh_url
                    self.protected_urls.add(url)
                    if ctx is None:
                        raise CoursesError(
                            "AUTH_REQUIRED: Expected public material."
                        ) from None
            if auth.token:
                try:
                    return await attempt(auth.token)
                except LoginNeeded as needed:
                    refresh_url = needed.url or refresh_url
            if not allow_sign_in:
                raise CoursesError("AUTH_REQUIRED: Open this page directly to sign in.")
            await auth.sign_in(ctx, generation, target_url=refresh_url)
            if auth.external_changes != external_changes or not auth.token:
                raise CoursesError("IDENTITY_CHANGED: Retry after session change.")
            generation = auth.generation
            self._generation = generation
            self.protected_urls = {url}
            try:
                return await attempt(auth.token)
            except LoginNeeded:
                auth.outcome = "login_failed"
                raise CoursesError(
                    "AUTH_FAILED: FIT still requests login for this resource."
                ) from None
        except RateLimited as error:
            self.retry_at = max(self.retry_at, time.monotonic() + error.seconds)
            raise
        except (httpx.HTTPError, TimeoutError):
            raise CoursesError(
                "NETWORK_ERROR: Could not complete the Courses request."
            ) from None
