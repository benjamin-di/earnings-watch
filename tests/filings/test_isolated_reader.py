"""Each document is read in its own process, without the pictures it carries."""

from __future__ import annotations

import asyncio
import base64
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import httpx
import pytest

from filings_library.extractor import app as extractor_app
from filings_library.extractor import isolated
from filings_library.extractor.html_ixbrl import extract_html_ixbrl

PAGE = b"<html><body><h2>Results</h2><p>Net income was 12.</p>%s<p>Equity was 90.</p></body></html>"


def _client() -> httpx.AsyncClient:
    app = extractor_app.create_extractor_app(isolate=True)
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://reader.example"
    )


@pytest.mark.asyncio
async def test_the_isolated_reader_gives_the_same_document() -> None:
    page = PAGE % b""
    assert await isolated.read_document_isolated("html", page) == extract_html_ixbrl(page)


@pytest.mark.asyncio
async def test_an_unreadable_file_is_refused_with_its_reason() -> None:
    async with _client() as client:
        answer = await client.post("/extract", params={"filename": "a.xlsx"}, content=b"not a zip")
    assert answer.status_code == 422
    assert answer.json()["error"] == "extraction_failed"
    assert answer.json()["detail"]


@pytest.mark.asyncio
async def test_a_killed_reader_does_not_take_the_service_down(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    killed = tmp_path / "python"
    killed.write_text("#!/bin/sh\nkill -9 $$\n")
    killed.chmod(0o755)
    async with _client() as client:
        with monkeypatch.context() as m:
            m.setattr(isolated.sys, "executable", str(killed))
            refused = await client.post(
                "/extract", params={"filename": "a.html"}, content=PAGE % b"x"
            )
        read = await client.post("/extract", params={"filename": "a.html"}, content=PAGE % b"")
    assert (refused.status_code, refused.json()["error"]) == (503, "reader_stopped")
    assert read.status_code == 200


@pytest.mark.asyncio
async def test_a_reader_that_takes_too_long_is_stopped_with_its_tools(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tool = tmp_path / "tool.pid"
    slow = tmp_path / "python"
    slow.write_text(
        f"#!/bin/sh\necho x > $TMPDIR/input.pdf && touch {tmp_path}/wrote\n"
        f"sleep 60 &\necho $! > {tool}\nwait\n"
    )
    slow.chmod(0o755)
    monkeypatch.setattr(isolated.sys, "executable", str(slow))
    files = tmp_path / "files"
    files.mkdir()
    monkeypatch.setattr(isolated.tempfile, "tempdir", str(files))
    with pytest.raises(isolated.ReaderStoppedError, match="not read within"):
        await isolated.read_document_isolated("html", b"x", timeout=1.0)
    assert (tmp_path / "wrote").exists()
    assert not list(files.iterdir()), "a stopped reader leaves no files"
    state = Path(f"/proc/{tool.read_text().strip()}/stat")
    for _ in range(50):
        # The process can be reaped even after procfs opens its stat file.
        try:
            status = state.read_text()
        except (FileNotFoundError, ProcessLookupError):
            return
        if status.split()[2] == "Z":
            return
        await asyncio.sleep(0.1)
    pytest.fail("the tool outlived its reader")


@pytest.mark.parametrize("quote", ['"', "'"])
def test_embedded_pictures_change_nothing_in_the_text(quote: str) -> None:
    picture = base64.encodebytes(os.urandom(4000)).decode()
    page = PAGE % f"<img src={quote}data:image/png;base64,{picture}{quote}/>".encode()
    font = f"<style>@font-face{{src:url(data:font/woff2;charset=utf-8;base64,{picture})}}</style>"
    page = page.replace(b"<body>", b"<head>" + font.encode() + b"</head><body>")
    assert extract_html_ixbrl(page) == extract_html_ixbrl(PAGE % b"")
    assert extract_html_ixbrl(page.decode()) == extract_html_ixbrl(page)


def test_a_report_full_of_pictures_needs_little_more_than_its_size() -> None:
    """80 MB of pictures took over 500 MB when they went through the parser."""
    script = textwrap.dedent(
        """
        import resource
        from filings_library.extractor.html_ixbrl import extract_html_ixbrl
        before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        img = b'<img src="data:image/png;base64,' + b"QUJD" * 1_000_000 + b'"/>'
        page = b"<html><body><p>Equity was 90.</p>" + img * 20 + b"</body></html>"
        assert "Equity was 90." in extract_html_ixbrl(page).markdown
        print((resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - before) // 1024)
        """
    )
    out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True)
    assert int(out.stdout) < 250
