"""SEC EDGAR submissions, 6-K EX-99 exhibit selection, and XBRL companyfacts adapter."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

import httpx

from filings_library.adapters import FilingCandidate
from filings_library.models import CompanyTarget, FormFamily, SourceAdapter
from filings_library.url_safety import (
    SEC_ALLOWED_HOSTS,
    HostResolver,
    UnsafeUrlError,
    validate_public_https_url,
)

if TYPE_CHECKING:
    from filings_library.store import FilingsStore

SEC_SUBMISSIONS_BASE = "https://data.sec.gov/submissions"
SEC_SUBMISSIONS_URL = f"{SEC_SUBMISSIONS_BASE}/CIK{{cik:010d}}.json"
SEC_COMPANYFACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
SEC_ARCHIVES_BASE = "https://www.sec.gov/Archives/edgar/data"
MAX_OVERFLOW_FILES = 10

_ALLOWED_FORMS = frozenset(
    {
        "10-K",
        "10-K/A",
        "10-Q",
        "10-Q/A",
        "20-F",
        "20-F/A",
        "40-F",
        "40-F/A",
        "6-K",
        "8-K",
        "DEF 14A",
        "424B4",
    }
)
_ALLOWED_8K_ITEMS = frozenset({"2.02", "7.01", "8.01"})

_SEC_8K_ITEM_LABELS: dict[str, str] = {
    "1.01": "Material Agreement",
    "1.02": "Termination of Material Agreement",
    "2.01": "Acquisition or Disposition",
    "2.02": "Results of Operations",
    "2.03": "Direct Financial Obligation",
    "2.05": "Exit or Disposal",
    "2.06": "Material Impairments",
    "3.01": "Delisting Notice",
    "3.02": "Unregistered Equity Sales",
    "4.01": "Auditor Change",
    "4.02": "Non-Reliance on Financials",
    "5.02": "Leadership / Board",
    "5.03": "Bylaws / Charter Amendment",
    "5.07": "Shareholder Vote",
    "7.01": "Regulation FD Disclosure",
    "8.01": "Other Events",
    "9.01": "Financial Statements and Exhibits",
}

_PERIOD_TITLED_FORMS = frozenset(
    {"10-K", "10-K/A", "10-Q", "10-Q/A", "20-F", "20-F/A", "40-F", "40-F/A", "DEF 14A"}
)


def _format_sec_title(
    form: str,
    raw_desc: str,
    *,
    company_name: str,
    period_end: str | None,
    item_set: set[str],
) -> str:
    """Format descriptive SEC filing titles when `primaryDocDescription` is bare."""
    cleaned = (raw_desc or "").strip()
    upper_cleaned = cleaned.upper()
    upper_form = form.strip().upper()
    is_bare = (
        not cleaned
        or upper_cleaned == upper_form
        or upper_cleaned == f"FORM {upper_form}"
        or cleaned.lower() == f"{company_name} {form}".strip().lower()
    )

    if upper_form in {"8-K", "8-K/A"} and is_bare and item_set:
        substantive = sorted(item for item in item_set if item != "9.01")
        chosen = substantive or sorted(item_set)
        formatted = [
            f"Item {code} {_SEC_8K_ITEM_LABELS[code]}"
            if code in _SEC_8K_ITEM_LABELS
            else f"Item {code}"
            for code in chosen
        ]
        return f"{form} · {', '.join(formatted)}"

    if upper_form == "424B4" and is_bare:
        return "424B4 · Final Prospectus"

    if upper_form in _PERIOD_TITLED_FORMS and is_bare and period_end:
        return f"{form} ({period_end})"

    return cleaned or f"{company_name} {form}"


_FORM_FAMILY_MAP: dict[str, FormFamily] = {
    "10-K": FormFamily.ANNUAL_REPORT,
    "10-K/A": FormFamily.ANNUAL_REPORT,
    "20-F": FormFamily.ANNUAL_REPORT,
    "20-F/A": FormFamily.ANNUAL_REPORT,
    "40-F": FormFamily.ANNUAL_REPORT,
    "40-F/A": FormFamily.ANNUAL_REPORT,
    "10-Q": FormFamily.QUARTERLY_REPORT,
    "10-Q/A": FormFamily.QUARTERLY_REPORT,
    "6-K": FormFamily.CURRENT_REPORT,
    "8-K": FormFamily.CURRENT_REPORT,
    "DEF 14A": FormFamily.PROXY,
    "424B4": FormFamily.OFFERING,
}

_EX99_NAME_RE = re.compile(r"(?:ex(?:hibit)?[-_]?99|99[-_.]?\d)", re.IGNORECASE)
_EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")

_ROUTINE_6K_SUBSTRINGS = (
    "buyback",
    "buy-back",
    "buy back",
    "own shares",
    "transaction in own shares",
    "total voting rights",
    "pdmr",
    "block listing",
    "director/pdmr",
    "director shareholding",
    "change of director",
    "director dealing",
    "appointment of director",
    "resignation of director",
    "holding(s) in company",
    "holdings in company",
    "holding in company",
    "dividend declaration",
    "notice of redemption",
    "publication of final terms",
    "final terms",
    "registration statement",
    "filing of registration",
    "notice of annual general meeting",
    "notice of agm",
    "result of agm",
    "results of agm",
    "results of annual general meeting",
)

_FINANCIAL_RESULTS_GUARD_SUBSTRINGS = (
    "results",
    "interim report",
    "half-year",
    "half year",
    "financial statements",
    "earnings",
    "annual report",
    "quarterly report",
    "quarterly financial",
    "financial report",
    "financial review",
    "trading update",
    "condensed consolidated",
    "operating and financial",
)

_RESULTS_6K_FILENAME_RE = re.compile(
    r"(?:^|[^a-z0-9])(?:[a-z]{1,6}(?:fs|pr)[1-4]q\d{2}|(?:q[1-4]|[1-4]q|h[12]|fy)\d{2,4}|earnings|results|interim|financials)(?:[^a-z0-9]|_|$)",
    re.IGNORECASE,
)


def is_routine_6k(title: str, doc_name: str = "") -> bool:
    """Return True when a 6-K filing is routine share/governance noise, not results."""
    raw = f"{title or ''} {doc_name or ''}".lower()
    normalized = re.sub(r"[_-]+", " ", raw)
    # Check explicit routine markers that can contain the word "results" (e.g. "results of agm")
    if any(
        agm in normalized
        for agm in ("result of agm", "results of agm", "results of annual general meeting")
    ):
        return True
    if any(guard in raw or guard in normalized for guard in _FINANCIAL_RESULTS_GUARD_SUBSTRINGS):
        return False
    return any(marker in raw or marker in normalized for marker in _ROUTINE_6K_SUBSTRINGS)


def classify_6k_family(title: str, doc_name: str = "") -> FormFamily:
    """Classify an SEC 6-K as `results_release` only with positive results signals."""
    if is_routine_6k(title, doc_name):
        return FormFamily.CURRENT_REPORT
    raw = f"{title or ''} {doc_name or ''}".lower()
    normalized = re.sub(r"[_-]+", " ", raw)
    if any(guard in raw or guard in normalized for guard in _FINANCIAL_RESULTS_GUARD_SUBSTRINGS):
        return FormFamily.RESULTS_RELEASE
    if doc_name and _RESULTS_6K_FILENAME_RE.search(doc_name):
        return FormFamily.RESULTS_RELEASE
    return FormFamily.CURRENT_REPORT


def validate_sec_user_agent(user_agent: str) -> str:
    """Enforce SEC EDGAR fair-access User-Agent requirement (non-empty with contact email)."""
    cleaned = (user_agent or "").strip()
    if not cleaned or not _EMAIL_RE.search(cleaned):
        raise ValueError(
            "SEC EDGAR requires an explicit User-Agent containing a contact email "
            "(e.g. 'FilingsLibrary/0.1 (contact@example.com)')"
        )
    return cleaned


def _guess_mime(filename: str) -> str:
    lower = filename.lower()
    if lower.endswith(".pdf"):
        return "application/pdf"
    if lower.endswith(".xlsx"):
        return "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    return "text/html"


def _is_safe_doc_name(name: str) -> bool:
    if not name or name in {".", ".."}:
        return False
    if "/" in name or "\\" in name or ".." in name:
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in name):
        return False
    return True


def _select_ex99_exhibit(index_json: dict[str, Any], primary_doc: str) -> str | None:
    """Pick the best EX-99.1 / EX-99.* exhibit from an accession `index.json`, or None."""
    items = index_json.get("directory", {}).get("item", [])
    if not isinstance(items, list):
        return None

    candidates: list[tuple[int, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not _is_safe_doc_name(name):
            continue
        lower = name.lower()
        if not lower.endswith((".htm", ".html", ".pdf")):
            continue
        if lower == primary_doc.lower() or "index" in lower:
            continue
        if _EX99_NAME_RE.search(name):
            # Prefer 99-1 / 99_1 / ex991 HTML over secondary exhibits or PDFs.
            score = 0
            if re.search(r"99[-_.]?1\b", lower):
                score -= 20
            if lower.endswith((".htm", ".html")):
                score -= 10
            try:
                size = int(item.get("size") or 0)
            except (TypeError, ValueError):
                size = 0
            candidates.append((score - (1 if size > 4096 else 0), name))

    if candidates:
        candidates.sort(key=lambda pair: (pair[0], pair[1]))
        return candidates[0][1]
    return None


_EXHIBIT_ROW_RE = re.compile(
    r"<tr[^>]*>(?:(?!</tr>).)*?<a\s[^>]*>([^<]+)</a>(?:(?!</tr>).)*?<td[^>]*>\s*(EX-99[.\d]*)\s*</td>",
    re.IGNORECASE | re.DOTALL,
)


def parse_exhibit_types(index_html: str) -> dict[str, str]:
    """File name to exhibit type, for the press-release exhibits of a filing's index page."""
    return {name.strip(): kind.upper() for name, kind in _EXHIBIT_ROW_RE.findall(index_html)}


