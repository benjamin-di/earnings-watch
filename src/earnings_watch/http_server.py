"""HTTP authentication chooses personal state; library reads stay shared."""

from __future__ import annotations
import asyncio
import hashlib
import hmac
import os
import re
from urllib.parse import urlsplit
from starlette.responses import JSONResponse
from . import diagnostics
from .build_identity import BUILD
from .errors import EarningsError
from .mcp_server import create, person_context, portfolio_admitted_context
from .settings import Settings
from .store.database import people, token_hash, LibraryReader


class AuthenticatedApp:
    def __init__(self, settings: Settings, mode: str, *, directory=None):
        diagnostics.configure_logging()
        self.settings, self.mode, self.directory = settings, mode, directory
        if mode not in {"standalone", "gateway"}:
            raise ValueError("invalid HTTP identity mode")
        main = create(settings).http_app(path="/mcp", stateless_http=True, json_response=True)
        from fastmcp import FastMCP
        from contextlib import asynccontextmanager
        from starlette.applications import Starlette
        from starlette.routing import Mount

        monitor = FastMCP("Earnings operations", version=BUILD.version, mask_error_details=True)

        @monitor.tool(annotations={"readOnlyHint": True})
        def earnings_status() -> dict:
            """Shared acquisition health only; no personal interests or receipts."""
            status = LibraryReader(settings.db).status()
            compact = {key: status[key] for key in ("sources", "events", "documents", "sequence")}
            for key in ("last_run", "last_sweep", "last_full_sweep"):
                row = status[key]
                compact[key] = (
                    {k: row[k] for k in ("kind", "started", "ended", "exit")} if row else None
                )
            return compact

        monitoring = monitor.http_app(path="/mcp", stateless_http=True, json_response=True)
        self.main, self.monitoring = main, monitoring

        from .filings_bridge import open_optional_filings_service

        self._filings_service = open_optional_filings_service(settings, directory=directory)
        self.filings_mcp = None
        if self._filings_service is not None:
            from filings_library.mcp_server import create_mcp_server as create_filings_mcp

            self.filings_mcp = create_filings_mcp(
                self._filings_service,
                public_base_url=settings.public_url or None,
            ).http_app(path="/mcp", stateless_http=True, json_response=True)

        @asynccontextmanager
        async def lifespan(app):
            from contextlib import AsyncExitStack

            async with AsyncExitStack() as stack:
                await stack.enter_async_context(main.router.lifespan_context(main))
                await stack.enter_async_context(monitoring.router.lifespan_context(monitoring))
                if self.filings_mcp is not None:
                    await stack.enter_async_context(
                        self.filings_mcp.router.lifespan_context(self.filings_mcp)
                    )
                try:
                    yield
                finally:
                    if self._filings_service is not None:
                        self._filings_service.store.close()

        self.app = Starlette(routes=[Mount("/", app=main)], lifespan=lifespan)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        header_lists: dict[bytes, list[bytes]] = {}
        for k, v in scope.get("headers", []):
            header_lists.setdefault(k.lower(), []).append(v)
        no_store = {"Cache-Control": "no-store"}
        if len(header_lists.get(b"authorization", [])) > 1:
            return await JSONResponse(
                {"error": "unauthorized", "detail": "Duplicate Authorization header"},
                401,
                headers=no_store,
            )(scope, receive, send)
        if (
            len(header_lists.get(b"x-fleet-subject", [])) > 1
            or len(header_lists.get(b"x-fleet-person", [])) > 1
        ):
            return await JSONResponse(
                {"error": "forbidden", "detail": "Duplicate identity header"},
                403,
                headers=no_store,
            )(scope, receive, send)
        headers = {k: vals[0] for k, vals in header_lists.items()}
        host = headers.get(b"host", b"").decode("latin-1").lower()
        allowed = self.settings.allowed_hosts
        host_only = host.rsplit(":", 1)[0] if ":" in host and not host.endswith("]") else host
        origin = headers.get(b"origin", b"").decode("latin-1")
        try:
            valid_origin = not origin or urlsplit(origin).netloc.lower() == host
        except ValueError:
            valid_origin = False
        if host_only not in allowed or not valid_origin:
            return await JSONResponse({"error": "host or origin refused"}, 403)(
                scope, receive, send
            )
        try:
            length = int(headers.get(b"content-length", b"0"))
        except ValueError:
            length = 262145
        if length < 0 or length > 262144:
            return await JSONResponse({"error": "body too large"}, 413)(scope, receive, send)
        bearer = headers.get(b"authorization", b"").decode("latin-1")
        token = bearer[7:] if bearer.startswith("Bearer ") else ""
        path = scope.get("path", "")
        person = None
        portfolio_admitted = True
        monitor_path = False
        filings_path = False
        filings_subject = None
        clean_path = path.rstrip("/")
        if self.mode == "standalone":
            match = re.fullmatch(r"/users/([a-z0-9][a-z0-9_-]{0,63})/mcp/?", path)
            if match and len(token) >= 32:
                candidate = match.group(1)
                expected = await asyncio.to_thread(token_hash, self.settings.db, candidate)
                if expected and hmac.compare_digest(
                    expected, hashlib.sha256(token.encode()).hexdigest()
                ):
                    person = candidate
        elif clean_path == "/filings/mcp":
            filings_tokens = [
                os.environ.get(name, "") for name in self.settings.filings_backend_tokens_env
            ]
            valid_filings = len(token) >= 32 and any(
                len(t) >= 32 and hmac.compare_digest(token.encode(), t.encode())
                for t in filings_tokens
            )
            if not valid_filings:
                return await JSONResponse({"error": "unauthorized"}, 401, headers=no_store)(
                    scope, receive, send
                )
            subject = headers.get(b"x-fleet-subject", b"").decode("latin-1").strip()
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,199}", subject):
                return await JSONResponse({"error": "forbidden"}, 403, headers=no_store)(
                    scope, receive, send
                )
            if self.filings_mcp is None:
                return await JSONResponse(
                    {"error": "filings_unavailable", "detail": "Filings store is not available"},
                    503,
                    headers=no_store,
                )(scope, receive, send)
            filings_path = True
            filings_subject = subject
        else:
            tokens = [os.environ.get(name, "") for name in self.settings.backend_tokens_env]
            valid = len(token) >= 32 and any(
                len(t) >= 32 and hmac.compare_digest(token.encode(), t.encode()) for t in tokens
            )
            if valid and clean_path == "/monitor/mcp":
                monitor_path = True
            candidate = headers.get(b"x-fleet-person", b"").decode("latin-1")
            if valid and self.directory is not None and clean_path == "/mcp":
                subject = headers.get(b"x-fleet-subject", b"").decode("latin-1")
                if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,199}", subject):
                    return await JSONResponse({"error": "unauthorized"}, 401)(scope, receive, send)
                try:
                    info = await self.directory.resolve(subject)
                    if info["admitted"] and not info["disabled"]:
                        portfolio_admitted = bool(info.get("portfolio_admitted") is True)
                        from .store.accounts import provision

                        person = await asyncio.to_thread(
                            provision, self.settings.db, subject, candidate
                        )
                except EarningsError as exc:
                    if exc.code == "unauthorized":
                        return await JSONResponse({"error": "unauthorized"}, 401)(
                            scope, receive, send
                        )
                    return await JSONResponse({"error": "identity directory unavailable"}, 503)(
                        scope, receive, send
                    )
                except Exception:
                    return await JSONResponse({"error": "identity directory unavailable"}, 503)(
                        scope, receive, send
                    )
            elif valid and not self.settings.directory_required and clean_path == "/mcp":
                known = await asyncio.to_thread(people, self.settings.db)
                if candidate in {p["id"] for p in known}:
                    person = candidate
        if person is None and not monitor_path and not filings_path:
            return await JSONResponse({"error": "unauthorized"}, 401)(scope, receive, send)
        received = 0
        messages = []
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            received += len(message.get("body", b""))
            if received > 262144:
                return await JSONResponse({"error": "body too large"}, 413)(scope, receive, send)
            messages.append(message)
            if not message.get("more_body", False):
                break

        async def bounded_receive():
            return messages.pop(0) if messages else await receive()

        rewritten = dict(scope, path="/mcp", raw_path=b"/mcp")
        if monitor_path:
            return await self.monitoring(rewritten, bounded_receive, send)
        if filings_path:
            assert self.filings_mcp is not None and filings_subject is not None
            from filings_library.mcp_server import (
                _current_subject_var,
                _hub_errors_var,
                _inject_no_store,
            )
            from filings_library.targets_client import HubUnavailableError

            subject_tok = _current_subject_var.set(filings_subject)
            hub_errors: list[HubUnavailableError] = []
            hub_tok = _hub_errors_var.set(hub_errors)
            captured: list[dict] = []

            async def _capture_send(msg):
                captured.append(msg)

            try:
                await self.filings_mcp(rewritten, bounded_receive, _capture_send)
            except HubUnavailableError as exc:
                return await JSONResponse(
                    {"error": "hub_unavailable", "detail": str(exc)},
                    503,
                    headers={"Cache-Control": "no-store"},
                )(scope, receive, send)
            finally:
                _current_subject_var.reset(subject_tok)
                _hub_errors_var.reset(hub_tok)
            if hub_errors:
                return await JSONResponse(
                    {"error": "hub_unavailable", "detail": str(hub_errors[0])},
                    503,
                    headers={"Cache-Control": "no-store"},
                )(scope, receive, send)
            for msg in captured:
                if msg["type"] == "http.response.start":
                    msg = dict(msg)
                    msg["headers"] = _inject_no_store(list(msg.get("headers", [])))
                await send(msg)
            return
        assert person is not None
        identity = person_context.set(person)
        admitted_token = portfolio_admitted_context.set(portfolio_admitted)
        try:
            await self.app(rewritten, bounded_receive, send)
        finally:
            portfolio_admitted_context.reset(admitted_token)
            person_context.reset(identity)
