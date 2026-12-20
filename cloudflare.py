"""Thin async client for the Cloudflare DNS records API (v4)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from config import Config


class CloudflareAPIError(RuntimeError):
    pass


@dataclass
class DNSRecord:
    id: str
    type: str
    name: str
    content: str
    ttl: int
    proxied: bool = False
    priority: int | None = None
    comment: str | None = None

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "DNSRecord":
        return cls(
            id=data.get("id", ""),
            type=data["type"],
            name=data["name"],
            content=data["content"],
            ttl=data.get("ttl", 1),
            proxied=data.get("proxied", False),
            priority=data.get("priority"),
            comment=data.get("comment"),
        )


class CloudflareClient:
    def __init__(self, config: Config, transport: httpx.AsyncBaseTransport | None = None):
        self._config = config
        self._zones = {config.root_domain.lower(): config.zone_id}
        self._client = httpx.AsyncClient(
            base_url=config.api_base_url,
            transport=transport,
            headers={
                "Authorization": f"Bearer {config.api_token}",
                "Content-Type": "application/json",
            },
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _request(self, method: str, path: str, *, json: Any = None, params: dict[str, Any] | None = None) -> Any:
        response = await self._client.request(method, path, json=json, params=params)
        body = response.json()
        if not body.get("success"):
            errors = body.get("errors") or []
            msgs = [f"{e.get('code')}: {e.get('message')}" for e in errors] or [f"HTTP {response.status_code}"]
            raise CloudflareAPIError(f"cloudflare API error: {'; '.join(msgs)}")
        return body

    async def find_record(self, name: str) -> DNSRecord | None:
        """Look up a single DNS record by exact name. Returns None if none exists."""
        body = await self._request(
            "GET", f"/zones/{self._config.zone_id}/dns_records", params={"name": name}
        )
        records = body["result"]
        if not records:
            return None
        return DNSRecord.from_json(records[0])

    async def list_all_records(self) -> list[DNSRecord]:
        """Fetch every DNS record in the zone, across pages."""
        all_records: list[DNSRecord] = []
        page = 1
        while True:
            body = await self._request(
                "GET",
                f"/zones/{self._config.zone_id}/dns_records",
                params={"page": page, "per_page": 100},
            )
            all_records.extend(DNSRecord.from_json(r) for r in body["result"])
            total_pages = body.get("result_info", {}).get("total_pages", 0)
            if total_pages == 0 or page >= total_pages:
                break
            page += 1
        return all_records

    async def create_record(self, name: str, ip: str, ttl: int) -> DNSRecord:
        body = await self._request(
            "POST",
            f"/zones/{self._config.zone_id}/dns_records",
            json={"type": "A", "name": name, "content": ip, "ttl": ttl, "proxied": False},
        )
        return DNSRecord.from_json(body["result"])

    async def delete_record(self, record_id: str) -> None:
        await self._request("DELETE", f"/zones/{self._config.zone_id}/dns_records/{record_id}")

    async def zone_id(self, domain: str) -> str:
        """Zone ID of an allowed domain, looked up once and then remembered."""
        if domain not in self._zones:
            body = await self._request("GET", "/zones", params={"name": domain})
            match = [z for z in body["result"] if z["name"].lower() == domain]
            if not match:
                raise CloudflareAPIError(f"the API token cannot see the zone {domain}")
            self._zones[domain] = match[0]["id"]
        return self._zones[domain]

    async def list_records(
        self, domain: str, name: str | None = None, record_type: str | None = None
    ) -> list[DNSRecord]:
        zone = await self.zone_id(domain)
        params: dict[str, Any] = {"per_page": 100}
        if name:
            params["name"] = name
        if record_type:
            params["type"] = record_type
        records: list[DNSRecord] = []
        page = 1
        while True:
            body = await self._request("GET", f"/zones/{zone}/dns_records", params={**params, "page": page})
            records.extend(DNSRecord.from_json(r) for r in body["result"])
            if page >= (body.get("result_info") or {}).get("total_pages", 0):
                return records
            page += 1

    async def add_record(self, domain: str, fields: dict[str, Any]) -> DNSRecord:
        zone = await self.zone_id(domain)
        body = await self._request("POST", f"/zones/{zone}/dns_records", json=fields)
        return DNSRecord.from_json(body["result"])

    async def patch_record(self, domain: str, record_id: str, fields: dict[str, Any]) -> DNSRecord:
        zone = await self.zone_id(domain)
        body = await self._request("PATCH", f"/zones/{zone}/dns_records/{record_id}", json=fields)
        return DNSRecord.from_json(body["result"])

    async def remove_record(self, domain: str, record_id: str) -> None:
        zone = await self.zone_id(domain)
        await self._request("DELETE", f"/zones/{zone}/dns_records/{record_id}")
