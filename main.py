"""faybers_dns entrypoint.

An MCP server that lets an LLM check, claim, release, and list subdomains
under <ROOT_DOMAIN>, and manage A, AAAA, CNAME, MX and TXT records on every
allowed domain, backed by the Cloudflare DNS API. Runs over stdio by
default, or over streamable HTTP (behind a bearer token) when
MCP_TRANSPORT=http.
"""

from __future__ import annotations

import hmac
import ipaddress
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from mcp.server.mcpserver import Context, MCPServer
from starlette.responses import PlainTextResponse
from starlette.types import Receive, Scope, Send

from cloudflare import CloudflareClient
from config import Config, ConfigError
from records import register_record_tools


@dataclass
class AppState:
    config: Config
    cf: CloudflareClient


def _build_lifespan(config: Config):
    @asynccontextmanager
    async def lifespan(_server: MCPServer) -> AsyncIterator[AppState]:
        cf = CloudflareClient(config)
        try:
            yield AppState(config=config, cf=cf)
        finally:
            await cf.aclose()

    return lifespan


def build_server(config: Config) -> MCPServer:
    mcp = MCPServer("cloudflare-dns", version="1.1.0", lifespan=_build_lifespan(config))

    @mcp.tool(
        description=f"Check whether <subdomain>.{config.root_domain} already has a DNS record."
    )
    async def check_subdomain_availability(ctx: Context, subdomain: str) -> dict[str, Any]:
        """Args:
        subdomain: Label to check, e.g. "pos". Do not include the domain suffix.
        """
        state: AppState = ctx.request_context.lifespan_context
        fqdn = state.config.hostname_for(subdomain)
        record = await state.cf.find_record(fqdn)
        result: dict[str, Any] = {
            "subdomain": subdomain,
            "fqdn": fqdn,
            "available": record is None,
        }
        if record is not None:
            result["existing_record"] = {
                "type": record.type,
                "address": record.content,
                "ttl": record.ttl,
            }
        return result

    @mcp.tool(
        description=(
            f"Claim <subdomain>.{config.root_domain} and point it at "
            "ip_address via an A record. Fails if already taken."
        )
    )
    async def request_domain(
        ctx: Context, subdomain: str, ip_address: str, ttl: int = 1800
    ) -> dict[str, Any]:
        """Args:
        subdomain: Label to claim, e.g. "pos".
        ip_address: IPv4 address the A record should point to.
        ttl: DNS TTL in seconds. Defaults to 1800. Use 1 for Cloudflare's "Auto" TTL.
        """
        state: AppState = ctx.request_context.lifespan_context

        try:
            parsed = ipaddress.ip_address(ip_address)
        except ValueError:
            parsed = None
        if parsed is None or not isinstance(parsed, ipaddress.IPv4Address):
            return {"success": False, "error": f"{ip_address!r} is not a valid IPv4 address"}

        fqdn = state.config.hostname_for(subdomain)
        existing = await state.cf.find_record(fqdn)
        if existing is not None:
            return {"success": False, "error": f"{fqdn} is already taken", "fqdn": fqdn}

        created = await state.cf.create_record(fqdn, ip_address, ttl)
        return {
            "success": True,
            "fqdn": fqdn,
            "ip_address": created.content,
            "ttl": created.ttl,
        }

    @mcp.tool(
        description=f"Remove the DNS record for <subdomain>.{config.root_domain}, freeing it up again."
    )
    async def release_subdomain(ctx: Context, subdomain: str) -> dict[str, Any]:
        """Args:
        subdomain: Label to release, e.g. "pos".
        """
        state: AppState = ctx.request_context.lifespan_context
        fqdn = state.config.hostname_for(subdomain)

        existing = await state.cf.list_records(state.config.root_domain, name=fqdn)
        if not existing:
            return {"success": False, "error": f"no record found for {fqdn}"}
        if len(existing) > 1 or existing[0].type != "A":
            return {
                "success": False,
                "error": f"{fqdn} has records other than a single A record; use delete_dns_record",
                "types": sorted(r.type for r in existing),
            }

        await state.cf.delete_record(existing[0].id)
        return {"success": True, "fqdn": fqdn, "removed": True}

    @mcp.tool(
        description=f"List every *.{config.root_domain} record currently registered."
    )
    async def list_subdomains(ctx: Context) -> dict[str, Any]:
        state: AppState = ctx.request_context.lifespan_context
        all_records = await state.cf.list_all_records()
        suffix = f".{state.config.root_domain}"
        records = []
        for r in all_records:
            if not r.name.lower().endswith(suffix):
                continue
            records.append(
                {
                    "subdomain": r.name[: -len(suffix)],
                    "fqdn": r.name,
                    "type": r.type,
                    "address": r.content,
                    "ttl": r.ttl,
                }
            )
        return {"count": len(records), "records": records}

    register_record_tools(mcp, config)
    return mcp


class _BearerAuthMiddleware:
    """Rejects HTTP requests that don't carry the expected bearer token.

    The MCP SDK's built-in auth wiring assumes a full OAuth resource server
    (issuer URL, metadata endpoints, etc.), which is overkill for a single
    shared-secret deployment. This checks the Authorization header directly
    and passes lifespan/non-HTTP scopes through untouched.
    """

    def __init__(self, app: Any, token: str) -> None:
        self._app = app
        self._expected = f"Bearer {token}"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        headers = dict(scope.get("headers") or [])
        supplied = headers.get(b"authorization", b"").decode("latin-1")
        if hmac.compare_digest(supplied, self._expected):
            await self._app(scope, receive, send)
            return

        response = PlainTextResponse("Unauthorized", status_code=401, headers={"WWW-Authenticate": "Bearer"})
        await response(scope, receive, send)


def run_http(mcp: MCPServer, *, host: str, port: int, path: str, token: str) -> None:
    import uvicorn

    app = _BearerAuthMiddleware(mcp.streamable_http_app(streamable_http_path=path), token=token)
    uvicorn.run(app, host=host, port=port, log_level=mcp.settings.log_level.lower())


def main() -> None:
    try:
        config = Config.from_env()
    except ConfigError as e:
        print(f"cloudflare_dns: {e}", file=sys.stderr)
        raise SystemExit(1) from e

    mcp = build_server(config)

    transport = (os.environ.get("MCP_TRANSPORT") or "stdio").strip().lower()
    if transport == "stdio":
        mcp.run(transport="stdio")
    elif transport == "http":
        token = os.environ.get("MCP_HTTP_TOKEN")
        if not token:
            print(
                "cloudflare_dns: MCP_HTTP_TOKEN is required when MCP_TRANSPORT=http "
                "(this server can create/delete DNS records, so it must not be exposed unauthenticated)",
                file=sys.stderr,
            )
            raise SystemExit(1)
        run_http(
            mcp,
            host=os.environ.get("MCP_HTTP_HOST", "127.0.0.1"),
            port=int(os.environ.get("MCP_HTTP_PORT", "8000")),
            path=os.environ.get("MCP_HTTP_PATH", "/mcp"),
            token=token,
        )
    else:
        print(f"cloudflare_dns: unknown MCP_TRANSPORT {transport!r} (expected 'stdio' or 'http')", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
