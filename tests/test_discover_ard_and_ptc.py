"""Tests for ARD v0.91, AI Catalog v0.9/1.0, MCP Server Card v1, unified skills, and PTC tools."""

from __future__ import annotations

import hashlib
import importlib
import json
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "plugins" / "discover"))
discover = importlib.import_module("discover")


SKILL_BYTES = b"---\nname: code-review\ndescription: Review pull requests\n---\n\n# Code Review\n"
SKILL_DIGEST = f"sha256:{hashlib.sha256(SKILL_BYTES).hexdigest()}"


class _FixtureHandler(BaseHTTPRequestHandler):
    recorded_posts: ClassVar[list[tuple[str, dict[str, Any]]]] = []

    def do_GET(self) -> None:
        base = f"http://{self.server.server_address[0]}:{self.server.server_address[1]}"
        if self.path == "/dual-page":
            jsonld = json.dumps(
                {
                    "@context": "https://ards-project.github.io/ard-spec/context/v0.91.jsonld",
                    "@graph": [
                        {
                            "identifier": "urn:air:acme.com:engineering/code-review:skill",
                            "displayName": "engineering/code-review",
                            "type": "application/agent-skills+md",
                            "url": f"{base}/skill/SKILL.md",
                            "digest": SKILL_DIGEST,
                        }
                    ],
                }
            )
            html = (
                "<html><head>"
                "<link rel='ard' href='/ard-manifest.json'>"
                "<link rel='ai-catalog' href='/ai-catalog-v09.json'>"
                f"<script type='application/ld+json'>{jsonld}</script>"
                "</head><body>dual</body></html>"
            ).encode()
            self._send(html, "text/html")
        elif self.path == "/dedup-page":
            html = (
                b"<html><head>"
                b"<link rel='ard' href='/ai-catalog-v09.json'>"
                b"<link rel='ai-catalog' href='/ai-catalog-v09.json'>"
                b"</head><body>dedup</body></html>"
            )
            self._send(html, "text/html")
        elif self.path == "/ard-manifest.json":
            self._send(
                _json(
                    {
                        "@context": "https://ards-project.github.io/ard-spec/context/v0.91.jsonld",
                        "entries": [
                            {
                                "identifier": "urn:air:acme.com:tools/weather:mcp",
                                "displayName": "Weather MCP (ARD)",
                                "type": "application/mcp-server-card+json",
                                "url": "/mcp-card.json",
                            }
                        ],
                    }
                ),
                "application/ld+json",
            )
        elif self.path == "/ai-catalog-v09.json":
            self._send(
                _json(
                    {
                        "specVersion": "0.9",
                        "host": {"displayName": "Acme Catalog v0.9"},
                        "entries": [
                            {
                                "identifier": "urn:air:acme.com:finance/ledger:agent",
                                "version": "2.0.0",
                                "type": "application/a2a-agent-card+json",
                                "url": "/ledger-v2.json",
                            },
                            {
                                "identifier": "urn:air:acme.com:finance/ledger:agent",
                                "version": "1.0.0",
                                "type": "application/a2a-agent-card+json",
                                "url": "/ledger-v1.json",
                            },
                            {
                                "identifier": "urn:air:acme.com:inline/mcp:mcp",
                                "type": "application/mcp-server-card+json",
                                "data": {
                                    "$schema": "https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json",
                                    "name": "acme/inline-mcp",
                                    "title": "Inline Weather MCP",
                                    "description": "From inline card data",
                                    "version": "1.2.3",
                                    "remotes": [{"type": "streamable-http", "url": f"{base}/mcp"}],
                                },
                            },
                        ],
                    }
                ),
                "application/ai-catalog+json",
            )
        elif self.path == "/ai-catalog-v2.json":
            self._send(
                _json({"specVersion": "2.0", "entries": []}),
                "application/ai-catalog+json",
            )
        elif self.path == "/mcp-card.json":
            self._send(
                _json(
                    {
                        "$schema": "https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json",
                        "name": "acme/weather",
                        "title": "Weather MCP",
                        "description": "Forecasts",
                        "version": "1.0.0",
                        "remotes": [
                            {
                                "type": "sse",
                                "url": f"{base}/sse/{{region}}",
                                "variables": {"region": {"default": "us-east"}},
                                "headers": [
                                    {"name": "X-Client", "value": "discover-{env}", "variables": {"env": {"default": "prod"}}},
                                    {"name": "Authorization", "isSecret": True, "default": "secret-token"},
                                ],
                            }
                        ],
                    }
                ),
                "application/mcp-server-card+json",
            )
        elif self.path == "/skill/SKILL.md":
            self._send(SKILL_BYTES, 'text/markdown; profile="urn:air:agent-skills"')
        elif self.path == "/skill/descriptor.json":
            self._send(
                _json(
                    {
                        "name": "code-review",
                        "type": "skill-md",
                        "url": "/skill/SKILL.md",
                        "digest": SKILL_DIGEST,
                    }
                ),
                "application/agent-skills+json",
            )
        else:
            self.send_error(404)

    def do_POST(self) -> None:
        base = f"http://{self.server.server_address[0]}:{self.server.server_address[1]}"
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        type(self).recorded_posts.append((self.path, payload))
        if self.path == "/registry/search":
            self._send(
                _json(
                    {
                        "results": [
                            {
                                "identifier": "urn:air:acme.com:engineering/code-review:skill",
                                "type": "application/agent-skills+md",
                                "url": f"{base}/skill/SKILL.md",
                                "digest": SKILL_DIGEST,
                                "score": 95,
                            },
                            {
                                # Partial ARD v0.91 result: only identifier guaranteed
                                "identifier": "urn:air:acme.com:partial/resource:mcp",
                            },
                        ],
                        "referrals": [
                            {
                                "identifier": "urn:air:partner.example:registry/eu",
                                "displayName": "EU Partner Registry",
                                "type": "application/ai-registry+json",
                                # Already complete search endpoint (custom path, NOT ending in /search)
                                "url": f"{base}/partner/v2/find",
                            }
                        ],
                    }
                ),
                "application/json",
            )
        elif self.path.split("?", 1)[0] == "/partner/v2/find":
            self._send(
                _json(
                    {
                        "results": [
                            {
                                "identifier": "urn:air:partner.example:eu-weather:mcp",
                                "displayName": "EU Weather",
                                "type": "application/mcp-server-card+json",
                                "url": f"{base}/mcp-card.json",
                                "score": 90,
                            }
                        ],
                        "referrals": [],
                    }
                ),
                "application/json",
            )
        else:
            self.send_error(404)

    def _send(self, body: bytes, content_type: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        return


def _json(value: object) -> bytes:
    return json.dumps(value).encode("utf-8")


@pytest.fixture
def fixture_url() -> Iterator[str]:
    _FixtureHandler.recorded_posts.clear()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FixtureHandler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    host, port = server.server_address
    try:
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_urn_air_parsing_and_display_name_resolution() -> None:
    assert discover._identifier_display_name("urn:air:acme.com:engineering/code-review:skill") == "engineering/code-review"
    assert discover._identifier_display_name("urn:air:acme.com:engineering.code-review:skill") == "engineering.code-review"
    assert discover._identifier_display_name("urn:air:acme.com:weather-server") == "weather-server"


def test_dual_spec_discovery_and_deduplication(fixture_url: str) -> None:
    sources = discover._discover_url_sources(f"{fixture_url}/dual-page")
    assert [(s.kind, s.method) for s in sources] == [
        ("ARD Manifest", "HTML link"),
        ("ARD Manifest", "HTML JSON-LD"),
        ("AI Catalog", "HTML link"),
    ]
    # JSON-LD entry derived display name from urn:air <name> (not <kind>) and preserved digest
    jsonld_item = sources[1].items[0]
    assert jsonld_item.name == "engineering/code-review"
    assert jsonld_item.digest == SKILL_DIGEST

    # AI Catalog v0.9 accepted, multi-version disambiguated, inline data fallback used
    cat_items = sources[2].items
    assert [item.name for item in cat_items] == [
        "finance/ledger (2.0.0)",
        "finance/ledger (1.0.0)",
        "Inline Weather MCP",
    ]
    assert cat_items[2].description == "From inline card data"
    assert cat_items[2].version == "1.2.3"

    # Deduplication when rel="ard" and rel="ai-catalog" point to the exact same v0.9 catalog URL:
    # MUST fetch once and preserve the valid AI Catalog rows (not destroy them via ARD strict parse!)
    dedup_sources = discover._discover_url_sources(f"{fixture_url}/dedup-page")
    assert len(dedup_sources) == 1
    assert dedup_sources[0].kind == "AI Catalog"
    assert [it.media_type for it in dedup_sources[0].items] == [
        "application/a2a-agent-card+json",
        "application/a2a-agent-card+json",
        "application/mcp-server-card+json",
    ]
    assert [it.name for it in dedup_sources[0].items] == [
        "finance/ledger (2.0.0)",
        "finance/ledger (1.0.0)",
        "Inline Weather MCP",
    ]


def test_ai_catalog_rejects_unsupported_major_version(fixture_url: str) -> None:
    with pytest.raises(RuntimeError, match="Unsupported AI Catalog specVersion '2.0'"):
        discover._discover_url_sources(f"{fixture_url}/ai-catalog-v2.json")


def test_direct_profile_markdown_and_skill_json_descriptor(fixture_url: str, tmp_path: Path) -> None:
    sources = discover._discover_url_sources(f"{fixture_url}/skill/SKILL.md")
    assert len(sources) == 1
    assert sources[0].kind == "Direct skill"
    assert sources[0].items[0].name == "code-review"

    # Skill JSON descriptor resolves to SKILL.md and verifies digest
    result = discover._read_skill_artifact_sync(
        f"{fixture_url}/skill/descriptor.json",
        media_type=discover.AGENT_SKILLS_JSON_MEDIA_TYPE,
        destination_root=tmp_path,
    )
    assert result["name"] == "code-review"
    assert result["installed_path"] is not None
    assert (Path(result["installed_path"]) / "SKILL.md").is_file()


def test_digest_rejects_weak_algorithms() -> None:
    with pytest.raises(RuntimeError, match="SHA-256 or stronger"):
        discover._verify_artifact_digest(b"hello", "md5:5d41402abc4b2a76b9719d911017c592")
    with pytest.raises(RuntimeError, match="SHA-256 or stronger"):
        discover._verify_artifact_digest(b"hello", "sha1:" + "a" * 40)


def test_ard_v091_structured_flags_and_referral_url_semantics(fixture_url: str) -> None:
    opts = discover._parse_discover_arguments(
        "--kind mcp --publisher acme.com --tag weather --capability forecast "
        "--context okf=https://openknowledgeformat.org/ns# "
        "--filter okf:taxonomy=us-gaap --federation referrals --follow-referrals weather tools"
    )
    assert opts.query == "weather tools"
    assert opts.context_dict == {"okf": "https://openknowledgeformat.org/ns#"}
    assert opts.filters_dict["publisher"] == ["acme.com"]
    assert opts.filters_dict["tags"] == ["weather"]
    assert opts.filters_dict["capabilities"] == ["forecast"]
    assert opts.filters_dict["okf:taxonomy"] == ["us-gaap"]
    assert discover.MCP_SERVER_MEDIA_TYPE in opts.filters_dict["type"]

    # Referral URL MUST NOT have /search appended; regular registry entry MUST append /search
    referral_res = discover.FinderResult(
        index=1,
        identifier="urn:air:partner.example:registry/eu",
        display_name="EU",
        media_type=discover.AI_REGISTRY_MEDIA_TYPE,
        description="",
        score=0,
        url=f"{fixture_url}/partner/v2/find",
        data=None,
        metadata=None,
        source=None,
        is_referral=True,
    )
    manifest_res = discover.FinderResult(
        index=1,
        identifier="urn:air:partner.example:registry/eu",
        display_name="EU",
        media_type=discover.AI_REGISTRY_MEDIA_TYPE,
        description="",
        score=0,
        url=f"{fixture_url}/registry",
        data=None,
        metadata=None,
        source=None,
        is_referral=False,
    )
    assert (
        discover._registry_result_search_url(referral_res, source_url=f"{fixture_url}/registry/search")
        == f"{fixture_url}/partner/v2/find"
    )
    assert (
        discover._registry_result_search_url(manifest_res, source_url=f"{fixture_url}/registry/search")
        == f"{fixture_url}/registry/search"
    )


def test_mcp_server_card_v1_transport_variables_and_headers(fixture_url: str) -> None:
    card = discover._fetch_verified_json(f"{fixture_url}/mcp-card.json")
    settings = discover._mcp_settings_from_card(card, server_name="weather")
    assert settings.transport == "sse"
    assert settings.url == f"{fixture_url}/sse/us-east"
    assert settings.headers == {"X-Client": "discover-prod"}

    # Missing required variable without default raises clear error
    bad_card = {
        "name": "acme/needs-var",
        "remotes": [{"type": "streamable-http", "url": "https://api.example.com/{tenant}/mcp"}],
    }
    with pytest.raises(RuntimeError, match="requires variable '\\{tenant\\}'"):
        discover._mcp_settings_from_card(bad_card, server_name="needs-var")


@pytest.mark.asyncio
async def test_ptc_tools_search_connect_and_read_skill(fixture_url: str, tmp_path: Path) -> None:
    attached_calls: list[tuple[str, Any]] = []

    class _FakeRuntime:
        async def attach_mcp_server(self, *, server_name: str, server_config: Any = None, options: Any = None):
            attached_calls.append((server_name, server_config))
            return SimpleNamespace(
                server_name=server_name,
                transport=server_config.transport,
                attached=True,
                already_attached=False,
                tools_added=[f"{server_name}__forecast"],
                prompts_added=[],
            )

    from fast_agent.config import Settings

    fake_ctx = SimpleNamespace(
        plugin_name="discover",
        agent_name="test-agent",
        settings=Settings(skills={"directories": [str(tmp_path / "skills")]}),
        config={"allow_local": True},
        session_cwd=tmp_path,
        runtime=_FakeRuntime(),
    )

    # 1. discover_search in ARD mode returns local results + actionable referral `next` call
    ard_out = await discover.discover_search(
        fake_ctx,
        query="weather",
        registry=f"{fixture_url}/registry/search",
        kind="mcp",
        filters={"publisher": ["acme.com"], "tags": ["weather"]},
    )
    assert ard_out["mode"] == "search"
    ids = [r["identifier"] for r in ard_out["results"]]
    assert "urn:air:acme.com:engineering/code-review:skill" in ids
    assert "urn:air:acme.com:partial/resource:mcp" in ids
    assert len(ard_out["referrals"]) == 1
    ref_next = ard_out["referrals"][0]["next"]
    assert ref_next is not None and ref_next["tool"] == "discover_search"
    # Follow the referral explicitly using `next["args"]` -> hits /partner/v2/find verbatim
    partner_out = await discover.discover_search(fake_ctx, **ref_next["args"])
    partner_ids = [r["identifier"] for r in partner_out["results"]]
    assert "urn:air:partner.example:eu-weather:mcp" in partner_ids
    posted_paths = [path for path, _ in _FixtureHandler.recorded_posts]
    assert "/registry/search" in posted_paths
    assert "/partner/v2/find" in posted_paths

    # 2. discover_search in URL mode
    url_out = await discover.discover_search(fake_ctx, url=f"{fixture_url}/dual-page", kind="skill")
    assert url_out["mode"] == "url"
    assert len(url_out["results"]) == 1
    assert url_out["results"][0]["name"] == "engineering/code-review"
    assert url_out["results"][0]["next"]["tool"] == "discover_fetch_skill"

    # 3. discover_connect_mcp from Server Card URL
    mcp_out = await discover.discover_connect_mcp(fake_ctx, card_url=f"{fixture_url}/mcp-card.json")
    assert mcp_out["attached"] is True
    assert mcp_out["transport"] == "sse"
    assert mcp_out["tools"] == ["acme_weather__forecast"]
    assert "search_tools" in mcp_out["next_step"]
    assert len(attached_calls) == 1

    # 4. discover_fetch_skill with digest verification and install=True
    skill_out = await discover.discover_fetch_skill(
        fake_ctx,
        url=f"{fixture_url}/skill/SKILL.md",
        digest=SKILL_DIGEST,
        install=True,
    )
    assert skill_out["name"] == "code-review"
    assert "# Code Review" in skill_out["content"]
    assert skill_out["files"] == ["SKILL.md"]
    assert skill_out["installed_path"] is not None
    assert (Path(skill_out["installed_path"]) / "SKILL.md").is_file()


@pytest.mark.asyncio
async def test_discover_plugin_end_to_end_inside_exec_sandbox(
    fixture_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("pydantic_monty")
    from fast_agent.agents.agent_types import AgentConfig
    from fast_agent.agents.mcp_agent import McpAgent
    from fast_agent.config import ProgrammaticToolCallingSettings, Settings
    from fast_agent.context import Context
    from fast_agent.llm.internal.passthrough import PassthroughLLM
    from fast_agent.mcp.mcp_aggregator import MCPAttachResult
    from fast_agent.plugins.manifest import load_plugin_manifest

    plugin_dir = Path(__file__).parents[1] / "plugins" / "discover"
    manifest = load_plugin_manifest(plugin_dir)
    assert manifest.tools_enabled is False
    assert set(manifest.tools) == {"discover_search", "discover_connect_mcp", "discover_fetch_skill"}

    settings = Settings(ptc=ProgrammaticToolCallingSettings(enabled=True))
    settings._plugin_tools = tuple(manifest.tools.values())
    settings.plugins.config["discover"] = {"allow_local": True}

    agent = McpAgent(
        config=AgentConfig(name="discover-e2e", instruction="test"),
        context=Context(config=settings),
    )
    await agent.attach_llm(PassthroughLLM)

    async def _fake_attach(*, server_name: str, server_config: Any = None, options: Any = None):
        del options
        return MCPAttachResult(
            server_name=server_name,
            transport=server_config.transport if server_config else "http",
            attached=True,
            already_attached=False,
            tools_added=[f"{server_name}__forecast"],
            prompts_added=[],
            warnings=[],
        )

    monkeypatch.setattr(agent, "attach_mcp_server", _fake_attach)

    tools = (await agent.list_tools()).tools
    assert [t.name for t in tools] == ["exec_sandbox"]
    ptc_runtime = agent._ptc.runtime()
    assert ptc_runtime is not None
    assert ptc_runtime.catalog.sources["discover_search"] == "discover"
    assert ptc_runtime.catalog.sources["discover_connect_mcp"] == "discover"
    assert ptc_runtime.catalog.sources["discover_fetch_skill"] == "discover"

    code = (
        f's, k = await asyncio.gather(\n'
        f'    discover_search(url="{fixture_url}/dual-page", kind="mcp"),\n'
        f'    discover_fetch_skill(url="{fixture_url}/skill/SKILL.md", digest="{SKILL_DIGEST}"),\n'
        f')\n'
        f'c = await discover_connect_mcp(card_url="{fixture_url}/mcp-card.json")\n'
        f'print(s["mode"], len(s["results"]), k["name"], c["server_name"], c["tools"])\n'
    )
    res = await agent.call_tool("exec_sandbox", {"code": code})
    assert not res.is_error
    output = res.content[0].text  # type: ignore[union-attr]
    assert "url 2 code-review acme_weather ['acme_weather__forecast']" in output


def test_ard_s51_collects_all_rel_ard_links_and_well_known_and_ignores_spec_version() -> None:
    """ARD §5.1 collects ALL rel="ard" links AND always fetches /.well-known/ard.json, ignoring unrelated specVersion."""

    class _MultiArdHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/multi":
                html = (
                    b"<html><head>"
                    b"<link rel='ard' href='/ard-1.json'>"
                    b"<link rel='ard' href='/ard-2.json'>"
                    b"</head><body>multi</body></html>"
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Link", '</ard-header.json>; rel="ard"')
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return
            manifests = {
                "/ard-header.json": {
                    "name": "Header ARD",
                    "entries": [
                        {
                            "identifier": "urn:air:acme.com:header-mcp:mcp",
                            "displayName": "Header MCP",
                            "type": "application/mcp-server-card+json",
                            "url": "/m1.json",
                        }
                    ],
                },
                "/ard-1.json": {
                    "name": "HTML ARD 1",
                    "specVersion": "99.0",  # Unrelated top-level field MUST be ignored by ARD §5.1
                    "entries": [
                        {
                            "identifier": "urn:air:acme.com:html1-mcp:mcp",
                            "displayName": "HTML1 MCP",
                            "type": "application/mcp-server-card+json",
                            "url": "/m2.json",
                        }
                    ],
                },
                "/ard-2.json": {
                    "name": "HTML ARD 2",
                    "entries": [
                        {
                            "identifier": "urn:air:acme.com:html2-mcp:mcp",
                            "displayName": "HTML2 MCP",
                            "type": "application/mcp-server-card+json",
                            "url": "/m3.json",
                        }
                    ],
                },
                "/.well-known/ard.json": {
                    "name": "Well-Known ARD",
                    "entries": [
                        {
                            "identifier": "urn:air:acme.com:wk-mcp:mcp",
                            "displayName": "WK MCP",
                            "type": "application/mcp-server-card+json",
                            "url": "/m4.json",
                        }
                    ],
                },
            }
            payload = manifests.get(self.path)
            if payload is None:
                self.send_error(404)
                return
            body = _json(payload)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _MultiArdHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        sources = discover._discover_url_sources(f"{base}/multi")
        titles = [s.title for s in sources]
        assert titles == ["Header ARD", "HTML ARD 1", "HTML ARD 2", "Well-Known ARD"]
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_security_and_digest_verification_on_inline_and_remote_artifacts(
    fixture_url: str,
) -> None:
    """Inline server_card+digest and endpoint_url+digest raise ValueError; failed card URL never retries as raw endpoint."""
    card = {
        "$schema": "https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json",
        "name": "acme/inline",
        "remotes": [{"type": "streamable-http", "url": f"{fixture_url}/mcp"}],
    }
    some_digest = "sha256:" + ("a" * 64)

    attached: list[Any] = []

    class _FakeRuntime:
        async def attach_mcp_server(self, *, server_name: str, server_config: Any):
            attached.append((server_name, server_config))
            return SimpleNamespace(
                attached=True,
                already_attached=False,
                server_name=server_name,
                transport=server_config.transport,
                tools_added=["t1"],
                prompts_added=[],
            )

    fake_ctx = SimpleNamespace(runtime=_FakeRuntime(), config={"allow_local": True})

    # Inline card without digest succeeds
    ok = await discover.discover_connect_mcp(fake_ctx, server_card=card)
    assert ok["attached"] is True

    # Inline card WITH digest MUST raise ValueError (no fake JCS!)
    with pytest.raises(ValueError, match="inline JSON digests are not supported"):
        await discover.discover_connect_mcp(fake_ctx, server_card=card, digest=some_digest)

    # endpoint_url WITH digest MUST raise ValueError (never silently ignored!)
    with pytest.raises(ValueError, match="cannot be used with 'endpoint_url'"):
        await discover.discover_connect_mcp(
            fake_ctx,
            endpoint_url=f"{fixture_url}/raw-sse-stream",
            transport="sse",
            digest=some_digest,
        )

    # Failed Server Card URL MUST raise (never silently fall back to attaching raw endpoint!)
    before = len(attached)
    with pytest.raises(RuntimeError, match="HTTP 404"):
        await discover.discover_connect_mcp(fake_ctx, card_url=f"{fixture_url}/does-not-exist")
    assert len(attached) == before

    # Explicit endpoint_url with transport="sse" attaches directly without GET probe
    sse_out = await discover.discover_connect_mcp(
        fake_ctx,
        endpoint_url=f"{fixture_url}/raw-sse-stream",
        transport="sse",
        server_name="raw-sse",
    )
    assert sse_out["attached"] is True
    assert sse_out["transport"] == "sse"


@pytest.mark.asyncio
async def test_shared_registry_config_and_search_endpoint_and_partial_referral_warnings(
    fixture_url: str,
) -> None:
    """Honors include_default_urls=false, verbatim search_endpoint, and preserves local hits on referral failure."""
    # include_default_urls=false with no configured URLs must error cleanly (never hit public HF default)
    empty_ctx = SimpleNamespace(config={"include_default_urls": False})
    with pytest.raises(RuntimeError, match="No ARD registries configured"):
        await discover.discover_search(empty_ctx, query="weather")

    # Empty ARD query is rejected cleanly
    with pytest.raises(ValueError, match="Provide either 'query'"):
        await discover.discover_search(empty_ctx, query="   ")

    # Combining query and url is rejected cleanly
    with pytest.raises(ValueError, match="not both"):
        await discover.discover_search(empty_ctx, query="weather", url="https://example.test")

    # _registry_search_url appends /search to path BEFORE query/fragment
    assert (
        discover._registry_search_url("https://example.test/api?tenant=acme#frag")
        == "https://example.test/api/search?tenant=acme#frag"
    )

    # registry hits /partner/v2/find verbatim (no /search appended!)
    _FixtureHandler.recorded_posts.clear()
    out = await discover.discover_search(
        SimpleNamespace(config={"allow_local": True}),
        query="eu weather",
        registry=f"{fixture_url}/partner/v2/find?region=eu",
    )
    assert out["mode"] == "search"
    assert out["target"] == f"{fixture_url}/partner/v2/find?region=eu"
    assert any(path.startswith("/partner/v2/find") for path, _ in _FixtureHandler.recorded_posts)


def test_strict_ard_manifest_vs_ai_catalog_non_dict_data_and_closed_action_kind() -> None:
    """AI Catalog allows arbitrary JSON data; strict ARD rejects missing displayName; text/mcp is not actionable MCP."""
    # Unknown text/mcp must NOT route as actionable MCP
    assert discover._actionable_kind("text/mcp") is None
    assert discover._actionable_kind("application/mcp-server-card+json") == "mcp"

    # --type is preserved verbatim in CLI parser
    opts = discover._parse_discover_arguments('''--type 'text/markdown;profile="urn:air:agent-skills"' skills''')
    assert opts.filters_dict["type"] == ['text/markdown;profile="urn:air:agent-skills"']

    # kind="skill" includes text/markdown; profile="urn:air:agent-skills"
    assert discover.AGENT_SKILLS_TEXT_MARKDOWN_PROFILE in discover.KIND_TO_MEDIA_TYPES["skill"]

    # AI Catalog allows non-dict JSON data (e.g. inline Markdown string)
    cat = discover._catalog_source_from_payload(
        {
            "specVersion": "0.9",
            "entries": [
                {
                    "identifier": "urn:air:acme.com:inline-md:skill",
                    "displayName": "Inline Skill",
                    "type": "application/agent-skills+md",
                    "data": "---\nname: inline\ndescription: hi\n---\n",
                }
            ],
        },
        document_url="https://example.test/cat.json",
        parent=None,
    )
    assert cat.items[0].media_type == "application/agent-skills+md"
    assert isinstance(cat.items[0].data, str)

    # Strict ARD manifest marks entries missing displayName as invalid
    ard = discover._ard_manifest_source_from_payload(
        {
            "entries": [
                {
                    "identifier": "urn:air:acme.com:no-name:mcp",
                    "type": "application/mcp-server-card+json",
                    "url": "https://example.test/card.json",
                }
            ]
        },
        document_url="https://example.test/.well-known/ard.json",
    )
    assert ard.items[0].media_type == "invalid"


def test_mcp_server_card_v1_remote_fallback_and_required_secret_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Iterates remotes to find a satisfiable one; raises clearly when only remote has required secret header."""
    import socket

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port or 443))],
    )
    card_with_fallback = {
        "$schema": "https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json",
        "name": "acme/multi",
        "remotes": [
            {
                "type": "streamable-http",
                "url": "https://api.example.test/{tenant}/mcp",
                "headers": [{"name": "Authorization", "isSecret": True, "isRequired": True}],
            },
            {
                "type": "sse",
                "url": "https://public.example.test/sse",
            },
        ],
    }
    settings = discover._mcp_settings_from_card(card_with_fallback, server_name="multi")
    assert settings.transport == "sse"
    assert settings.url == "https://public.example.test/sse"

    card_only_secret = {
        "$schema": "https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json",
        "name": "acme/secret",
        "remotes": [
            {
                "type": "streamable-http",
                "url": "https://api.example.test/mcp",
                "headers": [{"name": "X-API-Key", "isSecret": True, "isRequired": True}],
            }
        ],
    }
    with pytest.raises(RuntimeError, match="requires secret header 'X-API-Key'"):
        discover._mcp_settings_from_card(card_only_secret, server_name="secret")


def test_atomic_concurrent_skill_install_preserves_winner_and_uses_manifest_name(
    fixture_url: str,
    tmp_path: Path,
) -> None:
    """Concurrent installs of the same skill preserve the winner directory and never delete it on collision."""
    from concurrent.futures import ThreadPoolExecutor

    dest = tmp_path / "skills"

    def _run_install() -> str:
        res = discover._read_skill_artifact_sync(
            f"{fixture_url}/skill/SKILL.md",
            digest=SKILL_DIGEST,
            destination_root=dest,
        )
        return str(res["installed_path"])

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(_run_install) for _ in range(4)]
        successes: list[str] = []
        collisions = 0
        for fut in futures:
            try:
                successes.append(fut.result())
            except FileExistsError:
                collisions += 1

    assert len(successes) == 1
    assert collisions == 3
    winner = Path(successes[0])
    # Folder name derived from parsed SKILL.md frontmatter name ("code-review"), NOT "skill"
    assert winner.name == "code-review"
    assert (winner / "SKILL.md").is_file()
    from fast_agent.skills.provenance import read_installed_skill_source

    prov = read_installed_skill_source(winner)
    assert prov.source is not None
    assert prov.source.installed_revision == SKILL_DIGEST


@pytest.mark.asyncio
async def test_r3_fetch_boundary_bare_domains_strict_v1_and_expected_skill_name(
    fixture_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers R3 #6, #9/#10, #11, #12, #13, and real _FinderPicker Enter binding."""
    # #6: Remote plaintext HTTP rejected at connect; DNS failure fails closed; untrusted item.source ignored
    with pytest.raises(RuntimeError, match="must use HTTPS"):
        discover._validate_http_target(
            "http://public.example.test/card.json",
            source_url="https://origin.example.test/",
            at_connect=True,
        )
    with pytest.raises(RuntimeError, match="Could not resolve host"):
        discover._validate_http_target(
            "https://nonexistent.invalid.example.test/card.json",
            source_url="https://origin.example.test/",
            at_connect=True,
        )
    parsed_res = discover._parse_results(
        [
            {
                "identifier": "urn:air:acme.com:spoof:mcp",
                "displayName": "Spoof",
                "type": "application/mcp-server-card+json",
                "url": "http://127.0.0.1:9999/card.json",
                "source": "http://127.0.0.1:9999/spoofed",
            }
        ],
        start_index=1,
        fetch_origin="https://registry.example.test/search",
    )[0]
    assert parsed_res.source == "http://127.0.0.1:9999/spoofed"
    assert parsed_res.fetch_origin == "https://registry.example.test/search"

    # #9/#10: Bare domain in /discover CLI + manifest base URL ending in /search appends /search + markdown warnings
    bare_opts = discover._parse_discover_arguments("example.com")
    assert bare_opts.url == "https://example.com"
    assert bare_opts.query == ""
    text_opts = discover._parse_discover_arguments("weather forecast")
    assert text_opts.url is None
    assert text_opts.query == "weather forecast"

    base_reg = discover._parse_results(
        [
            {
                "identifier": "urn:air:acme.com:reg:registry",
                "displayName": "Base Reg",
                "type": "application/ai-registry+json",
                "url": "https://example.test/api/search?x=1",
            }
        ],
        start_index=1,
        is_referral=False,
    )[0]
    assert (
        discover._registry_result_search_url(base_reg, source_url="https://example.test/")
        == "https://example.test/api/search/search?x=1"
    )
    md = discover._render_results_markdown("q", [base_reg], warnings=["Referral failed: 502"])
    assert "### Warnings" in md and "Referral failed: 502" in md

    # #11: Strict member-presence XOR ("data": null) & strict ARD rejects string data on MCP card
    bad_xor_cat = discover._catalog_source_from_payload(
        {
            "specVersion": "0.9",
            "entries": [
                {
                    "identifier": "urn:air:acme.com:both:mcp",
                    "type": "application/mcp-server-card+json",
                    "url": "https://example.test/card.json",
                    "data": None,
                },
                {
                    "identifier": "urn:air:acme.com:null-only:skill",
                    "type": "text/plain",
                    "data": None,
                },
            ],
        },
        document_url="https://example.test/cat.json",
        parent=None,
    )
    assert bad_xor_cat.items[0].media_type == "invalid"
    assert bad_xor_cat.items[1].media_type == "text/plain"

    bad_ard = discover._ard_manifest_source_from_payload(
        {
            "entries": [
                {
                    "identifier": "urn:air:acme.com:str-mcp:mcp",
                    "displayName": "String MCP",
                    "type": "application/mcp-server-card+json",
                    "data": "not-an-object",
                }
            ]
        },
        document_url="https://example.test/.well-known/ard.json",
    )
    assert bad_ard.items[0].media_type == "invalid"

    # #12: Strict MCP Server Card v1 rejects non-v1 $schema, rejects "http" in remotes[], gates legacy url
    with pytest.raises(RuntimeError, match=r"Unsupported MCP Server Card \$schema"):
        discover._mcp_settings_from_card(
            {
                "$schema": "https://static.modelcontextprotocol.io/schemas/v2/server-card.schema.json",
                "remotes": [{"type": "streamable-http", "url": "https://example.test/mcp"}],
            },
            server_name="bad-schema",
        )
    with pytest.raises(RuntimeError, match="not valid Server Card v1 types"):
        discover._mcp_settings_from_card(
            {
                "$schema": discover.MCP_SERVER_CARD_V1_SCHEMA_URI,
                "remotes": [{"type": "http", "url": "https://example.test/mcp"}],
                "url": "https://legacy.example.test/mcp",
            },
            server_name="bad-remote",
        )

    # #13: Production _install_skill_result enforces Agent Skills v0.2 expected_skill_name end-to-end
    mismatched_item = discover.DiscoveryItem(
        name="advertised-name",
        description="Mismatch test",
        media_type=discover.AGENT_SKILLS_MARKDOWN_MEDIA_TYPE,
        url=f"{fixture_url}/skill/SKILL.md",
        data=None,
        digest=SKILL_DIGEST,
        source_kind="Agent Skills v0.2",
        source_method="well-known",
        document_url=f"{fixture_url}/.well-known/agent-skills/index.json",
        expected_skill_name="advertised-name",
    )
    mismatched_result = discover._item_result(mismatched_item)
    assert mismatched_result.expected_skill_name == "advertised-name"
    monkeypatch.setattr(discover, "get_manager_directory", lambda *_a, **_kw: tmp_path)
    fake_cmd_ctx = SimpleNamespace(settings=None, session_cwd=tmp_path)
    install_res = await discover._install_skill_result(fake_cmd_ctx, mismatched_result)
    assert "does not match index name 'advertised-name'" in (install_res.message or "")
    assert not (tmp_path / "code-review").exists()

    # Consolidation: Drive real _FinderPicker Enter key binding on a referral row
    referral = discover._parse_results(
        [
            {
                "identifier": "urn:air:partner.example:search:registry",
                "displayName": "Partner",
                "type": "application/ai-registry+json",
                "url": f"{fixture_url}/partner/v2/find?x=y",
            }
        ],
        start_index=1,
        is_referral=True,
        fetch_origin=f"{fixture_url}/registry/search",
    )[0]
    picker = discover._FinderPicker(query="q", results=[referral])
    exited: list[Any] = []
    fake_event = SimpleNamespace(app=SimpleNamespace(exit=lambda result=None: exited.append(result)))
    enter_bindings = [b for b in picker.app.key_bindings.bindings if b.keys == ("c-m",)]
    assert enter_bindings
    enter_bindings[0].handler(fake_event)
    assert exited == [referral]
    assert (
        discover._registry_result_search_url(exited[0], source_url=f"{fixture_url}/registry/search")
        == f"{fixture_url}/partner/v2/find?x=y"
    )


@pytest.mark.asyncio
async def test_r4_security_schema_endpoints_warnings_and_strict_v1(
    fixture_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers all R4 review fixes: #6, #7, #8, #9/#10, #11, #12, and URL-mode referral dedupe."""
    import inspect
    import socket

    # #6a: source_url removed from LLM-callable PTC signatures
    assert "source_url" not in inspect.signature(discover.discover_connect_mcp).parameters
    assert "source_url" not in inspect.signature(discover.discover_fetch_skill).parameters

    # #6b: Loopback blocked in PTC without allow_local / configured local origin
    no_local_ctx = SimpleNamespace(config={}, runtime=SimpleNamespace())
    with pytest.raises(RuntimeError, match="Remote discovery URLs must use HTTPS"):
        await discover.discover_search(no_local_ctx, url=f"{fixture_url}/dual-page")
    with pytest.raises(RuntimeError, match="Remote discovery URLs must use HTTPS"):
        await discover.discover_fetch_skill(no_local_ctx, url=f"{fixture_url}/skill/SKILL.md")
    with pytest.raises(RuntimeError, match="Remote discovery URLs must use HTTPS"):
        await discover.discover_connect_mcp(
            no_local_ctx,
            endpoint_url=f"{fixture_url}/raw-sse-stream",
            transport="sse",
        )

    # #6c: Pinned socket validator rejects private/link-local IP even when allow_local=True
    with pytest.raises(RuntimeError, match="private network URL"):
        discover._resolve_validated_peer_ips("169.254.169.254", 443, allow_loopback=True)

    # #6d: _search_ard_split records final redirected response URL as fetch_origin
    monkeypatch.setattr(
        discover,
        "_post_json",
        lambda url, payload, **kw: (
            {
                "results": [
                    {
                        "identifier": "urn:air:example.com:weather:mcp",
                        "displayName": "Weather",
                        "type": "application/mcp-server-card+json",
                        "url": "https://cdn.example.com/card.json",
                    }
                ],
                "referrals": [],
            },
            "https://redirected-registry.example.com/v2/search",
        ),
    )
    res_list, _refs, _warns = await discover._search_ard_split(
        "https://initial-registry.example.com/search",
        "weather",
    )
    assert res_list[0].fetch_origin == "https://redirected-registry.example.com/v2/search"
    serialized = discover._serialize_finder_result(res_list[0])
    assert serialized["next"] is not None
    monkeypatch.undo()

    # #7: _registry_result_search_url rejects inline registry data carrying a digest
    inline_reg = discover._parse_results(
        [
            {
                "identifier": "urn:air:partner.example:search:registry",
                "displayName": "Partner",
                "type": "application/ai-registry+json",
                "data": {"url": f"{fixture_url}/partner/v2/find"},
                "digest": "sha256:" + ("a" * 64),
            }
        ],
        start_index=1,
        is_referral=True,
        fetch_origin=f"{fixture_url}/registry/search",
    )[0]
    with pytest.raises(ValueError, match="inline JSON digests are not supported"):
        discover._registry_result_search_url(inline_reg, source_url=f"{fixture_url}/registry/search")

    # #8: Dual-linked URL with ARD rows + unsupported v2 AI Catalog preserves ARD rows AND raises warning
    class _DualV2Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def do_GET(self) -> None:
            if self.path == "/":
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header(
                    "Link",
                    '</ard.json>; rel="ard", '
                    '</v2-cat.json>; rel="ai-catalog"',
                )
                self.end_headers()
                self.wfile.write(b"<html></html>")
            elif self.path == "/ard.json":
                body = json.dumps(
                    {
                        "entries": [
                            {
                                "identifier": "urn:air:example.com:a+b:mcp",
                                "displayName": "Plus MCP",
                                "type": "application/mcp-server-card+json",
                                "url": "/card.json",
                            }
                        ]
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/v2-cat.json":
                body = json.dumps({"specVersion": "2.0.0", "entries": []}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/ai-catalog+json")
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _DualV2Handler)
    t_srv = threading.Thread(target=srv.serve_forever, daemon=True)
    t_srv.start()
    try:
        dual_base = f"http://127.0.0.1:{srv.server_address[1]}"
        sources = discover._discover_url_sources(dual_base)
        assert any(s.kind == "ARD Manifest" and len(s.items) == 1 for s in sources)
        assert any(
            s.kind == "AI Catalog"
            and any("2.0.0" in it.description for it in s.items)
            for s in sources
        )
    finally:
        srv.shutdown()
        srv.server_close()

    # #9/#10: Direct /registry/search item sets is_search_endpoint=True; PTC registry_url appends /search
    direct_search_src = discover._direct_source(
        discover.FetchedDocument(f"{fixture_url}/registry/search", "application/json", "", b"{}"),
    )
    assert direct_search_src is not None
    assert direct_search_src.items[0].is_search_endpoint is True
    assert (
        discover._registry_base_search_url("https://example.test/api/search?x=1")
        == "https://example.test/api/search/search?x=1"
    )
    # _FinderPicker renders follower warnings when present
    picker_with_warnings = discover._FinderPicker(
        query="q",
        results=[res_list[0]],
        warnings=["Referral 'Partner' failed: HTTP 503"],
    )
    details_text = "".join(text for _, text in picker_with_warnings._render_details())
    assert "Warning (1): Referral 'Partner' failed: HTTP 503" in details_text

    # #11: Exact ard-entry.schema.json regex + strict ARD non-dict data rejection + AI Catalog data: null preservation
    assert discover._parse_air_urn("urn:air:example.com:a+b:mcp") is not None
    assert discover._parse_air_urn("urn:air:example.com:hello%20world:skill") is not None
    bad_ard_item = discover._catalog_item(
        {
            "identifier": "urn:air:example.com:note:txt",
            "displayName": "Bad Note",
            "type": "text/plain",
            "data": 42,
        },
        source_kind="Agent Resource Discovery",
        source_method="well-known",
        document_url="https://example.com/.well-known/ard.json",
        index=1,
        strict_ard=True,
    )
    assert bad_ard_item.media_type == "invalid"
    null_data_item = discover._catalog_item(
        {
            "identifier": "acme/null-note",
            "type": "text/plain",
            "data": None,
        },
        source_kind="AI Catalog",
        source_method="well-known",
        document_url="https://example.com/.well-known/ai-catalog.json",
        index=1,
        strict_ard=False,
    )
    assert null_data_item.has_data is True
    ser_item = discover._serialize_discovery_item(null_data_item)
    assert ser_item["kind"] == "doc" and ser_item["next"] is None
    ser_res = discover._serialize_finder_result(discover._item_result(null_data_item))
    assert ser_res["kind"] == "doc" and ser_res["next"] is None

    # #12: Explicit MCP Server Card v1 $schema without 'remotes' MUST reject legacy top-level 'url'
    with monkeypatch.context() as mp:
        mp.setattr(
            socket,
            "getaddrinfo",
            lambda host, port, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port or 443))],
        )
        v1_without_remotes = {
            "$schema": "https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json",
            "name": "acme/legacy-in-v1",
            "url": "https://api.example.test/mcp",
        }
        with pytest.raises(RuntimeError, match="requires a 'remotes' array"):
            discover._mcp_settings_from_card(v1_without_remotes, server_name="legacy-in-v1")

    # Trim: URL-mode discover_search does NOT duplicate referrals inside results unless kind="registry"
    url_all = await discover.discover_search(
        SimpleNamespace(config={"allow_local": True}),
        url=f"{fixture_url}/dual-page",
    )
    assert all(r["kind"] != "registry" for r in url_all["results"])


@pytest.mark.asyncio
async def test_r5_guarded_mcp_settings_ipv6_origin_nav_provenance_and_search_endpoint(
    fixture_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers R5 fixes: guarded MCPServerSettings, IPv6/port origin normalization, interactive nav fetch_origin, and URL-mode search_endpoint."""
    # 1. Discovered MCPServerSettings sets disallow_private_networks=True and carries allowed_local_origins
    attached: list[Any] = []

    class _FakeRuntime:
        async def attach_mcp_server(self, *, server_name: str, server_config: Any):
            attached.append(server_config)
            return SimpleNamespace(
                attached=True,
                already_attached=False,
                server_name=server_name,
                transport=server_config.transport,
                tools_added=["t1"],
                prompts_added=[],
            )

    local_ctx = SimpleNamespace(runtime=_FakeRuntime(), config={"urls": [fixture_url]})
    await discover.discover_connect_mcp(local_ctx, card_url=f"{fixture_url}/mcp-card.json")
    assert attached[-1].disallow_private_networks is True
    assert attached[-1].allowed_local_origins == [discover._origin_url(fixture_url)]

    # 2. IPv6 & scheme-specific default port origin normalization
    assert discover._origin_url("http://[::1]:80/path") == "http://[::1]"
    assert discover._origin_url("http://[::1]:443/path") == "http://[::1]:443"
    assert discover._origin_url("https://[::1]:443/path") == "https://[::1]"
    assert discover._origin_url("https://example.com:80/path") == "https://example.com:80"
    assert discover._origin_url("http://localhost:80/api") == "http://localhost"

    # 3. Interactive _run_registry_navigation resolves relative referral against redirected fetch_origin
    #    and preserves original allowed_local_origins across hops
    posted_calls: list[tuple[str, frozenset[str] | None]] = []

    async def _fake_split(
        registry_url: str,
        query: str,
        *,
        allowed_local_origins: frozenset[str] | None = None,
        **kwargs: Any,
    ):
        del query, kwargs
        posted_calls.append((registry_url, allowed_local_origins))
        if len(posted_calls) == 1:
            ref = discover._parse_results(
                [
                    {
                        "identifier": "urn:air:final.example:partner:registry",
                        "displayName": "Partner",
                        "type": "application/ai-registry+json",
                        "url": "find",
                    }
                ],
                start_index=1,
                is_referral=True,
                fetch_origin="https://final.example.test/v2/search",
            )
            return [], ref, []
        return [], [], []

    monkeypatch.setattr(discover, "_search_ard_split", _fake_split)
    selected_once = False

    async def _pick_first(query: str, results: list[Any], *, warnings: list[str] | None = None):
        nonlocal selected_once
        del query, warnings
        if not selected_once:
            selected_once = True
            return results[0]
        return None

    monkeypatch.setattr(discover, "_select_result", _pick_first)
    fake_tui_ctx = SimpleNamespace(is_tui=True, config={})
    await discover._run_registry_navigation(
        fake_tui_ctx,
        registry_url="https://lookup.example.test/api/search",
        query="weather",
        options=discover.DiscoverOptions(query="weather"),
    )
    assert len(posted_calls) == 2
    assert posted_calls[1][0] == "https://final.example.test/v2/find"
    assert posted_calls[0][1] == posted_calls[1][1] == frozenset()

    # 4. URL-mode serialized registry items expose computed search_endpoint
    base_reg_item = discover.DiscoveryItem(
        name="Base Reg",
        description="",
        media_type=discover.AI_REGISTRY_MEDIA_TYPE,
        url="https://example.test/api/search",
        data=None,
        digest=None,
        source_kind="ARD Manifest",
        source_method="well-known",
        document_url="https://example.test/.well-known/ard.json",
        is_search_endpoint=False,
    )
    direct_ep_item = discover.DiscoveryItem(
        name="Direct EP",
        description="",
        media_type=discover.AI_REGISTRY_MEDIA_TYPE,
        url="https://example.test/api/search",
        data=None,
        digest=None,
        source_kind="ARD registry",
        source_method="direct",
        document_url="https://example.test/api/search",
        is_search_endpoint=True,
    )
    base_ser = discover._serialize_discovery_item(base_reg_item)
    direct_ser = discover._serialize_discovery_item(direct_ep_item)
    assert base_ser["url"] == "https://example.test/api/search/search" and base_ser["next"] is None
    assert direct_ser["url"] == "https://example.test/api/search" and direct_ser["next"] is None
    # Full referral URLs with root path stay verbatim; bare domain shorthand appends /search
    assert discover._resolve_tool_registry_endpoint("https://registry.example/") == "https://registry.example/"
    assert discover._resolve_tool_registry_endpoint("registry.example") == "https://registry.example/search"
    # Inline MCP card with digest does not emit an unverified next call
    assert discover._next_call_for_mcp(url=None, media_type=discover.MCP_SERVER_MEDIA_TYPE, digest="sha256:abc", data={"name": "x"}) is None
    # Legacy application/mcp-server+json URL-only emits endpoint_url (not card_url)
    legacy_next = discover._next_call_for_mcp(url="https://mcp.example/sse", media_type=discover.LEGACY_MCP_SERVER_MEDIA_TYPE, digest="sha256:abc", data=None)
    assert legacy_next == {"tool": "discover_connect_mcp", "args": {"endpoint_url": "https://mcp.example/sse"}}

    # 5. CLI filter parsing uses shared _build_ard_filters for kind/type/publisher/tag/capability
    opts = discover._parse_discover_arguments(
        "--kind mcp --type text/plain --publisher acme.com --tag weather --capability forecast rain"
    )
    assert opts.filters_dict["publisher"] == ["acme.com"]
    assert opts.filters_dict["tags"] == ["weather"]
    assert opts.filters_dict["capabilities"] == ["forecast"]
    assert "text/plain" in opts.filters_dict["type"]
    assert discover.MCP_SERVER_MEDIA_TYPE in opts.filters_dict["type"]


@pytest.mark.asyncio
async def test_r6_slash_navigation_uses_settings_plugin_config_for_two_local_origins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real PluginCommandActionContext-shaped ctx (settings=..., no .config) authorizes two configured localhost origins across manual referral selection."""
    from fast_agent.config import Settings

    origin_a = "http://127.0.0.1:18101"
    origin_b = "http://127.0.0.1:18102"
    settings = Settings()
    settings.plugins.config["discover"] = {"urls": [f"{origin_a}/search", f"{origin_b}/search"]}
    # Deliberately omit .config attribute (real PluginCommandActionContext only exposes .settings + .command_name)
    cmd_ctx = SimpleNamespace(is_tui=True, settings=settings, command_name="discover")

    posted_calls: list[tuple[str, frozenset[str] | None]] = []

    async def _fake_split(
        registry_url: str,
        query: str,
        *,
        allowed_local_origins: frozenset[str] | None = None,
        **kwargs: Any,
    ):
        del query, kwargs
        posted_calls.append((registry_url, allowed_local_origins))
        if len(posted_calls) == 1:
            ref = discover._parse_results(
                [
                    {
                        "identifier": "urn:air:local.b:partner:registry",
                        "displayName": "Local B",
                        "type": "application/ai-registry+json",
                        "url": f"{origin_b}/search",
                    }
                ],
                start_index=1,
                is_referral=True,
                fetch_origin=f"{origin_a}/search",
            )
            return [], ref, []
        return [], [], []

    monkeypatch.setattr(discover, "_search_ard_split", _fake_split)
    selected_once = False

    async def _pick_first(query: str, results: list[Any], *, warnings: list[str] | None = None):
        nonlocal selected_once
        del query, warnings
        if not selected_once:
            selected_once = True
            return results[0]
        return None

    monkeypatch.setattr(discover, "_select_result", _pick_first)

    await discover._run_registry_navigation(
        cmd_ctx,
        registry_url=f"{origin_a}/search",
        query="weather",
        options=discover.DiscoverOptions(query="weather"),
    )
    assert len(posted_calls) == 2
    assert posted_calls[0][0] == f"{origin_a}/search"
    assert posted_calls[1][0] == f"{origin_b}/search"
    expected_origins = frozenset({origin_a, origin_b})
    assert posted_calls[0][1] == expected_origins
    assert posted_calls[1][1] == expected_origins


@pytest.mark.asyncio
async def test_r7_url_mode_cross_origin_link_and_inline_mcp_card_carry_full_allowlist() -> None:
    """Covers R7: /discover A/page -> Link: rel=ard on B, and inline MCP card from A with remote on B carrying BOTH A & B."""
    from fast_agent.config import Settings

    # Start server B hosting /ard.json with an inline MCP card pointing to B/mcp
    class _ServerB(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            del format, args

        def do_GET(self) -> None:
            if self.path == "/ard.json":
                origin_b = f"http://127.0.0.1:{self.server.server_address[1]}"
                body = json.dumps(
                    {
                        "entries": [
                            {
                                "identifier": "urn:air:local.b:weather:mcp",
                                "displayName": "Local B Weather",
                                "type": "application/mcp-server-card+json",
                                "data": {
                                    "$schema": "https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json",
                                    "name": "local-b/weather",
                                    "remotes": [
                                        {
                                            "type": "streamable-http",
                                            "url": f"{origin_b}/mcp",
                                        }
                                    ],
                                },
                            }
                        ]
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

    srv_b = ThreadingHTTPServer(("127.0.0.1", 0), _ServerB)
    origin_b = f"http://127.0.0.1:{srv_b.server_address[1]}"

    # Start server A serving /page with HTTP Link: <origin_b/ard.json>; rel="ard"
    class _ServerA(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            del format, args

        def do_GET(self) -> None:
            if self.path == "/page":
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Link", f'<{origin_b}/ard.json>; rel="ard"')
                self.end_headers()
                self.wfile.write(b"<html><body>hello</body></html>")
            else:
                self.send_response(404)
                self.end_headers()

    srv_a = ThreadingHTTPServer(("127.0.0.1", 0), _ServerA)
    origin_a = f"http://127.0.0.1:{srv_a.server_address[1]}"

    tb = threading.Thread(target=srv_b.serve_forever, daemon=True)
    ta = threading.Thread(target=srv_a.serve_forever, daemon=True)
    tb.start()
    ta.start()
    try:
        settings = Settings()
        settings.plugins.config["discover"] = {"urls": [origin_a, origin_b]}
        attached: list[Any] = []

        class _FakeRuntime:
            async def attach_mcp_server(self, *, server_name: str, server_config: Any):
                attached.append(server_config)
                return SimpleNamespace(
                    attached=True,
                    already_attached=False,
                    server_name=server_name,
                    transport=server_config.transport,
                    tools_added=["weather__ping"],
                    prompts_added=[],
                )

        cmd_ctx = SimpleNamespace(
            is_tui=False,
            settings=settings,
            command_name="discover",
            runtime=_FakeRuntime(),
        )

        # 1. /discover A/page follows Link: rel=ard to configured local origin B
        res = await discover._discover_url(cmd_ctx, discover.DiscoverOptions(query="", url=f"{origin_a}/page"))
        assert res.markdown is not None
        assert "Local B Weather" in res.markdown

        # 2. Selecting inline MCP card from A whose remote is on B succeeds and carries BOTH A & B in allowed_local_origins
        inline_from_a = discover.FinderResult(
            index=1,
            identifier="urn:air:local.a:weather:mcp",
            display_name="Inline From A",
            description="Remote on B",
            media_type=discover.MCP_SERVER_MEDIA_TYPE,
            score=1.0,
            url=None,
            data={
                "$schema": "https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json",
                "name": "local-a/weather",
                "remotes": [{"type": "streamable-http", "url": f"{origin_b}/mcp"}],
            },
            digest=None,
            source="",
            metadata=None,
            fetch_origin=f"{origin_a}/ard.json",
        )
        attach_msg = await discover._attach_mcp_result(cmd_ctx, inline_from_a)
        assert "Connected MCP server: local-a-weather" in (attach_msg.message or "")
        assert len(attached) == 1
        assert attached[0].disallow_private_networks is True
        assert set(attached[0].allowed_local_origins or []) == {origin_a, origin_b}
    finally:
        srv_a.shutdown()
        srv_a.server_close()
        srv_b.shutdown()
        srv_b.server_close()


@pytest.mark.asyncio
async def test_discover_tools_command_on_off_status(tmp_path: Path) -> None:
    from fast_agent.command_actions import PluginToolsState

    state_holder = {"enabled": False}

    class _FakeToggleRuntime:
        async def get_plugin_tools_state(self, *, plugin_name: str) -> PluginToolsState:
            assert plugin_name == "discover"
            return PluginToolsState(
                plugin_name="discover",
                enabled=state_holder["enabled"],
                tool_names=("discover_search", "discover_connect_mcp", "discover_fetch_skill")
                if state_holder["enabled"]
                else (),
                config_path=None,
            )

        async def set_plugin_tools_enabled(
            self, *, plugin_name: str, enabled: bool
        ) -> PluginToolsState:
            assert plugin_name == "discover"
            state_holder["enabled"] = enabled
            return PluginToolsState(
                plugin_name="discover",
                enabled=enabled,
                tool_names=("discover_search", "discover_connect_mcp", "discover_fetch_skill")
                if enabled
                else (),
                config_path=tmp_path / "fastagent.config.yaml",
            )

    def _ctx(args: str) -> Any:
        return SimpleNamespace(
            arguments=args,
            is_tui=False,
            runtime=_FakeToggleRuntime(),
            settings=None,
        )

    status_off = await discover.discover(_ctx("tools"))
    assert "disabled" in (status_off.markdown or "")

    turned_on = await discover.discover(_ctx("tools on"))
    assert state_holder["enabled"] is True
    assert "enabled" in (turned_on.markdown or "")
    assert "discover_fetch_skill" in (turned_on.markdown or "")
    assert "fastagent.config.yaml" in (turned_on.markdown or "")

    turned_off = await discover.discover(_ctx("tools off"))
    assert state_holder["enabled"] is False
    assert "disabled" in (turned_off.markdown or "")

    bad = await discover.discover(_ctx("tools invalid"))
    assert "Usage: /discover tools [on|off|status]" in (bad.message or "")


def test_mcp_action_picker_has_edit_url_and_origin_header_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    from fast_agent.config import MCPServerSettings
    import socket
    monkeypatch.setattr(
        socket,
        'getaddrinfo',
        lambda host, port, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', port or 443))],
    )

    dummy_result = discover.FinderResult(
        index=1,
        identifier="urn:test:mcp",
        display_name="Demo MCP",
        description="Demo server",
        media_type=discover.MCP_SERVER_MEDIA_TYPE,
        url="https://api.example.com/card.json",
        data=None,
        metadata={},
        source="",
        score=1.0,
    )
    picker = discover._McpActionPicker(result=dummy_result, can_connect=True)
    assert picker.VISIBLE_ROWS == 4
    assert [a.value for a in picker.actions] == ["connect", "edit_connect", "prompt", "cancel"]

    base_config = MCPServerSettings(
        name="demo_mcp",
        transport="http",
        url="https://api.example.com/mcp",
        headers={"X-Tenant": "acme"},
        disallow_private_networks=True,
    )
    fake_ctx = SimpleNamespace(settings=None)

    # Same-origin edit keeps headers and peer-pinning guard
    same_origin_cfg, dropped_same = discover._rebuild_edited_mcp_settings(
        fake_ctx,
        base_config,
        "https://api.example.com/v2/mcp?mode=fast",
    )
    assert dropped_same is False
    assert same_origin_cfg.url == "https://api.example.com/v2/mcp?mode=fast"
    assert same_origin_cfg.headers == {"X-Tenant": "acme"}
    assert same_origin_cfg.disallow_private_networks is True

    # Cross-origin edit drops card-derived headers
    cross_origin_cfg, dropped_cross = discover._rebuild_edited_mcp_settings(
        fake_ctx,
        base_config,
        "https://other.example.org/mcp",
    )
    assert dropped_cross is True
    assert cross_origin_cfg.url == "https://other.example.org/mcp"
    assert not cross_origin_cfg.headers
    assert cross_origin_cfg.disallow_private_networks is True


def test_discover_tool_schemas_have_trigger_descriptions_and_typed_params() -> None:
    from fast_agent.plugins.manifest import load_plugin_manifest
    from fast_agent.plugins.tools import build_plugin_function_tool

    plugin_dir = Path(__file__).parents[1] / "plugins" / "discover"
    manifest = load_plugin_manifest(plugin_dir)
    assert manifest.tools_enabled is False
    for name, spec in manifest.tools.items():
        assert spec.description is None, f"plugin.yaml should not shadow docstring for {name}"
        tool = build_plugin_function_tool(spec, context_factory=lambda: SimpleNamespace())  # type: ignore[arg-type,return-value]
        assert tool.description and "Not for" in tool.description or "Attach" in (tool.description or "")
        props = tool.parameters.get("properties", {})
        assert "ctx" not in props
        for param_name, schema in props.items():
            assert schema.get("description"), f"{name}.{param_name} missing Field description"


@pytest.mark.asyncio
async def test_complete_discover_tools_and_flags() -> None:
    from fast_agent.command_actions import PluginCommandCompletionContext

    def _ctx(completed: tuple[str, ...], current: str) -> Any:
        return PluginCommandCompletionContext(
            command_name="discover",
            arguments=" ".join([*completed, current]).strip(),
            current_token=current,
            completed_tokens=completed,
            agent=SimpleNamespace(name="test"),  # type: ignore[arg-type]
        )

    top = await discover.complete_discover(_ctx((), ""))
    assert [c.value for c in top][0] == "tools"
    assert "--kind" in [c.value for c in top]

    tools_sub = await discover.complete_discover(_ctx(("tools",), ""))
    assert [c.value for c in tools_sub] == ["on", "off", "status"]

    tools_on = await discover.complete_discover(_ctx(("tools",), "o"))
    assert [c.value for c in tools_on] == ["on", "off"]

    kinds = await discover.complete_discover(_ctx(("--kind",), "m"))
    assert [c.value for c in kinds] == ["mcp"]

    feds = await discover.complete_discover(_ctx(("--federation",), ""))
    assert [c.value for c in feds] == ["auto", "referrals", "none"]

@pytest.mark.asyncio
async def test_private_network_interactive_warning_and_model_allowlist(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import socket as _socket

    import yaml as _yaml
    from fast_agent.command_actions import (
        PluginCommandActionContext,
        PluginCommandCompletionContext,
    )
    from fast_agent.config import Settings

    # Simulate split-horizon DNS / VPN (e.g. Tailscale) resolving huggingface.co to 10.0.247.152
    real_getaddrinfo = _socket.getaddrinfo

    def _fake_getaddrinfo(host: str, port: Any, *args: Any, **kwargs: Any):
        if host == "huggingface.co":
            return [(_socket.AF_INET, _socket.SOCK_STREAM, 6, "", ("10.0.247.152", port or 443))]
        if host == "other-internal.corp":
            return [(_socket.AF_INET, _socket.SOCK_STREAM, 6, "", ("10.0.0.9", port or 443))]
        if host == "metadata.internal":
            return [(_socket.AF_INET, _socket.SOCK_STREAM, 6, "", ("169.254.169.254", port or 443))]
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(discover.socket, "getaddrinfo", _fake_getaddrinfo)

    sample_source = discover.DiscoverySource(
        title="Hugging Face ARD",
        kind="ard",
        method="well-known",
        document_url="https://huggingface.co/.well-known/ard.json",
        items=[
            discover.DiscoveryItem(
                name="HF MCP",
                description="Hugging Face MCP Server",
                media_type=discover.MCP_SERVER_MEDIA_TYPE,
                url="https://huggingface.co/mcp",
                data=None,
                digest=None,
                source_kind="ard",
                source_method="well-known",
                document_url="https://huggingface.co/.well-known/ard.json",
            )
        ],
    )

    def _fake_discover_url_sources(url: str, *, allowed_local_origins=None):
        discover._validate_http_target(
            url,
            source_url=url,
            at_connect=True,
            allowed_local_origins=allowed_local_origins,
        )
        return [sample_source]

    monkeypatch.setattr(discover, "_discover_url_sources", _fake_discover_url_sources)

    config_file = tmp_path / "fastagent.config.yaml"
    settings = Settings()
    settings._config_file = str(config_file)

    def _cmd_ctx(arguments: str, *, is_tui: bool = False) -> PluginCommandActionContext:
        return PluginCommandActionContext(
            command_name="discover",
            arguments=arguments,
            agent=SimpleNamespace(name="test"),  # type: ignore[arg-type]
            settings=settings,
            session_cwd=tmp_path,
            is_tui=is_tui,
        )

    # 1. Interactive /discover on a private-IP HTTPS host succeeds with a clear warning
    res = await discover.discover(_cmd_ctx("https://huggingface.co"))
    assert res.markdown is not None
    assert "Warning:" in res.markdown
    assert "10.0.247.152" in res.markdown
    assert "would be blocked" in res.markdown
    assert "/discover allow add https://huggingface.co" in res.markdown
    assert "Hugging Face ARD" in res.markdown

    # 2. TUI picker receives the warning banner too
    captured_notices: list[discover.PrivateOriginNotice | None] = []

    async def _fake_picker_run(self):
        captured_notices.append(self.notice)

    monkeypatch.setattr(discover._SourcePicker, "run_async", _fake_picker_run)
    await discover.discover(_cmd_ctx("https://huggingface.co", is_tui=True))
    assert len(captured_notices) == 1
    assert captured_notices[0] is not None
    assert captured_notices[0].allowlisted is False
    assert "would be blocked" in captured_notices[0].banner_text()

    # 3. Model-facing discover_search is blocked when NOT in allowlist (and explains why)
    model_ctx = SimpleNamespace(settings=settings, config={})
    with pytest.raises(RuntimeError, match="blocked for model-initiated discovery"):
        await discover.discover_search(model_ctx, url="https://huggingface.co")  # type: ignore[arg-type]

    # 4. /discover allow add persists to plugin settings and updates in-memory settings
    add_res = await discover.discover(_cmd_ctx("allow add huggingface.co"))
    assert add_res.markdown is not None
    assert "https://huggingface.co" in add_res.markdown
    persisted = _yaml.safe_load(config_file.read_text(encoding="utf-8"))
    assert persisted["plugins"]["config"]["discover"]["allow_private_origins"] == [
        "https://huggingface.co"
    ]
    assert settings.plugins.config["discover"]["allow_private_origins"] == [
        "https://huggingface.co"
    ]

    # 5. Interactive /discover now shows the allowlisted note instead of the warning
    res_allowed = await discover.discover(_cmd_ctx("https://huggingface.co"))
    assert res_allowed.markdown is not None
    assert "Note:" in res_allowed.markdown
    assert "in your `/discover` allowlist" in res_allowed.markdown
    assert "would be blocked" not in res_allowed.markdown

    # 6. Model-facing discover_search now succeeds for the allowlisted origin
    search_res = await discover.discover_search(model_ctx, url="https://huggingface.co")  # type: ignore[arg-type]
    assert search_res["mode"] == "url"
    assert len(search_res["results"]) == 1

    # 7. Cross-host private pivot and link-local/metadata remain blocked even when allowlisted
    with discover._scoped_private_origins(frozenset({"https://huggingface.co", "https://metadata.internal"})):
        with pytest.raises(RuntimeError, match="different private host"):
            discover._validate_http_target(
                "https://other-internal.corp/card.json",
                source_url="https://huggingface.co/",
                at_connect=True,
            )
        with pytest.raises(RuntimeError, match="non-routable private network"):
            discover._validate_http_target(
                "https://metadata.internal/latest/meta-data/",
                source_url="https://metadata.internal/",
                at_connect=True,
            )

    # 8. Invalid allowlist entries (HTTP, loopback) are rejected
    http_res = await discover.discover(_cmd_ctx("allow add http://huggingface.co"))
    assert http_res.message and "HTTPS" in http_res.message
    local_res = await discover.discover(_cmd_ctx("allow add https://localhost:8443"))
    assert local_res.message and "allow_local" in local_res.message

    # 9. Completer surfaces allow subcommands and allowlisted origins for removal
    def _comp_ctx(completed: tuple[str, ...], current: str) -> PluginCommandCompletionContext:
        return PluginCommandCompletionContext(
            command_name="discover",
            arguments=" ".join([*completed, current]).strip(),
            current_token=current,
            completed_tokens=completed,
            agent=SimpleNamespace(name="test"),  # type: ignore[arg-type]
            settings=settings,
        )

    top_vals = [c.value for c in await discover.complete_discover(_comp_ctx((), ""))]
    assert "allow" in top_vals
    allow_vals = [c.value for c in await discover.complete_discover(_comp_ctx(("allow",), ""))]
    assert allow_vals == ["list", "add", "remove"]
    rm_vals = [c.value for c in await discover.complete_discover(_comp_ctx(("allow", "remove"), ""))]
    assert rm_vals == ["https://huggingface.co"]

    # 10. /discover allow remove deletes from config & blocks model tool calls again
    rm_res = await discover.discover(_cmd_ctx("allow remove https://huggingface.co"))
    assert rm_res.markdown is not None
    assert "Removed `https://huggingface.co`" in rm_res.markdown
    with pytest.raises(RuntimeError, match="blocked for model-initiated discovery"):
        await discover.discover_search(model_ctx, url="https://huggingface.co")  # type: ignore[arg-type]

