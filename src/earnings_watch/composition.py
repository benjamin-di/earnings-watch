from .service import PersonService
from .settings import Settings
from .store.database import LibraryReader, PersonalStore


def open_service(
    settings: Settings, person: str = "local", *, include_holdings: bool = True
) -> PersonService:
    filings_db = (
        settings.filings_data_dir / "filings.sqlite3"
        if settings.filings_data_dir is not None
        else None
    )
    return PersonService(
        LibraryReader(settings.db),
        PersonalStore(settings.db, person),
        (settings.data_dir / "calendar.key").read_bytes(),
        include_holdings=include_holdings,
        market_db=settings.market_db,
        filings_db=filings_db,
    )
