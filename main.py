"""faybers_dns entrypoint.

An MCP server (stdio transport) that lets an LLM check, claim, release,
and list subdomains under <ROOT_DOMAIN> 
backed by the Cloudflare DNS API.
"""

from __future__ import annotations

import ipaddress
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from mcp.server.mcpserver import Context, MCPServer

from cloudflare import CloudflareClient
from config import Config, ConfigError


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
    mcp = MCPServer("cloudflare-dns", version="1.0.0", lifespan=_build_lifespan(config))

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

        existing = await state.cf.find_record(fqdn)
        if existing is None:
            return {"success": False, "error": f"no record found for {fqdn}"}

        await state.cf.delete_record(existing.id)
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

    return mcp


def main() -> None:
    try:
        config = Config.from_env()
    except ConfigError as e:
        print(f"cloudflare_dns: {e}", file=sys.stderr)
        raise SystemExit(1) from e

    mcp = build_server(config)
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
