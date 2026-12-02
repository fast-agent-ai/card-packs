"""Run a local ARD v0.91 + AI Catalog v0.9 URL-discovery fixture for the discover plugin."""

from __future__ import annotations

import functools
import hashlib
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

SKILL = b"---\nname: demo-skill\ndescription: Local demo skill\n---\n\n# Demo skill\n"
SKILL_DIGEST = f"sha256:{hashlib.sha256(SKILL).hexdigest()}"


def _json(payload: object) -> bytes:
    return json.dumps(payload, indent=2).encode("utf-8")


@functools.lru_cache(maxsize=8)
def _build_routes(base: str) -> dict[str, tuple[str, bytes, dict[str, str]]]:
    jsonld_entry = json.dumps(
        {
            "@context": "https://ards-project.github.io/ard-spec/context/v0.91.jsonld",
            "identifier": "urn:air:localhost:engineering/embedded-skill:skill",
            "displayName": "Embedded JSON-LD Skill",
            "description": "Skill advertised via HTML JSON-LD script block",
            "type": "application/agent-skills+md",
            "url": f"{base}/skill/SKILL.md",
            "digest": SKILL_DIGEST,
        }
    )
    page_html = (
        "<html><head>"
        "<link rel='ard' href='/.well-known/ard.json'>"
        "<link rel='ai-catalog' href='/.well-known/ai-catalog.json'>"
        f"<script type='application/ld+json'>{jsonld_entry}</script>"
        "</head><body>demo</body></html>"
    ).encode()

    return {
        "/page": (
            "text/html",
            page_html,
            {
                "Link": (
                    '</.well-known/ard.json>; rel="ard", '
                    '</.well-known/ai-catalog.json>; rel="ai-catalog"'
                )
            },
        ),
        "/.well-known/ard.json": (
            "application/ld+json",
            _json(
                {
                    "@context": "https://ards-project.github.io/ard-spec/context/v0.91.jsonld",
                    "entries": [
                        {
                            "identifier": "urn:air:localhost:demo-mcp:mcp",
                            "displayName": "Demo MCP (ARD)",
                            "description": "Discovery-only MCP Server Card v1 fixture (no live MCP server on /mcp)",
                            "type": "application/mcp-server-card+json",
                            "url": "/mcp.json",
                        },
                        {
                            "identifier": "urn:air:localhost:demo-registry:registry",
                            "displayName": "Demo ARD Registry",
                            "description": "Local searchable ARD v0.91 registry",
                            "type": "application/ai-registry+json",
                            "url": "/registry",
                        },
                    ],
                }
            ),
            {},
        ),
        "/.well-known/ai-catalog.json": (
            "application/ai-catalog+json",
            _json(
                {
                    "specVersion": "0.9",
                    "host": {"displayName": "Demo AI Catalog (v0.9)"},
                    "entries": [
                        {
                            "identifier": "urn:air:localhost:catalog/nested:catalog",
                            "displayName": "Nested catalog",
                            "type": "application/ai-catalog+json",
                            "url": "/nested.json",
                        },
                        {
                            "identifier": "urn:air:localhost:demo-mcp:mcp",
                            "displayName": "Demo MCP",
                            "description": "Discovery-only MCP Server Card v1 fixture",
                            "type": "application/mcp-server-card+json",
                            "url": "/mcp.json",
                        },
                        {
                            "identifier": "urn:air:localhost:demo-skill:skill",
                            "displayName": "Demo Skill",
                            "description": "Digest-verified SKILL.md",
                            "type": "application/agent-skills+md",
                            "url": "/skill/SKILL.md",
                            "digest": SKILL_DIGEST,
                        },
                    ],
                }
            ),
            {},
        ),
        "/nested.json": (
            "application/ai-catalog+json",
            _json(
                {
                    "specVersion": "0.9",
                    "host": {"displayName": "Nested demo catalog"},
                    "entries": [
                        {
                            "identifier": "urn:air:localhost:nested/demo-skill:skill",
                            "displayName": "Nested skill",
                            "type": "application/agent-skills+md",
                            "url": "/skill/SKILL.md",
                            "digest": SKILL_DIGEST,
                        }
                    ],
                }
            ),
            {},
        ),
        "/mcp.json": (
            "application/mcp-server-card+json",
            _json(
                {
                    "$schema": "https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json",
                    "name": "localhost/demo",
                    "title": "Demo MCP Server (Discovery Fixture)",
                    "description": "Discovery-only MCP Server Card v1 fixture; /mcp is a placeholder URL.",
                    "version": "1.0.0",
                    "remotes": [{"type": "streamable-http", "url": f"{base}/mcp"}],
                }
            ),
            {},
        ),
        "/.well-known/agent-skills/index.json": (
            "application/json",
            _json(
                {
                    "$schema": "https://schemas.agentskills.io/discovery/0.2.0/schema.json",
                    "skills": [
                        {
                            "name": "demo-skill",
                            "type": "skill-md",
                            "description": "Digest-verified local skill",
                            "url": "/skill/SKILL.md",
                            "digest": SKILL_DIGEST,
                        }
                    ],
                }
            ),
            {},
        ),
        "/skill/SKILL.md": ('text/markdown; profile="urn:air:agent-skills"', SKILL, {}),
    }