def _first_ex99(exhibit_types: dict[str, str]) -> str | None:
    named = sorted(
        (kind, name)
        for name, kind in exhibit_types.items()
        if _is_safe_doc_name(name) and name.lower().endswith((".htm", ".html", ".pdf"))
    )
    return named[0][1] if named else None


def _select_6k_exhibit(index_json: dict[str, Any], primary_doc: str) -> str:
    """Pick an earnings/results EX-99.* exhibit from a 6-K accession `index.json`."""
    return _select_ex99_exhibit(index_json, primary_doc) or primary_doc


class SecEdgarAdapter:
    """Tier-1 SEC EDGAR adapter for submissions discovery and XBRL companyfacts."""

    def __init__(
        self,
        *,
        user_agent: str,
        backfill_years: int = 3,
        timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
        resolver: HostResolver | None = None,
        store: FilingsStore | None = None,
    ) -> None:
        self._user_agent = validate_sec_user_agent(user_agent)
        self._backfill_years = max(1, backfill_years)
        self._timeout = timeout
        self._transport = transport
        self._resolver = resolver
        self._store = store
        self._index_cache: dict[tuple[int, str], dict[str, Any]] = {}

    async def _fetch_accession_index(
        self,
        client: httpx.AsyncClient,
        *,
        cik: int,
        accn: str,
        accn_nodash: str,
    ) -> dict[str, Any] | None:
        cache_key = (cik, accn)
        if cache_key in self._index_cache:
            return self._index_cache[cache_key]
        if self._store is not None:
            cached = self._store.get_sec_index_cache(cik, accn)
            if cached is not None:
                self._index_cache[cache_key] = cached
                return cached

        index_url = validate_public_https_url(
            f"{SEC_ARCHIVES_BASE}/{cik}/{accn_nodash}/index.json",
            allowed_hosts=SEC_ALLOWED_HOSTS,
            resolver=self._resolver,
        )
        idx_resp = await client.get(index_url)
        if idx_resp.status_code != 200:
            return None
        data = idx_resp.json()
        if not isinstance(data, dict):
            return None
        self._index_cache[cache_key] = data
        if self._store is not None:
            self._store.put_sec_index_cache(cik, accn, data)
        return data

    async def _exhibit_from_index_page(
        self, client: httpx.AsyncClient, index: dict[str, Any], *, cik: int, accn: str
    ) -> str | None:
        """Ask the index page which file is the release when its name does not say so.

        Many issuers call it `q3fy27pr.htm`. The answer is kept with the cached file list.
        """
        types = index.get("exhibit_types")
        if not isinstance(types, dict):
            url = validate_public_https_url(
                f"{SEC_ARCHIVES_BASE}/{cik}/{accn.replace('-', '')}/{accn}-index.htm",
                allowed_hosts=SEC_ALLOWED_HOSTS,
                resolver=self._resolver,
            )
            response = await client.get(url)
            if response.status_code != 200:
                return None
            types = parse_exhibit_types(response.text)
            index["exhibit_types"] = types
            if self._store is not None:
                self._store.put_sec_index_cache(cik, accn, index)
        return _first_ex99(types)

    @property
    def user_agent(self) -> str:
        return self._user_agent

    def _headers(self) -> dict[str, str]:
        return {"User-Agent": self._user_agent, "Accept": "application/json"}

    async def discover(
        self, company: CompanyTarget, *, today: date | None = None
    ) -> list[FilingCandidate]:
        if company.sec_cik is None:
            return []

        cik = int(company.sec_cik)
        ref_date = today or date.today()
        cutoff = (ref_date - timedelta(days=365 * self._backfill_years)).isoformat()

        submissions_url = validate_public_https_url(
            SEC_SUBMISSIONS_URL.format(cik=cik),
            allowed_hosts=SEC_ALLOWED_HOSTS,
            resolver=self._resolver,
        )

        async with httpx.AsyncClient(
            headers=self._headers(),
            transport=self._transport,
            timeout=self._timeout,
        ) as client:
            resp = await client.get(submissions_url)
            resp.raise_for_status()
            payload = resp.json()

            filings_obj = payload.get("filings", {})
            recent = filings_obj.get("recent", {})
            blocks: list[dict[str, Any]] = [recent] if isinstance(recent, dict) else []

            recent_dates = [
                str(d).strip()
                for d in (recent.get("filingDate", []) if isinstance(recent, dict) else [])
                if str(d).strip()
            ]
            overflow_files = filings_obj.get("files", []) if isinstance(filings_obj, dict) else []
            if isinstance(overflow_files, list) and (
                not recent_dates or min(recent_dates) >= cutoff
            ):
                fetched_overflow = 0
                for file_meta in overflow_files:
                    if fetched_overflow >= MAX_OVERFLOW_FILES:
                        break
                    if not isinstance(file_meta, dict):
                        continue
                    filing_to = str(file_meta.get("filingTo") or "").strip()
                    if filing_to and filing_to < cutoff:
                        continue
                    file_name = str(file_meta.get("name") or "").strip()
                    if not _is_safe_doc_name(file_name) or not file_name.endswith(".json"):
                        continue
                    try:
                        overflow_url = validate_public_https_url(
                            f"{SEC_SUBMISSIONS_BASE}/{file_name}",
                            allowed_hosts=SEC_ALLOWED_HOSTS,
                            resolver=self._resolver,
                        )
                    except UnsafeUrlError:
                        continue
                    overflow_resp = await client.get(overflow_url)
                    if overflow_resp.status_code == 200:
                        overflow_data = overflow_resp.json()
                        if isinstance(overflow_data, dict):
                            blocks.append(overflow_data)
                            fetched_overflow += 1

            candidates: list[FilingCandidate] = []
            seen_accns: set[str] = set()
            for block in blocks:
                forms: list[str] = block.get("form", [])
                accession_numbers: list[str] = block.get("accessionNumber", [])
                filing_dates: list[str] = block.get("filingDate", [])
                report_dates: list[str] = block.get("reportDate", [])
                primary_docs: list[str] = block.get("primaryDocument", [])
                primary_descs: list[str] = block.get("primaryDocDescription", [])
                items_list: list[Any] = block.get("items", [])

                count = min(
                    len(forms), len(accession_numbers), len(filing_dates), len(primary_docs)
                )
                for idx in range(count):
                    form = str(forms[idx]).strip().upper()
                    if form not in _ALLOWED_FORMS:
                        continue
                    fdate = str(filing_dates[idx]).strip()
                    if not fdate or fdate < cutoff:
                        continue

                    item_set: set[str] = set()
                    if form == "8-K":
                        raw_items = items_list[idx] if idx < len(items_list) else []
                        if isinstance(raw_items, str):
                            item_set = {s.strip() for s in raw_items.split(",") if s.strip()}
                        elif isinstance(raw_items, list):
                            item_set = {str(s).strip() for s in raw_items}
                        if not (item_set & _ALLOWED_8K_ITEMS):
                            continue

                    accn = str(accession_numbers[idx]).strip()
                    if accn in seen_accns:
                        continue
                    accn_nodash = accn.replace("-", "")
                    if not accn_nodash or not accn_nodash.isdigit():
                        continue
                    primary_doc = str(primary_docs[idx]).strip()
                    selected_doc = primary_doc
                    ex99_doc: str | None = None

                    if form == "6-K":
                        index_data = await self._fetch_accession_index(
                            client, cik=cik, accn=accn, accn_nodash=accn_nodash
                        )
                        if index_data is not None:
                            selected_doc = _select_6k_exhibit(index_data, primary_doc)
                    elif form == "8-K" and "2.02" in item_set:
                        index_data = await self._fetch_accession_index(
                            client, cik=cik, accn=accn, accn_nodash=accn_nodash
                        )
                        if index_data is not None:
                            ex99_doc = _select_ex99_exhibit(
                                index_data, primary_doc
                            ) or await self._exhibit_from_index_page(
                                client, index_data, cik=cik, accn=accn
                            )

                    if not _is_safe_doc_name(selected_doc):
                        continue

                    period_end = (
                        str(report_dates[idx]).strip() or None if idx < len(report_dates) else None
                    )
                    raw_desc = (
                        str(primary_descs[idx]).strip()
                        if idx < len(primary_descs) and primary_descs[idx]
                        else ""
                    )
                    desc = _format_sec_title(
                        form,
                        raw_desc,
                        company_name=company.name,
                        period_end=period_end,
                        item_set=item_set,
                    )
                    is_amendment = form.endswith("/A")
                    base_form = form[:-2] if is_amendment else form
                    form_family = _FORM_FAMILY_MAP[form]
                    if form == "6-K":
                        form_family = classify_6k_family(desc, selected_doc)

                    try:
                        source_url = validate_public_https_url(
                            f"{SEC_ARCHIVES_BASE}/{cik}/{accn_nodash}/{selected_doc}",
                            allowed_hosts=SEC_ALLOWED_HOSTS,
                            resolver=self._resolver,
                        )
                    except UnsafeUrlError:
                        continue

                    seen_accns.add(accn)
                    candidates.append(
                        FilingCandidate(
                            source_key=company.source_key,
                            adapter=SourceAdapter.SEC_EDGAR,
                            external_id=f"{accn}:{selected_doc}",
                            form_type=form,
                            form_family=form_family,
                            title=desc,
                            filing_date=fdate,
                            period_end=period_end,
                            source_url=source_url,
                            source_mime=_guess_mime(selected_doc),
                            language="en",
                            refetchable=True,
                            is_amendment=is_amendment,
                            base_form_type=base_form,
                        )
                    )

                    if ex99_doc and _is_safe_doc_name(ex99_doc) and ex99_doc != selected_doc:
                        try:
                            ex99_url = validate_public_https_url(
                                f"{SEC_ARCHIVES_BASE}/{cik}/{accn_nodash}/{ex99_doc}",
                                allowed_hosts=SEC_ALLOWED_HOSTS,
                                resolver=self._resolver,
                            )
                        except UnsafeUrlError:
                            ex99_url = ""
                        if ex99_url:
                            candidates.append(
                                FilingCandidate(
                                    source_key=company.source_key,
                                    adapter=SourceAdapter.SEC_EDGAR,
                                    external_id=f"{accn}:{ex99_doc}",
                                    form_type="8-K EX-99.1",
                                    form_family=FormFamily.RESULTS_RELEASE,
                                    title=f"{desc} (Exhibit 99.1)",
                                    filing_date=fdate,
                                    period_end=period_end,
                                    source_url=ex99_url,
                                    source_mime=_guess_mime(ex99_doc),
                                    language="en",
                                    refetchable=True,
                                    is_amendment=is_amendment,
                                    base_form_type="8-K",
                                )
                            )

        return candidates

    async def fetch_company_facts(self, cik: int) -> dict[str, Any]:
        """Fetch SEC XBRL `companyfacts` JSON for `cik`."""
        facts_url = validate_public_https_url(
            SEC_COMPANYFACTS_URL.format(cik=int(cik)),
            allowed_hosts=SEC_ALLOWED_HOSTS,
            resolver=self._resolver,
        )
        async with httpx.AsyncClient(
            headers=self._headers(),
            transport=self._transport,
            timeout=self._timeout,
        ) as client:
            resp = await client.get(facts_url)
            resp.raise_for_status()
            return dict(resp.json())

    async def fetch_xbrl_instance_xml(
        self,
        cik: int,
        accn: str,
        *,
        max_bytes: int = 50 * 1024 * 1024,
    ) -> bytes | None:
        """Fetch the extracted XBRL instance XML (`*_htm.xml` or fallback) for an SEC accession."""
        accn_clean = accn.strip()
        accn_nodash = accn_clean.replace("-", "")
        if not accn_nodash or not accn_nodash.isdigit():
            return None
        async with httpx.AsyncClient(
            headers=self._headers(),
            transport=self._transport,
            timeout=self._timeout,
        ) as client:
            index_data = await self._fetch_accession_index(
                client, cik=int(cik), accn=accn_clean, accn_nodash=accn_nodash
            )
            if not isinstance(index_data, dict):
                return None
            items = index_data.get("directory", {}).get("item", [])
            if not isinstance(items, list):
                return None

            names = [
                str(it.get("name") or "").strip()
                for it in items
                if isinstance(it, dict) and _is_safe_doc_name(str(it.get("name") or "").strip())
            ]
            # Prefer SEC's auto-extracted Inline XBRL instance (*_htm.xml).
            xml_name = next((n for n in names if n.lower().endswith("_htm.xml")), None)
            if xml_name is None:
                # Fallback for legacy non-iXBRL filings: primary non-linkbase instance XML.
                for n in names:
                    nl = n.lower()
                    if not nl.endswith(".xml"):
                        continue
                    if nl in {"filingsummary.xml", "metalinks.json"} or nl.endswith(
                        ("_cal.xml", "_def.xml", "_lab.xml", "_pre.xml")
                    ):
                        continue
                    if re.match(r"^r\d+\.xml$", nl):
                        continue
                    xml_name = n
                    break
            if xml_name is None:
                return None

            xml_url = validate_public_https_url(
                f"{SEC_ARCHIVES_BASE}/{int(cik)}/{accn_nodash}/{xml_name}",
                allowed_hosts=SEC_ALLOWED_HOSTS,
                resolver=self._resolver,
            )
            chunks: list[bytes] = []
            total = 0
            async with client.stream(
                "GET",
                xml_url,
                headers={"User-Agent": self._user_agent, "Accept": "application/xml, text/xml"},
            ) as resp:
                if resp.status_code != 200:
                    return None
                async for chunk in resp.aiter_bytes():
                    total += len(chunk)
                    if total > max_bytes:
                        return None
                    chunks.append(chunk)
            return b"".join(chunks)


