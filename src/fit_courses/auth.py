"""HTTP-first FIT sign-in, semester discovery, optional Playwright fallback, and renewal consent."""

import asyncio
import os
import re
import shutil
import sys
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup
from pydantic import BaseModel

from .token_store import TokenStoreError, valid_token

ORIGIN = "https://courses.fit.cvut.cz"
IDP = "https://auth.fit.cvut.cz"
COOKIE = "oauth_access_token"
REFRESH_COOKIE = "oauth_refresh_token"
ALLOWED_AUTH_HOSTS = {"courses.fit.cvut.cz", "auth.fit.cvut.cz"}
USER_AGENT = "fit-courses-mcp/0.1"
MAX_BUNDLE_BYTES = 4 * 1024**2
MAX_SEMESTER_PROBES = 24


class CoursesError(Exception):
    """Only fixed, user-facing messages belong here."""


class BrowserUnavailable(Exception):
    """Raised when optional Playwright or a browser binary is unavailable."""


class InteractiveAuthRequired(Exception):
    """Raised when HTTP sign-in encounters an interactive step (such as MFA)."""


def _load_playwright():
    try:
        from playwright.async_api import Error as BrowserError
        from playwright.async_api import async_playwright
    except ImportError:
        return None, None
    return async_playwright, BrowserError


def _same_origin(url, origin):
    try:
        parsed = urlsplit(url)
        expected = urlsplit(origin)
        return (
            parsed.scheme == "https"
            and parsed.netloc == expected.netloc
            and "\\" not in url
            and parsed.username is None
            and parsed.password is None
        )
    except ValueError:
        return False


def _allowed_auth_host(url):
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme == "https"
            and parsed.netloc in ALLOWED_AUTH_HOSTS
            and "\\" not in url
            and parsed.username is None
            and parsed.password is None
        ):
            return parsed.netloc
    except ValueError:
        pass
    return None


def _store_cookies(jar, host, response):
    for raw in response.headers.get_list("set-cookie"):
        parsed = SimpleCookie()
        try:
            parsed.load(raw)
        except Exception:
            continue
        for name, morsel in parsed.items():
            domain = (morsel["domain"] or "").strip().lstrip(".").lower()
            if domain and domain != host:
                continue
            max_age = (morsel["max-age"] or "").strip()
            if not morsel.value or max_age == "0":
                jar[host].pop(name, None)
            else:
                jar[host][name] = morsel.value


def _cookie_header(jar, host):
    items = jar.get(host)
    if not items:
        return None
    return "; ".join(f"{name}={value}" for name, value in items.items())


def _next_semester(code):
    year = int(code[1:3])
    term = int(code[3])
    if term == 1:
        return f"B{year:02d}2"
    return f"B{(year + 1) % 100:02d}1"


def display_available():
    return bool(
        os.getenv("DISPLAY")
        or os.getenv("WAYLAND_DISPLAY")
        or os.name == "nt"
        or sys.platform == "darwin"
    )


def chrome_options(visible=False, driver=None):
    executable = None
    if driver is not None:
        bundled = getattr(driver.chromium, "executable_path", None)
        if not bundled or not Path(bundled).is_file():
            executable = shutil.which("google-chrome") or shutil.which("chromium")
    else:
        executable = shutil.which("google-chrome") or shutil.which("chromium")
    return {
        "headless": not visible,
        "executable_path": executable,
    }


async def http_semesters(current_semester=None, *, client=None):
    owns_client = client is None
    if owns_client:
        client = httpx.AsyncClient(timeout=15)
    try:
        resp = await client.get(
            ORIGIN + "/", headers={"User-Agent": USER_AGENT}, follow_redirects=False
        )
        if resp.status_code != 200:
            raise CoursesError(
                f"SNAPSHOTS_UNAVAILABLE: Courses returned HTTP {resp.status_code}."
            )
        soup = BeautifulSoup(resp.text, "html.parser")
        found = set(re.findall(r"\bB\d{3}\b", resp.text))
        for script in soup.select("script[src]"):
            script_url = urljoin(ORIGIN + "/", script["src"])
            if not _same_origin(script_url, ORIGIN):
                continue
            bundle = await client.get(
                script_url, headers={"User-Agent": USER_AGENT}, follow_redirects=False
            )
            if bundle.status_code != 200 or len(bundle.content) > MAX_BUNDLE_BYTES:
                continue
            found.update(re.findall(r'["\'`](B\d{3})["\'`]', bundle.text))
        if (
            found
            and current_semester
            and re.fullmatch(r"B\d{3}", current_semester)
            and current_semester > max(found)
        ):
            candidate = _next_semester(max(found))
            probes = 0
            while candidate <= current_semester and probes < MAX_SEMESTER_PROBES:
                probes += 1
                head = await client.head(
                    f"{ORIGIN}/data/courses-{candidate}.json",
                    headers={"User-Agent": USER_AGENT},
                    follow_redirects=False,
                )
                content_type = (
                    head.headers.get("content-type", "").split(";")[0].strip().lower()
                )
                if head.status_code == 200 and content_type == "application/json":
                    found.add(candidate)
                if candidate == current_semester:
                    break
                candidate = _next_semester(candidate)
        return sorted(found, reverse=True)
    except (httpx.HTTPError, TimeoutError):
        raise CoursesError(
            "SNAPSHOTS_UNAVAILABLE: Could not fetch published semester list."
        ) from None
    finally:
        if owns_client:
            await client.aclose()


