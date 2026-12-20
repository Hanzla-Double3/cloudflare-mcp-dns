"""Tools for A, AAAA, CNAME, MX and TXT records on every allowed domain.

Changing or deleting a record requires its current content, so a caller has to
look before it overwrites, and a record that changed meanwhile is left alone.
"""

from __future__ import annotations

import ipaddress
from typing import Any

from mcp.server.mcpserver import Context, MCPServer

from cloudflare import CloudflareAPIError, DNSRecord
from config import Config

RECORD_TYPES = ("A", "AAAA", "CNAME", "MX", "TXT")
PROXIABLE = ("A", "AAAA", "CNAME")
# A name may hold only one TXT record of each of these kinds.
SINGLE_TXT = ("v=spf1", "v=dmarc1")


def check_domain(config: Config, domain: str) -> str:
    clean = domain.strip().strip(".").lower()
    if clean not in config.domains:
        raise ValueError(f"{domain!r} is not allowed; choose one of {', '.join(config.domains)}")
    return clean


def check_type(record_type: str) -> str:
    clean = record_type.strip().upper()
    if clean not in RECORD_TYPES:
        raise ValueError(f"unsupported record type {record_type!r}; use {', '.join(RECORD_TYPES)}")
    return clean


def full_name(domain: str, name: str) -> str:
    """'@' or the domain is the domain itself; anything else is made to end in it."""
    clean = name.strip().rstrip(".").lower()
    if clean in ("@", domain):
        return domain
    if not clean or any(c.isspace() for c in clean) or "" in clean.split("."):
        raise ValueError(f"invalid record name {name!r}")
    return clean if clean.endswith("." + domain) else f"{clean}.{domain}"


def txt_value(content: str) -> str:
    """The text of a TXT record without the quotes Cloudflare may wrap it in."""
    text = content.strip()
    if len(text) >= 2 and text[0] == text[-1] == '"':
        return text[1:-1].replace('" "', "")
    return text


def normal(record_type: str, content: str) -> str:
    """Content in a form that can be compared."""
    if record_type == "TXT":
        return txt_value(content)
    return content.strip().rstrip(".").lower()


def check_content(record_type: str, content: str) -> str:
    text = content.strip()
    if not text or "\n" in text or "\r" in text:
        raise ValueError("content must be one non-empty line")
    if record_type in ("A", "AAAA"):
        version = 4 if record_type == "A" else 6
        try:
            address = ipaddress.ip_address(text)
        except ValueError:
            address = None
        if address is None or address.version != version:
            raise ValueError(f"{content!r} is not a valid IPv{version} address")
        return str(address)
    if record_type in ("CNAME", "MX"):
        host = text.rstrip(".")
        if not host or any(c.isspace() for c in host) or "/" in host or "." not in host:
            raise ValueError(f"{content!r} is not a valid host name")
        if host.replace(".", "").isdigit():
            raise ValueError(f"{record_type} must point to a host name, not an IP address")
        return host.lower()
    return f'"{txt_value(text)}"' if len(txt_value(text)) <= 255 else txt_value(text)


def txt_kind(content: str) -> str | None:
    text = txt_value(content).lower()
    return next((k for k in SINGLE_TXT if text == k or text.startswith((k + " ", k + ";"))), None)


def check_options(record_type: str, ttl: int, proxied: bool) -> None:
    if proxied and record_type not in PROXIABLE:
        raise ValueError(f"{record_type} records cannot be proxied")
    if ttl != 1 and not 60 <= ttl <= 86400:
        raise ValueError("ttl must be 1 (automatic) or 60 to 86400 seconds")
    if proxied and ttl != 1:
        raise ValueError("a proxied record needs ttl 1 (automatic)")


def view(record: DNSRecord) -> dict[str, Any]:
    out: dict[str, Any] = {
        "type": record.type,
        "name": record.name,
        "content": txt_value(record.content) if record.type == "TXT" else record.content,
        "ttl": record.ttl,
        "proxied": record.proxied,
    }
    if record.priority is not None:
        out["priority"] = record.priority
    if record.comment:
        out["comment"] = record.comment
    return out


