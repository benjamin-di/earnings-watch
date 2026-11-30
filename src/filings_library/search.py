"""Scoped FTS5 financial search, unified virtual chunking, redline diff, and bounded reader."""

from __future__ import annotations

import difflib
import html
import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from filings_library.models import Citation, DocumentRecord, ExtractedSection, FormFamily
from filings_library.store import FilingsStore

_FORM_FAMILY_WEIGHTS: dict[str, float] = {
    FormFamily.ANNUAL_REPORT.value: 1.40,
    FormFamily.FINANCIAL_STATEMENTS.value: 1.30,
    FormFamily.TRANSCRIPT.value: 1.25,
    FormFamily.INTERIM_REPORT.value: 1.20,
    FormFamily.QUARTERLY_REPORT.value: 1.20,
    FormFamily.RESULTS_RELEASE.value: 1.05,
    FormFamily.CURRENT_REPORT.value: 1.00,
    FormFamily.PRESENTATION.value: 0.95,
    FormFamily.DATABOOK.value: 0.95,
    FormFamily.OFFERING.value: 0.90,
    FormFamily.CIRCULAR.value: 0.90,
    FormFamily.PROXY.value: 0.85,
    FormFamily.OTHER.value: 0.80,
    FormFamily.WEBCAST.value: 0.70,
}

# Chunk threshold for very large single-section documents (e.g. 100+ MB ESEF annual reports).
LARGE_SECTION_CHUNK_THRESHOLD = 48_000
TARGET_CHUNK_CHARS = 32_000

_FORMATTED_NUM_TOKEN_RE = re.compile(r"^[($€£¥]*(\d{1,3}(?:,\d{3})+(?:\.\d+)?)[)%]*$")
_QUOTED_OR_WORD_RE = re.compile(r'"([^"]+)"|(\S+)')
_WORD_RE = re.compile(r"[a-z0-9]+")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_HEADING_LINE_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*$", re.MULTILINE)
_HKEX_BRACKET_RE = re.compile(r"\[([^\]]+)\]")
_WORD_TOKEN_RE = re.compile(r"\S+\s*")

MIN_SEARCH_LIMIT = 1
MAX_SEARCH_LIMIT = 200
MIN_READ_MAX_CHARS = 100
MAX_READ_MAX_CHARS = 200_000


class DocumentNotFoundError(KeyError):
    """Raised when a document does not exist or is outside the caller's allowed scope."""


def format_display_form_type(form_type: str, adapter: str = "") -> str:
    """Clean raw HTML-entity-encoded HKEX categories and IR/ASR types into crisp badges."""
    raw = (form_type or "").strip()
    lower = raw.lower()
    if lower == "earnings_call_transcript_asr":
        return "Self-Transcribed (ASR)"
    if lower == "prepared_remarks":
        return "Prepared Remarks"
    if lower in {"transcript", "call_transcript", "q4-transcript"}:
        return "Official Transcript"
    if lower in {"presentation", "slides", "deck", "q4-pres"}:
        return "Presentation"
    if lower in {"webcast_replay", "webcast_page", "q4-webcast"}:
        return "Webcast"
    if lower in {"results_release", "earnings_release"}:
        return "Results Release"
    if lower == "databook":
        return "Databook"
    if lower == "financial_statements":
        return "Financial Statements"
    if lower == "interim_report":
        return "Interim Report"
    if lower == "annual_report":
        return "Annual Report"
    if lower == "quarterly_report":
        return "Quarterly Report"
    if lower == "current_report":
        return "Current Report"
    if lower == "proxy":
        return "Proxy"
    if lower == "circular":
        return "Circular"
    cleaned = _WS_RE.sub(" ", _HTML_TAG_RE.sub(" ", html.unescape(raw))).strip()
    if not cleaned:
        return "Filing"
    if adapter == "hkexnews" or len(cleaned) > 36:
        bracket_match = _HKEX_BRACKET_RE.search(cleaned)
        if bracket_match:
            inner = bracket_match.group(1).strip()
            primary = inner.split("/")[0].strip()
            if primary:
                return primary[:32]
        if len(cleaned) > 32:
            return cleaned[:29].rstrip() + "..."
    return cleaned


