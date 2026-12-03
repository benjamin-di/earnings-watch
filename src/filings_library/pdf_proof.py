"""Visual PDF Page Proof — pre-rendered WebP statement pages and CropBox-normalized word bboxes.

The worker pass (`sync_pdf_proof_artifacts_for_company`) runs only in the `filings` worker image
(which has `poppler-utils`, `pypdfium2`, and `pillow`). The read-only resolver (`locate_pdf_bbox`)
has zero native PDF/image dependencies so `serve` can import it safely.
"""

from __future__ import annotations

import io
import json
import re
import subprocess
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from filings_library.models import ArtifactKind, CompanyTarget

if TYPE_CHECKING:
    from filings_library.cas import ContentAddressedStore
    from filings_library.store import FilingsStore

PDF_PROOF_VERSION = "1"
PDF_WEBP_DPI = 150
PDF_WEBP_QUALITY = 80

_PAGE_LOC_RE = re.compile(r"^page:(\d+)$", re.I)
_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")
_XHTML_NS = {"x": "http://www.w3.org/1999/xhtml"}


def webp_converter_id(page: int) -> str:
    return f"pdf-page-webp:p{page}"


def bbox_converter_id(page: int) -> str:
    return f"pdf-page-bbox:p{page}"


def parse_page_locator(locator: str | None) -> int | None:
    if not locator:
        return None
    m = _PAGE_LOC_RE.match(locator.strip())
    if not m:
        return None
    pg = int(m.group(1))
    return pg if pg >= 1 else None


def normalize_poppler_bbox_to_cropbox(
    x_min: float,
    y_min: float,
    x_max: float,
    y_max: float,
    *,
    mediabox: tuple[float, float, float, float],
    cropbox: tuple[float, float, float, float],
    rotation: int = 0,
) -> tuple[float, float, float, float] | None:
    """Convert a Poppler MediaBox top-left word bbox into CropBox-normalized `[0..1]` coords.

    `mediabox` and `cropbox` are `(x0, y0, x1, y1)` in PDF points (bottom-left origin).
    `pypdfium2` renders the intersection of MediaBox and CropBox.
    """
    if rotation not in (0, 360):
        # Rotated statement pages are rare (0/267 in production); fall back safely.
        return None
    mx0, my0, mx1, my1 = mediabox
    cx0, cy0, cx1, cy1 = cropbox
    vx0 = max(mx0, cx0)
    vy0 = max(my0, cy0)
    vx1 = min(mx1, cx1)
    vy1 = min(my1, cy1)
    vw = vx1 - vx0
    vh = vy1 - vy0
    if vw <= 0.0 or vh <= 0.0:
        return None

    left_crop = vx0 - mx0
    top_crop = my1 - vy1

    nx0 = max(0.0, min(1.0, (x_min - left_crop) / vw))
    nx1 = max(0.0, min(1.0, (x_max - left_crop) / vw))
    ny0 = max(0.0, min(1.0, (y_min - top_crop) / vh))
    ny1 = max(0.0, min(1.0, (y_max - top_crop) / vh))
    if nx1 <= nx0 or ny1 <= ny0:
        return None
    return (round(nx0, 4), round(ny0, 4), round(nx1, 4), round(ny1, 4))


