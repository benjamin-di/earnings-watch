"""In-process bridge from Earnings Watch identity/scoping to optional read-only FilingsService."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from .errors import EarningsError
from .settings import Settings
from .store.database import LibraryReader, PersonalStore

DB_FILENAME = "filings.sqlite3"


class InProcessScopeResolver:
    """Resolves allowed `source_keys` in-process using `earnings.db` + identity directory.

    Enforces the exact same admission and `portfolio_admitted` privacy rules as
    `/internal/library-targets`: disabled or unadmitted subjects get an empty set,
    non-`portfolio_admitted` subjects never see `holdings:*` follows, and directory
    failures fail closed by raising `HubUnavailableError`.
    """

    def __init__(self, settings: Settings, *, directory: Any = None) -> None:
        self._settings = settings
        self._directory = directory

    async def _portfolio_admitted(self, subject: str) -> bool | None:
        """Whether an admitted person may see holdings; `None` when they may see nothing."""
        from filings_library.targets_client import HubUnavailableError

        if not subject:
            return None
        if self._directory is not None:
            try:
                info = await self._directory.resolve(subject)
            except EarningsError as exc:
                if exc.code == "unauthorized":
                    return None
                raise HubUnavailableError("identity directory unavailable") from exc
            except Exception as exc:
                raise HubUnavailableError("identity directory unavailable") from exc
            if not info.get("admitted") or info.get("disabled"):
                return None
            return bool(info.get("portfolio_admitted") is True)
        if self._settings.directory_required:
            raise HubUnavailableError("identity directory required but unconfigured")
        return True

    async def peer_source_keys(self, person: str) -> set[str]:
        """Companies kept for comparison: public, and the same for every admitted person."""
        from filings_library.targets_client import HubUnavailableError

        if await self._portfolio_admitted((person or "").strip()) is None:
            return set()
        try:
            return await asyncio.to_thread(LibraryReader(self._settings.db).peer_keys)
        except Exception as exc:
            raise HubUnavailableError(f"earnings catalogue unavailable: {exc}") from exc

    async def allowed_source_keys(self, person: str) -> set[str]:
        from filings_library.targets_client import HubUnavailableError

        subject = (person or "").strip()
        portfolio_admitted = await self._portfolio_admitted(subject)
        if portfolio_admitted is None:
            return set()

        def _load_keys() -> set[str]:
            library = LibraryReader(self._settings.db)
            known = {s.key for s in library.sources()}
            follows = PersonalStore(self._settings.db, subject).follows()
            out: set[str] = set()
            for row in follows:
                if row["origin"].startswith("holdings:") and not portfolio_admitted:
                    continue
                skey = row.get("source_key")
                if skey and skey in known:
                    out.add(skey)
            return out

        try:
            return await asyncio.to_thread(_load_keys)
        except Exception as exc:
            raise HubUnavailableError(f"earnings catalogue unavailable: {exc}") from exc


def open_optional_filings_service(
    settings: Settings,
    *,
    directory: Any = None,
) -> Any | None:
    """Open a read-only `FilingsService` if `settings.filings_data_dir` has an existing DB.

    Returns `None` cleanly when `[filings]` is not installed, `filings_data_dir` is unset,
    or `filings.sqlite3` has not been created yet.
    """
    data_dir: Path | None = settings.filings_data_dir
    if data_dir is None:
        return None
    db_path = data_dir / DB_FILENAME
    if not db_path.is_file():
        return None
    try:
        from filings_library.cas import ContentAddressedStore
        from filings_library.service import FilingsService
        from filings_library.store import FilingsStore
    except ImportError:
        return None
    store = FilingsStore.open_readonly(db_path)
    cas = ContentAddressedStore(data_dir, readonly=True)
    resolver = InProcessScopeResolver(settings, directory=directory)
    return FilingsService(store=store, cas=cas, scope_resolver=resolver)