def transcript_origin_for(form_type: str, form_family: str) -> str | None:
    if (form_type or "").strip().lower() == "earnings_call_transcript_asr":
        return "asr"
    if str(form_family) == "transcript":
        return "official"
    return None


@dataclass(frozen=True)
class VirtualSection:
    locator: str
    title: str
    ordinal: int
    markdown: str
    ocr_used: bool
    parent_locator: str


def expand_sections_for_reader(sections: Sequence[ExtractedSection]) -> list[VirtualSection]:
    """Split oversized single-section docs (e.g. 1–2.4 MB ESEF HTML) into navigable chunks."""
    expanded: list[VirtualSection] = []
    ordinal = 0
    for sec in sections:
        md = sec.markdown or ""
        if len(md) <= LARGE_SECTION_CHUNK_THRESHOLD:
            expanded.append(
                VirtualSection(
                    locator=sec.locator,
                    title=sec.title or sec.locator,
                    ordinal=ordinal,
                    markdown=md,
                    ocr_used=sec.ocr_used,
                    parent_locator=sec.locator,
                )
            )
            ordinal += 1
            continue

        headings = list(_HEADING_LINE_RE.finditer(md))
        chunks: list[tuple[str, str]] = []
        if len(headings) >= 3:
            cur_title = sec.title or "Overview"
            cur_start = 0
            for m in headings:
                pos = m.start()
                if pos - cur_start >= TARGET_CHUNK_CHARS // 2:
                    piece = md[cur_start:pos].strip()
                    if piece:
                        chunks.append((cur_title, piece))
                    cur_title = m.group(2).strip()[:80]
                    cur_start = pos
            tail = md[cur_start:].strip()
            if tail:
                chunks.append((cur_title, tail))
        else:
            pos = 0
            part = 1
            while pos < len(md):
                end = min(pos + TARGET_CHUNK_CHARS, len(md))
                if end < len(md):
                    nl = md.rfind("\n\n", pos + TARGET_CHUNK_CHARS // 2, end)
                    if nl != -1:
                        end = nl
                piece = md[pos:end].strip()
                if piece:
                    chunks.append((f"{sec.title or 'Section'} (Part {part})", piece))
                    part += 1
                pos = end

        if not chunks:
            chunks = [(sec.title or sec.locator, md)]

        for idx, (chunk_title, chunk_md) in enumerate(chunks, start=1):
            expanded.append(
                VirtualSection(
                    locator=f"{sec.locator}#p{idx}",
                    title=chunk_title,
                    ordinal=ordinal,
                    markdown=chunk_md,
                    ocr_used=sec.ocr_used,
                    parent_locator=sec.locator,
                )
            )
            ordinal += 1
    return expanded


_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?\s*$", re.MULTILINE)


def count_query_hits(text: str, query: str) -> int:
    """Count case-insensitive occurrences of meaningful query tokens in `text`."""
    terms = [t.lower() for t in re.findall(r"[A-Za-z0-9][A-Za-z0-9._-]{1,}", query)]
    if not terms or not text:
        return 0
    low = text.lower()
    return sum(low.count(term) for term in set(terms))


def count_phrase_hits(text: str, query: str) -> int:
    """Count exact case-insensitive whitespace-normalized phrase occurrences for multi-word queries."""
    norm_q = _WS_RE.sub(" ", (query or "").strip()).lower()
    if " " not in norm_q or not text:
        return 0
    norm_text = _WS_RE.sub(" ", text).lower()
    return norm_text.count(norm_q)


def count_markdown_tables(text: str) -> int:
    """Count markdown table separator lines in a section chunk."""
    if not text or "|" not in text:
        return 0
    return len(_TABLE_SEP_RE.findall(text))


def find_previous_document_id(
    docs: Sequence[DocumentRecord], current: DocumentRecord
) -> str | None:
    """Find the immediately preceding filing of the same issuer and form family."""
    if not current.filing_date or current.filing_date == "undated":
        return None
    candidates = [
        d
        for d in docs
        if d.document_id != current.document_id
        and d.form_family == current.form_family
        and d.filing_date != "undated"
        and d.filing_date < current.filing_date
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda d: d.filing_date, reverse=True)
    return candidates[0].document_id


def compute_section_diff(
    old_markdown: str,
    new_markdown: str,
    *,
    changes_only: bool = False,
    max_chars: int = 80_000,
) -> dict[str, Any]:
    """Compute a paragraph-aligned word-level redline diff between two filing sections."""
    old_paras = [p.strip() for p in re.split(r"\n{2,}", old_markdown[:max_chars]) if p.strip()]
    new_paras = [p.strip() for p in re.split(r"\n{2,}", new_markdown[:max_chars]) if p.strip()]

    sm = difflib.SequenceMatcher(None, old_paras, new_paras, autojunk=False)
    hunks: list[dict[str, Any]] = []
    added_words = 0
    removed_words = 0

    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            if not changes_only:
                for p in new_paras[j1:j2]:
                    hunks.append({"kind": "equal", "spans": [{"op": "equal", "text": p}]})
        elif tag == "insert":
            for p in new_paras[j1:j2]:
                added_words += len(p.split())
                hunks.append({"kind": "insert", "spans": [{"op": "insert", "text": p}]})
        elif tag == "delete":
            for p in old_paras[i1:i2]:
                removed_words += len(p.split())
                hunks.append({"kind": "delete", "spans": [{"op": "delete", "text": p}]})
        elif tag == "replace":
            old_block = "\n\n".join(old_paras[i1:i2])
            new_block = "\n\n".join(new_paras[j1:j2])
            old_tokens = _WORD_TOKEN_RE.findall(old_block)
            new_tokens = _WORD_TOKEN_RE.findall(new_block)
            wsm = difflib.SequenceMatcher(None, old_tokens, new_tokens, autojunk=False)
            spans: list[dict[str, str]] = []
            for wtag, wi1, wi2, wj1, wj2 in wsm.get_opcodes():
                if wtag == "equal":
                    spans.append({"op": "equal", "text": "".join(new_tokens[wj1:wj2])})
                elif wtag == "delete":
                    txt = "".join(old_tokens[wi1:wi2])
                    removed_words += len(txt.split())
                    spans.append({"op": "delete", "text": txt})
                elif wtag == "insert":
                    txt = "".join(new_tokens[wj1:wj2])
                    added_words += len(txt.split())
                    spans.append({"op": "insert", "text": txt})
                elif wtag == "replace":
                    del_txt = "".join(old_tokens[wi1:wi2])
                    ins_txt = "".join(new_tokens[wj1:wj2])
                    removed_words += len(del_txt.split())
                    added_words += len(ins_txt.split())
                    if del_txt:
                        spans.append({"op": "delete", "text": del_txt})
                    if ins_txt:
                        spans.append({"op": "insert", "text": ins_txt})
            hunks.append({"kind": "replace", "spans": spans})

    return {
        "added_words": added_words,
        "removed_words": removed_words,
        "truncated": len(old_markdown) > max_chars or len(new_markdown) > max_chars,
        "hunks": hunks[:250],
    }


def render_diff_markdown(diff_payload: dict[str, Any]) -> str:
    """Render paragraph/word diff hunks into compact inline redline markdown."""
    blocks: list[str] = []
    for hunk in diff_payload.get("hunks", []):
        kind = hunk.get("kind")
        spans = hunk.get("spans", [])
        if kind == "insert":
            text = "".join(str(s.get("text") or "") for s in spans).strip()
            if text:
                blocks.append(f"{{+{text}+}}")
        elif kind == "delete":
            text = "".join(str(s.get("text") or "") for s in spans).strip()
            if text:
                blocks.append(f"[-{text}-]")
        elif kind == "equal":
            text = "".join(str(s.get("text") or "") for s in spans).strip()
            if text:
                blocks.append(text)
        else:
            parts: list[str] = []
            for span in spans:
                op = span.get("op")
                txt = str(span.get("text") or "")
                if not txt:
                    continue
                if op == "delete":
                    parts.append(f"[-{txt.strip()}-] ")
                elif op == "insert":
                    parts.append(f"{{+{txt.strip()}+}} ")
                else:
                    parts.append(txt)
            line = "".join(parts).strip()
            if line:
                blocks.append(line)
    return "\n\n".join(blocks)


def normalize_query(query: str) -> str:
    """Convert a user query into a safe FTS5 MATCH query with numeric normalization."""
    sanitized = _CONTROL_CHARS_RE.sub(" ", query or "")
    terms: list[str] = []
    for match in _QUOTED_OR_WORD_RE.finditer(sanitized.strip()):
        quoted, raw = match.group(1), match.group(2)
        if quoted is not None:
            cleaned = quoted.replace('"', " ").strip()
            if cleaned:
                terms.append(f'"{cleaned}"')
            continue
        if raw is None:
            continue
        num_match = _FORMATTED_NUM_TOKEN_RE.match(raw)
        if num_match:
            normalized = num_match.group(1).replace(",", "")
            terms.append(f'"{normalized}"')
            continue
        cleaned = re.sub(r"[^\w.\-]", "", raw)
        if not cleaned:
            continue
        if cleaned.upper() in {"AND", "OR", "NOT", "NEAR"}:
            terms.append(f'"{cleaned}"')
        elif "." in cleaned or "-" in cleaned:
            terms.append(f'"{cleaned}"')
        else:
            terms.append(cleaned)
    return " ".join(terms)


def _parse_iso_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _recency_multiplier(filing_date: str | None, reference_date: date) -> float:
    parsed = _parse_iso_date(filing_date)
    if parsed is None:
        return 0.70
    age_days = max(0, (reference_date - parsed).days)
    # 2-year half-life, floored at 0.35 so older annual reports remain discoverable.
    decay = 0.5 ** (age_days / 730.0)
    return float(max(0.35, min(1.0, decay)))


def _boilerplate_shingles(text: str) -> set[str]:
    words = _WORD_RE.findall(text.lower())
    if len(words) < 4:
        return {" ".join(words)} if words else set()
    return {" ".join(words[i : i + 4]) for i in range(len(words) - 3)}


def _is_near_duplicate(shingles_a: set[str], shingles_b: set[str], threshold: float = 0.80) -> bool:
    if not shingles_a or not shingles_b:
        return False
    inter = len(shingles_a & shingles_b)
    union = len(shingles_a | shingles_b)
    return (inter / union) >= threshold if union else False


def _make_snippet(text: str, query_tokens: list[str], max_len: int = 240) -> str:
    compact = " ".join(text.split())
    if len(compact) <= max_len:
        return compact
    lower = compact.lower()
    pos = -1
    for tok in query_tokens:
        idx = lower.find(tok)
        if idx != -1:
            pos = idx
            break
    if pos == -1:
        return compact[: max_len - 1].rstrip() + "…"
    start = max(0, pos - 60)
    end = min(len(compact), start + max_len)
    snippet = compact[start:end].strip()
    if start > 0:
        snippet = "…" + snippet
    if end < len(compact):
        snippet = snippet + "…"
    return snippet


def search_filings(
    store: FilingsStore,
    query: str,
    *,
    allowed_source_keys: Collection[str],
    source_key: str | None = None,
    form_family: FormFamily | str | None = None,
    form_families: Sequence[FormFamily | str] | None = None,
    language: str | None = None,
    since: str | None = None,
    limit: int = 20,
) -> list[Citation]:
    """Search filings strictly within `allowed_source_keys` using financial ranking."""
    allowed = sorted(set(allowed_source_keys))
    if not allowed:
        return []
    bounded_limit = max(MIN_SEARCH_LIMIT, min(int(limit), MAX_SEARCH_LIMIT))
    if source_key is not None:
        if source_key not in allowed:
            return []
        allowed = [source_key]

    fts_query = normalize_query(query)
    if not fts_query:
        return []

    placeholders = ",".join("?" for _ in allowed)
    clauses = [
        "fts_chunks MATCH ?",
        f"d.source_key IN ({placeholders})",
    ]
    params: list[Any] = [fts_query, *allowed]
    families: list[str] = []
    if form_family is not None:
        families.append(str(form_family))
    if form_families:
        families.extend(str(f).strip() for f in form_families if str(f).strip())
    if families:
        unique_families = sorted(set(families))
        fam_placeholders = ",".join("?" for _ in unique_families)
        clauses.append(f"d.form_family IN ({fam_placeholders})")
        params.extend(unique_families)
    if language is not None and language.strip():
        clauses.append("LOWER(d.language) = ?")
        params.append(language.strip().lower())
    if since is not None:
        clauses.append("d.filing_date != 'undated' AND d.filing_date >= ?")
        params.append(since)

    candidate_limit = max(bounded_limit * 6, 120)
    params.append(candidate_limit)

    sql = f"""
        SELECT
            d.document_id,
            d.source_key,
            d.adapter,
            d.form_type,
            d.form_family,
            d.title AS doc_title,
            d.period_end,
            d.filing_date,
            d.source_sha256,
            d.source_url,
            COALESCE(d.converter_id, 'unknown') AS converter_id,
            d.is_amendment,
            fts_chunks.locator,
            fts_chunks.title,
            fts_chunks.body,
            bm25(fts_chunks, 2.0, 1.0, 1.5) AS raw_bm25
        FROM fts_chunks
        JOIN documents d ON d.document_id = fts_chunks.document_id
        WHERE {" AND ".join(clauses)}
        ORDER BY raw_bm25 ASC
        LIMIT ?
    """
    rows = store.conn.execute(sql, params).fetchall()
    if not rows:
        return []

    superseded_rows = store.conn.execute(
        f"""
        SELECT DISTINCT supersedes_document_id
        FROM documents
        WHERE source_key IN ({placeholders})
          AND supersedes_document_id IS NOT NULL
        """,
        allowed,
    ).fetchall()
    superseded_ids = {str(r["supersedes_document_id"]) for r in superseded_rows}

    parsed_dates = [_parse_iso_date(r["filing_date"]) for r in rows]
    valid_dates = [d for d in parsed_dates if d is not None]
    reference_date = max(valid_dates) if valid_dates else date.today()
    if date.today() > reference_date:
        reference_date = date.today()

    query_tokens = [t.strip('"').lower() for t in fts_query.split() if t.strip('"')]

    scored: list[tuple[float, str, str, str, set[str], Citation]] = []
    for r in rows:
        raw_bm25 = float(r["raw_bm25"])
        bm25_rel = max(0.1, -raw_bm25 + 1.0)
        recency = _recency_multiplier(r["filing_date"], reference_date)
        family_weight = _FORM_FAMILY_WEIGHTS.get(str(r["form_family"]), 0.85)
        doc_id = str(r["document_id"])
        if doc_id in superseded_ids:
            supersession_weight = 0.30
        elif bool(r["is_amendment"]):
            supersession_weight = 1.08
        else:
            supersession_weight = 1.0

        score = round(bm25_rel * recency * family_weight * supersession_weight, 6)
        body_text = str(r["body"])
        snippet = _make_snippet(body_text, query_tokens)
        form_type = str(r["form_type"])
        adapter = str(r["adapter"] or "")
        citation = Citation(
            document_id=doc_id,
            source_key=str(r["source_key"]),
            form_type=form_type,
            form_family=str(r["form_family"]),
            title=str(r["doc_title"] or ""),
            display_form_type=format_display_form_type(form_type, adapter),
            period_end=r["period_end"],
            filing_date=str(r["filing_date"]),
            source_sha256=str(r["source_sha256"]),
            locator=str(r["locator"]),
            source_url=str(r["source_url"]),
            converter_id=str(r["converter_id"]),
            snippet=snippet,
            score=score,
        )
        scored.append(
            (
                score,
                "" if str(r["filing_date"]) == "undated" else str(r["filing_date"]),
                doc_id,
                str(r["locator"]),
                _boilerplate_shingles(body_text),
                citation,
            )
        )

    scored.sort(key=lambda item: (-item[0], item[1], item[2], item[3]))
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)

    results: list[Citation] = []
    seen_shingles_by_company: dict[str, list[set[str]]] = {}
    for _score, _fdate, _doc_id, _loc, shingles, citation in scored:
        prior_list = seen_shingles_by_company.setdefault(citation.source_key, [])
        if any(_is_near_duplicate(shingles, prev) for prev in prior_list):
            continue
        prior_list.append(shingles)
        results.append(citation)
        if len(results) >= bounded_limit:
            break

    return results