def parse_bbox_layout_xml(
    xml_text: str,
    *,
    page: int,
    mediabox: tuple[float, float, float, float] | None = None,
    cropbox: tuple[float, float, float, float] | None = None,
    rotation: int = 0,
) -> dict[str, Any]:
    """Parse `pdftotext -bbox-layout` XHTML into a compact CropBox-normalized word index."""
    if not xml_text or not xml_text.strip():
        return {"v": 1, "page": page, "w": 0.0, "h": 0.0, "words": []}
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return {"v": 1, "page": page, "w": 0.0, "h": 0.0, "words": []}

    page_el = root.find(".//x:page", _XHTML_NS)
    if page_el is None:
        return {"v": 1, "page": page, "w": 0.0, "h": 0.0, "words": []}
    pw = float(page_el.attrib.get("width", "0") or 0.0)
    ph = float(page_el.attrib.get("height", "0") or 0.0)
    if pw <= 0.0 or ph <= 0.0:
        return {"v": 1, "page": page, "w": 0.0, "h": 0.0, "words": []}

    eff_media = mediabox if mediabox is not None else (0.0, 0.0, pw, ph)
    eff_crop = cropbox if cropbox is not None else eff_media

    words_out: list[list[Any]] = []
    for w_el in root.findall(".//x:word", _XHTML_NS):
        txt = (w_el.text or "").strip()
        if not txt:
            continue
        try:
            x0 = float(w_el.attrib["xMin"])
            y0 = float(w_el.attrib["yMin"])
            x1 = float(w_el.attrib["xMax"])
            y1 = float(w_el.attrib["yMax"])
        except (KeyError, ValueError):
            continue
        norm = normalize_poppler_bbox_to_cropbox(
            x0, y0, x1, y1, mediabox=eff_media, cropbox=eff_crop, rotation=rotation
        )
        if norm is not None:
            words_out.append([txt, norm[0], norm[1], norm[2], norm[3]])

    return {
        "v": 1,
        "page": page,
        "w": round(eff_crop[2] - eff_crop[0], 2),
        "h": round(eff_crop[3] - eff_crop[1], 2),
        "words": words_out,
    }


def _parse_num_token(raw: str) -> float | None:
    s = (raw or "").strip()
    if not s or not any(ch.isdigit() for ch in s):
        return None
    neg = ("(" in s and ")" in s) or s.startswith("-") or s.startswith("−")
    cleaned = re.sub(r"[^0-9.,]", "", s)
    if not cleaned or not any(ch.isdigit() for ch in cleaned):
        return None
    if "." in cleaned and "," in cleaned:
        norm = (
            cleaned.replace(".", "").replace(",", ".")
            if cleaned.rfind(",") > cleaned.rfind(".")
            else cleaned.replace(",", "")
        )
    elif "." in cleaned and re.fullmatch(r"\d{1,3}(?:\.\d{3})+", cleaned):
        norm = cleaned.replace(".", "")
    elif "," in cleaned and re.fullmatch(r"\d{1,3}(?:,\d{3})+", cleaned):
        norm = cleaned.replace(",", "")
    elif cleaned.count(",") == 1 and "." not in cleaned:
        norm = cleaned.replace(",", ".")
    else:
        norm = cleaned.replace(",", "")
    if norm.count(".") > 1 or norm == ".":
        return None
    try:
        v = float(norm)
    except ValueError:
        return None
    return -abs(v) if neg else v


def _norm_printed_token(raw: str) -> str:
    return re.sub(r"[\s$€£¥₩,]+", "", (raw or "").strip()).replace("−", "-")


