"""The command line composes services; business rules live behind the same API as MCP."""

from __future__ import annotations

import argparse
import asyncio
import json
import secrets
import sys
from pathlib import Path
from typing import NoReturn
from urllib.parse import urlsplit

from .diagnostics import configure_logging, executable_diagnostics, write_error, failure_details
from .errors import EarningsError


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        choices = [action for action in self._actions if action.choices is not None]
        guidance = "; ".join(
            f"{action.option_strings[0] if action.option_strings else action.dest}: "
            + ", ".join(str(choice) for choice in (action.choices or ()))
            for action in choices
        )
        write_error(
            EarningsError(
                "invalid_argument",
                "invalid command arguments; use --help",
                usage=self.format_usage().strip(),
                choices=guidance,
            ).envelope()
        )
        self.exit(2)


def parser() -> argparse.ArgumentParser:
    root = _ArgumentParser(
        prog="earnings-watch", description="Verified issuer earnings dates and results documents"
    )
    root.add_argument("--config", type=Path)
    root.add_argument("--person", default="local")
    sub = root.add_subparsers(dest="command", required=True)
    for name in (
        "init",
        "doctor",
        "health",
        "status",
        "preflight",
        "docs-guard",
        "watchlist",
        "review-legacy",
        "freeze",
        "unfreeze",
    ):
        p = sub.add_parser(name)
        if name == "doctor":
            p.add_argument("--live", action="store_true")
    for name in ("watch", "unwatch"):
        p = sub.add_parser(name)
        p.add_argument("ticker")
        p.add_argument("--exchange")
    p = sub.add_parser("holdings")
    p.add_argument("action", choices=["sync"])
    p.add_argument("--feed", required=True)
    p.add_argument("file", type=Path)
    p = sub.add_parser("notify")
    p.add_argument("--channel", choices=["stdout", "webhook", "smtp"], default="stdout")
    p.add_argument("--url")
    p.add_argument("--all", dest="all_people", action="store_true")
    p.add_argument("--smtp-host")
    p.add_argument("--smtp-port", type=int)
    p.add_argument("--smtp-username")
    p.add_argument("--smtp-password-file", type=Path)
    p.add_argument("--smtp-from")
    p.add_argument("--smtp-tls", choices=["starttls", "ssl"])
    p.add_argument("--to")
    p.add_argument("--preview", action="store_true")
    p.add_argument("--inspect", action="store_true")
    p.add_argument("--resolve")
    p.add_argument("--receipt", type=Path)
    p = sub.add_parser("overrides")
    p.add_argument("action", choices=["import", "set", "clear"])
    p.add_argument("value")
    p.add_argument("--kind", choices=["remove", "timing_selection"], default="remove")
    p.add_argument("--payload", default="{}")
    p = sub.add_parser("upcoming")
    p.add_argument("--days", type=int, default=30)
    p.add_argument("--limit", type=int, default=100)
    p.add_argument("--scope", choices=["following", "all"], default="following")
    p.add_argument("--ticker", action="append")
    p.add_argument("--cursor")
    p.add_argument("--format", choices=["table", "json", "ics"], default="table")
    p = sub.add_parser("show")
    p.add_argument("ids", nargs="+")
    p = sub.add_parser("documents")
    p.add_argument("--ticker", action="append")
    p.add_argument("--download", type=Path)
    p.add_argument("--allow-unverified", action="store_true")
    p = sub.add_parser("changes")
    p.add_argument("--cursor")
    p.add_argument("--limit", type=int, default=100)
    p = sub.add_parser("calendar")
    p.add_argument("action", choices=["plan", "ack", "ics"])
    p.add_argument("--sink", default="delegated")
    p.add_argument("--event-id", action="append")
    p.add_argument("--file", type=Path, help="JSON object containing handle and results")
    for name in ("backup", "restore"):
        p = sub.add_parser(name)
        p.add_argument("file", type=Path)
    p = sub.add_parser("sources")
    p.add_argument("action", choices=["list", "show", "import", "validate", "export"])
    p.add_argument("value", nargs="?")
    p = sub.add_parser("peers", help="Companies kept for comparison that nobody follows")
    p.add_argument("action", choices=["list", "sync"])
    p.add_argument("group", nargs="?")
    p.add_argument("file", nargs="?", type=Path, help="YAML with a `sources` list")
    p = sub.add_parser("export")
    p.add_argument("kind", choices=["events", "sources", "mail"])
    p.add_argument("--legacy", action="store_true")
    p.add_argument("--format", choices=["yaml", "json", "csv"], default="yaml")
    p = sub.add_parser("import")
    p.add_argument("--legacy", type=Path, required=True)
    p.add_argument("--sink", default="legacy")
    p = sub.add_parser("archive-effects")
    p.add_argument("file", type=Path)
    p = sub.add_parser("reconcile-legacy")
    p.add_argument("file", type=Path, help="Externally reviewed JSON receipt")
    p = sub.add_parser("users")
    p.add_argument("action", choices=["add", "list", "remove", "rotate"])
    p.add_argument("id", nargs="?")
    p = sub.add_parser("sweep")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--force", action="store_true")
    p.add_argument("--docs-only", action="store_true")
    p.add_argument("--search", default="")
    p = sub.add_parser("harvest-ir")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--ticker", action="append")
    p.add_argument("--backfill-events", action="store_true")
    p = sub.add_parser("gap-hunt")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--ticker", action="append")
    p.add_argument("--max-hunts", type=int, default=5)
    p = sub.add_parser("market-sync")
    p.add_argument("--source", action="append")
    p.add_argument("--backfill-years", type=int, default=5)
    p.add_argument("--force", action="store_true")
    sub.add_parser("worker")
    p = sub.add_parser("serve")
    p.add_argument("--http", action="store_true")
    p.add_argument("--stdio", action="store_true")
    p.add_argument("--mode", choices=["standalone", "gateway"], default="standalone")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8787)
    return root