def read_document(
    store: FilingsStore,
    *,
    document_id: str,
    allowed_source_keys: Collection[str],
    start_locator: str | None = None,
    end_locator: str | None = None,
    max_chars: int = 24000,
    char_offset: int = 0,
) -> dict[str, Any]:
    """Read bounded sections of a document with unified virtual chunking and pagination."""
    bounded_max_chars = max(MIN_READ_MAX_CHARS, min(int(max_chars), MAX_READ_MAX_CHARS))
    bounded_offset = max(0, int(char_offset))
    allowed = set(allowed_source_keys)
    doc = store.get_document(document_id)
    if doc is None or doc.source_key not in allowed:
        raise DocumentNotFoundError(f"Document not found: {document_id}")

    expanded = expand_sections_for_reader(store.get_sections(document_id))
    total_sections = len(expanded)
    total_doc_chars = sum(len(s.markdown) for s in expanded)

    start_idx = 0
    if start_locator is not None:
        found_start = next(
            (
                i
                for i, s in enumerate(expanded)
                if s.locator == start_locator or s.parent_locator == start_locator
            ),
            None,
        )
        if found_start is None:
            selected: list[VirtualSection] = []
            start_idx = total_sections
        else:
            start_idx = found_start
            selected = expanded[start_idx:]
    else:
        selected = expanded

    end_abs_idx = total_sections - 1
    if end_locator is not None and selected:
        found_end = None
        for idx in range(len(selected) - 1, -1, -1):
            s = selected[idx]
            if s.locator == end_locator or s.parent_locator == end_locator:
                found_end = idx
                break
        if found_end is not None:
            selected = selected[: found_end + 1]
            end_abs_idx = start_idx + found_end

    out_sections: list[dict[str, Any]] = []
    citations: list[dict[str, Any]] = []
    total_chars = 0
    truncated = False
    converter_id = doc.converter_id or "unknown"
    disp_form = format_display_form_type(doc.form_type, str(doc.adapter))
    last_included_abs_idx: int | None = None
    next_char_offset: int | None = None

    for rel_idx, sec in enumerate(selected):
        abs_idx = start_idx + rel_idx
        remaining = bounded_max_chars - total_chars
        if remaining <= 0:
            truncated = True
            break
        raw_text = sec.markdown
        if rel_idx == 0 and bounded_offset > 0:
            if bounded_offset >= len(raw_text):
                continue
            text = raw_text[bounded_offset:]
            cur_offset = bounded_offset
        else:
            text = raw_text
            cur_offset = 0

        if len(text) > remaining:
            text = text[:remaining]
            truncated = True
            next_char_offset = cur_offset + len(text)
        total_chars += len(text)
        last_included_abs_idx = abs_idx
        out_sections.append(
            {
                "locator": sec.locator,
                "title": sec.title,
                "ordinal": sec.ordinal,
                "markdown": text,
                "ocr_used": sec.ocr_used,
            }
        )
        citation = Citation(
            document_id=doc.document_id,
            source_key=doc.source_key,
            form_type=doc.form_type,
            form_family=str(doc.form_family.value),
            title=doc.title,
            display_form_type=disp_form,
            period_end=doc.period_end,
            filing_date=doc.filing_date,
            source_sha256=doc.source_sha256,
            locator=sec.locator,
            source_url=doc.source_url,
            converter_id=converter_id,
            snippet=_make_snippet(text, [], max_len=200),
            score=1.0,
        )
        citations.append(citation.model_dump())
        if truncated:
            break

    prev_locator = expanded[start_idx - 1].locator if 0 < start_idx < total_sections else None
    next_locator: str | None = None
    if next_char_offset is not None and last_included_abs_idx is not None:
        # More characters remain within the last returned section; stay on its locator with next_char_offset
        next_locator = expanded[last_included_abs_idx].locator
    elif last_included_abs_idx is not None and last_included_abs_idx + 1 <= end_abs_idx:
        next_locator = expanded[last_included_abs_idx + 1].locator

    consumed_end_chars = 0
    if last_included_abs_idx is not None:
        if next_char_offset is not None:
            consumed_end_chars = len(expanded[last_included_abs_idx].markdown) - next_char_offset
        for idx in range(last_included_abs_idx + 1, end_abs_idx + 1):
            consumed_end_chars += len(expanded[idx].markdown)

    return {
        "document": doc.model_dump(),
        "sections": out_sections,
        "citations": citations,
        "truncated": truncated,
        "total_chars": total_chars,
        "total_sections": total_sections,
        "total_doc_chars": total_doc_chars,
        "prev_locator": prev_locator,
        "next_locator": next_locator,
        "next_char_offset": next_char_offset,
        "remaining_chars": consumed_end_chars,
    }
