from __future__ import annotations
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from earnings_watch.model.limits import PAST_RETIRE_DAYS
from collections.abc import Iterable
from earnings_watch.model.events import (
    DatePrecision,
    Event,
    EventStatus,
    EventType,
    ExtractClaim,
    RejectedClaim,
    TimingEvidence,
    TimingCandidate,
    TimingKind,
)
from earnings_watch.model.sources import Source, canonical_period, event_id, is_fixed_income_call
from .dividend_dates import states_dividend_date
from .timing import (
    CALL_ONLY_RESULTS,
    board_only,
    clock_key,
    evidence_clock_key,
    is_press_conference,
    kind_for,
    merge_timing_disputes,
    pre_earnings_call,
    timing_withdrawn,
    with_legacy_evidence,
)

logger = logging.getLogger("earnings_watch.verify")
_DATE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile("\\b(20\\d{2}-\\d{2}-\\d{2})\\b"), "%Y-%m-%d"),
    (re.compile("\\b(\\d{1,2}\\.\\d{1,2}\\.20\\d{2})\\b"), "%d.%m.%Y"),
    (
        re.compile(
            "\\b(\\d{1,2}\\s+(?:January|February|March|April|May|June|July|August|September|October|November|December)(?:,\\s*|\\s+)20\\d{2})\\b",
            re.IGNORECASE,
        ),
        "%d %B %Y",
    ),
    (
        re.compile(
            "\\b((?:January|February|March|April|May|June|July|August|September|October|November|December)\\s+\\d{1,2}(?:,\\s*|\\s+)20\\d{2})\\b",
            re.IGNORECASE,
        ),
        "%B %d %Y",
    ),
    (
        re.compile(
            "\\b(\\d{1,2}\\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)(?:,\\s*|\\s+)20\\d{2})\\b",
            re.IGNORECASE,
        ),
        "%d %b %Y",
    ),
    (
        re.compile(
            "\\b((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\\s+\\d{1,2}(?:,\\s*|\\s+)20\\d{2})\\b",
            re.IGNORECASE,
        ),
        "%b %d %Y",
    ),
)
_SLASH_DATE_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(20\d{2})\b")
_US_EXCHANGES = frozenset({"XNAS", "XNYS", "ARCX", "BATS", "XASE"})
_MONTH_NAME = "(?:January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)"
_ORDINAL_DAY_RE = re.compile("\\b(\\d{1,2})(?:st|nd|rd|th)\\b", re.IGNORECASE)
_YEARLESS_DATE_RES: tuple[re.Pattern[str], ...] = (
    re.compile(
        f"\\b(?P<day>\\d{{1,2}})\\s+(?P<month>{_MONTH_NAME})\\b(?!\\s*,?\\s*20\\d{{2}})",
        re.IGNORECASE,
    ),
    re.compile(
        f"\\b(?P<month>{_MONTH_NAME})\\s+(?P<day>\\d{{1,2}})\\b(?!\\s*,?\\s*20\\d{{2}})",
        re.IGNORECASE,
    ),
)
_EVIDENCE_TIME_RE = re.compile(
    "\\b(?:(\\d{1,2})(?::|\\.|(?-i:h))(\\d{2})(?:\\s*(a\\.?\\s?m\\.?|p\\.?\\s?m\\.?))?|(\\d{1,2})\\s*(a\\.?\\s?m\\.?|p\\.?\\s?m\\.?))\\b",
    re.IGNORECASE,
)
CALL_WORD_RE = re.compile(
    "\\b(?:conference\\s+call|call|webcast|(?:management|analysts?|investors?|results)\\s+presentation|(?:results|earnings)\\s+(?:event|briefing)|briefing|Q\\s?&\\s?A)\\b",
    re.IGNORECASE,
)
_PUBLICATION_WORD_RE = re.compile(
    "\\b(?:publish(?:ed|es|ing)?|publication|release[ds]?|report(?:s|ed|ing)?|announc(?:e|ed|es|ement)|distributed|posted|available)\\b",
    re.IGNORECASE,
)
_NON_PUBLICATION_WORD_RE = re.compile(
    "\\b(?:presentation|press\\s+conference|board(?:\\s+of\\s+directors)?|approval|approve[ds]?)\\b",
    re.IGNORECASE,
)
_SUBJECT_WORD_RE = re.compile("\\b(?:results?|earnings|figures)\\b", re.IGNORECASE)
_UNIT_BOUNDARY_RE = re.compile("\\n+|;|(?<=[.!?])(?<![ap]\\.m\\.)\\s+(?=[A-Z#\\[])")
_RESULTS_PHRASE_RE = re.compile(
    "\\b(?:preliminary\\s+results?|earnings\\s+report|interim\\s+report|"
    "financial\\s+results?|annual\\s+results?|quarterly\\s+results?)\\b",
    re.IGNORECASE,
)
_CONFERENCE_OR_CALL_RE = re.compile(
    "\\b(?:conference\\s+call|annual\\s+media\\s+conference|media\\s+conference|"
    "press\\s+conference|analyst\\s+call|investor\\s+call|webcast)\\b",
    re.IGNORECASE,
)
_ANNUAL_REPORT_RE = re.compile(
    r"\b(?:annual\s+(?:financial\s+)?report|form\s+(?:20-F|10-K)|universal\s+registration)\b",
    re.IGNORECASE,
)
_RESULTS_LINE_RE = re.compile(
    r"\b(?:preliminary|full[- ]year|annual|FY\s?\d{0,4}|Q4|fourth[- ]quarter|year[- ]end)\b[^\n]*\bresults?\b"
    r"|\bresults?\b[^\n]*\b(?:full[- ]year|FY\s?\d{0,4}|Q4|financial\s+year|fourth[- ]quarter)\b",
    re.IGNORECASE,
)
_WEEK_OF_RE = re.compile("\\bweek\\s+of\\b", re.IGNORECASE)


