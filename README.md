# cloudflare-dns-mcp

An [MCP](https://modelcontextprotocol.io) server (stdio transport) that lets an LLM check,
claim, release, and list subdomains under a root domain, backed by the Cloudflare DNS API.

## Tools

- **check_subdomain_availability** — check whether `<subdomain>.<root_domain>` already has a DNS record.
- **request_domain** — claim `<subdomain>.<root_domain>` by creating an A record pointing at an IPv4 address. Fails if the subdomain is already taken.
- **release_subdomain** — delete the DNS record for `<subdomain>.<root_domain>`, freeing it up again.
- **list_subdomains** — list every record under `<root_domain>` currently registered.

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Copy `.env.example` to `.env` and fill in your Cloudflare credentials:

```bash
cp .env.example .env
```

| Variable | Required | Description |
| --- | --- | --- |
| `CLOUDFLARE_API_TOKEN_DNS` | yes | Cloudflare API token with `Zone:DNS:Edit` permission for the target zone. |
| `CLOUDFLARE_ZONE_ID` | yes | Zone ID of the domain in Cloudflare. |
| `CLOUDFLARE_ROOT_DOMAIN` | yes | Root domain that subdomains are created under, e.g. `example.com`. |
| `CLOUDFLARE_API_BASE_URL` | no | Overrides the Cloudflare API base URL. Defaults to `https://api.cloudflare.com/client/v4`. |

## Running

```bash
python main.py
```

The server communicates over stdio, so it's meant to be launched by an MCP client rather
than run standalone.

### Claude Code

```bash
claude mcp add cloudflare-dns /path/to/.venv/bin/python /path/to/main.py \
  --env CLOUDFLARE_API_TOKEN_DNS=your-token \
  --env CLOUDFLARE_ZONE_ID=your-zone-id \
  --env CLOUDFLARE_ROOT_DOMAIN=example.com
```

Or add it by hand to `.mcp.json` (project scope) or `~/.claude.json` (user scope):

```json
{
  "mcpServers": {
    "cloudflare-dns": {
      "command": "/path/to/.venv/bin/python",
      "args": ["/path/to/main.py"],
      "env": {
        "CLOUDFLARE_API_TOKEN_DNS": "your-token",
        "CLOUDFLARE_ZONE_ID": "your-zone-id",
        "CLOUDFLARE_ROOT_DOMAIN": "example.com"
      }
    }
  }
}
```

### opencode

Add to `opencode.json` (project) or `~/.config/opencode/opencode.json` (global):

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "cloudflare-dns": {
      "type": "local",
      "command": ["/path/to/.venv/bin/python", "/path/to/main.py"],
      "enabled": true,
      "environment": {
        "CLOUDFLARE_API_TOKEN_DNS": "your-token",
        "CLOUDFLARE_ZONE_ID": "your-zone-id",
        "CLOUDFLARE_ROOT_DOMAIN": "example.com"
      }
    }
  }
}
```

### Other MCP clients

Generic stdio client config:

```json
{
  "mcpServers": {
    "cloudflare-dns": {
      "command": "/path/to/.venv/bin/python",
      "args": ["/path/to/main.py"],
      "env": {
        "CLOUDFLARE_API_TOKEN_DNS": "...",
        "CLOUDFLARE_ZONE_ID": "...",
        "CLOUDFLARE_ROOT_DOMAIN": "example.com"
      }
    }
  }
}
```

## Security

Never commit your `.env` file — it contains a Cloudflare API token that can edit DNS records
for your zone. `.gitignore` already excludes it; only `.env.example` (with placeholder values)
is tracked.
