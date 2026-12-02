# Agent Resource Discovery

Adds `/discover` and opt-in Programmatic Tool Calling (`exec_sandbox`) tools for discovering
skills, MCP servers, A2A agents, and nested registries from **ARD v0.91**, **AI Catalog (v0.9 / v1.0)**,
**MCP Server Card v1**, and **Agent Skills v0.2**.

## Slash Command (`/discover`)

Search an ARD registry with optional structured ARD v0.91 filters:

```text
/discover weather tools
/discover --kind mcp --tag weather --publisher example.com forecast
/discover --type application/agent-skills+md --capability code-review review
/discover --context okf=https://openknowledgeformat.org/ns# --filter okf:taxonomy=us-gaap filing
/discover --federation referrals --follow-referrals flight booking
```

Or discover resources published at an HTTP(S) URL or domain:

```text
/discover http://localhost:8765/page
/discover http://localhost:8765/page weather tools
```

When selecting an MCP server interactively in TUI mode, you can connect directly,
**edit the resolved endpoint URL before connecting**, or insert the server config into your prompt.

URL mode recognizes direct ARD Manifests (`/.well-known/ard.json`), AI Catalogs
(`specVersion` 0.x / 1.x), Agent Skills v0.2 indexes, MCP Server Cards v1, `SKILL.md`
documents (`application/agent-skills+md` or `text/markdown; profile="urn:air:agent-skills"`),
skill archives (`+zip`, `+gzip`), skill JSON descriptors (`+json`), and ARD `/search` endpoints.

All fetched skill artifacts and remote MCP Server Cards are SHA-256 digest-verified when
a `digest` is declared.

## Model Tools (Opt-in)

Model tools are **disabled by default** (`tools_enabled: false`) so `/discover` does not add
tool-schema tokens to every turn unless you want autonomous discovery. Toggle them live and
persist the choice across sessions with:

```text
/discover tools on
/discover tools off
/discover tools
```

When enabled, `discover` exposes three async tools grouped under source `discover`:

- `discover_search(query=..., url=..., registry=..., kind=..., filters=..., limit=10)`:
  Search an ARD registry or inspect a site/domain; returns uniform items with `next`
  follow-up tool call specs (`{"tool": ..., "args": {...}}`).
- `discover_connect_mcp(card_url=..., server_card=..., endpoint_url=..., transport=..., digest=..., server_name=...)`:
  Resolve an MCP Server Card v1 or direct HTTP/SSE endpoint, attach it to the live agent,
  and report `server_name`, `tools`, and `next_step`.
- `discover_fetch_skill(url=..., digest=..., media_type=..., install=False)`:
  Fetch, digest-verify, and return a remote `SKILL.md`, skill archive, or descriptor,
  optionally installing it (`install=True`).

## Private / VPN / Split-DNS Hosts

If a domain resolves to a private network IP (for example over Tailscale, WireGuard, or corporate
split-horizon DNS):

- **Interactive `/discover <url>`** allows the explicit HTTPS origin and displays a warning noting
  that model tool calls would be blocked unless the origin is allowlisted.
- **Model-facing tools** (`discover_search`, `discover_connect_mcp`, `discover_fetch_skill`) block
  private network IPs by default to prevent SSRF.
- **Manage the allowlist** in plugin settings (`plugins.config.discover.allow_private_origins`) with:

```text
/discover allow list
/discover allow add https://huggingface.co
/discover allow remove https://huggingface.co
```

Once allowlisted, both interactive `/discover` (with an allowlist note instead of a warning) and
model tool calls are permitted for that HTTPS origin. Link-local and cloud metadata addresses
(such as `169.254.169.254`) and cross-host pivots to other private hosts remain blocked.

## Local Demo Server

```bash
python plugins/discover/demo_server.py
```

The demo server serves ARD v0.91 (`/.well-known/ard.json`, `rel="ard"`, HTML JSON-LD,
`/registry/search`), AI Catalog v0.9 (`/.well-known/ai-catalog.json`), Agent Skills v0.2,
an MCP Server Card v1, and a digest-verified `SKILL.md`.