async def browser_semesters():
    async_playwright, BrowserError = _load_playwright()
    if async_playwright is None:
        raise BrowserUnavailable("Optional Playwright browser support is not installed.")
    try:
        async with async_playwright() as driver:
            browser = await driver.chromium.launch(**chrome_options(driver=driver))
            try:
                page = await browser.new_page()
                await page.goto(ORIGIN, wait_until="domcontentloaded")
                await page.locator('option[value^="B"]').first.wait_for(
                    state="attached", timeout=10000
                )
                values = await page.locator("select option").evaluate_all(
                    "opts => opts.map(o => o.value)"
                )
                return sorted(
                    {v for v in values if re.fullmatch(r"B\d{3}", v)}, reverse=True
                )
            finally:
                await browser.close()
    except BrowserError as exc:
        raise BrowserUnavailable("Browser semester discovery failed.") from exc


async def semesters(current_semester=None, *, client=None):
    try:
        found = await http_semesters(current_semester, client=client)
        if found:
            return found
    except CoursesError:
        pass
    try:
        found = await browser_semesters()
        if found:
            return found
    except BrowserUnavailable:
        pass
    raise CoursesError(
        "SNAPSHOTS_UNAVAILABLE: Could not discover published semesters."
    )


async def _follow_auth_redirects(client, jar, method, url, *, data=None):
    current_method, current_url, current_data = method, url, data
    for _ in range(10):
        host = _allowed_auth_host(current_url)
        if host is None:
            raise CoursesError("AUTH_FAILED: Unexpected redirect during FIT sign-in.")
        headers = {"User-Agent": USER_AGENT}
        cookie = _cookie_header(jar, host)
        if cookie:
            headers["Cookie"] = cookie
        response = await client.request(
            current_method,
            current_url,
            data=current_data,
            headers=headers,
            follow_redirects=False,
        )
        _store_cookies(jar, host, response)
        if response.is_redirect and "location" in response.headers:
            target = urljoin(current_url, response.headers["location"])
            if _allowed_auth_host(target) is None:
                raise CoursesError(
                    "AUTH_FAILED: Unexpected redirect during FIT sign-in."
                )
            if response.status_code in (301, 302, 303):
                current_method, current_data = "GET", None
            current_url = target
            continue
        return current_url, response
    raise CoursesError("AUTH_FAILED: Too many redirects during FIT sign-in.")


