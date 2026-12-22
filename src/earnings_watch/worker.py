"""Restart-safe UTC scheduler; a due sweep has priority over documents."""

import asyncio
from datetime import datetime, timezone
from .engine.schedule import sweep_due
from .maintenance import Maintenance
from .settings import Settings

__all__ = ["run", "sweep_due"]


async def run(settings: Settings) -> None:
    maintenance = Maintenance(settings)
    last_tick = None
    last_probe_bucket = None
    while True:
        now = datetime.now(timezone.utc)
        tick = int(now.timestamp() // 600)
        if tick != last_tick:
            last_tick = tick
            try:
                if sweep_due(maintenance.catalogue.status(), now):
                    await maintenance.sweep()
                else:
                    if maintenance.catalogue.has_pending_registrations():
                        await maintenance.register()
                    probe_bucket = int(now.timestamp() // 14400)
                    if probe_bucket != last_probe_bucket:
                        last_probe_bucket = probe_bucket
                        await maintenance.probe_near_earnings()
                    await maintenance.sweep(docs_only=True)
            except Exception:
                # Retry on the next bounded tick; never retire the daily sweep.
                pass
        await asyncio.sleep(30)
