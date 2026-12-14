"""Persistent local storage for Courses OAuth tokens (OS keyring with private file fallback)."""

import asyncio
import fcntl
import json
import os
import re
import secrets
import stat
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

try:
    from keyring.errors import KeyringError as _KeyringError
except ImportError:
    _KeyringError = ()

_KEYRING_ERRORS = (
    (_KeyringError, OSError, RuntimeError) if _KeyringError else (OSError, RuntimeError)
)

SERVICE_NAME = "fit-courses-mcp"
ACCOUNT_NAME = "courses.fit.cvut.cz"
MAX_TOKEN_FILE_BYTES = 64 * 1024

Backend = Literal["keyring", "token_file"]


class TokenStoreError(Exception):
    """Fixed, user-facing token storage failure without secret values."""


@dataclass(frozen=True)
class StoredTokens:
    access_token: str
    refresh_token: str | None
    backend: Backend
    revision: str = ""


def valid_token(value) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and bool(re.fullmatch(r"[!-~]+", value))
        and ";" not in value
    )


def default_token_path() -> Path:
    xdg = (os.environ.get("XDG_CONFIG_HOME") or "").strip()
    if xdg:
        base = Path(xdg).expanduser()
        if base.is_absolute():
            return base / SERVICE_NAME / "tokens.json"
    return Path.home() / ".config" / SERVICE_NAME / "tokens.json"


def _is_usable_backend(backend) -> bool:
    if backend is None:
        return False
    module_name = type(backend).__module__ or ""
    if module_name.startswith(("keyring.backends.fail", "keyring.backends.null")):
        return False
    children = getattr(backend, "backends", None)
    if children is not None:
        return any(_is_usable_backend(child) for child in children)
    priority = getattr(backend, "priority", 0)
    try:
        return float(priority) > 0
    except (TypeError, ValueError):
        return False


def _encode(access_token: str, refresh_token: str | None) -> str:
    if not valid_token(access_token):
        raise TokenStoreError("Invalid access token format.")
    if refresh_token is not None and not valid_token(refresh_token):
        raise TokenStoreError("Invalid refresh token format.")
    payload = {"oauth_access_token": access_token}
    if refresh_token:
        payload["oauth_refresh_token"] = refresh_token
    return json.dumps(payload)


def _decode(raw: str | None) -> tuple[str, str | None] | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    access = data.get("oauth_access_token")
    refresh = data.get("oauth_refresh_token")
    if not valid_token(access):
        return None
    if refresh is not None and not valid_token(refresh):
        refresh = None
    return access, refresh


