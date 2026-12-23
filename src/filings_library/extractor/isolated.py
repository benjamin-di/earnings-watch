"""Read one document in a process of its own.

Reading a large report needs several times its size in memory, and Python keeps part of that
afterwards. In a process that ends with the document, nothing adds up over many reports, and a
report that needs too much ends its own process instead of the service.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import tempfile
from collections.abc import Callable
from typing import Any

from filings_library.extractor.html_ixbrl import extract_html_ixbrl
from filings_library.extractor.pdf_extract import EncryptedPdfError, extract_pdf
from filings_library.extractor.pptx_extract import extract_pptx
from filings_library.extractor.xlsx_extract import extract_xlsx
from filings_library.models import ExtractedDocument

_READERS: dict[str, Callable[[bytes], ExtractedDocument]] = {
    "html": extract_html_ixbrl,
    "pdf": extract_pdf,
    "pptx": extract_pptx,
    "xlsx": extract_xlsx,
}
# Just inside the 120 s the client waits, so it hears the reason.
ISOLATED_TIMEOUT_SECONDS = 115.0


class ReaderStoppedError(RuntimeError):
    """The reading process ended without an answer: out of memory, out of time, or a crash."""


def read_document(kind: str, body: bytes) -> ExtractedDocument:
    return _READERS[kind](body)


def _stop(proc: asyncio.subprocess.Process) -> None:
    """End the reader and the tools it started (qpdf, pdftotext, tesseract)."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


async def read_document_isolated(
    kind: str, body: bytes, *, timeout: float = ISOLATED_TIMEOUT_SECONDS
) -> ExtractedDocument:
    # A killed reader cannot remove its files, so they live in a directory of ours.
    with tempfile.TemporaryDirectory(prefix="reader-", ignore_cleanup_errors=True) as files:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "filings_library.extractor.isolated",
            kind,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            start_new_session=True,
            env={**os.environ, "TMPDIR": files},
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(body), timeout)
        except TimeoutError as exc:
            raise ReaderStoppedError(f"not read within {timeout:.0f} seconds") from exc
        finally:
            _stop(proc)
            await proc.wait()
    if proc.returncode != 0:
        raise ReaderStoppedError(f"the reader ended with status {proc.returncode}")
    answer: dict[str, Any] = json.loads(out)
    if answer.get("error") == "encrypted_pdf":
        raise EncryptedPdfError(answer["detail"])
    if "error" in answer:
        raise ValueError(answer["detail"])
    return ExtractedDocument.model_validate(answer["document"])


def _give_way_first() -> None:
    """When memory runs out, the kernel should end this process and not the service."""
    try:
        with open("/proc/self/oom_score_adj", "w", encoding="ascii") as f:
            f.write("1000")
    except OSError:
        pass


def main() -> int:
    _give_way_first()
    # Only the answer may reach the pipe; anything a library prints goes to the log.
    answer_fd = os.dup(1)
    os.dup2(2, 1)
    answer: dict[str, Any]
    try:
        answer = {"document": read_document(sys.argv[1], sys.stdin.buffer.read()).model_dump()}
    except EncryptedPdfError as exc:
        answer = {"error": "encrypted_pdf", "detail": str(exc)}
    except MemoryError:
        return 1
    except Exception as exc:
        answer = {"error": "extraction_failed", "detail": str(exc)}
    with os.fdopen(answer_fd, "wb") as out:
        out.write(json.dumps(answer).encode("utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