def search_concepts(
    facts_json: dict[str, Any],
    query: str,
    *,
    limit: int = 30,
) -> list[dict[str, Any]]:
    """Search available XBRL concept names and labels in `companyfacts` JSON."""
    q = (query or "").strip().lower()
    if not q:
        return []
    facts_root = facts_json.get("facts", {})
    if not isinstance(facts_root, dict):
        return []
    bounded = max(1, min(int(limit), 100))
    matches: list[dict[str, Any]] = []
    for taxonomy, tax_dict in facts_root.items():
        if not isinstance(tax_dict, dict):
            continue
        for concept_name, concept_obj in tax_dict.items():
            if not isinstance(concept_obj, dict):
                continue
            label = str(concept_obj.get("label") or "")
            if q not in concept_name.lower() and q not in label.lower():
                continue
            units_obj = concept_obj.get("units", {})
            unit_names: list[str] = []
            entry_count = 0
            latest_end = ""
            if isinstance(units_obj, dict):
                for uname, entries in units_obj.items():
                    if isinstance(entries, list) and entries:
                        unit_names.append(str(uname))
                        entry_count += len(entries)
                        for e in entries:
                            if isinstance(e, dict):
                                end_s = str(e.get("end") or "")
                                if end_s > latest_end:
                                    latest_end = end_s
            matches.append(
                {
                    "concept": concept_name,
                    "taxonomy": str(taxonomy),
                    "label": label,
                    "units": sorted(unit_names),
                    "latest_end": latest_end or None,
                    "entry_count": entry_count,
                }
            )
    matches.sort(key=lambda m: (str(m["latest_end"] or ""), int(m["entry_count"])), reverse=True)
    return matches[:bounded]