class TokenStore:
    """Stores Courses OAuth tokens in the OS keyring, falling back to a 0600 file."""

    def __init__(
        self,
        *,
        path: Path | None = None,
        use_keyring: bool = True,
        keyring_module=None,
    ):
        self.path = path if path is not None else default_token_path()
        self.state = self.path.with_suffix(".state")
        self.use_keyring = use_keyring
        self._keyring_module = keyring_module

    def _usable_keyring(self):
        if not self.use_keyring:
            return None
        kr = self._keyring_module
        if kr is None:
            try:
                import keyring as kr
            except (ImportError, OSError, RuntimeError):
                return None
        try:
            backend = kr.get_keyring()
        except _KEYRING_ERRORS:
            return None
        if not _is_usable_backend(backend):
            return None
        return kr

    @contextmanager
    def _lock_file(self, suffix):
        try:
            parent = self.path.parent
            parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if not stat.S_ISDIR(parent.lstat().st_mode):
                raise TokenStoreError(
                    "Refusing to use a symlinked configuration directory."
                )
            fd = os.open(
                self.path.with_suffix(suffix),
                os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                0o600,
            )
        except OSError:
            raise TokenStoreError("Could not open the session lock.") from None
        try:
            yield fd
        finally:
            os.close(fd)

    @contextmanager
    def _locked(self):
        with self._lock_file(".lock") as fd:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
            except OSError:
                raise TokenStoreError("Could not lock session storage.") from None
            yield

    @asynccontextmanager
    async def refresh_lock(self):
        # Serialize refresh requests across clients without blocking CLI logout/login.
        with self._lock_file(".refresh.lock") as fd:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    await asyncio.sleep(0.05)
                except OSError:
                    raise TokenStoreError("Could not lock session renewal.") from None
            yield

    @staticmethod
    def _read(path):
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_TOKEN_FILE_BYTES:
                raise TokenStoreError("Invalid session file.")
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as handle:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise TokenStoreError("Invalid session file.")
                data = handle.read(MAX_TOKEN_FILE_BYTES + 1)
                if len(data) > MAX_TOKEN_FILE_BYTES:
                    raise TokenStoreError("Session file is too large.")
                return data.decode()
        except FileNotFoundError:
            return None
        except (OSError, UnicodeError):
            raise TokenStoreError("Could not read session storage.") from None

    @staticmethod
    def _write(path, payload):
        if len(payload.encode()) > MAX_TOKEN_FILE_BYTES:
            raise TokenStoreError("Session data is too large.")
        temp = path.parent / f".tokens-{secrets.token_hex(16)}.tmp"
        try:
            if path.is_symlink() or (path.exists() and not path.is_file()):
                raise TokenStoreError(
                    "Refusing to overwrite a non-regular session file."
                )
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temp, path)
            finally:
                with suppress(FileNotFoundError):
                    temp.unlink()
        except OSError:
            raise TokenStoreError("Could not save session storage.") from None

    def _state(self):
        # Legacy installations have no selector. Once present it is authoritative,
        # even if an old keyring entry becomes accessible again after logout.
        raw = self._read(self.state)
        if raw is None:
            return None, "", False
        try:
            data = json.loads(raw)
            backend = data["backend"]
            revision = data["revision"]
            if backend not in ("keyring", "token_file", "signed_out") or not isinstance(
                revision, str
            ):
                raise ValueError
            return backend, revision, bool(data.get("pending_keyring"))
        except (ValueError, KeyError, TypeError):
            raise TokenStoreError("Invalid saved session state.") from None

    def _select(self, backend, pending_keyring=False):
        revision = secrets.token_hex(16)
        self._write(
            self.state,
            json.dumps(
                {
                    "backend": backend,
                    "revision": revision,
                    "pending_keyring": pending_keyring,
                }
            ),
        )
        return revision

    def _load(self):
        backend, revision, _ = self._state()
        if backend == "signed_out":
            return None
        if backend != "token_file":
            kr = self._usable_keyring()
            if kr is None and backend == "keyring":
                raise TokenStoreError("Saved session keyring is unavailable.")
            if kr is not None:
                try:
                    raw = kr.get_password(SERVICE_NAME, ACCOUNT_NAME)
                except _KEYRING_ERRORS:
                    raise TokenStoreError("Could not read the OS keyring.") from None
                if raw is not None:
                    pair = _decode(raw)
                    if pair is None:
                        raise TokenStoreError("Invalid saved keyring session.")
                    return StoredTokens(*pair, "keyring", revision)
            if backend == "keyring":
                return None
        if backend is None and self.path.is_symlink():
            return None
        raw = self._read(self.path)
        if raw is None:
            return None
        pair = _decode(raw)
        if pair is None:
            raise TokenStoreError("Invalid saved token file.")
        return StoredTokens(*pair, "token_file", revision)

    def load(self):
        with self._locked():
            return self._load()

    @staticmethod
    def _delete_keyring(kr):
        if kr.get_password(SERVICE_NAME, ACCOUNT_NAME) is None:
            return False
        kr.delete_password(SERVICE_NAME, ACCOUNT_NAME)
        if kr.get_password(SERVICE_NAME, ACCOUNT_NAME) is not None:
            raise TokenStoreError("OS keyring deletion failed.")
        return True

    def _delete_file(self):
        try:
            if not stat.S_ISREG(self.path.lstat().st_mode):
                raise TokenStoreError("Refusing to delete a non-regular token file.")
            self.path.unlink()
            return True
        except FileNotFoundError:
            return False
        except OSError:
            raise TokenStoreError("Could not remove the token file.") from None

    def _save(self, access_token, refresh_token, force_file):
        payload = _encode(access_token, refresh_token)
        previous, _, pending = self._state()
        kr = self._usable_keyring()
        if not force_file and kr is not None:
            try:
                kr.set_password(SERVICE_NAME, ACCOUNT_NAME, payload)
                if kr.get_password(SERVICE_NAME, ACCOUNT_NAME) != payload:
                    raise TokenStoreError("Could not verify the saved keyring session.")
            except _KEYRING_ERRORS:
                pass
            else:
                revision = self._select("keyring")
                self._delete_file()
                return StoredTokens(access_token, refresh_token, "keyring", revision)

        self._write(self.path, payload)
        pending = pending or previous == "keyring" or kr is not None
        revision = self._select("token_file", pending)
        if kr is not None:
            try:
                self._delete_keyring(kr)
            except _KEYRING_ERRORS:
                # The selector prevents a stale credential from taking precedence.
                # Remember to retry deletion on logout, including when locked.
                pass
            else:
                revision = self._select("token_file")
        return StoredTokens(access_token, refresh_token, "token_file", revision)

    def save(self, access_token, refresh_token=None, *, force_file=False) -> Backend:
        with self._locked():
            return self._save(access_token, refresh_token, force_file).backend

    def replace_if_current(self, expected, access_token, refresh_token):
        with self._locked():
            if self._load() != expected:
                return None
            return self._save(
                access_token, refresh_token, expected.backend == "token_file"
            )

    def clear(self) -> list[Backend]:
        with self._locked():
            backend, _, pending = self._state()
            kr = self._usable_keyring()
            pending = pending or backend == "keyring" or kr is not None
            self._select("signed_out", pending)
            removed = []
            failed = []
            if kr is not None:
                try:
                    if self._delete_keyring(kr):
                        removed.append("keyring")
                except (*_KEYRING_ERRORS, TokenStoreError):
                    failed.append("OS keyring")
                else:
                    self._select("signed_out")
            elif pending:
                failed.append("OS keyring")
            try:
                if self._delete_file():
                    removed.append("token_file")
            except TokenStoreError:
                failed.append("token file")
            if failed:
                raise TokenStoreError(
                    "Could not confirm removal from "
                    + " and ".join(failed)
                    + ". Retry logout."
                )
            return removed

    def status(self) -> dict:
        stored = self.load()
        return {
            "authenticated": stored is not None,
            "backend": stored.backend if stored else None,
            "has_refresh_token": bool(stored and stored.refresh_token),
            "token_file": str(self.path),
        }
