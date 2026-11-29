"""Shared library reads and personal mutations; no provider, model or network imports."""

from __future__ import annotations

import base64
import json
from datetime import date, datetime, timedelta, timezone
from typing import Any

from . import calendar, ics
from .engine.coverage import confirmation_deadline_days
from .errors import EarningsError
from .store.database import LibraryReader, PersonalStore, connect, database_id
from .store.accounts import effective_follows


_DOC_ROLE_ALIASES: dict[str, str] = {
    "press-release": "release",
    "financial-statements": "statements",
}


class PersonService:
    def __init__(
        self,
        library: LibraryReader,
        person: PersonalStore,
        signing_key: bytes,
        *,
        include_holdings: bool = True,
    ):
        self.library, self.person, self.signing_key = library, person, signing_key
        self.include_holdings = include_holdings

    def _effective_include_holdings(self, include_holdings: bool | None) -> bool:
        return self.include_holdings if include_holdings is None else include_holdings

    def _events(
        self, scope: str = "following", *, include_holdings: bool | None = None
    ) -> list[dict[str, Any]]:
        if scope not in {"following", "all"}:
            raise EarningsError("invalid_argument", "scope must be following or all")
        follows = effective_follows(self.person.path, self.person.person)
        if not self._effective_include_holdings(include_holdings):
            follows = [row for row in follows if not row["origin"].startswith("holdings:")]
        keys = {row["source_key"] for row in follows}
        return [row for row in self.library.events() if scope == "all" or row["issuer_key"] in keys]

    def upcoming(
        self,
        days: int = 30,
        tickers: list[str] | None = None,
        types: list[str] | None = None,
        limit: int = 100,
        cursor: str | None = None,
        scope: str = "following",
        *,
        include_holdings: bool | None = None,
    ) -> dict[str, Any]:
        if not 1 <= days <= 90 or not 1 <= limit <= 100 or (tickers and len(tickers) > 20):
            raise EarningsError("invalid_argument", "days, tickers or limit exceeds its budget")
        effective_holdings = self._effective_include_holdings(include_holdings)
        today = datetime.now(timezone.utc).date()
        rows = [
            row
            for row in self._events(scope, include_holdings=effective_holdings)
            if str(today) <= row["date"] <= str(today + timedelta(days=days))
            and (not tickers or row["ticker"] in tickers)
            and (not types or row["type"] in types)
        ]
        identity = database_id(self.person.path)
        # Stable keyset paging. Catalogue changes remain available via changes().
        if cursor:
            try:
                parts = base64.urlsafe_b64decode(cursor).decode().split("|", 2)
                if len(parts) != 3 or parts[0] != identity:
                    raise ValueError()
            except (ValueError, UnicodeError):
                raise EarningsError("invalid_argument", "invalid cursor") from None
            rows = [row for row in rows if (row["date"], row["id"]) > tuple(parts[1:])]
        selected = rows[:limit]
        next_cursor = (
            base64.urlsafe_b64encode(
                (identity + "|" + selected[-1]["date"] + "|" + selected[-1]["id"]).encode()
            ).decode()
            if len(rows) > limit
            else None
        )
        from .presentation import present

        sources_by_key = {s.key: s for s in self.library.sources()}
        all_events_by_key: dict[str, list[dict[str, Any]]] = {}
        for ev in self.library.events():
            ik = ev.get("issuer_key")
            if isinstance(ik, str):
                all_events_by_key.setdefault(ik, []).append(ev)
        selected = [
            present(e, self.person, self.library, sources_by_key=sources_by_key) for e in selected
        ]
        for row in selected:
            if row.get("type") == "earnings" and row.get("status") == "expected":
                src = sources_by_key.get(row["issuer_key"])
                if src is not None:
                    _, typical = confirmation_deadline_days(
                        src, all_events_by_key.get(row["issuer_key"], ())
                    )
                    if typical is not None:
                        row["typical_lead_days"] = typical
        if not effective_holdings:
            for row in selected:
                row["why_followed"] = [w for w in row.get("why_followed", []) if w != "holding"]
        # The compact view stays within the MCP response budget.
        fields = {
            "id",
            "issuer_key",
            "ticker",
            "company_name",
            "type",
            "period",
            "date",
            "time_hint",
            "release_time",
            "release_tz",
            "timing_issue",
            "status",
            "source_url",
            "revision",
            "title",
            "when",
            "certainty",
            "documents",
            "why_followed",
            "typical_lead_days",
        }
        return {
            "events": [{k: v for k, v in row.items() if k in fields} for row in selected],
            "cursor": next_cursor,
            **self._freshness(),
        }

    def recent(
        self,
        days: int = 14,
        tickers: list[str] | None = None,
        types: list[str] | None = None,
        limit: int = 100,
        scope: str = "following",
        *,
        include_holdings: bool | None = None,
    ) -> dict[str, Any]:
        if not 1 <= days <= 90 or not 1 <= limit <= 100 or (tickers and len(tickers) > 20):
            raise EarningsError("invalid_argument", "days, tickers or limit exceeds its budget")
        effective_holdings = self._effective_include_holdings(include_holdings)
        today = datetime.now(timezone.utc).date()
        lower = str(today - timedelta(days=days))
        upper = str(today)
        rows = [
            row
            for row in self._events(scope, include_holdings=effective_holdings)
            if lower <= row["date"] < upper
            and (not tickers or row["ticker"] in tickers)
            and (not types or row["type"] in types)
        ]
        rows.sort(key=lambda row: (row["date"], row["id"]), reverse=True)
        selected = rows[:limit]
        from .presentation import present

        sources_by_key = {s.key: s for s in self.library.sources()}
        selected = [
            present(e, self.person, self.library, sources_by_key=sources_by_key) for e in selected
        ]
        if not effective_holdings:
            for row in selected:
                row["why_followed"] = [w for w in row.get("why_followed", []) if w != "holding"]
        fields = {
            "id",
            "issuer_key",
            "ticker",
            "company_name",
            "type",
            "period",
            "date",
            "time_hint",
            "release_time",
            "release_tz",
            "timing_issue",
            "status",
            "source_url",
            "revision",
            "title",
            "when",
            "certainty",
            "documents",
            "why_followed",
        }
        return {
            "events": [{k: v for k, v in row.items() if k in fields} for row in selected],
            **self._freshness(),
        }

    def get_events(self, ids: list[str]) -> dict[str, Any]:
        if not 1 <= len(ids) <= 20:
            raise EarningsError("invalid_argument", "provide 1 to 20 event ids")
        by_id = {row["id"]: row for row in self.library.events()}
        missing = set(ids) - by_id.keys()
        if missing:
            raise EarningsError("not_found", "event not found", ids=sorted(missing))
        return {
            "events": [by_id[key] | {"history": by_id[key].get("history", [])[-10:]} for key in ids]
        }

    def documents(
        self,
        event_ids: list[str] | None = None,
        tickers: list[str] | None = None,
        roles: list[str] | None = None,
        since: str | None = None,
        limit: int = 100,
        scope: str = "following",
        *,
        include_holdings: bool | None = None,
    ) -> dict[str, Any]:
        if not 1 <= limit <= 100 or len(event_ids or []) > 20 or len(tickers or []) > 20:
            raise EarningsError("invalid_argument", "document query exceeds its budget")
        effective_holdings = self._effective_include_holdings(include_holdings)
        events = {
            row["id"]: row for row in self._events(scope, include_holdings=effective_holdings)
        }
        if event_ids:
            events = {row["id"]: row for row in self.library.events() if row["id"] in event_ids}
        normalized_roles = {_DOC_ROLE_ALIASES.get(role, role) for role in roles} if roles else None
        docs = [
            row
            for row in self.library.documents()
            if row["event_id"] in events
            and (not tickers or events[row["event_id"]]["ticker"] in tickers)
            and (
                not normalized_roles
                or _DOC_ROLE_ALIASES.get(row["role"], row["role"]) in normalized_roles
            )
            and (not since or row["first_seen"] >= since)
        ]
        return {"documents": docs[:limit], "truncated": len(docs) > limit, **self._freshness()}

    def changes(
        self,
        cursor: str | None = None,
        limit: int = 100,
        *,
        after_seq: int = 0,
        include_holdings: bool | None = None,
    ) -> dict[str, Any]:
        try:
            identity = database_id(self.person.path)
            if cursor:
                prefix, number = cursor.split(":", 1)
                if prefix != identity:
                    raise ValueError()
                seq = int(number)
            else:
                seq = after_seq
        except ValueError:
            raise EarningsError("invalid_argument", "invalid change cursor") from None
        if seq < 0 or not 1 <= limit <= 100:
            raise EarningsError("invalid_argument", "invalid change query")
        rows = self.library.changes(seq, limit)
        follows = effective_follows(self.person.path, self.person.person)
        if not self._effective_include_holdings(include_holdings):
            follows = [r for r in follows if not r["origin"].startswith("holdings:")]
        keys = {r["source_key"] for r in follows}
        return {
            "changes": [r for r in rows if r["doc"].get("issuer_key") in keys],
            "cursor": identity + ":" + str(rows[-1]["seq"] if rows else seq),
            **self._freshness(),
        }

    def watchlist(self, *, include_holdings: bool | None = None) -> dict[str, Any]:
        follows = self.person.follows()
        if not self._effective_include_holdings(include_holdings):
            follows = [r for r in follows if not r["origin"].startswith("holdings:")]
        return {"follows": follows}

    def watch(
        self,
        ticker: str,
        exchange: str | None = None,
        isin: str | None = None,
        name: str | None = None,
        *,
        ir_url: str | None = None,
    ) -> dict[str, Any]:
        return self.person.watch(ticker, exchange or "", isin=isin, name=name, ir_url=ir_url)

    def unwatch(self, ticker: str, exchange: str | None = None) -> dict[str, Any]:
        return self.person.unwatch(ticker, exchange, include_holdings=self.include_holdings)

    def calendar_plan(
        self,
        sink: str = "delegated",
        full: bool = False,
        event_ids: list[str] | None = None,
        *,
        include_holdings: bool | None = None,
    ) -> dict[str, Any]:
        return calendar.plan(
            self.person,
            key=self.signing_key,
            sink=sink,
            full=full,
            event_ids=event_ids,
            include_holdings=self._effective_include_holdings(include_holdings),
        )

    def calendar_ack(self, handle: str, results: list[dict[str, Any]]) -> dict[str, Any]:
        return calendar.ack(self.person, handle, results, key=self.signing_key)

    def calendar_ics(self, *, include_holdings: bool | None = None) -> str:
        return ics.render(
            self._events(include_holdings=self._effective_include_holdings(include_holdings))
        )

    def status(self) -> dict[str, Any]:
        warnings, info = self._coverage_status()
        return (
            self.library.status()
            | self._freshness()
            | {"coverage_warnings": warnings, "coverage_info": info}
        )

    def _coverage_warnings(self) -> list[dict[str, Any]]:
        return self._coverage_status()[0]

    def _coverage_status(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        follows = [
            row
            for row in effective_follows(self.person.path, self.person.person)
            if row.get("source_key")
            and (self.include_holdings or not str(row.get("origin") or "").startswith("holdings:"))
        ]
        if not follows:
            return [], []
        sources_by_key = {s.key: s for s in self.library.sources()}
        followed_keys: dict[str, str] = {}
        added_dates: dict[str, date] = {}
        for row in follows:
            key = str(row["source_key"])
            if key in sources_by_key:
                if key not in followed_keys:
                    followed_keys[key] = sources_by_key[key].ticker
                added_raw = row.get("added_at")
                if isinstance(added_raw, str) and added_raw:
                    try:
                        added_dt = datetime.fromisoformat(added_raw).date()
                    except ValueError:
                        added_dt = None
                    if added_dt is not None and (
                        key not in added_dates or added_dt < added_dates[key]
                    ):
                        added_dates[key] = added_dt
        if not followed_keys:
            return [], []

        now = datetime.now(timezone.utc)
        today = now.date()
        events_by_key: dict[str, list[dict[str, Any]]] = {k: [] for k in followed_keys}
        for ev in self.library.events():
            issuer_key = ev.get("issuer_key")
            if isinstance(issuer_key, str) and issuer_key in events_by_key:
                events_by_key[issuer_key].append(ev)

        fetch_states: dict[str, dict[str, Any]] = {}
        heal_states: dict[str, dict[str, Any]] = {}
        with connect(self.library.path) as db:
            for key in followed_keys:
                row = db.execute("SELECT doc FROM fetch_state WHERE key=?", (key,)).fetchone()
                if row:
                    fetch_states[key] = json.loads(row[0])
                hrow = db.execute(
                    "SELECT doc FROM heal_state WHERE key=?", ("source:" + key,)
                ).fetchone()
                if hrow:
                    heal_states[key] = json.loads(hrow[0])

        warnings: list[dict[str, Any]] = []
        info: list[dict[str, Any]] = []
        for key in sorted(followed_keys):
            ticker = followed_keys[key]
            source_obj = sources_by_key[key]
            ev_list = events_by_key[key]
            fstate = fetch_states.get(key) or {}
            consecutive_failures = int(fstate.get("consecutive_failures") or 0)
            is_healthy = (
                bool(fstate.get("last_ok"))
                and consecutive_failures == 0
                and not fstate.get("error")
            )

            if not ev_list:
                ipo_raw = fstate.get("ipo_date")
                ipo_dt: date | None = None
                if isinstance(ipo_raw, str) and ipo_raw:
                    try:
                        ipo_dt = date.fromisoformat(ipo_raw[:10])
                    except ValueError:
                        ipo_dt = None
                if is_healthy and ipo_dt is not None and 0 <= (today - ipo_dt).days <= 180:
                    info.append(
                        {
                            "source_key": key,
                            "ticker": ticker,
                            "kind": "newly_listed",
                            "ipo_date": ipo_dt.isoformat(),
                            "message": f"{ticker}: newly listed (IPO {ipo_dt:%b %Y}) — awaiting first earnings",
                        }
                    )
                elif (
                    is_healthy and key in added_dates and 0 <= (today - added_dates[key]).days <= 90
                ):
                    info.append(
                        {
                            "source_key": key,
                            "ticker": ticker,
                            "kind": "awaiting_first_event",
                            "message": f"{ticker}: awaiting first scheduled event",
                        }
                    )
                else:
                    warnings.append(
                        {
                            "source_key": key,
                            "ticker": ticker,
                            "kind": "no_events",
                            "message": f"{ticker}: no tracked events",
                        }
                    )
            else:
                deadline, _ = confirmation_deadline_days(source_obj, ev_list)
                degraded = consecutive_failures > 0 or bool(fstate.get("error"))
                effective_deadline = max(deadline, 14) if degraded else deadline
                soon_cutoff = today + timedelta(days=effective_deadline)
                has_confirmed_soon = any(
                    ev.get("type") == "earnings"
                    and ev.get("status") == "ir-confirmed"
                    and today <= date.fromisoformat(ev["date"]) <= soon_cutoff
                    for ev in ev_list
                )
                if not has_confirmed_soon:
                    for ev in ev_list:
                        if ev.get("type") == "earnings" and ev.get("status") == "expected":
                            ev_date = date.fromisoformat(ev["date"])
                            if today <= ev_date <= soon_cutoff:
                                warnings.append(
                                    {
                                        "source_key": key,
                                        "ticker": ticker,
                                        "kind": "unconfirmed_soon",
                                        "date": ev["date"],
                                        "message": f"{ticker}: expected earnings on {ev['date']} still unconfirmed",
                                    }
                                )
                                break

            hstate = heal_states.get(key) or {}
            if hstate.get("state") == "demoted":
                demoted_raw = hstate.get("demoted_at")
                demoted_dt: datetime | None = None
                if isinstance(demoted_raw, str) and demoted_raw:
                    try:
                        demoted_dt = datetime.fromisoformat(demoted_raw)
                    except ValueError:
                        demoted_dt = None
                elif isinstance(hstate.get("next_attempt"), str):
                    try:
                        demoted_dt = datetime.fromisoformat(hstate["next_attempt"]) - timedelta(
                            days=1
                        )
                    except ValueError:
                        demoted_dt = None
                if demoted_dt is not None and (now - demoted_dt) > timedelta(hours=48):
                    warnings.append(
                        {
                            "source_key": key,
                            "ticker": ticker,
                            "kind": "demoted",
                            "message": f"{ticker}: source demoted for >48h",
                        }
                    )

            rejected = fstate.get("rejected") or []
            if rejected:
                warnings.append(
                    {
                        "source_key": key,
                        "ticker": ticker,
                        "kind": "claims_rejected",
                        "count": len(rejected),
                        "message": f"{ticker}: {len(rejected)} claim(s) rejected in latest check",
                    }
                )

            if fstate.get("error") and consecutive_failures >= 3:
                last_ok_raw = fstate.get("last_ok")
                stale = True
                if isinstance(last_ok_raw, str) and last_ok_raw:
                    try:
                        last_ok_dt = datetime.fromisoformat(last_ok_raw)
                        if last_ok_dt.tzinfo is None:
                            last_ok_dt = last_ok_dt.replace(tzinfo=timezone.utc)
                        stale = (now - last_ok_dt) > timedelta(hours=72)
                    except ValueError:
                        stale = True
                if stale:
                    detail = str(fstate.get("error_detail") or fstate.get("error"))
                    warnings.append(
                        {
                            "source_key": key,
                            "ticker": ticker,
                            "kind": "stale_error",
                            "message": f"{ticker}: latest checks failing ({detail})",
                        }
                    )
        return warnings, info

    def _freshness(self) -> dict[str, Any]:
        status = self.library.status()
        last = status.get("last_sweep") or {}
        result: dict[str, Any] = {"as_of": last.get("ended")}
        if not last or last.get("exit") != 0:
            result["coverage_note"] = (
                "Some company information has not been checked successfully. Sources and certainty are shown for each event."
            )
        return result

    def company_brief_calendar(
        self,
        company: str,
        *,
        include_holdings: bool | None = None,
    ) -> dict[str, Any]:
        """Return scoped company identity + upcoming/past calendar milestones for one issuer."""
        query = (company or "").strip()
        if not query or len(query) > 120:
            raise EarningsError("invalid_argument", "company must be a non-empty key or ticker")
        effective_holdings = self._effective_include_holdings(include_holdings)
        follows = self.person.follows()
        if not effective_holdings:
            follows = [row for row in follows if not row["origin"].startswith("holdings:")]
        allowed_keys = {row["source_key"] for row in follows if row.get("source_key")}
        sources = self.library.sources()
        q_lower = query.casefold()
        matched = next((s for s in sources if s.key.casefold() == q_lower), None)
        if matched is None:
            matched = next(
                (s for s in sources if s.key in allowed_keys and s.ticker.casefold() == q_lower),
                None,
            )
        if matched is None or matched.key not in allowed_keys:
            raise EarningsError("not_found", f"company not found in your watchlist: {query}")

        today = str(datetime.now(timezone.utc).date())
        from .presentation import present

        sources_by_key = {matched.key: matched}
        issuer_events = [
            present(e, self.person, self.library, sources_by_key=sources_by_key)
            for e in self.library.events()
            if e.get("issuer_key") == matched.key
        ]
        if not effective_holdings:
            for row in issuer_events:
                row["why_followed"] = [w for w in row.get("why_followed", []) if w != "holding"]

        def _compact(ev: dict[str, Any]) -> dict[str, Any]:
            item = {
                k: ev[k]
                for k in (
                    "id",
                    "type",
                    "period",
                    "date",
                    "summary",
                    "when",
                    "certainty",
                    "status",
                    "release_time",
                    "release_tz",
                    "time_hint",
                    "date_precision",
                    "source_url",
                    "documents",
                )
                if k in ev
            }
            item["time"] = ev.get("release_time")
            item["timezone"] = ev.get("release_tz")
            item["evidence_url"] = ev.get("source_url")
            return item

        upcoming = [_compact(e) for e in issuer_events if str(e.get("date") or "") >= today][:10]
        recent_past = sorted(
            [_compact(e) for e in issuer_events if str(e.get("date") or "") < today],
            key=lambda e: str(e.get("date") or ""),
            reverse=True,
        )[:5]
        ir_assets = [
            {
                "id": str(a.get("id") or ""),
                "category": str(a.get("category") or "other"),
                "title": str(a.get("title") or ""),
                "published_date": a.get("published_date"),
                "url": str(a.get("url") or ""),
            }
            for a in self.library.ir_assets(matched.key)
        ][:15]
        return {
            "company": {
                "source_key": matched.key,
                "ticker": matched.ticker,
                "exchange": matched.exchange or "",
                "name": matched.name,
                "isin": matched.isin,
                "sec_cik": matched.sec_cik,
                "lei": matched.lei,
            },
            "calendar": {
                "available": True,
                "upcoming": upcoming,
                "recent_past": recent_past,
                "ir_assets": ir_assets,
            },
        }