def locate_pdf_bbox(
    bbox_index: Mapping[str, Any],
    *,
    label: str = "",
    printed_value: str = "",
    target_val: float | None = None,
    source_scale: float | None = None,
    period_end: str = "",
) -> dict[str, Any]:
    """Locate the best normalized `[0..1]` bbox for a financial cell on a PDF page.

    Disambiguates duplicate printed numbers using row-label y-band overlap and
    column-header year x-band proximity.
    """
    raw_words = bbox_index.get("words") or []
    if not raw_words:
        return {
            "bbox": None,
            "printed_text": printed_value or None,
            "match_count": 0,
            "confidence": "page-only",
        }

    words: list[tuple[str, float, float, float, float, float, float]] = []
    for item in raw_words:
        if not isinstance(item, (list, tuple)) or len(item) < 5:
            continue
        txt = str(item[0])
        x0, y0, x1, y1 = float(item[1]), float(item[2]), float(item[3]), float(item[4])
        words.append((txt, x0, y0, x1, y1, (x0 + x1) / 2.0, (y0 + y1) / 2.0))

    if not words:
        return {
            "bbox": None,
            "printed_text": printed_value or None,
            "match_count": 0,
            "confidence": "page-only",
        }

    norm_printed = _norm_printed_token(printed_value)
    expected_nums: list[float] = []
    if printed_value:
        pv_f = _parse_num_token(printed_value)
        if pv_f is not None:
            expected_nums.append(pv_f)
    if target_val is not None:
        scales: list[float] = [source_scale] if (source_scale and source_scale > 0) else []
        for sc in (1.0, 1e3, 1e6, 1e9):
            if sc not in scales:
                scales.append(sc)
        for sc in scales:
            expected_nums.append(target_val / sc)

    if not norm_printed and not expected_nums:
        return {"bbox": None, "printed_text": None, "match_count": 0, "confidence": "page-only"}

    # Find target year column centers in top 35% of page
    target_year = ""
    if period_end and len(period_end) >= 4 and period_end[:4].isdigit():
        target_year = period_end[:4]
    year_xcs: list[float] = []
    if target_year:
        for txt, _x0, _y0, _x1, _y1, xc, yc in words:
            if yc <= 0.35 and target_year in _YEAR_RE.findall(txt):
                year_xcs.append(xc)

    label_words = [
        w for w in re.sub(r"[^a-z0-9]+", " ", (label or "").lower()).split() if len(w) >= 2
    ]

    candidates: list[tuple[float, tuple[str, float, float, float, float]]] = []
    for txt, x0, y0, x1, y1, xc, yc in words:
        exact_tok = bool(norm_printed and _norm_printed_token(txt) == norm_printed)
        num_val = _parse_num_token(txt)
        num_match = False
        sign_match = False
        if not exact_tok and num_val is not None and expected_nums:
            for exp in expected_nums:
                tol = max(1e-3, abs(exp) * 5e-4)
                if abs(abs(num_val) - abs(exp)) <= tol:
                    num_match = True
                    if num_val * exp >= 0:
                        sign_match = True
                    break
        if not exact_tok and not num_match:
            continue

        # Row-label y-band overlap (tight band first, wider band for wrapped labels)
        l_score = 0.0
        if label_words:
            for band in (0.015, 0.028):
                left_text = " ".join(
                    w[0].lower() for w in words if abs(w[6] - yc) <= band and w[1] < x0
                )
                if left_text:
                    hits = sum(1 for lw in label_words if lw in left_text)
                    sc_band = hits / len(label_words)
                    if band > 0.015:
                        sc_band *= 0.85
                    if sc_band > l_score:
                        l_score = sc_band
                if l_score >= 0.8:
                    break

        col_bonus = 0.0
        if year_xcs and any(abs(xc - yx) <= 0.075 for yx in year_xcs):
            col_bonus = 1.5

        tok_bonus = 2.5 if exact_tok else (1.5 if sign_match else 0.8)
        score = l_score * 5.0 + tok_bonus + col_bonus
        candidates.append((score, (txt, x0, y0, x1, y1)))

    if not candidates:
        return {
            "bbox": None,
            "printed_text": printed_value or None,
            "match_count": 0,
            "confidence": "page-only",
        }

    candidates.sort(key=lambda item: item[0], reverse=True)
    best_score, (b_txt, bx0, by0, bx1, by1) = candidates[0]
    tied = sum(1 for sc, _ in candidates if abs(sc - best_score) < 1e-6)

    pad_x = 0.004
    pad_y = 0.003
    px0 = max(0.0, round(bx0 - pad_x, 4))
    py0 = max(0.0, round(by0 - pad_y, 4))
    px1 = min(1.0, round(bx1 + pad_x, 4))
    py1 = min(1.0, round(by1 + pad_y, 4))

    return {
        "bbox": {
            "x": px0,
            "y": py0,
            "w": round(max(0.005, px1 - px0), 4),
            "h": round(max(0.005, py1 - py0), 4),
        },
        "printed_text": b_txt,
        "match_count": len(candidates),
        "confidence": "exact" if tied == 1 else "ambiguous",
    }


