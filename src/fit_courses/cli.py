"""Interactive CLI commands for managing saved FIT Courses sessions."""

import getpass
import sys

from . import auth
from .auth import CoursesError, _unpack_tokens
from .token_store import TokenStore, TokenStoreError


async def run_login(
    *,
    browser: bool = False,
    force_file: bool = False,
    username: str | None = None,
    token_store: TokenStore | None = None,
    input_fn=input,
    getpass_fn=getpass.getpass,
    isatty_fn=None,
    out=None,
    err=None,
) -> int:
    store = token_store if token_store is not None else TokenStore()
    out = out if out is not None else sys.stdout
    err = err if err is not None else sys.stderr
    isatty = isatty_fn if isatty_fn is not None else sys.stdin.isatty

    try:
        if browser:
            print("Opening FIT Courses sign-in in a browser window...", file=err)
            allow = auth._ALLOW_SSH_LOCAL_DISPLAY.set(True)
            try:
                tokens = await auth.browser_login(None, None)
            finally:
                auth._ALLOW_SSH_LOCAL_DISPLAY.reset(allow)
        else:
            user = (username or "").strip()
            if not user:
                if not isatty():
                    print(
                        "Interactive sign-in requires a terminal. Run 'fit-courses-mcp login' "
                        "in a terminal or use '--browser'.",
                        file=err,
                    )
                    return 2
                user = input_fn("FIT username: ").strip()
                if not user:
                    print("FIT username is required.", file=err)
                    return 2
            if not isatty():
                print(
                    "Interactive password entry requires a terminal. Run 'fit-courses-mcp login' "
                    "in a terminal or use '--browser'.",
                    file=err,
                )
                return 2
            password = getpass_fn("FIT password: ")
            if not password:
                print("FIT password is required.", file=err)
                return 2
            try:
                try:
                    tokens = await auth.http_login(user, password)
                except auth.InteractiveAuthRequired as exc:
                    async_playwright, _ = auth._load_playwright()
                    if auth.display_available() and async_playwright is not None:
                        print(
                            "FIT requested an interactive step (such as MFA); opening browser sign-in...",
                            file=err,
                        )
                        tokens = await auth.browser_login(user, password)
                    else:
                        raise CoursesError(
                            f"{exc} Install optional '.[browser]' support (and run "
                            "'playwright install chromium') and re-run 'fit-courses-mcp login --browser'."
                        ) from None
            finally:
                password = None

        access_token, refresh_token = _unpack_tokens(tokens)
        has_refresh = bool(refresh_token)
        try:
            backend = store.save(access_token, refresh_token, force_file=force_file)
        finally:
            access_token = None
            refresh_token = None
    except (KeyboardInterrupt, EOFError):
        print("\nSign-in cancelled.", file=err)
        return 130
    except (CoursesError, TokenStoreError) as exc:
        print(str(exc), file=err)
        return 1

    if backend == "keyring":
        print(
            "Signed in to FIT Courses. Session tokens saved to OS keyring.",
            file=out,
        )
    elif force_file:
        print(
            f"Signed in to FIT Courses. Session tokens saved to {store.path} (mode 0600).",
            file=out,
        )
    else:
        print(
            f"Signed in to FIT Courses. OS keyring unavailable; session tokens saved to {store.path} (mode 0600).",
            file=out,
        )

    if has_refresh:
        print(
            "Automatic token renewal is enabled. Your university password was not stored.",
            file=out,
        )
    else:
        print(
            "Your university password was not stored. FIT did not issue a refresh token; "
            "re-run 'fit-courses-mcp login' if the session expires.",
            file=out,
        )
    return 0


def run_logout(*, token_store: TokenStore | None = None, out=None) -> int:
    store = token_store if token_store is not None else TokenStore()
    out = out if out is not None else sys.stdout
    try:
        removed = store.clear()
    except TokenStoreError as exc:
        print(str(exc), file=out)
        return 1
    if not removed:
        print("No saved FIT Courses session found.", file=out)
        return 0
    labels = [
        "OS keyring" if b == "keyring" else f"token file ({store.path})"
        for b in removed
    ]
    print(
        f"Cleared saved FIT Courses session from {' and '.join(labels)}.",
        file=out,
    )
    return 0


def run_status(*, token_store: TokenStore | None = None, out=None) -> int:
    store = token_store if token_store is not None else TokenStore()
    out = out if out is not None else sys.stdout
    try:
        info = store.status()
    except TokenStoreError as exc:
        print(str(exc), file=out)
        return 1
    if not info["authenticated"]:
        print("FIT Courses session: not signed in", file=out)
        print("Run 'fit-courses-mcp login' to sign in.", file=out)
        return 0
    storage = (
        "OS keyring"
        if info["backend"] == "keyring"
        else f"private token file ({info['token_file']})"
    )
    renewal = (
        "yes (refresh token stored)"
        if info["has_refresh_token"]
        else "no (access token only)"
    )
    print("FIT Courses session: signed in", file=out)
    print(f"Storage: {storage}", file=out)
    print(f"Automatic renewal: {renewal}", file=out)
    return 0