_INTERIM_RE = re.compile(
    r"\bH[12]\b|\b[12]H\b|\bhalf[- ]year|\bQ[1-3]\b|\b[1-3]Q\b|\b9M\b|\binterim\b"
    r"|\bnine[- ]month|\bsix[- ]month|\b(?:first|second|third)[- ]quarter",
    re.IGNORECASE,
)


def annual_report_only(evidence: str, page_text: str, period: str) -> bool:
    """True for "15 March | Annual Report" when the page dates that year's results elsewhere."""
    if not _ANNUAL_REPORT_RE.search(evidence) or _SUBJECT_WORD_RE.search(evidence):
        return False
    year = period[:4]
    for line in page_text.splitlines():
        if not _RESULTS_LINE_RE.search(line) or _ANNUAL_REPORT_RE.search(line):
            continue
        if _INTERIM_RE.search(line):
            continue  # Half-year results say nothing about when the full year is published.
        text = _normalized_date_text(line)
        for pattern, _format in _DATE_PATTERNS:
            text = pattern.sub(" ", text)
        if year in text:
            return True
    return False


def _is_combined_results_and_call(evidence: str) -> bool:
    return bool(_RESULTS_PHRASE_RE.search(evidence) and _CONFERENCE_OR_CALL_RE.search(evidence))