def execute(args, settings):
    import yaml

    from .composition import open_service
    from .store.database import (
        Catalogue,
        LibraryReader,
        SCHEMA,
        add_person,
        backup,
        connect,
        initialize,
        integrity,
        people,
    )
    from .maintenance import maintenance_lock

    command = args.command
    if command == "init":
        with maintenance_lock(settings):
            initialize(settings.db)
        if "local" not in {p["id"] for p in people(settings.db)}:
            add_person(settings.db, "local")
        return {"state": "initialized", "database": str(settings.db)}
    if command in {"doctor", "health"}:
        result = {
            "integrity": integrity(settings.db),
            "database": str(settings.db),
            "schema": SCHEMA,
            "paused": (settings.data_dir / ".paused").exists(),
            "backends": settings.backends,
        }
        if result["integrity"] != "ok":
            result["exit"] = 1
        if command == "doctor":
            from .llm.doctor import inspect

            async def checks():
                return [
                    await inspect(backend, args.live, settings.codex_endpoint)
                    for backend in settings.backends
                ]

            result["capabilities"] = asyncio.run(checks())
            if "exit" not in result and any(
                r["state"] not in {"ready", "disabled"} or r.get("canary") is False
                for r in result["capabilities"]
            ):
                result["exit"] = 3
        return result
    if command == "preflight":
        if (settings.data_dir / ".paused").exists():
            return {"state": "paused", "exit": 3}
        with maintenance_lock(settings):
            return {"state": "ready"}
    if command == "docs-guard":
        events = LibraryReader(settings.db).events()
        from datetime import date, datetime, timezone

        today = datetime.now(timezone.utc).date()
        due = any(-1 <= (today - date.fromisoformat(e["date"])).days <= 7 for e in events)
        return {"state": "links" if due else "none", "exit": 0 if due else 3}
    if command in {"freeze", "unfreeze"}:
        with maintenance_lock(settings):
            pause = settings.data_dir / ".paused"
            pause.touch(mode=0o600) if command == "freeze" else pause.unlink(missing_ok=True)
        return {"state": "paused" if command == "freeze" else "ready"}
    if command == "backup":
        backup(settings.db, args.file)
        return {"backup": str(args.file)}
    if command == "restore":
        # Restore to a separate DB first, validate, then exchange under the lock.
        if not (settings.data_dir / ".paused").exists():
            raise EarningsError("invalid_argument", "freeze maintenance before restoring")
        from .store.database import restore

        with maintenance_lock(settings):
            restore(settings.db, args.file)
        return {"state": "restored"}
    if command == "users":
        if args.action == "list":
            return {"people": people(settings.db)}
        if not args.id:
            raise EarningsError("invalid_argument", "person id is required")
        if args.action == "add":
            token = secrets.token_urlsafe(32)
            add_person(settings.db, args.id, token=token)
            return {"person": args.id, "token": token}
        from hashlib import sha256

        with connect(settings.db, write=True) as db:
            if args.action == "remove":
                db.execute("DELETE FROM people WHERE id=?", (args.id,))
                db.execute(
                    "INSERT OR REPLACE INTO metadata VALUES(?,?)", ("blocked:" + args.id, "removed")
                )
                for prefix in ("email:", "baseline:", "brief-cutoff:", "weekly-brief-cutoff:"):
                    db.execute("DELETE FROM metadata WHERE key=?", (prefix + args.id,))
                for namespace in ("holdings:", "delivery-review:"):
                    prefix = namespace + args.id + ":"
                    db.execute(
                        "DELETE FROM metadata WHERE substr(key,1,?)=?", (len(prefix), prefix)
                    )
                return {"state": "removed"}
            token = secrets.token_urlsafe(32)
            changed = db.execute(
                "UPDATE people SET token_sha256=? WHERE id=?",
                (sha256(token.encode()).hexdigest(), args.id),
            )
            if not changed.rowcount:
                raise EarningsError("not_found", "person not found")
            return {"person": args.id, "token": token}
    if command == "sources":
        from .model.sources import Source

        catalogue = Catalogue(settings.db)
        if args.action in {"import", "validate"}:
            if not args.value:
                raise EarningsError("invalid_argument", "source file is required")
            raw = yaml.safe_load(Path(args.value).read_text())
            rows = raw.get("sources", []) if isinstance(raw, dict) else raw
            if not isinstance(rows, list):
                raise EarningsError("invalid_argument", "source file must list sources")
            sources = [Source.model_validate(row) for row in rows]
            if len({s.key for s in sources}) != len(sources) or len(
                {(s.ticker, s.exchange) for s in sources}
            ) != len(sources):
                raise EarningsError("invalid_argument", "duplicate source identity")
            if args.action == "import":
                with maintenance_lock(settings):
                    for source in sources:
                        catalogue.put_source(source)
            return {
                "sources": len(sources),
                "state": "valid" if args.action == "validate" else "imported",
            }
        rows = [
            s.model_dump(mode="json")
            for s in catalogue.sources()
            if args.action != "show" or s.key == args.value
        ]
        return {"sources": rows}
    if command == "peers":
        from .peers import sync_group

        catalogue = Catalogue(settings.db)
        if args.action == "list":
            return {"groups": catalogue.peer_groups()}
        if not args.group or not args.file:
            raise EarningsError("invalid_argument", "a group name and a source file are required")
        with maintenance_lock(settings):
            return sync_group(catalogue, args.group, yaml.safe_load(args.file.read_text()))
    if command == "export":
        from .exports import render

        if args.legacy:
            from .exports import legacy

            return legacy(LibraryReader(settings.db), args.kind, args.person)
        if args.kind == "mail":
            raise EarningsError("invalid_argument", "mail export requires --legacy")
        return render(LibraryReader(settings.db), args.kind, args.format)
    if command == "import":
        from .legacy import import_snapshot

        with maintenance_lock(settings):
            return import_snapshot(settings.db, args.legacy, args.person, args.sink)
    if command == "review-legacy":
        from .legacy import review

        return review(settings.db, args.person)
    if command == "archive-effects":
        from .store.accounts import archive_effects

        with maintenance_lock(settings):
            return archive_effects(settings.db, args.person, json.loads(args.file.read_text()))
    if command == "reconcile-legacy":
        from .legacy import reconcile

        with maintenance_lock(settings):
            return reconcile(settings.db, args.person, json.loads(args.file.read_text()))
    if command == "sweep":
        from .maintenance import Maintenance

        return asyncio.run(
            Maintenance(settings).sweep(
                dry_run=args.dry_run,
                force=args.force,
                docs_only=args.docs_only,
                search=set(filter(None, args.search.split(","))),
            )
        )
    if command == "harvest-ir":
        from .maintenance import Maintenance

        only = {t.strip().upper() for t in (args.ticker or []) if t.strip()} or None
        return asyncio.run(
            Maintenance(settings).harvest_ir(
                only=only,
                dry_run=args.dry_run,
                backfill_events=bool(args.backfill_events),
            )
        )
    if command == "gap-hunt":
        from .maintenance import Maintenance

        only = {t.strip().upper() for t in (args.ticker or []) if t.strip()} or None
        return asyncio.run(
            Maintenance(settings).gap_hunt(
                only=only,
                max_hunts=args.max_hunts,
                dry_run=args.dry_run,
            )
        )
    if command == "worker":
        from .worker import run

        asyncio.run(run(settings))
        return None
    if command == "serve":
        if args.http:
            import uvicorn
            from .connections import create_app

            uvicorn.run(
                create_app(settings, args.mode),
                host=args.host,
                port=args.port,
                access_log=False,
                timeout_keep_alive=65,
            )
        else:
            from .mcp_server import create, person_context

            person_context.set(args.person)
            create(settings).run(transport="stdio", show_banner=False)
        return None
    if command == "holdings":
        from .store.database import sync_holdings

        rows = yaml.safe_load(args.file.read_text())
        return sync_holdings(settings.db, args.person, args.feed, rows)
    if command == "overrides":
        from .model.events import TimingSelection
        from .store.database import encode

        rows = (
            yaml.safe_load(Path(args.value).read_text())
            if args.action == "import"
            else [{"event_id": args.value, "kind": args.kind, "payload": json.loads(args.payload)}]
        )
        for row in rows:
            if row["kind"] not in {"remove", "timing_selection"}:
                raise EarningsError("invalid_argument", "unsupported override kind")
            if row["kind"] == "timing_selection" and args.action != "clear":
                TimingSelection.model_validate(row["payload"])
        with maintenance_lock(settings), connect(settings.db, write=True) as db:
            for row in rows:
                if args.action == "clear":
                    db.execute(
                        "DELETE FROM overrides WHERE event_id=? AND kind=?",
                        (row["event_id"], row["kind"]),
                    )
                else:
                    db.execute(
                        "INSERT OR REPLACE INTO overrides VALUES(?,?,?)",
                        (row["event_id"], row["kind"], encode(row["payload"])),
                    )
        return {"overrides": len(rows)}
    if command == "notify":
        import os
        from .notify import SmtpNotifier, StdoutNotifier, WebhookNotifier, prepare
        from .outbox import deliver, Notifier
        from .transport import IdentityDirectory, Transport

        if args.inspect:
            from .store.database import digest

            with connect(settings.db) as db:
                return {
                    "deliveries": [
                        dict(r)
                        | {
                            "person": args.person,
                            "attempt": r["attempts"],
                            "payload_sha256": digest(json.loads(r["payload"])),
                        }
                        for r in db.execute(
                            "SELECT key,kind,state,payload,message_id,attempts FROM deliveries WHERE person=? AND state IN ('unknown','pending') ORDER BY key",
                            (args.person,),
                        )
                    ]
                }
        if args.resolve:
            if not args.receipt:
                raise EarningsError("invalid_argument", "a private submission proof is required")
            from .outbox import reconcile as reconcile_delivery

            return reconcile_delivery(
                settings.db, args.person, args.resolve, json.loads(args.receipt.read_text())
            )
        if args.preview:
            from .notify import notices

            return {"notices": notices(settings, args.person)}
        notifier: Notifier = StdoutNotifier()
        directory = (
            IdentityDirectory(
                settings.directory_url, os.environ.get(settings.directory_key_env, "")
            )
            if settings.directory_url
            else None
        )
        if args.channel == "webhook":
            if not args.url:
                raise EarningsError("invalid_argument", "webhook requires --url")
            from .model.urls import public_url

            url = public_url(args.url)
            notifier = WebhookNotifier(url, Transport({urlsplit(url).hostname or ""}))
        elif args.channel == "smtp":
            if settings.directory_required and directory is None:
                raise EarningsError(
                    "invalid_argument", "identity directory is required for SMTP notifications"
                )
            to_address = (args.to or settings.smtp_to or "").strip()
            if args.all_people and to_address:
                raise EarningsError(
                    "invalid_argument", "--to / smtp_to fallback cannot be used with --all"
                )
            notifier = SmtpNotifier(
                settings.db,
                host=args.smtp_host or settings.smtp_host,
                port=args.smtp_port if args.smtp_port is not None else settings.smtp_port,
                sender=args.smtp_from or settings.smtp_from,
                username=args.smtp_username or settings.smtp_username,
                password_file=args.smtp_password_file or settings.smtp_password_file,
                tls=args.smtp_tls or settings.smtp_tls,
                to_address=to_address,
                directory=directory,
            )
        with maintenance_lock(settings):
            prepare(settings, directory=directory)

            async def deliver_one(person_id: str) -> dict:
                include_holdings = True
                if directory is not None:
                    try:
                        info = await directory.resolve(person_id)
                    except Exception:
                        return {"sent": [], "unknown": [], "blocked": "directory unavailable"}
                    if not info.get("admitted") or info.get("disabled"):
                        return {"sent": [], "unknown": [], "blocked": "not admitted"}
                    include_holdings = bool(info.get("portfolio_admitted") is True)
                return await deliver(
                    settings.db, person_id, notifier, include_holdings=include_holdings
                )

            if args.all_people:

                async def deliver_all():
                    results = {}
                    for entry in people(settings.db):
                        results[entry["id"]] = await deliver_one(entry["id"])
                    return {"people": results}

                return asyncio.run(deliver_all())
            return asyncio.run(deliver_one(args.person))
    service = open_service(settings, args.person)
    if command == "upcoming":
        return (
            service.calendar_ics()
            if args.format == "ics"
            else service.upcoming(
                args.days,
                tickers=args.ticker,
                limit=args.limit,
                cursor=args.cursor,
                scope=args.scope,
            )
        )
    if command == "show":
        return service.get_events(args.ids)
    if command == "changes":
        return service.changes(args.cursor, args.limit)
    if command == "watchlist":
        return service.watchlist()
    if command in {"watch", "unwatch"}:
        return getattr(service, command)(args.ticker, args.exchange)
    if command == "calendar":
        if args.action == "ics":
            return service.calendar_ics()
        if args.action == "plan":
            return service.calendar_plan(args.sink, event_ids=args.event_id)
        if not args.file:
            raise EarningsError("invalid_argument", "ack requires --file")
        body = json.loads(args.file.read_text())
        return service.calendar_ack(body["handle"], body["results"])
    if command == "documents":
        rows = service.documents(tickers=args.ticker)
        if args.download:
            from .documents import download
            from .transport import Transport

            hosts = {urlsplit(d["url"]).hostname for d in rows["documents"]}
            transport = Transport({h for h in hosts if h}, sec_contact=settings.sec_contact)

            async def downloads():
                return [
                    str(
                        await download(
                            doc,
                            transport=transport,
                            folder=args.download,
                            root=settings.downloads_root,
                            allow_unverified=args.allow_unverified,
                            catalogue=Catalogue(settings.db),
                            person=args.person,
                            cache_dir=settings.data_dir / "cache" / "blobs",
                            cache_max_bytes=settings.cache_max_mb * 1024 * 1024,
                        )
                    )
                    for doc in rows["documents"]
                ]

            with maintenance_lock(settings):
                return {"files": asyncio.run(downloads())}
        return rows
    if command == "market-sync":
        from .market_sync import sync_market_data

        with maintenance_lock(settings):
            return sync_market_data(
                settings,
                source_keys=args.source,
                backfill_years=args.backfill_years,
                force=args.force,
            )
    if command == "status":
        return service.status()
    raise EarningsError("invalid_argument", "unknown command")