def query_facts(
    facts_json: dict[str, Any],
    concepts: Sequence[str],
    periods: Sequence[str] | None = None,
    *,
    forms: Sequence[str] | None = None,
    limit_per_concept: int | None = None,
    taxonomy: str = "us-gaap",
    aliases: dict[str, tuple[str, ...]] | None = None,
) -> list[dict[str, Any]]:
    """Query structured numeric facts from SEC XBRL `companyfacts` JSON."""
    facts_root = facts_json.get("facts", {})
    if not isinstance(facts_root, dict):
        return []

    period_filters = {p.strip().upper() for p in periods} if periods else None
    form_filters = {f.strip().upper() for f in forms if f.strip()} if forms else None
    taxonomy_order = [taxonomy] + [t for t in facts_root.keys() if t != taxonomy]
    results: list[dict[str, Any]] = []

    for requested in concepts:
        alias_key = requested.strip().lower()
        candidates = list(aliases[alias_key]) if aliases and alias_key in aliases else [requested]
        resolved_alias = alias_key if (aliases and alias_key in aliases) else None
        matched_tax: str | None = None
        matched_concept: str | None = None
        concept_obj: dict[str, Any] | None = None
        for cand in candidates:
            for tax in taxonomy_order:
                tax_dict = facts_root.get(tax)
                if isinstance(tax_dict, dict) and cand in tax_dict:
                    matched_tax = tax
                    matched_concept = cand
                    concept_obj = tax_dict[cand]
                    break
            if concept_obj is not None:
                break
        if concept_obj is None or matched_tax is None or matched_concept is None:
            continue

        units = concept_obj.get("units", {})
        if not isinstance(units, dict):
            continue

        concept_rows: list[dict[str, Any]] = []
        for unit_name, entries in units.items():
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                form_val = str(entry.get("form") or "").strip()
                if form_filters is not None and form_val.upper() not in form_filters:
                    continue
                fy = entry.get("fy")
                fp = str(entry.get("fp") or "").upper()
                end = str(entry.get("end") or "")
                if period_filters is not None:
                    candidates_keys = {end.upper()}
                    if fy is not None:
                        fy_s = str(fy)
                        candidates_keys.add(fy_s)
                        candidates_keys.add(f"FY{fy_s}")
                        if fp:
                            candidates_keys.add(f"{fy_s}-{fp}")
                            candidates_keys.add(f"{fp}{fy_s}")
                            candidates_keys.add(f"{fp}-{fy_s}")
                    if not (candidates_keys & period_filters):
                        continue
                row_entry: dict[str, Any] = {
                    "concept": matched_concept,
                    "taxonomy": matched_tax,
                    "unit": unit_name,
                    "val": entry.get("val"),
                    "start": entry.get("start"),
                    "end": end,
                    "fy": fy,
                    "fp": fp,
                    "form": entry.get("form"),
                    "filed": entry.get("filed"),
                    "accn": entry.get("accn"),
                }
                if resolved_alias is not None:
                    row_entry["alias"] = resolved_alias
                concept_rows.append(row_entry)

        concept_rows.sort(
            key=lambda r: (str(r.get("end") or ""), str(r.get("filed") or "")),
            reverse=True,
        )
        if limit_per_concept is not None:
            concept_rows = concept_rows[:limit_per_concept]
        results.extend(concept_rows)

    results.sort(key=lambda r: (str(r.get("end") or ""), str(r.get("filed") or "")), reverse=True)
    return results
