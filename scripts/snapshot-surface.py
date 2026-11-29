"""Record the public MCP contracts from isolated synthetic databases."""

import asyncio
import json
import tempfile
from pathlib import Path
from fastmcp import Client
from earnings_watch.settings import Settings
from earnings_watch.store.database import initialize, add_person
from earnings_watch.mcp_server import create
from filings_library.cas import ContentAddressedStore
from filings_library.mcp_server import create_mcp_server
from filings_library.service import FilingsService, StaticScopeResolver
from filings_library.store import FilingsStore


async def main():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        settings = Settings(data_dir=root / "earnings")
        initialize(settings.db)
        add_person(settings.db, "local")
        async with Client(create(settings)) as client:
            tools = await client.list_tools()
            prompts = await client.list_prompts()
            resources = await client.list_resources()
            result = {
                "tools": [t.model_dump(mode="json", exclude_none=True) for t in tools],
                "prompts": [p.model_dump(mode="json", exclude_none=True) for p in prompts],
                "resources": [r.model_dump(mode="json", exclude_none=True) for r in resources],
            }
        Path("tests/surface.json").write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")

        fdir = root / "filings"
        fdir.mkdir(parents=True, exist_ok=True)
        store = FilingsStore(fdir / "filings.sqlite3")
        try:
            cas = ContentAddressedStore(fdir)
            svc = FilingsService(store, cas, StaticScopeResolver({"local": set()}))
            async with Client(create_mcp_server(svc)) as client:
                ftools = await client.list_tools()
                fresult = {
                    "tools": [t.model_dump(mode="json", exclude_none=True) for t in ftools],
                }
            Path("tests/filings/surface.json").write_text(
                json.dumps(fresult, indent=2, sort_keys=True) + "\n"
            )
        finally:
            store.close()


asyncio.run(main())
