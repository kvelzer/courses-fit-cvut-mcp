"""Opt-in smoke test of the installed stdio command against live course sites."""

import os
import shutil
import sys
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters, stdio_client


@pytest.mark.asyncio
@pytest.mark.skipif(
    os.getenv("FIT_COURSES_LIVE") != "1", reason="requires the live FIT portal"
)
async def test_installed_server(tmp_path):
    command = shutil.which("fit-courses-mcp") or str(
        Path(sys.executable).with_name("fit-courses-mcp")
    )
    env_file = os.getenv("FIT_COURSES_LIVE_ENV_FILE")
    args = ["--env-file", env_file] if env_file else []
    args += ["--download-dir", str(tmp_path)]
    # Never pick up the developer's saved session. Only the optional, explicit
    # environment file may authenticate the protected part of this test.
    params = StdioServerParameters(
        command=command,
        args=args,
        cwd=tmp_path,
        env={
            "XDG_CONFIG_HOME": str(tmp_path / "config"),
            "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
        },
    )
    async with stdio_client(params) as streams, ClientSession(*streams) as session:
        await session.initialize()
        tools = await session.list_tools()
        assert {t.name for t in tools.tools} == {
            "list_snapshots",
            "find_courses",
            "list_pages",
            "list_attachments",
            "download_attachment",
            "search_attachments",
            "search_course_content",
            "read_page",
            "get_attachment",
            "get_attachment_image",
            "auth_status",
        }

        async def call(name, **arguments):
            result = await session.call_tool(name, arguments)
            assert not result.isError, name
            return result.structuredContent

        snapshots = await call("list_snapshots")
        assert snapshots["complete"] is True
        assert "B232" in snapshots["archives"]
        courses = await call("find_courses", query="BI-ML1.21")
        assert courses["results"][0]["code"] == "BI-ML1.21"
        szz = await call("find_courses", query="SZZ")
        assert szz["results"][0]["code"] == "SZZ"
        szz_docs = await call(
            "read_page",
            code="SZZ",
            url=(await call("list_pages", code="SZZ", query="stažení"))["results"][0][
                "url"
            ],
        )
        pdf_url = next(
            link["url"]
            for link in szz_docs["links"]
            if link["kind"] == "attachment" and link["url"].lower().endswith(".pdf")
        )
        pdf_res = await call(
            "get_attachment", code="SZZ", url=pdf_url, start_page=1, end_page=1
        )
        assert pdf_res["pages"] and "image_count" in pdf_res["pages"][0]
        img_res = await session.call_tool(
            "get_attachment_image",
            {"code": "SZZ", "url": pdf_url, "page": 1, "dpi": 100},
        )
        assert not img_res.isError
        assert any(
            c.type == "image" and c.mimeType == "image/jpeg" for c in img_res.content
        )
        szz_pdfs = await call("list_attachments", code="SZZ", extension="pdf")
        assert pdf_url in {row["url"] for row in szz_pdfs["results"]}
        listed = await call("get_attachment", code="SZZ", url=pdf_url)
        assert listed["pages"]
        saved = await call("download_attachment", code="SZZ", url=pdf_url)
        path = Path(saved["path"])
        assert path.parent == tmp_path.resolve() and path.read_bytes().startswith(
            b"%PDF-"
        )
        search = await call(
            "search_attachments", code="SZZ", query="zkouška", extension="pdf"
        )
        assert search["files_searched"] > 0
        archive = await call("read_page", code="BI-3DT.1", snapshot="B232")
        assert "/@B232/" in archive["source"] and archive["text"]
        if env_file:
            protected = await call("read_page", code="BIE-BEK.21")
            assert (
                protected["text"]
                and (await call("auth_status"))["last_outcome"] == "verified"
            )
