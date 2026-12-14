"""Persistent local storage for Courses OAuth tokens (OS keyring with private file fallback)."""

import json
import os
import re
import secrets
import stat
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

try:
    from keyring.errors import KeyringError as _KeyringError
except ImportError:
    _KeyringError = ()

_KEYRING_ERRORS = (_KeyringError, OSError, RuntimeError) if _KeyringError else (OSError, RuntimeError)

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
    if module_name.startswith(
        ("keyring.backends.fail", "keyring.backends.null")
    ):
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

    def _read_file(self) -> tuple[str, str | None] | None:
        try:
            info = os.lstat(self.path)
        except OSError:
            return None
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_TOKEN_FILE_BYTES:
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(self.path, flags)
        except OSError:
            return None
        try:
            finfo = os.fstat(fd)
            if not stat.S_ISREG(finfo.st_mode) or finfo.st_size > MAX_TOKEN_FILE_BYTES:
                os.close(fd)
                return None
        except OSError:
            os.close(fd)
            return None
        try:
            with os.fdopen(fd, "r", encoding="utf-8") as handle:
                raw = handle.read(MAX_TOKEN_FILE_BYTES + 1)
        except (OSError, UnicodeDecodeError):
            return None
        if len(raw) > MAX_TOKEN_FILE_BYTES:
            return None
        return _decode(raw)

    def _write_file(self, payload: str) -> None:
        parent = self.path.parent
        try:
            pinfo = os.lstat(parent)
            if stat.S_ISLNK(pinfo.st_mode) or not stat.S_ISDIR(pinfo.st_mode):
                raise TokenStoreError(
                    "Refusing to write tokens into a non-directory or symlinked folder."
                )
        except FileNotFoundError:
            try:
                parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            except OSError:
                raise TokenStoreError(
                    "Could not create private configuration directory for tokens."
                ) from None
        except OSError:
            raise TokenStoreError(
                "Could not inspect token configuration directory."
            ) from None

        try:
            os.chmod(parent, 0o700)
        except OSError:
            pass

        try:
            info = os.lstat(self.path)
            if not stat.S_ISREG(info.st_mode):
                raise TokenStoreError(
                    "Refusing to overwrite a non-regular token file."
                )
        except FileNotFoundError:
            pass
        except OSError:
            raise TokenStoreError("Could not inspect existing token file.") from None

        temp = parent / f".tokens-{secrets.token_hex(16)}.tmp"
        try:
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except OSError:
            raise TokenStoreError("Could not create temporary token file.") from None
        try:
            handle = os.fdopen(fd, "w", encoding="utf-8")
        except (OSError, ValueError):
            os.close(fd)
            with suppress(OSError):
                os.unlink(temp)
            raise TokenStoreError("Could not open temporary token file.") from None
        try:
            with handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, self.path)
        except OSError:
            raise TokenStoreError("Could not save token file.") from None
        finally:
            try:
                os.unlink(temp)
            except FileNotFoundError:
                pass
            except OSError:
                pass

    def _delete_file(self) -> bool:
        try:
            info = os.lstat(self.path)
        except FileNotFoundError:
            return False
        except OSError:
            return False
        if not stat.S_ISREG(info.st_mode):
            return False
        try:
            os.unlink(self.path)
            return True
        except FileNotFoundError:
            return False
        except OSError:
            return False

    def load(self) -> StoredTokens | None:
        kr = self._usable_keyring()
        if kr is not None:
            try:
                raw = kr.get_password(SERVICE_NAME, ACCOUNT_NAME)
            except _KEYRING_ERRORS:
                raw = None
            decoded = _decode(raw)
            if decoded is not None:
                return StoredTokens(decoded[0], decoded[1], "keyring")

        decoded = self._read_file()
        if decoded is not None:
            return StoredTokens(decoded[0], decoded[1], "token_file")
        return None

    def save(
        self,
        access_token: str,
        refresh_token: str | None = None,
        *,
        force_file: bool = False,
    ) -> Backend:
        payload = _encode(access_token, refresh_token)
        if not force_file:
            kr = self._usable_keyring()
            if kr is not None:
                try:
                    kr.set_password(SERVICE_NAME, ACCOUNT_NAME, payload)
                except _KEYRING_ERRORS:
                    pass
                else:
                    self._delete_file()
                    return "keyring"

        self._write_file(payload)
        if force_file:
            kr = self._usable_keyring()
            if kr is not None:
                with suppress(*_KEYRING_ERRORS):
                    if kr.get_password(SERVICE_NAME, ACCOUNT_NAME) is not None:
                        kr.delete_password(SERVICE_NAME, ACCOUNT_NAME)
        return "token_file"

    def clear(self) -> list[Backend]:
        removed: list[Backend] = []
        kr = self._usable_keyring()
        if kr is not None:
            try:
                existing = kr.get_password(SERVICE_NAME, ACCOUNT_NAME)
            except _KEYRING_ERRORS:
                existing = None
            if existing is not None:
                with suppress(*_KEYRING_ERRORS):
                    kr.delete_password(SERVICE_NAME, ACCOUNT_NAME)
                    removed.append("keyring")
        if self._delete_file():
            removed.append("token_file")
        return removed

    def status(self) -> dict:
        stored = self.load()
        return {
            "authenticated": stored is not None,
            "backend": stored.backend if stored else None,
            "has_refresh_token": bool(stored and stored.refresh_token),
            "token_file": str(self.path),
        }
