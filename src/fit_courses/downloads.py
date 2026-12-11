"""Save discovered attachments into folders the user approves once per session."""

import asyncio
import os
import secrets
import stat
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import unquote, urlsplit

from pydantic import BaseModel

from .auth import CoursesError


class AllowDownloads(BaseModel):
    approve: bool


def supports_form_elicitation(ctx):
    try:
        capabilities = ctx.session.client_params.capabilities
    except AttributeError:
        return False
    elicitation = getattr(capabilities, "elicitation", None)
    return elicitation is not None and (
        getattr(elicitation, "form", None) is not None
        or getattr(elicitation, "url", None) is None
    )


def safe_filename(name):
    name = (name or "").strip()
    if (
        not name
        or name in (".", "..")
        or not name.isprintable()
        or any(c in name for c in "/\\\x00")
        or len(name.encode("utf-8", errors="replace")) > 255
    ):
        raise CoursesError("INVALID_FILENAME: Use a plain file name without folders.")
    return name


def _inside(path, folder):
    return path == folder or path.is_relative_to(folder)


class Downloads:
    """Per-connection download approvals. Nothing is written outside approved folders."""

    def __init__(self, preapproved=None):
        self.approved = []
        self.declined = set()
        self.lock = asyncio.Lock()
        self.default = None
        if preapproved:
            folder = Path(preapproved).expanduser()
            if not folder.is_absolute() or not str(folder).isprintable():
                raise CoursesError("The download folder must be an absolute path.")
            self.default = folder.resolve()
            self.approved.append(self.default)

    def clear(self):
        self.approved.clear()
        self.declined.clear()

    def folder(self, directory):
        if not directory:
            if self.default is None:
                raise CoursesError(
                    "DOWNLOAD_DIR_REQUIRED: Supply an absolute directory to save into."
                )
            return self.default
        folder = Path(directory).expanduser()
        if not folder.is_absolute() or not str(folder).isprintable():
            raise CoursesError("INVALID_DIRECTORY: Use an absolute directory path.")
        return folder.resolve()

    async def approve(self, folder, ctx):
        async with self.lock:
            if any(_inside(folder, ok) for ok in self.approved):
                return
            if folder in self.declined:
                raise CoursesError(
                    "DOWNLOAD_DECLINED: Saving into this folder was declined for this session."
                )
            if ctx is None or not supports_form_elicitation(ctx):
                raise CoursesError(
                    "DOWNLOAD_NOT_APPROVED: This MCP client cannot show approval prompts. "
                    "Restart the server with --download-dir /absolute/folder to pre-approve a folder."
                )
            result = await ctx.elicit(
                f"May FIT Courses save course files into {folder} (including its subfolders) for this session?",
                AllowDownloads,
            )
            if result.action == "accept" and result.data.approve:
                self.approved.append(folder)
                return
            self.declined.add(folder)
            raise CoursesError(
                "DOWNLOAD_DECLINED: Saving into this folder was declined for this session."
            )

    @contextmanager
    def _directory(self, folder):
        # Walk the approved canonical path without following later symlink changes.
        if ".." in folder.parts or not any(_inside(folder, ok) for ok in self.approved):
            raise CoursesError(
                "INVALID_DIRECTORY: The folder is outside the approved one."
            )
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        current = os.open(folder.anchor, flags)
        try:
            for part in folder.parts[1:]:
                try:
                    child = os.open(part, flags, dir_fd=current)
                except FileNotFoundError:
                    try:
                        os.mkdir(part, 0o700, dir_fd=current)
                    except FileExistsError:
                        pass  # Another download may have created the same folder.
                    child = os.open(part, flags, dir_fd=current)
                os.close(current)
                current = child
            yield current
        finally:
            os.close(current)

    async def confirm_overwrite(self, target, ctx):
        if not supports_form_elicitation(ctx):
            raise CoursesError(
                "OVERWRITE_NOT_APPROVED: Choose another filename or use a client with prompts."
            )
        async with self.lock:
            result = await ctx.elicit(
                f"Replace the existing file {target!s} with the downloaded attachment? Its current contents will be lost.",
                AllowDownloads,
            )
            if result.action != "accept" or not result.data.approve:
                raise CoursesError("OVERWRITE_DECLINED: Existing file kept.")

    def write(self, folder, filename, content, overwrite):
        filename = safe_filename(filename)
        with self._directory(folder) as directory:
            try:
                info = os.stat(filename, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                info = None
            if info and not stat.S_ISREG(info.st_mode):
                raise CoursesError(
                    "INVALID_FILENAME: The target is not a regular file."
                )
            if info and not overwrite:
                raise FileExistsError(filename)
            temp = f".fit-{secrets.token_hex(16)}.part"
            fd = os.open(
                temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory
            )
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(content)
                if info and overwrite:
                    os.replace(
                        temp, filename, src_dir_fd=directory, dst_dir_fd=directory
                    )
                else:
                    # Atomic publication without replacing a concurrent writer's file.
                    os.link(
                        temp,
                        filename,
                        src_dir_fd=directory,
                        dst_dir_fd=directory,
                        follow_symlinks=False,
                    )
            finally:
                try:
                    os.unlink(temp, dir_fd=directory)
                except FileNotFoundError:
                    pass
        return folder / filename, info is not None


async def download(
    materials, downloads, code, snapshot, url, directory, filename, overwrite, ctx
):
    root, target = await materials.reference(snapshot, code, url, "attachment")
    folder = downloads.folder(directory)
    if filename:
        filename = safe_filename(filename)
    await downloads.approve(folder, ctx)
    doc = await materials._fetch_attachment_doc(root, target, ctx, force_full=True)
    name = filename or safe_filename(unquote(urlsplit(doc.url).path.rsplit("/", 1)[-1]))
    try:
        try:
            path, existed = await asyncio.to_thread(
                downloads.write, folder, name, doc.content, False
            )
        except FileExistsError:
            if not overwrite:
                raise CoursesError(
                    "FILE_EXISTS: Choose another filename or request an overwrite."
                ) from None
            await downloads.confirm_overwrite(folder / name, ctx)
            path, existed = await asyncio.to_thread(
                downloads.write, folder, name, doc.content, True
            )
    except OSError:
        raise CoursesError(
            "WRITE_FAILED: Could not save the file into the folder."
        ) from None
    return {
        "source": doc.url,
        "path": str(path),
        "filename": name,
        "media_type": doc.media_type or None,
        "bytes": len(doc.content),
        "overwritten": existed,
    }