def _registry_fixtures(base: str) -> list[dict[str, Any]]:
    return [
        {
            "identifier": "urn:air:localhost:demo-skill:skill",
            "displayName": "Demo Skill",
            "description": "Local digest-verified skill from ARD registry",
            "type": "application/agent-skills+md",
            "url": f"{base}/skill/SKILL.md",
            "digest": SKILL_DIGEST,
            "score": 98.5,
        },
        {
            "identifier": "urn:air:localhost:demo-mcp:mcp",
            "displayName": "Demo MCP Server",
            "description": "Discovery-only MCP Server Card v1 fixture from ARD registry",
            "type": "application/mcp-server-card+json",
            "url": f"{base}/mcp.json",
            "score": 91.0,
        },
    ]


class DemoHandler(BaseHTTPRequestHandler):
    def _base_url(self) -> str:
        return f"http://{self.server.server_address[0]}:{self.server.server_address[1]}"

    def do_GET(self) -> None:
        route = _build_routes(self._base_url()).get(self.path)
        if route is None:
            self.send_error(404)
            return
        content_type, body, headers = route
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self) -> None:
        route = _build_routes(self._base_url()).get(self.path)
        if route is None:
            self.send_error(404)
            return
        content_type, _body, _headers = route
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.end_headers()

    def do_POST(self) -> None:
        if self.path != "/registry/search":
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            req = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            req = {}
        query_obj = req.get("query") if isinstance(req, dict) and isinstance(req.get("query"), dict) else {}
        text = str(query_obj.get("text") or "").strip().lower()
        filters = query_obj.get("filter") if isinstance(query_obj.get("filter"), dict) else {}
        type_filters = {
            str(t).strip().lower()
            for t in (filters.get("type") or [])
            if isinstance(t, str) and t.strip()
        }

        items = _registry_fixtures(self._base_url())
        matched: list[dict[str, Any]] = []
        for item in items:
            if type_filters and str(item["type"]).lower() not in type_filters:
                continue
            haystack = f"{item['displayName']} {item['description']} {item['identifier']}".lower()
            if text and not any(tok in haystack for tok in text.split()):
                continue
            matched.append(item)

        body = _json({"results": matched, "referrals": []})
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        return


def main() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 8765), DemoHandler)
    print("Serving discover demo on http://127.0.0.1:8765/page")
    print("Also available:")
    print("  http://127.0.0.1:8765/.well-known/ard.json")
    print("  http://127.0.0.1:8765/.well-known/ai-catalog.json")
    print("  http://127.0.0.1:8765/.well-known/agent-skills/index.json")
    print("  http://127.0.0.1:8765/registry/search (POST)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.server_close()


if __name__ == "__main__":
    main()