async def http_login(username, password, *, client=None):
    if not username or not password:
        raise CoursesError(
            "AUTH_REQUIRED: Run 'fit-courses-mcp login' in a terminal to sign in to FIT Courses."
        )
    jar = {"courses.fit.cvut.cz": {}, "auth.fit.cvut.cz": {}}
    owns_client = client is None
    if owns_client:
        client = httpx.AsyncClient(timeout=15)
    try:
        landing_url, landing = await _follow_auth_redirects(
            client, jar, "POST", f"{ORIGIN}/_oauth/login"
        )
        if COOKIE in jar["courses.fit.cvut.cz"]:
            return (
                jar["courses.fit.cvut.cz"][COOKIE],
                jar["courses.fit.cvut.cz"].get(REFRESH_COOKIE),
            )
        if not _same_origin(landing_url, IDP) or landing.status_code != 200:
            raise CoursesError("AUTH_FAILED: Unrecognized FIT sign-in redirect.")

        soup = BeautifulSoup(landing.text, "html.parser")
        login_form = None
        for form in soup.find_all("form"):
            if form.find("input", attrs={"name": "j_password"}) and form.find(
                "input", attrs={"name": "j_username"}
            ):
                login_form = form
                break
        if login_form is None:
            raise InteractiveAuthRequired(
                "INTERACTION_REQUIRED: FIT presented an unexpected sign-in step."
            )
        if (login_form.get("method") or "get").strip().lower() != "post":
            raise CoursesError("AUTH_FAILED: Unrecognized FIT login form.")
        action_url = urljoin(landing_url, login_form.get("action") or "")
        if not _same_origin(action_url, IDP):
            raise CoursesError("AUTH_FAILED: Unrecognized FIT login form.")

        payload = {}
        for inp in login_form.find_all("input"):
            name = inp.get("name")
            if (inp.get("type") or "").strip().lower() == "hidden" and name:
                payload[name] = inp.get("value", "")
        payload["j_username"] = username
        payload["j_password"] = password

        final_url, final = await _follow_auth_redirects(
            client, jar, "POST", action_url, data=payload
        )
        access_token = jar["courses.fit.cvut.cz"].get(COOKIE)
        if access_token:
            return access_token, jar["courses.fit.cvut.cz"].get(REFRESH_COOKIE)

        if _same_origin(final_url, IDP):
            parsed_final = urlsplit(final_url)
            final_query = parse_qs(parsed_final.query, keep_blank_values=True)
            final_soup = BeautifulSoup(final.text, "html.parser")
            has_password_form = bool(
                final_soup.find("form")
                and final_soup.find("input", attrs={"name": "j_password"})
            )
            if "authentication_error" in final_query or (
                parsed_final.path == "/login.html" and has_password_form
            ):
                raise CoursesError(
                    "AUTH_FAILED: FIT still shows the login form. Check your credentials."
                )
            raise InteractiveAuthRequired(
                "INTERACTION_REQUIRED: FIT sign-in requires an interactive browser step (such as MFA)."
            )
        raise CoursesError("AUTH_FAILED: FIT did not issue a Courses access cookie.")
    except (httpx.HTTPError, TimeoutError):
        raise CoursesError(
            "NETWORK_ERROR: Could not complete FIT sign-in over HTTP."
        ) from None
    finally:
        if owns_client:
            await client.aclose()


async def http_refresh(refresh_token, target_url, *, client=None):
    if not refresh_token or not target_url or not _same_origin(target_url, ORIGIN):
        return None, None
    jar = {"courses.fit.cvut.cz": {}}
    owns_client = client is None
    if owns_client:
        client = httpx.AsyncClient(timeout=15)
    try:
        response = await client.head(
            target_url,
            headers={
                "User-Agent": USER_AGENT,
                "Cookie": f"{REFRESH_COOKIE}={refresh_token}",
            },
            follow_redirects=False,
        )
        _store_cookies(jar, "courses.fit.cvut.cz", response)
        access_token = jar["courses.fit.cvut.cz"].get(COOKIE)
        if not access_token:
            return None, None
        return access_token, jar["courses.fit.cvut.cz"].get(
            REFRESH_COOKIE, refresh_token
        )
    except (httpx.HTTPError, TimeoutError):
        return None, None
    finally:
        if owns_client:
            await client.aclose()


async def browser_login(username, password):
    visible = display_available()
    if not username and not visible:
        raise CoursesError(
            "INTERACTION_REQUIRED: No display is available for browser sign-in. Run 'fit-courses-mcp login' in a terminal."
        )
    async_playwright, BrowserError = _load_playwright()
    if async_playwright is None:
        raise CoursesError(
            "INTERACTION_REQUIRED: Interactive browser sign-in requires optional Playwright support "
            "(install '.[browser]' and run 'playwright install chromium'), or run 'fit-courses-mcp login' in a terminal."
        )
    try:
        async with async_playwright() as driver:
            browser = await driver.chromium.launch(
                **chrome_options(visible, driver=driver)
            )
            try:
                page = await browser.new_page(locale="cs-CZ")
                await page.goto(ORIGIN, wait_until="domcontentloaded")
                await page.get_by_role(
                    "button", name=re.compile(r"přihla|sign in|log in", re.IGNORECASE)
                ).first.click(timeout=15000)
                await page.wait_for_url(IDP + "/login.html*", timeout=15000)
                if username:
                    form = page.locator("form").filter(
                        has=page.locator('input[name="j_password"]')
                    )
                    safe = await form.evaluate("""f => location.origin === 'https://auth.fit.cvut.cz'
                        && new URL(f.action).origin === location.origin && f.method === 'post'""")
                    if not safe:
                        raise CoursesError("AUTH_FAILED: Unrecognized FIT login form.")
                    await form.locator("[name=j_username]").fill(username)
                    await form.locator("[name=j_password]").fill(password)
                    async with page.expect_navigation(
                        wait_until="domcontentloaded", timeout=15000
                    ):
                        await form.locator("button[type=submit]").click()
                    if urlsplit(page.url).path == "/login.html" and await form.count():
                        raise CoursesError(
                            "AUTH_FAILED: FIT still shows the login form. Check your credentials."
                        )
                await page.wait_for_url(
                    ORIGIN + "/**", timeout=120000 if visible else 15000
                )
                access_token = None
                refresh_token = None
                for cookie in await page.context.cookies(ORIGIN):
                    if cookie["domain"] == "courses.fit.cvut.cz":
                        if cookie["name"] == COOKIE:
                            access_token = cookie["value"]
                        elif cookie["name"] == REFRESH_COOKIE:
                            refresh_token = cookie["value"]
                if access_token:
                    return access_token, refresh_token
            finally:
                await browser.close()
    except BrowserError:
        raise CoursesError(
            "AUTH_FAILED: FIT sign-in did not finish. Check browser installation, credentials or MFA, or supply a fresh cookie."
        ) from None
    raise CoursesError("AUTH_FAILED: FIT did not issue a Courses access cookie.")


