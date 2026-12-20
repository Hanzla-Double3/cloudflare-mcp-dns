"""Environment-driven configuration for faybers_dns."""

from __future__ import annotations

import os
from dataclasses import dataclass

DEFAULT_API_BASE_URL = "https://api.cloudflare.com/client/v4"


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Config:
    api_token: str
    zone_id: str
    root_domain: str
    api_base_url: str
    # Every domain the record tools may touch. Always includes root_domain.
    domains: tuple[str, ...] = ()

    @classmethod
    def from_env(cls) -> "Config":
        token = os.environ.get("CLOUDFLARE_API_TOKEN_DNS")
        zone_id = os.environ.get("CLOUDFLARE_ZONE_ID")
        root_domain = os.environ.get("CLOUDFLARE_ROOT_DOMAIN")
        if not token:
            raise ConfigError("CLOUDFLARE_API_TOKEN_DNS is required")
        if not zone_id:
            raise ConfigError("CLOUDFLARE_ZONE_ID is required")
        if not root_domain:
            raise ConfigError("CLOUDFLARE_ROOT_DOMAIN is required")
        root_domain = root_domain.strip().strip(".").lower()
        extra = (d.strip().strip(".").lower() for d in os.environ.get("CLOUDFLARE_DOMAINS", "").split(","))
        return cls(
            api_token=token,
            zone_id=zone_id,
            root_domain=root_domain,
            api_base_url=(os.environ.get("CLOUDFLARE_API_BASE_URL") or DEFAULT_API_BASE_URL).rstrip("/"),
            domains=tuple(dict.fromkeys([root_domain, *(d for d in extra if d)])),
        )

    def hostname_for(self, subdomain: str) -> str:
        sub = subdomain.strip(".").lower()
        if not sub or any(c in sub for c in "./ \t"):
            raise ValueError(f"invalid subdomain label {subdomain!r}")
        return f"{sub}.{self.root_domain}"