def render_pdf_page_proof(
    pdf_path: Path,
    page: int,
    *,
    dpi: int = PDF_WEBP_DPI,
    quality: int = PDF_WEBP_QUALITY,
) -> tuple[bytes, dict[str, Any]]:
    """Render a single 1-indexed PDF page to WebP bytes and extract CropBox-normalized word bboxes."""
    import pypdfium2 as pdfium

    pdf = pdfium.PdfDocument(str(pdf_path))
    try:
        if page < 1 or page > len(pdf):
            raise IndexError(f"PDF page {page} out of range (1..{len(pdf)})")
        pdf_page = pdf[page - 1]
        rotation = int(pdf_page.get_rotation())
        mediabox = tuple(float(v) for v in pdf_page.get_mediabox())
        cropbox = tuple(float(v) for v in pdf_page.get_cropbox())
        bmp = pdf_page.render(scale=dpi / 72.0)
        pil_img = bmp.to_pil()
        buf = io.BytesIO()
        pil_img.save(buf, format="WEBP", quality=quality, method=4)
        webp_bytes = buf.getvalue()
    finally:
        pdf.close()

    proc = subprocess.run(
        ["pdftotext", "-f", str(page), "-l", str(page), "-bbox-layout", str(pdf_path), "-"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    xml_text = proc.stdout if proc.returncode == 0 else ""
    bbox_index = parse_bbox_layout_xml(
        xml_text,
        page=page,
        mediabox=(mediabox[0], mediabox[1], mediabox[2], mediabox[3]),
        cropbox=(cropbox[0], cropbox[1], cropbox[2], cropbox[3]),
        rotation=rotation,
    )
    return webp_bytes, bbox_index


def sync_pdf_proof_artifacts_for_company(
    company: CompanyTarget,
    store: FilingsStore,
    cas: ContentAddressedStore,
    *,
    max_pages: int = 120,
) -> int:
    """Pre-render WebP page images and CropBox-normalized bbox indices for PDF statement pages."""
    rows = store.conn.execute(
        """
        SELECT d.source_sha256, t.tree_sha256
        FROM filing_statement_trees t
        JOIN documents d ON d.document_id = t.document_id
        WHERE d.source_key = ?
          AND lower(COALESCE(d.source_mime, '')) LIKE '%pdf%'
        ORDER BY CASE WHEN d.filing_date = 'undated' THEN '' ELSE d.filing_date END DESC
        """,
        (company.source_key,),
    ).fetchall()

    needed: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    for r in rows:
        source_sha = str(r["source_sha256"] or "")
        tree_sha = str(r["tree_sha256"] or "")
        if not source_sha or not tree_sha or not cas.has(source_sha) or not cas.has(tree_sha):
            continue
        try:
            tree = json.loads(cas.get_bytes(tree_sha).decode("utf-8"))
        except Exception:
            continue
        for st_block in (tree.get("statements") or {}).values():
            if not isinstance(st_block, Mapping):
                continue
            for row_obj in st_block.get("rows") or ():
                if not isinstance(row_obj, Mapping):
                    continue
                for v in row_obj.get("values") or ():
                    if not isinstance(v, Mapping):
                        continue
                    pg = parse_page_locator(str(v.get("locator") or ""))
                    if pg is not None and (source_sha, pg) not in seen:
                        seen.add((source_sha, pg))
                        needed.append((source_sha, pg))

    generated = 0
    for source_sha, pg in needed:
        if generated >= max_pages:
            break
        has_webp = (
            store.get_artifact(
                source_sha256=source_sha,
                kind=ArtifactKind.PDF_PAGE_WEBP,
                converter_id=webp_converter_id(pg),
                converter_version=PDF_PROOF_VERSION,
            )
            is not None
        )
        has_bbox = (
            store.get_artifact(
                source_sha256=source_sha,
                kind=ArtifactKind.PDF_PAGE_BBOX,
                converter_id=bbox_converter_id(pg),
                converter_version=PDF_PROOF_VERSION,
            )
            is not None
        )
        if has_webp and has_bbox:
            continue

        pdf_path = cas.path_for(source_sha)
        if not pdf_path.is_file():
            continue
        try:
            webp_bytes, bbox_index = render_pdf_page_proof(pdf_path, pg)
        except Exception:
            continue

        bbox_bytes = json.dumps(bbox_index, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
        webp_sha = cas.put_bytes(webp_bytes)
        bbox_sha = cas.put_bytes(bbox_bytes)
        with store.transaction():
            store.put_artifact(
                source_sha256=source_sha,
                kind=ArtifactKind.PDF_PAGE_WEBP,
                converter_id=webp_converter_id(pg),
                converter_version=PDF_PROOF_VERSION,
                artifact_sha256=webp_sha,
                byte_size=len(webp_bytes),
            )
            store.put_artifact(
                source_sha256=source_sha,
                kind=ArtifactKind.PDF_PAGE_BBOX,
                converter_id=bbox_converter_id(pg),
                converter_version=PDF_PROOF_VERSION,
                artifact_sha256=bbox_sha,
                byte_size=len(bbox_bytes),
            )
        generated += 1

    return generated