class Renew(BaseModel):
    approve: bool


async def ask_renewal(ctx):
    message = "May FIT Courses sign in again to renew your cookie for this session?"
    capabilities = ctx.session.client_params.capabilities
    elicitation = getattr(capabilities, "elicitation", None)
    if elicitation is not None and (
        getattr(elicitation, "form", None) is not None
        or getattr(elicitation, "url", None) is None
    ):
        result = await ctx.elicit(message, Renew)
        return result.action == "accept" and result.data.approve
    if display_available():
        async_playwright, BrowserError = _load_playwright()
        if async_playwright is None:
            raise CoursesError(
                "INTERACTION_REQUIRED: Your MCP client does not support renewal prompts and optional browser support is not installed. "
                "Run 'fit-courses-mcp login' (or update your secondary configuration), or install '.[browser]' and run 'playwright install chromium'."
            )
        try:
            async with async_playwright() as driver:
                browser = await driver.chromium.launch(
                    **chrome_options(visible=True, driver=driver)
                )
                try:
                    page = await browser.new_page()
                    await page.set_content(f"""<title>FIT Courses sign-in</title><h1>Renew your Courses cookie?</h1>
                        <p>{message}</p><button onclick="window.choice='yes'">Allow for this session</button>
                        <button onclick="window.choice='no'">Decline</button>""")
                    decision = await page.wait_for_function(
                        "window.choice", timeout=120000
                    )
                    return await decision.json_value() == "yes"
                finally:
                    await browser.close()
        except BrowserError:
            return False
    raise CoursesError(
        "INTERACTION_REQUIRED: Run 'fit-courses-mcp login' in a terminal (or update your secondary configuration and restart)."
    )


def _unpack_tokens(result):
    if isinstance(result, tuple):
        return result[0], result[1]
    return result, None