def _main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    # --json works before or after subcommands.
    json_output = "--json" in raw
    raw = [arg for arg in raw if arg != "--json"]
    args = parser().parse_args(raw)
    if json_output and args.command == "upcoming":
        args.format = "json"
    import yaml

    from .settings import load
    from .store.database import DatabaseError

    try:
        result = execute(args, load(args.config))
        if args.command == "upcoming" and args.format == "table":
            columns = ("date", "ticker", "type", "period", "time_hint")
            rows = [[str(event.get(c) or "") for c in columns] for event in result["events"]]
            rows.insert(0, [c.upper().replace("_", " ") for c in columns])
            widths = [max(len(row[i]) for row in rows) for i in range(len(columns))]
            for row in rows:
                print("  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip())
            if result["cursor"]:
                print(f"More events are available; continue with --cursor {result['cursor']}")
        elif isinstance(result, str):
            print(result, end="" if result.endswith("\n") else "\n")
        elif result is not None:
            print(json.dumps({"ok": True, **result}, default=str, indent=2))
        return result.get("exit", 0) if isinstance(result, dict) else 0
    except EarningsError as exc:
        write_error(exc.envelope())
        return 3 if exc.code == "temporarily_unavailable" else 1
    except (ValueError, OSError, KeyError, yaml.YAMLError) as error:
        from pydantic import ValidationError
        from .settings import Settings

        invalid_fields = (
            sorted(
                {
                    str(issue["loc"][0])
                    for issue in error.errors(
                        include_input=False, include_context=False, include_url=False
                    )
                    if issue["loc"] and issue["loc"][0] in Settings.model_fields
                }
            )
            if isinstance(error, ValidationError)
            else []
        )
        write_error(
            EarningsError(
                "invalid_argument",
                "invalid command arguments or configuration; check --help and --config",
                fields=invalid_fields,
            ).envelope()
        )
        return 1
    except DatabaseError:
        database_error = EarningsError(
            "temporarily_unavailable",
            "database unavailable; initialize it with `earnings-watch init` or retry",
        )
        write_error(database_error.envelope())
        return 3


def main(argv: list[str] | None = None) -> int:
    configure_logging()
    with executable_diagnostics():
        try:
            return _main(argv)
        except KeyboardInterrupt:
            write_error(EarningsError("interrupted", "command interrupted").envelope())
            return 130
        except Exception as error:
            write_error(
                EarningsError(
                    "internal_error", "command failed", **failure_details(error)
                ).envelope()
            )
            return 1


if __name__ == "__main__":
    raise SystemExit(main())