def _date_spans_for_event(event_date: date, evidence: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    normalized = _normalized_date_text(evidence)
    for pattern, date_format in _DATE_PATTERNS:
        for match in pattern.finditer(normalized):
            raw = re.sub("\\bSept\\b", "Sep", match.group(1), flags=re.I)
            raw = re.sub(r",\s*", " ", raw)
            try:
                parsed = datetime.strptime(raw, date_format).replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            if parsed.date() == event_date:
                spans.append(match.span(1))
    for pattern in _YEARLESS_DATE_RES:
        for match in pattern.finditer(normalized):
            day = int(match.group("day"))
            month = datetime.strptime(match.group("month")[:3].title(), "%b").month
            if day == event_date.day and month == event_date.month:
                spans.append(match.span())
    return spans


def _inferred_date_precision(claim: ExtractClaim) -> DatePrecision:
    if claim.date_precision != DatePrecision.EXACT:
        return claim.date_precision
    normalized = _normalized_date_text(claim.evidence)
    week_matches = list(_WEEK_OF_RE.finditer(normalized))
    if not week_matches:
        return DatePrecision.EXACT
    date_spans = _date_spans_for_event(claim.date, claim.evidence)
    for week_match in week_matches:
        for start, end in date_spans:
            if (0 <= start - week_match.end() <= 40) or (0 <= week_match.start() - end <= 20):
                return DatePrecision.WEEK_OF
    return DatePrecision.EXACT


def _finalize_event(event: Event) -> Event:
    finalized = with_legacy_evidence(event)
    if (
        event.type == EventType.EARNINGS
        and _is_combined_results_and_call(event.evidence)
        and finalized.timing_issue == CALL_ONLY_RESULTS
        and event.timing_issue != CALL_ONLY_RESULTS
    ):
        finalized = finalized.model_copy(
            update={
                "status": event.status,
                "time_hint": event.time_hint,
                "timing_issue": event.timing_issue,
            }
        )
    return finalized


@dataclass(frozen=True)
class VerificationResult:
    events: tuple[Event, ...]
    rejected: tuple[RejectedClaim, ...]
    merged: tuple[ExtractClaim, ...] = ()


def normalize_whitespace(value: str) -> str:
    return " ".join(value.split())


def _normalized_date_text(evidence: str) -> str:
    normalized = _ORDINAL_DAY_RE.sub("\\1", normalize_whitespace(evidence))
    return re.sub(
        "\\b(Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\\.(?=\\s)",
        "\\1",
        normalized,
        flags=re.I,
    )


def _uses_us_dates(source: Source | None) -> bool:
    return bool(source is not None and source.exchange in _US_EXCHANGES)


def dates_in_evidence(evidence: str, *, us_dates: bool = False) -> set[date]:
    found: set[date] = set()
    normalized = _normalized_date_text(evidence)
    for pattern, date_format in _DATE_PATTERNS:
        for match in pattern.finditer(normalized):
            raw = re.sub("\\bSept\\b", "Sep", match.group(1), flags=re.I)
            raw = re.sub(r",\s*", " ", raw)
            try:
                parsed = datetime.strptime(raw, date_format).replace(tzinfo=timezone.utc)
                found.add(parsed.date())
            except ValueError:
                continue
    for match in _SLASH_DATE_RE.finditer(normalized):
        first, second, year = int(match.group(1)), int(match.group(2)), int(match.group(3))
        if first > 12 and second <= 12:
            month, day = second, first
        elif second > 12 and first <= 12:
            month, day = first, second
        elif us_dates:
            month, day = first, second
        else:
            day, month = first, second
        try:
            found.add(date(year, month, day))
        except ValueError:
            continue
    return found


def _loose(value: str) -> str:
    return " ".join(re.sub("[^0-9A-Za-z]+", " ", value).split())


def _contains_anchored(needle: str, haystack: str) -> bool:
    return bool(
        needle and re.search(r"(?<![0-9A-Za-z])" + re.escape(needle) + r"(?![0-9A-Za-z])", haystack)
    )


_MARKDOWN_LINK_RE = re.compile('\\[([^\\]\\n]*)\\]\\([^)\\s]*(?:\\s+"[^"]*")?\\)')


def _visible_text(page_text: str) -> str:
    return _MARKDOWN_LINK_RE.sub("\\1", page_text)


def evidence_verifies(
    event_date: date, evidence: str, page_text: str, *, us_dates: bool = False
) -> bool:
    normalized_evidence = normalize_whitespace(evidence)
    if not normalized_evidence:
        return False
    visible = _visible_text(page_text)
    if not _contains_anchored(
        normalized_evidence, normalize_whitespace(page_text)
    ) and not _contains_anchored(normalized_evidence, normalize_whitespace(visible)):
        loose_evidence = _loose(evidence)
        if not _contains_anchored(loose_evidence, _loose(visible)):
            return False
    if event_date in dates_in_evidence(normalized_evidence, us_dates=us_dates):
        return True
    return _yearless_dates_match(event_date, normalized_evidence)


def evidence_has_full_date(event_date: date, evidence: str, *, us_dates: bool = False) -> bool:
    """Whether the quote states the claimed date including its year."""
    return event_date in dates_in_evidence(evidence, us_dates=us_dates)


def period_date_plausible(period: str, event_date: date, fy_end_month: int) -> bool:
    """A yearless quoted date fixes only day and month; bind it to the period's window.

    Results are published from shortly before a period ends until within a year
    after it, so the next occurrence of the same day and month is rejected.
    """
    match = re.fullmatch("(20\\d{2})(FQ|Q|H)([1-4])", period)
    if match is None:
        return True
    year, kind, number = int(match.group(1)), match.group(2), int(match.group(3))
    ends = []
    if kind == "Q":
        ends.append((year, 3 * number))
    if kind != "Q" or fy_end_month != 12:
        # Fiscal labels, including Q labels of a non-December fiscal year.
        back = 12 - (6 * number if kind == "H" else 3 * number)
        end_year, end_month = divmod(year * 12 + fy_end_month - 1 - back, 12)
        ends.append((end_year, end_month + 1))
    for end_year, end_month in ends:
        following = date(end_year + end_month // 12, end_month % 12 + 1, 1)
        period_end = following - timedelta(days=1)
        if period_end - timedelta(days=92) <= event_date <= period_end + timedelta(days=365):
            return True
    return False


def _yearless_dates_match(event_date: date, evidence: str) -> bool:
    normalized = _normalized_date_text(evidence)
    for pattern in _YEARLESS_DATE_RES:
        for match in pattern.finditer(normalized):
            day = int(match.group("day"))
            month = datetime.strptime(match.group("month")[:3].title(), "%b").month
            if day == event_date.day and month == event_date.month:
                return True
    return False


def _dotted_date(text: str, match: re.Match[str]) -> bool:
    """A dotted HH.MM that is really part of a dd.mm[.yyyy] date."""
    start, end = match.start(1), match.end(2)
    return bool(
        re.search("\\d\\.$", text[max(0, start - 2) : start])
        or re.match("\\.\\d|\\.\\s\\d", text[end : end + 3])
    )


def _time_matches(evidence: str) -> list[tuple[tuple[int, int], tuple[int, int]]]:
    found: list[tuple[tuple[int, int], tuple[int, int]]] = []
    text = normalize_whitespace(evidence)
    for match in _EVIDENCE_TIME_RE.finditer(text):
        if match.group(1) is not None and text[match.end(1)] == "." and _dotted_date(text, match):
            continue
        if match.group(1) is not None:
            hour = int(match.group(1))
            minute = int(match.group(2))
            raw_suffix = match.group(3)
        else:
            hour = int(match.group(4))
            minute = 0
            raw_suffix = match.group(5)
        if hour > 23 or minute > 59:
            continue
        suffix = (raw_suffix or "").lower().replace(".", "").replace(" ", "")
        if suffix == "pm" and hour < 12:
            hour += 12
        elif suffix == "am" and hour == 12:
            hour = 0
        found.append(((hour, minute), match.span()))
    return found


def times_in_evidence(evidence: str) -> set[tuple[int, int]]:
    return {value for value, _span in _time_matches(evidence)}


def _release_time_is_supported(claim: ExtractClaim) -> bool:
    if claim.release_time is None:
        return False
    target = tuple((int(part) for part in claim.release_time.split(":")))
    if claim.type not in {EventType.EARNINGS, EventType.EARNINGS_CALL} or (
        claim.type == EventType.EARNINGS and is_press_conference(claim.evidence)
    ):
        return target in times_in_evidence(claim.evidence)
    units = [
        unit
        for unit in (normalize_whitespace(part) for part in _UNIT_BOUNDARY_RE.split(claim.evidence))
        if unit
    ]
    is_call = claim.type == EventType.EARNINGS_CALL
    for index, unit in enumerate(units):
        for value, span in _time_matches(unit):
            if value == target and _clock_binds(units, index, span, is_call=is_call):
                return True
    return False


def _milestone_patterns(is_call: bool) -> tuple[re.Pattern[str], tuple[re.Pattern[str], ...]]:
    if is_call:
        return (CALL_WORD_RE, (_PUBLICATION_WORD_RE,))
    return (_PUBLICATION_WORD_RE, (CALL_WORD_RE, _NON_PUBLICATION_WORD_RE))


def _clock_binds(units: list[str], index: int, span: tuple[int, int], *, is_call: bool) -> bool:
    own, others = _milestone_patterns(is_call)
    unit = units[index]
    center = (span[0] + span[1]) // 2
    own_distance = min((abs(center - match.start()) for match in own.finditer(unit)), default=None)
    other_distance = min(
        (abs(center - match.start()) for pattern in others for match in pattern.finditer(unit)),
        default=None,
    )
    if own_distance is not None and other_distance is not None:
        return own_distance < other_distance
    if own_distance is not None or other_distance is not None:
        return own_distance is not None
    if _SUBJECT_WORD_RE.search(unit):
        return not is_call
    for neighbour in (index + 1, index - 1):
        if not 0 <= neighbour < len(units):
            continue
        text = units[neighbour]
        has_own = bool(own.search(text))
        has_other = any((pattern.search(text) for pattern in others))
        if has_own or has_other:
            return has_own and (not has_other)
        if _SUBJECT_WORD_RE.search(text):
            return not is_call
    return False


def timing_evidence(
    claim: ExtractClaim,
    url: str,
    today: date,
    *,
    release_time: str | None = None,
    release_tz: str | None = None,
) -> TimingEvidence | None:
    if claim.type not in {EventType.EARNINGS, EventType.EARNINGS_CALL}:
        return None
    inferred = (
        TimingKind.INVESTOR_CALL
        if claim.type == EventType.EARNINGS_CALL
        else TimingKind.BOARD_APPROVAL
        if board_only(claim.evidence)
        else TimingKind.PUBLICATION
        if _is_combined_results_and_call(claim.evidence)
        else TimingKind.PRESS_CONFERENCE
        if is_press_conference(claim.evidence)
        else TimingKind.PUBLICATION
    )
    if (
        claim.timing_kind is not None
        and claim.timing_kind != inferred
        and (inferred != TimingKind.BOARD_APPROVAL)
    ):
        return None
    return TimingEvidence(
        kind=inferred,
        source_url=url,
        evidence=claim.evidence,
        verified_on=today,
        release_time=release_time,
        release_tz=release_tz,
        withdrawn=timing_withdrawn(claim.evidence),
    )


def verified_hint(claim: ExtractClaim, page: str = ""):
    patterns = {
        "BMO": "\\b(?:before\\s+(?:(?:the\\s+)?market\\s+open(?:ing)?|(?:the\\s+)?opening\\s+of)|pre[-\\s]market)\\b",
        "AMC": "\\b(?:after\\s+(?:(?:the\\s+)?market\\s+clos(?:e|ing)|(?:the\\s+)?close\\s+of)|post[-\\s]market)\\b",
        "DURING": "\\b(?:during\\s+(?:market|trading)\\s+hours)\\b",
    }
    if claim.time_hint is None:
        return (None, None)
    pattern = patterns[claim.time_hint.value]
    if re.search(pattern, claim.evidence, re.I):
        return (claim.time_hint, claim.evidence)
    for sentence in re.split("(?<=[.!?])\\s+|\\n\\n", page):
        if re.search(
            "\\b(?:announcements? of financial results|financial results announcements?)\\b",
            sentence,
            re.I,
        ) and re.search(pattern, sentence, re.I):
            return (claim.time_hint, sentence.strip())
    return (None, None)


def verified_release_time(claim: ExtractClaim) -> tuple[str | None, str | None]:
    if claim.release_time is None or claim.release_tz is None:
        return (None, None)
    local = datetime.fromisoformat(f"{claim.date}T{claim.release_time}").replace(
        tzinfo=ZoneInfo(claim.release_tz)
    )
    if local.utcoffset() != local.replace(fold=1).utcoffset():
        return (None, None)
    if _release_time_is_supported(claim):
        return (claim.release_time, claim.release_tz)
    logger.warning(
        "verify.release_time_stripped",
        extra={
            "extras": {
                "type": claim.type.value,
                "period": claim.period,
                "date": claim.date.isoformat(),
                "release_time": claim.release_time,
                "evidence": claim.evidence,
            }
        },
    )
    return (None, None)


def _verified_candidate(
    parent: ExtractClaim,
    *,
    source: Source,
    today: date,
    source_url: str,
    evidence: str,
    release_time: str,
    release_tz: str,
    document_text: str,
) -> TimingEvidence | None:
    candidate = parent.model_copy(
        update={
            "release_time": release_time,
            "release_tz": release_tz,
            "evidence": evidence,
            "source_url": source_url,
            "timing_candidates": [],
            "timing_conflict": False,
        }
    )
    if not evidence_verifies(
        candidate.date, candidate.evidence, document_text, us_dates=_uses_us_dates(source)
    ):
        return None
    verified_time, verified_tz = verified_release_time(candidate)
    if not verified_time or not verified_tz:
        return None
    from .timing_search import seasonal_label, seasonal_note, timezone_supported

    convention = (
        source_url == source.calendar_url
        and source.calendar_timezone == verified_tz
        and source.calendar_timezone_basis
    )
    if not timezone_supported(candidate, document_text) and (not convention):
        return None
    basis = timing_evidence(
        candidate, source_url, today, release_time=verified_time, release_tz=verified_tz
    )
    if basis is None or basis.withdrawn:
        return None
    label = seasonal_label(candidate)
    if label and source.calendar_timezone == verified_tz and source.calendar_timezone_basis:
        timezone_basis = source.calendar_timezone_basis
    elif label:
        timezone_basis = seasonal_note(candidate, label)
    elif convention:
        timezone_basis = source.calendar_timezone_basis or "Primary document timezone"
    else:
        timezone_basis = "Primary document timezone"
    return basis.model_copy(update={"timezone_basis": timezone_basis})


def check_timing_candidates(
    events: list[Event] | tuple[Event, ...], source: Source, documents: dict[str, str]
) -> dict[str, bool]:
    from .timing import timing_candidate_fingerprint

    checks: dict[str, bool] = {}
    for event in events:
        for candidate in [event.timing, event.timing_resolution, *event.timing_disputes]:
            if not candidate or not candidate.release_time or (not candidate.release_tz):
                continue
            document_text = documents.get(candidate.source_url)
            if document_text is None:
                continue
            parent = ExtractClaim(
                type=event.type,
                period=event.period,
                date=event.date,
                timing_kind=candidate.kind,
                evidence=event.evidence,
                source_url=event.source_url,
            )
            verified = _verified_candidate(
                parent,
                source=source,
                today=event.last_verified,
                source_url=candidate.source_url,
                evidence=candidate.evidence,
                release_time=candidate.release_time,
                release_tz=candidate.release_tz,
                document_text=document_text,
            )
            checks[timing_candidate_fingerprint(event.date, candidate)] = verified is not None
    return checks


def _calendar_candidates(claim: ExtractClaim, source: Source, documents: dict[str, str]):
    expected = canonical_period(claim.period, source, claim.type, claim.date)
    claim_is_fi = claim.type == EventType.EARNINGS_CALL and is_fixed_income_call(
        f"{claim.period} {claim.evidence}"
    )
    if claim_is_fi and not expected.endswith("-fixed-income"):
        expected = f"{expected}-fixed-income"
    for url, text in documents.items():
        for match in re.finditer(
            "^Calendar event: (?P<title>[^\\n]+) on \\d{2} \\w+ 20\\d{2} at (?P<time>\\d{2}:\\d{2}) UTC\\.$",
            text,
            re.M,
        ):
            title = match.group("title")
            period = re.search("\\b(?:H[12]|Q[1-4]|FY|[369]M)\\s*20\\d{2}\\b", title, re.I)
            if not period or claim.date not in dates_in_evidence(
                match.group(), us_dates=_uses_us_dates(source)
            ):
                continue
            try:
                actual = canonical_period(period.group(), source, claim.type, claim.date)
            except ValueError:
                continue
            if claim.type == EventType.EARNINGS_CALL and is_fixed_income_call(title):
                actual = f"{actual}-fixed-income"
            is_call = bool(CALL_WORD_RE.search(title))
            if actual != expected or is_call != (claim.type == EventType.EARNINGS_CALL):
                continue
            yield TimingCandidate(
                release_time=match.group("time"),
                release_tz="UTC",
                source_url=url,
                evidence=match.group(),
            )


def rejection_covered(claim: ExtractClaim, source: Source, held: Iterable[Event]) -> bool:
    held = [event for event in held if event.issuer_key == source.key]
    try:
        period = canonical_period(claim.period, source, claim.type, claim.date)
    except ValueError:
        period = None
    if period is not None and event_id(claim.type, source.key, period) in {e.id for e in held}:
        return True
    if claim.type != EventType.EARNINGS_CALL:
        return False
    results = [e for e in held if e.type == EventType.EARNINGS]
    if period is not None:
        return any((e.id == event_id(EventType.EARNINGS, source.key, period) for e in results))
    return any((e.date == claim.date for e in results))


def verify_claims(
    claims: list[ExtractClaim],
    source: Source,
    page_text: str,
    *,
    today: date,
    documents: dict[str, str] | None = None,
) -> VerificationResult:
    events: list[Event] = []
    rejected: list[RejectedClaim] = []
    merged: list[ExtractClaim] = []
    seen_ids: set[str] = set()
    retire_cutoff = today - timedelta(days=PAST_RETIRE_DAYS)
    ancient = sum((1 for claim in claims if claim.date < retire_cutoff))
    if ancient:
        logger.info(
            "verify.ancient_claims_skipped",
            extra={"extras": {"source": source.key, "count": ancient}},
        )
        claims = [claim for claim in claims if claim.date >= retire_cutoff]
    us_dates = _uses_us_dates(source)
    for claim in claims:
        if claim.type == EventType.EARNINGS_CALL and pre_earnings_call(claim.evidence):
            continue
        document_url = source.calendar_url
        document_text = page_text
        if documents:
            candidates = [
                (url, text)
                for url, text in documents.items()
                if (not claim.source_url or url == claim.source_url)
                and evidence_verifies(claim.date, claim.evidence, text, us_dates=us_dates)
            ]
            if candidates:
                document_url, document_text = candidates[0]
            else:
                document_text = ""
        if not evidence_verifies(claim.date, claim.evidence, document_text, us_dates=us_dates):
            rejected.append(
                RejectedClaim(
                    claim=claim,
                    reason="evidence is not a verbatim page substring with the claimed date",
                )
            )
            continue
        if claim.type == EventType.EARNINGS and annual_report_only(
            claim.evidence, document_text, claim.period
        ):
            continue
        if claim.type == EventType.DIVIDEND and not states_dividend_date(
            claim.date, claim.evidence
        ):
            rejected.append(
                RejectedClaim(
                    claim=claim, reason="quoted date is not an ex, record or payment date"
                )
            )
            continue
        try:
            period = canonical_period(claim.period, source, claim.type, claim.date)
        except ValueError as exc:
            rejected.append(RejectedClaim(claim=claim, reason=str(exc)))
            continue
        if not evidence_has_full_date(
            claim.date, claim.evidence, us_dates=us_dates
        ) and not period_date_plausible(
            period.removesuffix("-fixed-income"), claim.date, source.fy_end_month
        ):
            rejected.append(
                RejectedClaim(
                    claim=claim,
                    reason="a quoted date without a year must fall in its period's publication window",
                )
            )
            continue
        if (
            claim.type == EventType.EARNINGS_CALL
            and is_fixed_income_call(f"{claim.period} {claim.evidence}")
            and not period.endswith("-fixed-income")
        ):
            period = f"{period}-fixed-income"
        identifier = event_id(claim.type, source.key, period)
        if identifier in seen_ids:
            if claim.type not in {EventType.EARNINGS, EventType.EARNINGS_CALL}:
                merged.append(claim)
                continue
        seen_ids.add(identifier)
        release_time, release_tz = verified_release_time(claim)
        if release_time and claim.type not in {EventType.EARNINGS, EventType.EARNINGS_CALL}:
            from .timing_search import timezone_supported

            convention = (
                document_url == source.calendar_url
                and source.calendar_timezone == release_tz
                and source.calendar_timezone_basis
            )
            if not timezone_supported(claim, document_text) and (not convention):
                release_time, release_tz = (None, None)
        basis = timing_evidence(claim, document_url, today)
        verified_candidates: list[TimingEvidence] = []
        if release_time and release_tz:
            verified = _verified_candidate(
                claim,
                source=source,
                today=today,
                source_url=document_url,
                evidence=claim.evidence,
                release_time=release_time,
                release_tz=release_tz,
                document_text=document_text,
            )
            if verified is not None:
                verified_candidates.append(verified)
            elif claim.type in {EventType.EARNINGS, EventType.EARNINGS_CALL}:
                release_time, release_tz = (None, None)
        for candidate in [
            *claim.timing_candidates,
            *_calendar_candidates(claim, source, documents or {document_url: document_text}),
        ]:
            candidate_text = (
                (documents or {}).get(candidate.source_url)
                if documents
                else document_text
                if candidate.source_url == document_url
                else None
            )
            verified = (
                _verified_candidate(
                    claim,
                    source=source,
                    today=today,
                    source_url=candidate.source_url,
                    evidence=candidate.evidence,
                    release_time=candidate.release_time,
                    release_tz=candidate.release_tz,
                    document_text=candidate_text,
                )
                if candidate_text is not None
                else None
            )
            if verified is None:
                if claim.date >= today:
                    rejected.append(
                        RejectedClaim(
                            claim=claim,
                            reason=f"timing candidate is not verified by its primary document: {candidate.source_url}",
                        )
                    )
                continue
            verified_candidates.append(verified)
        verified_candidates = merge_timing_disputes(claim.date, verified_candidates)
        timing_issue = None
        instants = {evidence_clock_key(claim.date, item) for item in verified_candidates}
        if len(instants) > 1:
            release_time, release_tz = (None, None)
            timing_issue = "Conflicting source timings; review required"
        elif verified_candidates:
            selected = verified_candidates[0]
            release_time, release_tz = (selected.release_time, selected.release_tz)
            basis = selected
        elif claim.timing_conflict:
            release_time, release_tz = (None, None)
            timing_issue = "Timing conflict lacks verified candidates; review required"
            rejected.append(
                RejectedClaim(
                    claim=claim, reason="timing conflict did not include verified candidates"
                )
            )
        hint, window_evidence = verified_hint(claim, document_text)
        if basis and window_evidence:
            basis = basis.model_copy(update={"window_evidence": window_evidence})
        if (
            release_time
            and basis is None
            and (claim.type in {EventType.EARNINGS, EventType.EARNINGS_CALL})
        ):
            release_time, release_tz = (None, None)
        item = Event(
            id=identifier,
            issuer_key=source.key,
            ticker=source.ticker,
            type=claim.type,
            period=period,
            date=claim.date,
            date_precision=_inferred_date_precision(claim),
            time_hint=hint,
            release_time=release_time,
            release_tz=release_tz,
            timing=basis,
            timing_issue=timing_issue,
            timing_disputes=verified_candidates
            if timing_issue or len(verified_candidates) > 1
            else [],
            status=EventStatus.PAST if claim.date < today else EventStatus.IR_CONFIRMED,
            source_url=document_url,
            evidence=claim.evidence,
            first_seen=today,
            last_verified=today,
        )
        previous = next((e for e in events if e.id == identifier), None)
        if previous:
            if kind_for(previous) != kind_for(item):
                priority = {
                    TimingKind.PUBLICATION: 3,
                    TimingKind.PRESS_CONFERENCE: 2,
                    TimingKind.BOARD_APPROVAL: 1,
                }
                item = max((previous, item), key=lambda e: priority.get(kind_for(e), 0))
            elif previous.date != item.date or (
                clock_key(previous) and clock_key(item) and (clock_key(previous) != clock_key(item))
            ):
                item = previous.model_copy(
                    update={
                        "release_time": None,
                        "release_tz": None,
                        "timing_issue": "Current source rows disagree; review required",
                        "timing_disputes": merge_timing_disputes(
                            previous.date,
                            previous.timing_disputes,
                            item.timing_disputes,
                            tuple((t for t in (previous.timing, item.timing) if t)),
                        ),
                    }
                )
            elif item.timing_issue or previous.timing_issue:
                item = item.model_copy(
                    update={
                        "release_time": None,
                        "release_tz": None,
                        "timing_issue": item.timing_issue or previous.timing_issue,
                        "timing_disputes": merge_timing_disputes(
                            item.date,
                            previous.timing_disputes,
                            item.timing_disputes,
                            tuple((t for t in (previous.timing, item.timing) if t)),
                        ),
                    }
                )
            elif (
                not item.release_time
                and previous.release_time
                and (not (item.timing and item.timing.withdrawn))
            ):
                item = previous
            events = [e for e in events if e.id != identifier]
        events.append(item)
    return VerificationResult(
        events=tuple((_finalize_event(e) for e in events)),
        rejected=tuple(rejected),
        merged=tuple(merged),
    )


def reverify_event(
    event: Event, page_text: str, *, today: date, us_dates: bool = False
) -> Event | None:
    if not evidence_verifies(event.date, event.evidence, page_text, us_dates=us_dates):
        return None
    return _finalize_event(event.model_copy(update={"last_verified": today}))