class Authentication:
    def __init__(self, config, *, token_store=None):
        self.username = config.get("COURSES_USERNAME") or None
        self.password = config.get("COURSES_PASSWORD") or None
        self.token = config.get("COURSES_OAUTH_ACCESS_TOKEN") or None
        self.refresh_token = None
        self.token_store = token_store
        self._explicit_config = bool(self.token or self.username or self.password)
        self._loaded_pair = None
        if bool(self.username) != bool(self.password):
            raise CoursesError(
                "Set both COURSES_USERNAME and COURSES_PASSWORD or leave both blank."
            )
        if self.token and not valid_token(self.token):
            raise CoursesError("Invalid access cookie format. Supply only its value.")
        if self.token:
            self.source = "cookie"
        elif self.username:
            self.source = "password"
        else:
            stored = self.token_store.load() if self.token_store is not None else None
            if stored is not None:
                self.token = stored.access_token
                self.refresh_token = stored.refresh_token
                self.source = stored.backend
                self._loaded_pair = (stored.access_token, stored.refresh_token)
            else:
                self.source = "anonymous"
        self.outcome = "untested"
        self.approval = "unasked"
        self.lock = asyncio.Lock()
        self.generation = 0

    async def _persist_tokens(self, access_token, refresh_token):
        if self.token_store is None or self._explicit_config:
            return
        force_file = self.source == "token_file"
        try:
            backend = await asyncio.to_thread(
                self.token_store.save,
                access_token,
                refresh_token,
                force_file=force_file,
            )
            self.source = backend
            self._loaded_pair = (access_token, refresh_token)
        except TokenStoreError:
            pass

    async def _reload_stored_tokens(self):
        if self.token_store is None or self._explicit_config:
            return False
        stored = await asyncio.to_thread(self.token_store.load)
        if stored is None:
            return False
        pair = (stored.access_token, stored.refresh_token)
        if pair == self._loaded_pair:
            return False
        self.token = stored.access_token
        self.refresh_token = stored.refresh_token
        self.source = stored.backend
        self._loaded_pair = pair
        self.outcome = "signed_in"
        self.generation += 1
        return True

    async def sign_in(self, ctx, generation, *, target_url=None):
        async with self.lock:
            if generation != self.generation:
                return
            if not self._explicit_config:
                if await self._reload_stored_tokens():
                    return
                if self.outcome == "login_failed":
                    raise CoursesError(
                        "AUTH_FAILED: Run 'fit-courses-mcp login' in a terminal to sign in again."
                    )
                if self.refresh_token and target_url:
                    refreshed, next_refresh = await http_refresh(
                        self.refresh_token, target_url
                    )
                    if refreshed:
                        self.token = refreshed
                        self.refresh_token = next_refresh
                        await self._persist_tokens(refreshed, next_refresh)
                        self.outcome = "signed_in"
                        self.generation += 1
                        return
                    self.refresh_token = None
                if not self.token and not self.generation:
                    raise CoursesError(
                        "AUTH_REQUIRED: Run 'fit-courses-mcp login' in a terminal to sign in to FIT Courses."
                    )
                self.outcome = "cookie_rejected"
                async_playwright, _ = _load_playwright()
                if not (display_available() and async_playwright is not None):
                    raise CoursesError(
                        "AUTH_REQUIRED: Your saved FIT Courses session expired. "
                        "Run 'fit-courses-mcp login' in a terminal, then retry."
                    )
                if self.approval == "unasked":
                    self.approval = "granted" if await ask_renewal(ctx) else "declined"
                if self.approval != "granted":
                    raise CoursesError(
                        "RENEWAL_DECLINED: Run 'fit-courses-mcp login' in a terminal to sign in again."
                    )
                try:
                    tokens = await browser_login(None, None)
                except CoursesError:
                    self.outcome = "login_failed"
                    raise
                access_token, refresh_token = _unpack_tokens(tokens)
                self.token = access_token
                self.refresh_token = refresh_token
                await self._persist_tokens(access_token, refresh_token)
                self.outcome = "signed_in"
                self.generation += 1
                return

            if self.outcome == "login_failed":
                raise CoursesError(
                    "AUTH_FAILED: Update the configuration and restart to retry sign-in."
                )
            if self.token or self.generation:
                self.outcome = "cookie_rejected"
                if self.approval == "unasked":
                    self.approval = "granted" if await ask_renewal(ctx) else "declined"
                if self.approval != "granted":
                    raise CoursesError(
                        "RENEWAL_DECLINED: Supply a fresh cookie locally and restart."
                    )
                if self.refresh_token and target_url:
                    refreshed, next_refresh = await http_refresh(
                        self.refresh_token, target_url
                    )
                    if refreshed:
                        self.token = refreshed
                        self.refresh_token = next_refresh
                        self.outcome = "signed_in"
                        self.generation += 1
                        return
                    self.refresh_token = None
            elif not self.username:
                raise CoursesError(
                    "AUTH_REQUIRED: Run 'fit-courses-mcp login' in a terminal to sign in to FIT Courses."
                )
            try:
                if self.username:
                    try:
                        tokens = await http_login(self.username, self.password)
                    except InteractiveAuthRequired as err:
                        async_playwright, _ = _load_playwright()
                        if display_available() and async_playwright is not None:
                            tokens = await browser_login(self.username, self.password)
                        else:
                            detail = str(err)
                            prefix = (
                                ""
                                if detail.startswith("INTERACTION_REQUIRED:")
                                else "INTERACTION_REQUIRED: "
                            )
                            raise CoursesError(
                                f"{prefix}{detail} Install optional '.[browser]' support (and run 'playwright install chromium') "
                                "or run 'fit-courses-mcp login' in a terminal."
                            ) from None
                else:
                    tokens = await browser_login(None, None)
            except CoursesError:
                self.outcome = "login_failed"
                raise
            self.token, self.refresh_token = _unpack_tokens(tokens)
            self.outcome = "signed_in"
            self.generation += 1
