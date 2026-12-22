"""Issuer PDFs are untrusted: a small file must not take the worker's memory."""

import subprocess
import sys
import zlib

import pytest


def character_map_bomb(entries: int) -> bytes:
    """A one-page PDF whose font carries one hugely oversized, highly compressible range."""
    cmap = zlib.compress(
        b"begincmap\n1 begincodespacerange\n<00> <ff>\nendcodespacerange\n"
        b"1 beginbfrange\n<00> <01> [" + b"<41> " * entries + b"]\nendbfrange\nendcmap\n",
        9,
    )

    def stream(head: bytes, body: bytes) -> bytes:
        return b"<<%s/Length %d>>stream\n%s\nendstream" % (head, len(body), body)

    objects = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R"
        b"/Resources<</Font<</F 5 0 R>>>>>>",
        stream(b"", b"BT /F 9 Tf 72 720 Td <01> Tj ET"),
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica/ToUnicode 6 0 R>>",
        stream(b"/Filter/FlateDecode", cmap),
    ]
    out, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    table = b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    trailer = b"trailer<</Size 7/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % len(out)
    return out + b"xref\n0 7\n0000000000 65535 f \n" + table + trailer


@pytest.mark.skipif(sys.platform != "linux", reason="peak memory is read as Linux reports it")
def test_oversized_character_map_stays_within_the_workers_memory(tmp_path):
    """GHSA-vxwm-8m4v-3m2w: a 100 KB PDF took over 1 GB while its text was read."""
    bomb = character_map_bomb(8_000_000)
    assert len(bomb) < 100_000
    source = tmp_path / "bomb.pdf"
    source.write_bytes(bomb)
    child = (
        "import pathlib, resource, sys\n"
        "from earnings_watch.providers.pdf import extract_pdf_text\n"
        "try:\n    extract_pdf_text(pathlib.Path(sys.argv[1]).read_bytes())\n"
        "except ValueError:\n    pass\n"
        "print(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", child, str(source)], capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0, done.stderr
    assert int(done.stdout) < 500