def refuse(error: str, existing: list[DNSRecord] | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"success": False, "error": error}
    if existing:
        out["existing"] = [view(r) for r in existing]
    return out


def register_record_tools(mcp: MCPServer, config: Config) -> None:
    allowed = ", ".join(config.domains)

    async def pick(
        ctx: Context, domain: str, record_type: str, name: str, current: str
    ) -> tuple[str, str, str, DNSRecord | None, list[DNSRecord]]:
        domain, record_type = check_domain(config, domain), check_type(record_type)
        fqdn = full_name(domain, name)
        found = await ctx.request_context.lifespan_context.cf.list_records(domain, fqdn, record_type)
        match = [r for r in found if normal(record_type, r.content) == normal(record_type, current)]
        return domain, record_type, fqdn, match[0] if len(match) == 1 else None, found

    @mcp.tool(description=f"List DNS records of a domain with their full details. Allowed domains: {allowed}.")
    async def list_dns_records(
        ctx: Context, domain: str, record_type: str | None = None, name: str | None = None
    ) -> dict[str, Any]:
        """Args:
        domain: One of the allowed domains.
        record_type: Optional filter, e.g. "MX". Any type Cloudflare knows can be listed.
        name: Optional filter. "@" is the domain itself, "www" is www.<domain>.
        """
        try:
            domain = check_domain(config, domain)
            fqdn = full_name(domain, name) if name else None
            kind = record_type.strip().upper() if record_type else None
            found = await ctx.request_context.lifespan_context.cf.list_records(domain, fqdn, kind)
        except (ValueError, CloudflareAPIError) as e:
            return refuse(str(e))
        return {"success": True, "domain": domain, "count": len(found), "records": [view(r) for r in found]}

    @mcp.tool(
        description=(
            "Add an A, AAAA, CNAME, MX or TXT record. Never changes existing records. "
            f"Allowed domains: {allowed}."
        )
    )
    async def create_dns_record(
        ctx: Context,
        domain: str,
        record_type: str,
        name: str,
        content: str,
        priority: int | None = None,
        proxied: bool = False,
        ttl: int = 1,
        comment: str | None = None,
        allow_additional: bool = False,
    ) -> dict[str, Any]:
        """Args:
        domain: One of the allowed domains.
        record_type: A, AAAA, CNAME, MX or TXT.
        name: "@" for the domain itself, or a label such as "www" or "_dmarc".
        content: IP address, host name or text, depending on the type.
        priority: Required for MX, not allowed for other types. Lower is tried first.
        proxied: Send web traffic through Cloudflare. Only for A, AAAA and CNAME. Never use it for mail hosts.
        ttl: Seconds, or 1 for automatic.
        comment: Optional note shown in the Cloudflare dashboard.
        allow_additional: Needed to add an MX, A or AAAA record next to existing ones of that type.
            A second MX on a name shares its incoming mail between mail servers.
        """
        try:
            domain, record_type = check_domain(config, domain), check_type(record_type)
            fqdn, content = full_name(domain, name), check_content(record_type, content)
            check_options(record_type, ttl, proxied)
            if (record_type == "MX") != (priority is not None):
                raise ValueError("priority is required for MX and not allowed for other types")
            if priority is not None and not 0 <= priority <= 65535:
                raise ValueError("priority must be 0 to 65535")
            cf = ctx.request_context.lifespan_context.cf
            at_name = await cf.list_records(domain, fqdn)
            same = [r for r in at_name if r.type == record_type]
            if any(normal(record_type, r.content) == normal(record_type, content) for r in same):
                return refuse("this record already exists", same)
            if at_name and (record_type == "CNAME" or any(r.type == "CNAME" for r in at_name)):
                return refuse(f"a CNAME cannot share the name {fqdn} with other records", at_name)
            if same and record_type in ("MX", "A", "AAAA") and not allow_additional:
                return refuse(f"{fqdn} already has {record_type} records; set allow_additional to add another", same)
            kind = txt_kind(content) if record_type == "TXT" else None
            if kind and any(txt_kind(r.content) == kind for r in same):
                return refuse(f"{fqdn} already has a {kind} record and may only have one; update it instead", same)
            fields: dict[str, Any] = {"type": record_type, "name": fqdn, "content": content, "ttl": ttl}
            if record_type in PROXIABLE:
                fields["proxied"] = proxied
            if priority is not None:
                fields["priority"] = priority
            if comment:
                fields["comment"] = comment
            created = await cf.add_record(domain, fields)
        except (ValueError, CloudflareAPIError) as e:
            return refuse(str(e))
        return {"success": True, "record": view(created)}

    @mcp.tool(
        description=(
            "Change one existing A, AAAA, CNAME, MX or TXT record. Give its current content, so nothing is "
            f"overwritten by accident. Allowed domains: {allowed}."
        )
    )
    async def update_dns_record(
        ctx: Context,
        domain: str,
        record_type: str,
        name: str,
        current_content: str,
        new_content: str | None = None,
        priority: int | None = None,
        proxied: bool | None = None,
        ttl: int | None = None,
    ) -> dict[str, Any]:
        """Args:
        domain: One of the allowed domains.
        record_type: Type of the existing record. It cannot be changed.
        name: "@" for the domain itself, or a label such as "www".
        current_content: The record's content now, as list_dns_records shows it.
        new_content: New content. Leave out to keep it.
        priority: New priority, only for MX.
        proxied: Turn the Cloudflare proxy on or off, only for A, AAAA and CNAME.
        ttl: New TTL in seconds, or 1 for automatic.
        """
        try:
            domain, record_type, fqdn, record, found = await pick(ctx, domain, record_type, name, current_content)
            if record is None:
                return refuse(f"no single {record_type} record at {fqdn} has that content; nothing changed", found)
            fields: dict[str, Any] = {}
            if new_content is not None:
                fields["content"] = check_content(record_type, new_content)
            if priority is not None:
                if record_type != "MX" or not 0 <= priority <= 65535:
                    raise ValueError("priority is only for MX and must be 0 to 65535")
                fields["priority"] = priority
            if proxied is not None:
                fields["proxied"] = proxied
            if ttl is not None:
                fields["ttl"] = ttl
            elif proxied:
                fields["ttl"] = 1
            if not fields:
                raise ValueError("nothing to change")
            check_options(record_type, fields.get("ttl", record.ttl), fields.get("proxied", record.proxied))
            others = [r for r in found if r.id != record.id]
            if "content" in fields:
                if any(normal(record_type, r.content) == normal(record_type, fields["content"]) for r in others):
                    return refuse("another record already has the new content; nothing changed", found)
                kind = txt_kind(fields["content"]) if record_type == "TXT" else None
                if kind and any(txt_kind(r.content) == kind for r in others):
                    return refuse(f"{fqdn} already has another {kind} record; nothing changed", found)
            cf = ctx.request_context.lifespan_context.cf
            updated = await cf.patch_record(domain, record.id, fields)
        except (ValueError, CloudflareAPIError) as e:
            return refuse(str(e))
        return {"success": True, "before": view(record), "after": view(updated)}

    @mcp.tool(
        description=(
            "Delete one A, AAAA, CNAME, MX or TXT record. Give its current content, so only that record is "
            f"removed. Allowed domains: {allowed}."
        )
    )
    async def delete_dns_record(
        ctx: Context, domain: str, record_type: str, name: str, current_content: str
    ) -> dict[str, Any]:
        """Args:
        domain: One of the allowed domains.
        record_type: Type of the record.
        name: "@" for the domain itself, or a label such as "www".
        current_content: The record's content now, as list_dns_records shows it.
        """
        try:
            domain, record_type, fqdn, record, found = await pick(ctx, domain, record_type, name, current_content)
            if record is None:
                return refuse(f"no single {record_type} record at {fqdn} has that content; nothing deleted", found)
            await ctx.request_context.lifespan_context.cf.remove_record(domain, record.id)
        except (ValueError, CloudflareAPIError) as e:
            return refuse(str(e))
        return {"success": True, "deleted": view(record)}
