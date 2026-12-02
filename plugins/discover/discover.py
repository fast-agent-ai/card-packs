"""Agent Resource Discovery plugin command."""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
from concurrent.futures import ThreadPoolExecutor
import http.client
import io
import ipaddress
import json
import re
import shlex
import shutil
import socket
import ssl
import tarfile
import tempfile
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass, replace
from html.parser import HTMLParser
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal, TypedDict
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urljoin, urlparse, urlsplit, urlunsplit
from urllib.request import (
    HTTPHandler,
    HTTPRedirectHandler,
    HTTPSHandler,
    Request,
    build_opener,
)

from fast_agent.command_actions import (
    PluginCommandActionContext,
    PluginCommandActionResult,
    PluginCommandCompletion,
    PluginCommandCompletionContext,
)
import yaml
from fast_agent.config import MCPServerSettings
from pydantic import Field

if TYPE_CHECKING:
    from fast_agent.plugins.models import PluginToolContext
from fast_agent.marketplace.formatting import iso_utc_now
from fast_agent.skills.direct_sources import is_direct_skill_source
from fast_agent.skills.models import (
    SKILL_NAME_PATTERN,
    SKILL_SOURCE_SCHEMA_VERSION,
    InstalledSkillSource,
)
from fast_agent.skills.provenance import (
    compute_skill_content_fingerprint,
    write_installed_skill_source,
)
from fast_agent.skills.registry import SkillRegistry
from fast_agent.skills.scope import get_manager_directory
from fast_agent.skills.service import install_direct_skill
from fast_agent.ui.picker_theme import build_picker_style
from prompt_toolkit.application import Application
from prompt_toolkit.application.current import get_app_or_none
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.data_structures import Point
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import HSplit, Layout, VSplit, Window
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.layout.margins import ScrollbarMargin
from prompt_toolkit.widgets import Frame

ARD_REGISTRY_URLS = ("https://huggingface-hf-discover.hf.space/search",)
ARD_SERVICE_URL_REWRITES = {
    "https://evalstate-hf-discover.hf.space": "https://huggingface-hf-discover.hf.space",
}
AI_SKILL_MEDIA_TYPE = "application/ai-skill"
MCP_SERVER_MEDIA_TYPE = "application/mcp-server-card+json"
LEGACY_MCP_SERVER_MEDIA_TYPE = "application/mcp-server+json"
A2A_AGENT_CARD_MEDIA_TYPE = "application/a2a-agent-card+json"
LEGACY_A2A_AGENT_CARD_MEDIA_TYPE = "application/agent-card+json"
AI_REGISTRY_MEDIA_TYPE = "application/ai-registry+json"
LEGACY_AI_REGISTRY_MEDIA_TYPE = "application/ai-registry"
AI_CATALOG_MEDIA_TYPE = "application/ai-catalog+json"
LEGACY_AI_CATALOG_MEDIA_TYPE = "application/ai-catalog"
AGENT_SKILLS_MARKDOWN_MEDIA_TYPE = "application/agent-skills+md"
AGENT_SKILLS_ZIP_MEDIA_TYPE = "application/agent-skills+zip"
AGENT_SKILLS_GZIP_MEDIA_TYPE = "application/agent-skills+gzip"
AGENT_SKILLS_JSON_MEDIA_TYPE = "application/agent-skills+json"
AGENT_PLUGINS_ZIP_MEDIA_TYPE = "application/agent-plugins+zip"
AGENT_PLUGINS_GZIP_MEDIA_TYPE = "application/agent-plugins+gzip"
TEXT_MARKDOWN_MEDIA_TYPE = "text/markdown"
AGENT_SKILLS_PROFILE_URN = "urn:air:agent-skills"
AGENT_SKILLS_TEXT_MARKDOWN_PROFILE = 'text/markdown; profile="urn:air:agent-skills"'
AGENT_SKILLS_SCHEMA_URI = "https://schemas.agentskills.io/discovery/0.2.0/schema.json"
MCP_SERVER_CARD_V1_SCHEMA_URI = "https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json"
AGENT_SKILLS_MEDIA_TYPES = {
    AGENT_SKILLS_MARKDOWN_MEDIA_TYPE,
    AGENT_SKILLS_ZIP_MEDIA_TYPE,
    AGENT_SKILLS_GZIP_MEDIA_TYPE,
}
SKILL_ARCHIVE_MEDIA_TYPES = {
    AGENT_SKILLS_ZIP_MEDIA_TYPE,
    AGENT_SKILLS_GZIP_MEDIA_TYPE,
}
ALL_SKILL_MEDIA_TYPES = {
    AI_SKILL_MEDIA_TYPE,
    AGENT_SKILLS_MARKDOWN_MEDIA_TYPE,
    AGENT_SKILLS_ZIP_MEDIA_TYPE,
    AGENT_SKILLS_GZIP_MEDIA_TYPE,
    AGENT_SKILLS_JSON_MEDIA_TYPE,
    TEXT_MARKDOWN_MEDIA_TYPE,
}
MCP_MEDIA_TYPES = {MCP_SERVER_MEDIA_TYPE, LEGACY_MCP_SERVER_MEDIA_TYPE}
A2A_MEDIA_TYPES = {A2A_AGENT_CARD_MEDIA_TYPE, LEGACY_A2A_AGENT_CARD_MEDIA_TYPE}
PLUGIN_MEDIA_TYPES = {AGENT_PLUGINS_ZIP_MEDIA_TYPE, AGENT_PLUGINS_GZIP_MEDIA_TYPE}
CATALOG_MEDIA_TYPES = {AI_CATALOG_MEDIA_TYPE, LEGACY_AI_CATALOG_MEDIA_TYPE}
REGISTRY_MEDIA_TYPES = {AI_REGISTRY_MEDIA_TYPE, LEGACY_AI_REGISTRY_MEDIA_TYPE}
KIND_TO_MEDIA_TYPES: dict[str, tuple[str, ...]] = {
    "mcp": (MCP_SERVER_MEDIA_TYPE,),
    "skill": (
        AGENT_SKILLS_MARKDOWN_MEDIA_TYPE,
        AGENT_SKILLS_TEXT_MARKDOWN_PROFILE,
        AGENT_SKILLS_ZIP_MEDIA_TYPE,
        AGENT_SKILLS_GZIP_MEDIA_TYPE,
        AGENT_SKILLS_JSON_MEDIA_TYPE,
        AI_SKILL_MEDIA_TYPE,
    ),
    "a2a": (A2A_AGENT_CARD_MEDIA_TYPE, LEGACY_A2A_AGENT_CARD_MEDIA_TYPE),
    "plugin": (AGENT_PLUGINS_ZIP_MEDIA_TYPE, AGENT_PLUGINS_GZIP_MEDIA_TYPE),
    "catalog": (AI_CATALOG_MEDIA_TYPE,),
    "registry": (AI_REGISTRY_MEDIA_TYPE,),
}
MAX_SKILL_ARCHIVE_BYTES = 50 * 1024 * 1024
MAX_SKILL_ARCHIVE_UNPACKED_BYTES = 100 * 1024 * 1024
MAX_DOCUMENT_BYTES = 2 * 1024 * 1024
MAX_ERROR_SNIPPET_CHARS = 240
FEDERATION_MODES = {"auto", "referrals", "none"}
SUPPORTED_AI_CATALOG_MAJORS = {0, 1}
SUPPORTED_DIGEST_ALGORITHMS = {"sha256", "sha384", "sha512"}


@dataclass(frozen=True, slots=True)
class SkillAction:
    label: str
    value: str
    enabled: bool = True
    hint: str = ""


@dataclass(frozen=True, slots=True)
class FinderRegistry:
    index: int
    url: str

    @property
    def display_name(self) -> str:
        return self.url.removesuffix("/search").removeprefix("https://").removeprefix("http://")


class UnsupportedSpecVersionError(RuntimeError):
    """Raised when a discovered catalog declares an unsupported major specVersion."""


DOC_MEDIA_TYPES = {
    "text/plain",
    "text/llms.txt",
    "application/json",
    "application/vnd.oai.openapi+json",
}
MAX_DOC_PROMPT_BYTES = 64 * 1024


def _actionable_kind(media_type: str) -> str | None:
    """Return the closed actionable resource kind for routing, or None if not actionable."""
    normalized = _normalize_media_type(media_type)
    if normalized in MCP_MEDIA_TYPES:
        return "mcp"
    if normalized in ALL_SKILL_MEDIA_TYPES:
        return "skill"
    if normalized in CATALOG_MEDIA_TYPES:
        return "catalog"
    if normalized in REGISTRY_MEDIA_TYPES:
        return "registry"
    if normalized in DOC_MEDIA_TYPES:
        return "doc"
    return None


def _media_type_kind(media_type: str) -> str:
    actionable = _actionable_kind(media_type)
    if actionable is not None:
        return actionable
    normalized = _normalize_media_type(media_type)
    if normalized in A2A_MEDIA_TYPES:
        return "a2a"
    if normalized in PLUGIN_MEDIA_TYPES:
        return "plugin"
    return normalized.rsplit("/", 1)[-1][:12] or "unknown"


@dataclass(frozen=True, slots=True)
class DiscoverOptions:
    query: str
    federation: str = "auto"
    follow_referrals: bool = False
    url: str | None = None
    context: tuple[tuple[str, str], ...] = ()
    filters: tuple[tuple[str, tuple[str, ...]], ...] = ()

    @property
    def context_dict(self) -> dict[str, str]:
        return dict(self.context)

    @property
    def filters_dict(self) -> dict[str, list[str]]:
        return {key: list(values) for key, values in self.filters}


@dataclass(frozen=True, slots=True)
class FetchedDocument:
    url: str
    content_type: str
    headers: str
    body: bytes


@dataclass(frozen=True, slots=True)
class DiscoveryItem:
    name: str
    description: str
    media_type: str
    url: str | None
    data: Any
    digest: str | None
    source_kind: str
    source_method: str
    document_url: str
    identifier: str = ""
    version: str | None = None
    expected_skill_name: str | None = None
    has_data: bool = False
    is_search_endpoint: bool = False

    @property
    def kind(self) -> str:
        return _media_type_kind(self.media_type)

    @property
    def action_kind(self) -> str | None:
        return _actionable_kind(self.media_type)


@dataclass(frozen=True, slots=True)
class DiscoverySource:
    title: str
    kind: str
    method: str
    document_url: str
    items: list[DiscoveryItem]


@dataclass(frozen=True, slots=True)
class PrivateOriginNotice:
    origin: str
    ip: str
    allowlisted: bool

    def markdown_notice(self) -> str:
        if self.allowlisted:
            return (
                f"> **Note:** `{self.origin}` resolved to a private network IP (`{self.ip}`). "
                "This origin is in your `/discover` allowlist, so both interactive and model "
                "tool calls are permitted."
            )
        return (
            f"> **Warning:** `{self.origin}` resolved to a private network IP (`{self.ip}`), "
            "such as a VPN or split-horizon DNS address. Allowed for interactive `/discover`, "
            "but model tool calls would be blocked. "
            f"Run `/discover allow add {self.origin}` to allowlist it."
        )

    def banner_text(self) -> str:
        if self.allowlisted:
            return (
                f"ℹ Private IP ({self.ip}) for {self.origin} — "
                "in /discover allowlist (allowed for interactive and model tool calls)."
            )
        return (
            f"⚠ Private IP ({self.ip}) for {self.origin} — "
            "allowed interactively; model tool calls would be blocked. "
            f"Run /discover allow add {self.origin} to allowlist."
        )


@dataclass(frozen=True, slots=True)
class FinderResult:
    index: int
    identifier: str
    display_name: str
    media_type: str
    description: str
    score: float
    url: str | None
    data: Any
    metadata: dict[str, Any] | None
    source: str | None
    digest: str | None = None
    version: str | None = None
    is_referral: bool = False
    fetch_origin: str | None = None
    expected_skill_name: str | None = None
    has_data: bool = False

    @property
    def kind(self) -> str:
        return _media_type_kind(self.media_type)

    @property
    def action_kind(self) -> str | None:
        return _actionable_kind(self.media_type)


async def _handle_discover_tools_command(
    ctx: PluginCommandActionContext,
    tokens: list[str],
) -> PluginCommandActionResult:
    if ctx.runtime is None:
        return PluginCommandActionResult(message="Runtime plugin tool toggling is not available.")
    if len(tokens) > 2:
        return PluginCommandActionResult(message="Usage: /discover tools [on|off|status]")

    action = tokens[1].lower() if len(tokens) == 2 else "status"
    try:
        if action in {"status", "show"}:
            state = await ctx.runtime.get_plugin_tools_state(plugin_name="discover")
        elif action in {"on", "enable", "true"}:
            state = await ctx.runtime.set_plugin_tools_enabled(
                plugin_name="discover",
                enabled=True,
            )
        elif action in {"off", "disable", "false"}:
            state = await ctx.runtime.set_plugin_tools_enabled(
                plugin_name="discover",
                enabled=False,
            )
        else:
            return PluginCommandActionResult(message="Usage: /discover tools [on|off|status]")
    except (RuntimeError, ValueError, OSError) as exc:
        return PluginCommandActionResult(message=f"Failed to update discover tools: {exc}")

    status_label = "enabled" if state.enabled else "disabled"
    lines = [f"### Discover model tools: `{status_label}`"]
    if state.enabled and state.tool_names:
        tools_list = ", ".join(f"`{name}`" for name in state.tool_names)
        lines.extend(["", f"**Active tools:** {tools_list}"])
    elif not state.enabled:
        lines.extend(["", "Model tools are removed from context. Run `/discover tools on` to expose them."])
    if state.config_path is not None:
        lines.extend(["", f"*Persisted in `{state.config_path}`.*"])
    elif state.enabled:
        lines.extend(["", "*Run `/discover tools off` to remove them from context.*"])
    return PluginCommandActionResult(
        message=f"Discover tools {status_label}.",
        markdown="\n".join(lines),
    )


_DISCOVER_FLAG_COMPLETIONS: tuple[tuple[str, str], ...] = (
    ("--kind", "Filter by resource kind (mcp|skill|a2a|plugin|catalog|registry)"),
    ("--federation", "Federation mode (auto|referrals|none)"),
    ("--follow-referrals", "Automatically follow registry referrals"),
    ("--tag", "Filter by ARD tag"),
    ("--publisher", "Filter by publisher domain"),
    ("--capability", "Filter by capability"),
    ("--type", "Filter by media type"),
    ("--filter", "Custom ARD filter (key=value)"),
    ("--context", "JSON-LD namespace prefix (prefix=uri)"),
)

_DISCOVER_TOOLS_COMPLETIONS: tuple[tuple[str, str], ...] = (
    ("on", "Enable discover model tools and persist setting"),
    ("off", "Disable discover model tools and persist setting"),
    ("status", "Show current discover model tools state"),
)

_DISCOVER_ALLOW_COMPLETIONS: tuple[tuple[str, str], ...] = (
    ("list", "Show private origins allowlisted for model discovery"),
    ("add", "Allowlist a private HTTPS origin for model discovery"),
    ("remove", "Remove a private origin from the model discovery allowlist"),
)


def _resolve_discover_config_path(ctx: PluginCommandActionContext) -> Path | None:
    settings = ctx.settings
    if settings is None:
        return None
    config_file = getattr(settings, "_config_file", None)
    try:
        from fast_agent.config import PREFERRED_CONFIG_FILENAME, find_config_in_directory
        from fast_agent.paths import resolve_home_paths
        from fast_agent.plugins.configuration import enabled_plugins_by_scope
    except ImportError:
        return Path(config_file) if config_file else None

    project_config = (
        Path(config_file)
        if config_file
        else resolve_home_paths(settings, cwd=ctx.session_cwd).root / PREFERRED_CONFIG_FILENAME
    )
    try:
        _home_enabled, project_enabled = enabled_plugins_by_scope(settings)
        in_project = "discover" in project_enabled
    except Exception:
        in_project = False

    global_home_raw = getattr(settings, "_fast_agent_global_plugin_home", None)
    if (
        not in_project
        and isinstance(global_home_raw, str)
        and global_home_raw.strip()
        and not _config_file_has_discover_config(project_config)
    ):
        global_home = Path(global_home_raw).expanduser()
        return find_config_in_directory(global_home) or (global_home / PREFERRED_CONFIG_FILENAME)
    return project_config


def _config_file_has_discover_config(path: Path) -> bool:
    if not path.exists():
        return False
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return False
    if not isinstance(data, dict):
        return False
    plugins = data.get("plugins")
    if not isinstance(plugins, dict):
        return False
    config = plugins.get("config")
    return isinstance(config, dict) and "discover" in config


def _persist_private_origins_allowlist(
    ctx: PluginCommandActionContext,
    origins: list[str],
) -> Path | None:
    if ctx.settings is not None:
        discover_cfg = ctx.settings.plugins.config.get("discover")
        if not isinstance(discover_cfg, dict):
            discover_cfg = {}
            ctx.settings.plugins.config["discover"] = discover_cfg
        discover_cfg["allow_private_origins"] = list(origins)

    target_path = _resolve_discover_config_path(ctx)
    if target_path is None:
        return None
    data: dict[str, Any] = {}
    if target_path.exists():
        loaded = yaml.safe_load(target_path.read_text(encoding="utf-8")) or {}
        if isinstance(loaded, dict):
            data = loaded
    plugins = data.get("plugins")
    if not isinstance(plugins, dict):
        plugins = {}
    config_map = plugins.get("config")
    if not isinstance(config_map, dict):
        config_map = {}
    discover_cfg = config_map.get("discover")
    if not isinstance(discover_cfg, dict):
        discover_cfg = {}
    if origins:
        discover_cfg["allow_private_origins"] = list(origins)
    else:
        discover_cfg.pop("allow_private_origins", None)
    config_map["discover"] = discover_cfg
    plugins["config"] = config_map
    data["plugins"] = plugins
    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return target_path


async def _handle_discover_allow_command(
    ctx: PluginCommandActionContext,
    tokens: list[str],
) -> PluginCommandActionResult:
    usage = "Usage: /discover allow [list | add <url-or-host> | remove <url-or-host>]"
    action = tokens[1].lower() if len(tokens) >= 2 else "list"
    current = sorted(_command_allowed_private_origins(ctx))

    if action in {"list", "status", "show"}:
        if len(tokens) > 2:
            return PluginCommandActionResult(message=usage)
        lines = ["### Discover private-network allowlist"]
        if current:
            lines.extend(["", "Model-facing discovery tools may access these private HTTPS origins:"])
            lines.extend(f"- `{origin}`" for origin in current)
        else:
            lines.extend(
                [
                    "",
                    "No private origins are currently allowlisted.",
                    "",
                    "Interactive `/discover <url>` permits VPN/split-DNS HTTPS hosts with a warning, "
                    "while model tool calls block them unless allowlisted with "
                    "`/discover allow add <url-or-host>`.",
                ]
            )
        return PluginCommandActionResult(
            message=f"Discover private allowlist: {len(current)} origin(s).",
            markdown="\n".join(lines),
        )

    if action == "add":
        if len(tokens) != 3:
            return PluginCommandActionResult(message="Usage: /discover allow add <url-or-host>")
        try:
            origin = _normalize_private_origin(tokens[2])
        except ValueError as exc:
            return PluginCommandActionResult(message=f"Invalid private origin: {exc}")
        already_present = origin in current
        updated = sorted(set(current) | {origin})
        try:
            config_path = _persist_private_origins_allowlist(ctx, updated)
        except OSError as exc:
            return PluginCommandActionResult(message=f"Failed to save allowlist: {exc}")
        lines = [
            f"### Allowlisted `{origin}`" if not already_present else f"### `{origin}` is already allowlisted",
            "",
            "Both interactive `/discover` and model tool calls may now access this private HTTPS origin.",
        ]
        if config_path is not None:
            lines.extend(["", f"*Persisted in `{config_path}`.*"])
        return PluginCommandActionResult(
            message=f"Allowlisted {origin} for discover.",
            markdown="\n".join(lines),
        )

    if action in {"remove", "rm", "del", "delete"}:
        if len(tokens) != 3:
            return PluginCommandActionResult(message="Usage: /discover allow remove <url-or-host>")
        try:
            origin = _normalize_private_origin(tokens[2])
        except ValueError as exc:
            return PluginCommandActionResult(message=f"Invalid private origin: {exc}")
        if origin not in current:
            return PluginCommandActionResult(
                message=f"Origin `{origin}` is not in the discover private allowlist."
            )
        updated = [entry for entry in current if entry != origin]
        try:
            config_path = _persist_private_origins_allowlist(ctx, updated)
        except OSError as exc:
            return PluginCommandActionResult(message=f"Failed to save allowlist: {exc}")
        lines = [
            f"### Removed `{origin}` from allowlist",
            "",
            "Model tool calls to this private HTTPS origin will now be blocked.",
        ]
        if config_path is not None:
            lines.extend(["", f"*Persisted in `{config_path}`.*"])
        return PluginCommandActionResult(
            message=f"Removed {origin} from discover allowlist.",
            markdown="\n".join(lines),
        )

    return PluginCommandActionResult(message=usage)


async def complete_discover(
    ctx: PluginCommandCompletionContext,
) -> list[PluginCommandCompletion]:
    """Provide interactive argument completions for `/discover`."""
    prefix = ctx.current_token.casefold()
    completed = ctx.completed_tokens

    if not completed:
        options = [
            ("tools", "Manage discover model tools (on|off|status)"),
            ("allow", "Manage private-network origin allowlist (list|add|remove)"),
            *_DISCOVER_FLAG_COMPLETIONS,
        ]
        return [
            PluginCommandCompletion(value=val, detail=detail)
            for val, detail in options
            if val.casefold().startswith(prefix)
        ]

    if completed[0].casefold() == "tools":
        if len(completed) == 1:
            return [
                PluginCommandCompletion(value=val, detail=detail)
                for val, detail in _DISCOVER_TOOLS_COMPLETIONS
                if val.casefold().startswith(prefix)
            ]
        return []

    if completed[0].casefold() == "allow":
        if len(completed) == 1:
            return [
                PluginCommandCompletion(value=val, detail=detail)
                for val, detail in _DISCOVER_ALLOW_COMPLETIONS
                if val.casefold().startswith(prefix)
            ]
        if len(completed) == 2 and completed[1].casefold() in {"remove", "rm", "del", "delete"}:
            return [
                PluginCommandCompletion(value=origin, detail="Allowlisted private origin")
                for origin in sorted(_command_allowed_private_origins(ctx))
                if origin.casefold().startswith(prefix)
            ]
        return []

    prev = completed[-1].casefold()
    if prev == "--kind":
        return [
            PluginCommandCompletion(value=kind)
            for kind in ("mcp", "skill", "a2a", "plugin", "catalog", "registry")
            if kind.startswith(prefix)
        ]
    if prev == "--federation":
        return [
            PluginCommandCompletion(value=mode)
            for mode in ("auto", "referrals", "none")
            if mode.startswith(prefix)
        ]

    if not prefix or prefix.startswith("-"):
        return [
            PluginCommandCompletion(value=val, detail=detail)
            for val, detail in _DISCOVER_FLAG_COMPLETIONS
            if val.casefold().startswith(prefix)
        ]
    return []


async def discover(ctx: PluginCommandActionContext) -> PluginCommandActionResult:
    """Search Agent Resource Discovery and interactively apply one selected result."""
    raw_args = (ctx.arguments or "").strip()
    if raw_args:
        try:
            leading_tokens = shlex.split(raw_args)
        except ValueError:
            leading_tokens = []
        if leading_tokens and leading_tokens[0].lower() == "tools":
            return await _handle_discover_tools_command(ctx, leading_tokens)
        if leading_tokens and leading_tokens[0].lower() == "allow":
            return await _handle_discover_allow_command(ctx, leading_tokens)
    if not raw_args and ctx.is_tui:
        options = DiscoverOptions(query="")
    else:
        try:
            options = _parse_discover_arguments(ctx.arguments)
        except ValueError as exc:
            return PluginCommandActionResult(message=str(exc))

    if options.url is not None:
        return await _discover_url(ctx, options)

    if not _configured_registry_urls(ctx):
        return PluginCommandActionResult(
            message="No ARD registries configured (include_default_urls is false)."
        )

    try:
        registry_url = await _select_registry(ctx)
    except KeyboardInterrupt:
        return PluginCommandActionResult()

    if registry_url is None:
        return PluginCommandActionResult()

    query = options.query
    if not query and ctx.is_tui:
        prompted = await _prompt_registry_query(
            title="ARD Registry",
            url=registry_url,
            options=options,
        )
        if prompted is None:
            return PluginCommandActionResult()
        query, options = prompted

    return await _run_registry_navigation(
        ctx,
        registry_url=registry_url,
        query=query,
        options=options,
    )


def _take_option_value(tokens: list[str], index: int, flag: str) -> tuple[str, int]:
    token = tokens[index]
    prefix = f"{flag}="
    if token.startswith(prefix):
        value = token[len(prefix) :].strip()
        if not value:
            raise ValueError(f"{flag} requires a value")
        return value, index + 1
    if index + 1 >= len(tokens):
        raise ValueError(f"{flag} requires a value")
    value = tokens[index + 1].strip()
    if not value:
        raise ValueError(f"{flag} requires a value")
    return value, index + 2


def _add_filter_value(filters: dict[str, list[str]], key: str, value: str) -> None:
    bucket = filters.setdefault(key, [])
    if value not in bucket:
        bucket.append(value)


def _build_ard_filters(
    *,
    kind: str | None = None,
    media_type: str | None = None,
    publisher: str | None = None,
    tags: list[str] | None = None,
    capabilities: list[str] | None = None,
    extra: dict[str, list[str]] | None = None,
) -> dict[str, list[str]]:
    merged: dict[str, list[str]] = {}
    if extra:
        for key, vals in extra.items():
            for val in vals:
                _add_filter_value(merged, key, val)
    if kind:
        kind_key = kind.strip().lower()
        mts = KIND_TO_MEDIA_TYPES.get(kind_key)
        if mts is None:
            valid = ", ".join(sorted(KIND_TO_MEDIA_TYPES))
            raise ValueError(f"kind must be one of: {valid}")
        for mt in mts:
            _add_filter_value(merged, "type", mt)
    if media_type and media_type.strip():
        _add_filter_value(merged, "type", media_type.strip())
    if publisher and publisher.strip():
        _add_filter_value(merged, "publisher", publisher.strip())
    if tags:
        for tag in tags:
            if tag.strip():
                _add_filter_value(merged, "tags", tag.strip())
    if capabilities:
        for cap in capabilities:
            if cap.strip():
                _add_filter_value(merged, "capabilities", cap.strip())
    return merged


def _parse_discover_arguments(arguments: str) -> DiscoverOptions:
    tokens = shlex.split(arguments)
    federation = "auto"
    follow_referrals = False
    context: dict[str, str] = {}
    filters: dict[str, list[str]] = {}
    query_parts: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--follow-referrals":
            follow_referrals = True
            index += 1
            continue
        if token == "--no-follow-referrals":
            follow_referrals = False
            index += 1
            continue
        if token == "--federation" or token.startswith("--federation="):
            value, index = _take_option_value(tokens, index, "--federation")
            federation = value.lower()
            if federation not in FEDERATION_MODES:
                raise ValueError("federation must be one of: auto, referrals, none")
            continue
        if token == "--kind" or token.startswith("--kind="):
            value, index = _take_option_value(tokens, index, "--kind")
            filters = _build_ard_filters(kind=value, extra=filters)
            continue
        if token == "--type" or token.startswith("--type="):
            value, index = _take_option_value(tokens, index, "--type")
            filters = _build_ard_filters(media_type=value, extra=filters)
            continue
        if token == "--publisher" or token.startswith("--publisher="):
            value, index = _take_option_value(tokens, index, "--publisher")
            filters = _build_ard_filters(publisher=value, extra=filters)
            continue
        if token == "--tag" or token.startswith("--tag="):
            value, index = _take_option_value(tokens, index, "--tag")
            filters = _build_ard_filters(tags=[value], extra=filters)
            continue
        if token == "--capability" or token.startswith("--capability="):
            value, index = _take_option_value(tokens, index, "--capability")
            filters = _build_ard_filters(capabilities=[value], extra=filters)
            continue
        if token == "--context" or token.startswith("--context="):
            value, index = _take_option_value(tokens, index, "--context")
            prefix_key, sep, iri = value.partition("=")
            if not sep or not prefix_key.strip() or not iri.strip():
                raise ValueError("--context must be in prefix=iri format")
            context[prefix_key.strip()] = iri.strip()
            continue
        if token == "--filter" or token.startswith("--filter="):
            value, index = _take_option_value(tokens, index, "--filter")
            filter_key, sep, filter_val = value.partition("=")
            if not sep or not filter_key.strip() or not filter_val.strip():
                raise ValueError("--filter must be in key=value format")
            _add_filter_value(filters, filter_key.strip(), filter_val.strip())
            continue
        query_parts.append(token)
        index += 1

    query = " ".join(query_parts).strip()
    url = (
        _normalize_discovery_url(query_parts[0])
        if query_parts and _is_url_or_bare_domain(query_parts[0])
        else None
    )
    if url is not None:
        query = " ".join(query_parts[1:]).strip()
    elif not query:
        raise ValueError(_discover_usage())
    if follow_referrals and federation == "none":
        federation = "referrals"
    return DiscoverOptions(
        query=query,
        federation=federation,
        follow_referrals=follow_referrals,
        url=url,
        context=tuple(context.items()),
        filters=tuple((k, tuple(v)) for k, v in filters.items()),
    )


def _discover_usage() -> str:
    return (
        "Usage: /discover [--federation none|auto|referrals] [--follow-referrals] "
        "[--kind mcp|skill|a2a|plugin|catalog|registry] [--type <media-type>] "
        "[--publisher <fqdn>] [--tag <tag>] [--capability <cap>] "
        "[--context <prefix=iri>] [--filter <key=value>] <thing you need>\n"
        "   or: /discover <http(s) URL> [registry query]"
    )


_BARE_DOMAIN_PATTERN = re.compile(
    r"^(?:localhost|[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
    r"(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)+)(?::\d{1,5})?(?:/\S*)?$"
)


def _is_absolute_http_url(value: str) -> bool:
    parsed = urlsplit(value)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _is_url_or_bare_domain(value: str) -> bool:
    if _is_absolute_http_url(value):
        return True
    if "://" in value or any(ch.isspace() for ch in value):
        return False
    return _BARE_DOMAIN_PATTERN.fullmatch(value) is not None


async def _discover_url(
    ctx: PluginCommandActionContext, options: DiscoverOptions
) -> PluginCommandActionResult:
    assert options.url is not None
    allowed_local = _command_allowed_local_origins(ctx, explicit_url=options.url)
    configured_private = _command_allowed_private_origins(ctx)
    normalized_url = _normalize_discovery_url(options.url)
    private_notice = await asyncio.to_thread(
        _inspect_private_origin_notice,
        normalized_url,
        configured_private,
    )
    effective_private = (
        configured_private | {private_notice.origin}
        if private_notice is not None
        else configured_private
    )
    try:
        with _scoped_private_origins(effective_private):
            sources = await asyncio.to_thread(
                _discover_url_sources,
                options.url,
                allowed_local_origins=allowed_local,
            )
    except (RuntimeError, ValueError, OSError) as exc:
        return PluginCommandActionResult(message=f"URL discovery failed: {exc}")
    if not sources:
        if private_notice is not None:
            return PluginCommandActionResult(
                message=f"No discoverable resources at: {options.url}",
                markdown=(
                    f"{private_notice.markdown_notice()}\n\n"
                    f"No discoverable resources at: `{options.url}`."
                ),
            )
        return PluginCommandActionResult(message=f"No discoverable resources at: {options.url}")
    if not ctx.is_tui:
        return PluginCommandActionResult(
            markdown=_render_sources_markdown(options.url, sources, notice=private_notice)
        )
    with _scoped_private_origins(effective_private):
        return await _navigate_sources(
            ctx,
            options,
            sources,
            allowed_local_origins=allowed_local,
            private_notice=private_notice,
        )


async def _navigate_sources(
    ctx: PluginCommandActionContext,
    options: DiscoverOptions,
    sources: list[DiscoverySource],
    *,
    allowed_local_origins: frozenset[str] | None = None,
    private_notice: PrivateOriginNotice | None = None,
) -> PluginCommandActionResult:
    effective_local = (
        allowed_local_origins
        if allowed_local_origins is not None
        else _command_allowed_local_origins(ctx, explicit_url=options.url)
    )
    while True:
        source = await _SourcePicker(sources, notice=private_notice).run_async()
        if source is None:
            return PluginCommandActionResult()
        result = await _navigate_source(
            ctx,
            options,
            source,
            allowed_local_origins=effective_local,
            private_notice=private_notice,
        )
        if result is not None:
            return result


async def _navigate_source(
    ctx: PluginCommandActionContext,
    options: DiscoverOptions,
    source: DiscoverySource,
    *,
    allowed_local_origins: frozenset[str] | None = None,
    private_notice: PrivateOriginNotice | None = None,
) -> PluginCommandActionResult | None:
    effective_local = (
        allowed_local_origins
        if allowed_local_origins is not None
        else _command_allowed_local_origins(ctx, explicit_url=options.url)
    )
    levels: list[DiscoverySource] = [source]
    while levels:
        current = levels[-1]
        choice = await _DiscoveryPicker(
            current,
            breadcrumb=tuple(level.title for level in levels),
            notice=private_notice,
        ).run_async()
        if choice == "back":
            levels.pop()
            continue
        if choice is None:
            return PluginCommandActionResult()
        assert isinstance(choice, DiscoveryItem)
        if choice.action_kind == "catalog":
            if len(levels) >= 5:
                return PluginCommandActionResult(
                    message="AI Catalog nesting is limited to four levels."
                )
            try:
                if choice.data is not None:
                    if not isinstance(choice.data, dict):
                        raise RuntimeError("Nested AI Catalog data must be a JSON object.")
                    _reject_inline_digest(choice.digest)
                    nested = _catalog_source_from_payload(
                        choice.data,
                        document_url=f"{choice.document_url}#{choice.name}",
                        parent=choice,
                        allowed_local_origins=effective_local,
                    )
                elif choice.url is not None:
                    nested = await asyncio.to_thread(
                        _fetch_nested_catalog_source,
                        choice,
                        allowed_local_origins=effective_local,
                    )
                else:
                    return PluginCommandActionResult(
                        message="Nested AI Catalog requires data or a URL."
                    )
            except (RuntimeError, ValueError, OSError) as exc:
                return PluginCommandActionResult(message=f"Failed to load AI Catalog: {exc}")
            if nested.document_url in {level.document_url for level in levels}:
                return PluginCommandActionResult(
                    message=f"AI Catalog already visited: {nested.document_url}"
                )
            levels.append(nested)
            continue
        if choice.action_kind == "registry":
            query = options.query
            effective_options = options
            if not query:
                prompted = await _prompt_registry_query(
                    title=choice.name,
                    url=choice.url,
                    options=options,
                )
                if prompted is None:
                    continue
                query, effective_options = prompted
            return await _navigate_url_registry(
                ctx,
                choice,
                query,
                effective_options,
                allowed_local_origins=effective_local,
            )
        if choice.action_kind == "mcp":
            return await _handle_mcp_result(
                ctx,
                _item_result(choice),
                allowed_local_origins=effective_local,
            )
        if choice.url is not None and _normalize_media_type(choice.media_type) in {
            AGENT_SKILLS_JSON_MEDIA_TYPE,
            "application/json",
        }:
            nested_skills = await asyncio.to_thread(
                _try_fetch_nested_skills_source,
                choice,
                allowed_local_origins=effective_local,
            )
            if nested_skills is not None:
                if nested_skills.document_url in {level.document_url for level in levels}:
                    return PluginCommandActionResult(
                        message=f"Agent Skills index already visited: {nested_skills.document_url}"
                    )
                levels.append(nested_skills)
                continue
        if choice.action_kind == "skill":
            return await _handle_skill_result(
                ctx,
                options.query,
                _item_result(choice),
                allowed_local_origins=effective_local,
            )
        if choice.action_kind == "doc":
            return await _handle_doc_result(
                options.query,
                choice,
                allowed_local_origins=effective_local,
            )
        return PluginCommandActionResult(
            message=f"Selected resource has unsupported media type: {choice.media_type}"
        )
    return None


_REGISTRY_QUERY_KINDS: tuple[str | None, ...] = (
    None,
    "mcp",
    "skill",
    "a2a",
    "plugin",
    "catalog",
    "registry",
)


class _RegistryQueryPicker:
    def __init__(
        self,
        *,
        title: str = "ARD Registry",
        url: str | None = None,
        initial_query: str = "",
        initial_kind: str | None = None,
    ) -> None:
        self.title = title
        self.url = url
        self.kind_index = (
            _REGISTRY_QUERY_KINDS.index(initial_kind)
            if initial_kind in _REGISTRY_QUERY_KINDS
            else 0
        )
        self.buffer = Buffer(
            document=None,
            multiline=False,
        )
        if initial_query:
            self.buffer.text = initial_query
            self.buffer.cursor_position = len(initial_query)
        self.error_text = ""

        header_lines = 2 if url else 1
        header = Window(
            FormattedTextControl(self._render_header),
            height=Dimension.exact(header_lines),
        )
        kind_bar = Window(
            FormattedTextControl(self._render_kinds),
            height=Dimension.exact(1),
        )
        input_row = VSplit(
            [
                Window(
                    FormattedTextControl(lambda: [("bold ansicyan", "Query ❯ ")]),
                    width=Dimension.exact(8),
                    height=Dimension.exact(1),
                ),
                Window(
                    BufferControl(buffer=self.buffer),
                    height=Dimension.exact(1),
                ),
            ]
        )
        footer = Window(
            FormattedTextControl(self._render_footer),
            height=Dimension.exact(1),
        )
        self.app: Application[tuple[str, str | None] | None] = Application(
            layout=Layout(
                Frame(
                    HSplit([header, kind_bar, input_row, footer]),
                    title=f"Search registry · {title}",
                ),
                focused_element=input_row.children[1],
            ),
            key_bindings=self._bindings(),
            style=build_picker_style(),
            full_screen=False,
            erase_when_done=True,
        )

    @property
    def selected_kind(self) -> str | None:
        return _REGISTRY_QUERY_KINDS[self.kind_index]

    def _render_header(self) -> list[tuple[str, str]]:
        fragments: list[tuple[str, str]] = [("bold ansiblue", self.title)]
        if self.url:
            fragments.append(("class:muted", f"\n{_display_url(self.url)}"))
        return fragments

    def _render_kinds(self) -> list[tuple[str, str]]:
        fragments: list[tuple[str, str]] = [("class:muted", "Kind:  ")]
        for idx, kind in enumerate(_REGISTRY_QUERY_KINDS):
            label = kind or "all"
            if idx == self.kind_index:
                fragments.append(("reverse bold ansicyan", f" {label} "))
            else:
                fragments.append(("class:muted", f" {label} "))
            fragments.append(("", " "))
        return fragments

    def _render_footer(self) -> list[tuple[str, str]]:
        if self.error_text:
            return [
                ("ansired", self.error_text),
                ("class:muted", " · Tab/↑/↓ kind · Enter search · Esc back"),
            ]
        return [
            ("class:muted", "Keys: type query · Tab/↑/↓ kind · Enter search · Esc back")
        ]

    def _bindings(self) -> KeyBindings:
        kb = KeyBindings()

        @kb.add("tab")
        @kb.add("down")
        def _next_kind(event) -> None:
            self.kind_index = (self.kind_index + 1) % len(_REGISTRY_QUERY_KINDS)
            self.error_text = ""
            event.app.invalidate()

        @kb.add("s-tab")
        @kb.add("up")
        def _prev_kind(event) -> None:
            self.kind_index = (self.kind_index - 1) % len(_REGISTRY_QUERY_KINDS)
            self.error_text = ""
            event.app.invalidate()

        @kb.add("enter")
        def _submit(event) -> None:
            text = self.buffer.text.strip()
            if not text:
                self.error_text = "Enter a search query"
                event.app.invalidate()
                return
            event.app.exit(result=(text, self.selected_kind))

        @kb.add("escape")
        @kb.add("c-c")
        def _cancel(event) -> None:
            event.app.exit(result=None)

        return kb

    async def run_async(self) -> tuple[str, str | None] | None:
        return await self.app.run_async()


async def _prompt_registry_query(
    *,
    title: str = "ARD Registry",
    url: str | None = None,
    options: DiscoverOptions | None = None,
) -> tuple[str, DiscoverOptions] | None:
    base_options = options or DiscoverOptions(query="")
    try:
        result = await _RegistryQueryPicker(
            title=title,
            url=url,
            initial_query=base_options.query,
        ).run_async()
    except KeyboardInterrupt:
        return None
    if result is None:
        return None
    query, selected_kind = result
    merged_filters = _build_ard_filters(
        kind=selected_kind,
        extra=base_options.filters_dict,
    )
    updated = DiscoverOptions(
        query=query,
        federation=base_options.federation,
        follow_referrals=base_options.follow_referrals,
        url=base_options.url,
        context=base_options.context,
        filters=tuple((k, tuple(v)) for k, v in merged_filters.items()),
    )
    return query, updated


async def _navigate_url_registry(
    ctx: PluginCommandActionContext,
    item: DiscoveryItem,
    query: str,
    options: DiscoverOptions,
    *,
    allowed_local_origins: frozenset[str] | None = None,
) -> PluginCommandActionResult:
    if item.url is None:
        return PluginCommandActionResult(message="Registry entry did not include a search URL.")
    registry_url = item.url if item.is_search_endpoint else _registry_base_search_url(item.url)
    return await _run_registry_navigation(
        ctx,
        registry_url=registry_url,
        query=query,
        options=options,
        allowed_local_origins=allowed_local_origins,
    )


async def _run_registry_navigation(
    ctx: PluginCommandActionContext,
    *,
    registry_url: str,
    query: str,
    options: DiscoverOptions,
    allowed_local_origins: frozenset[str] | None = None,
) -> PluginCommandActionResult:
    effective_local = (
        allowed_local_origins
        if allowed_local_origins is not None
        else _command_allowed_local_origins(ctx, explicit_url=registry_url)
    )
    visited = {registry_url}
    try:
        while True:
            is_first = len(visited) == 1
            results, referrals, warnings = await _search_ard_split(
                registry_url,
                query,
                federation=options.federation if is_first else "none",
                follow_referrals=options.follow_referrals if is_first else False,
                context=options.context_dict or None,
                filters=options.filters_dict or None,
                allowed_local_origins=effective_local,
            )
            combined = results if (is_first and options.follow_referrals) else [*results, *referrals]
            if not combined:
                msg = (
                    f"No Agent Resource Discovery results for: {query}"
                    if is_first
                    else f"No Agent Resource Discovery results in registry: {registry_url}"
                )
                if warnings:
                    msg += "\n\nWarnings:\n" + "\n".join(f"- {w}" for w in warnings)
                return PluginCommandActionResult(message=msg)
            if not ctx.is_tui:
                return PluginCommandActionResult(
                    markdown=_render_results_markdown(query, combined, warnings=warnings)
                )
            selected = await _select_result(query, combined, warnings=warnings)
            if selected is None:
                return PluginCommandActionResult()
            if selected.action_kind != "registry":
                break
            nested_url = _registry_result_search_url(
                selected,
                source_url=selected.fetch_origin or registry_url,
                allowed_local_origins=effective_local,
            )
            if nested_url is None:
                return PluginCommandActionResult(
                    message="Selected registry did not include a search URL."
                )
            if nested_url in visited:
                return PluginCommandActionResult(message=f"Registry already visited: {nested_url}")
            visited.add(nested_url)
            registry_url = nested_url
    except KeyboardInterrupt:
        return PluginCommandActionResult()
    except (RuntimeError, ValueError, OSError) as exc:
        return PluginCommandActionResult(message=f"Agent Resource Discovery search failed: {exc}")

    if selected.action_kind == "mcp":
        return await _handle_mcp_result(ctx, selected, allowed_local_origins=effective_local)
    if selected.action_kind == "skill":
        return await _handle_skill_result(ctx, query, selected, allowed_local_origins=effective_local)
    return PluginCommandActionResult(
        message=f"Selected result has unsupported media type: {selected.media_type}"
    )


def _normalize_discovery_url(value: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError("URL must not be empty.")
    if "://" not in stripped:
        stripped = f"https://{stripped}"
    return stripped


def _fetch_nested_catalog_source(
    choice: DiscoveryItem,
    *,
    allowed_local_origins: frozenset[str] | None = None,
) -> DiscoverySource:
    assert choice.url is not None
    doc = _fetch_document(
        choice.url,
        source_url=choice.document_url,
        allowed_local_origins=allowed_local_origins,
    )
    _verify_artifact_digest(doc.body, choice.digest)
    return _catalog_source(doc, choice, allowed_local_origins=allowed_local_origins)


def _try_fetch_nested_skills_source(
    choice: DiscoveryItem,
    *,
    allowed_local_origins: frozenset[str] | None = None,
) -> DiscoverySource | None:
    if choice.url is None:
        return None
    try:
        doc = _fetch_document(
            choice.url,
            source_url=choice.document_url,
            allowed_local_origins=allowed_local_origins,
        )
        _verify_artifact_digest(doc.body, choice.digest)
        return _agent_skills_source(
            doc,
            method="catalog",
            allowed_local_origins=allowed_local_origins,
        )
    except (RuntimeError, ValueError, OSError):
        return None


def _probe_streamable_http_server_card(
    url: str,
    *,
    allowed_local_origins: frozenset[str],
) -> DiscoverySource | None:
    parsed = urlparse(url)
    clean_path = parsed.path.rstrip("/")
    if not clean_path or clean_path.endswith("/server-card"):
        return None
    card_url = f"{url.rstrip('/')}/server-card"
    try:
        card_doc = _fetch_optional(
            card_url,
            source_url=url,
            allowed_local_origins=allowed_local_origins,
            accept=MCP_SERVER_MEDIA_TYPE,
        )
    except RuntimeError:
        return None
    if card_doc is None:
        return None
    direct = _direct_source(card_doc, allowed_local_origins=allowed_local_origins)
    if direct is not None and direct.kind == "MCP Server Card":
        return direct
    return None


def _discover_url_sources(
    url: str,
    *,
    allowed_local_origins: frozenset[str] | None = None,
) -> list[DiscoverySource]:
    dns_cache_token = _PARSE_DNS_CACHE.set({})
    try:
        return _discover_url_sources_impl(
            url,
            allowed_local_origins=allowed_local_origins,
        )
    finally:
        _PARSE_DNS_CACHE.reset(dns_cache_token)


def _discover_url_sources_impl(
    url: str,
    *,
    allowed_local_origins: frozenset[str] | None = None,
) -> list[DiscoverySource]:
    url = _normalize_discovery_url(url)
    # Explicit root URL supplied by the caller authorizes that exact loopback origin if local
    effective_local = (
        allowed_local_origins
        if allowed_local_origins is not None
        else _explicit_local_origin_set(url)
    )
    _validate_http_target(
        url,
        source_url=url,
        at_connect=True,
        allowed_local_origins=effective_local,
    )
    parsed_input = urlparse(url)
    if parsed_input.path.rstrip("/").endswith("/search"):
        return [
            _single_item_source(
                FetchedDocument(url, "", "", b""),
                "ARD registry",
                "direct",
                AI_REGISTRY_MEDIA_TYPE,
                is_search_endpoint=True,
            )
        ]

    # Cache raw fetched documents by candidate URL so dual-advertised URLs are fetched once
    fetched_cache: dict[str, FetchedDocument | None] = {}

    def _fetch_one_optional(candidate_url: str, source_anchor: str) -> FetchedDocument | None:
        try:
            return _fetch_optional(
                candidate_url,
                source_url=source_anchor,
                allowed_local_origins=effective_local,
            )
        except RuntimeError:
            return None

    def _prefetch_urls(candidate_urls: list[str], source_anchor: str) -> None:
        pending = [u for u in dict.fromkeys(candidate_urls) if u not in fetched_cache]
        if not pending:
            return
        if len(pending) == 1:
            u = pending[0]
            doc = _fetch_one_optional(u, source_anchor)
            fetched_cache[u] = doc
            if doc is not None:
                fetched_cache[doc.url] = doc
            return
        with ThreadPoolExecutor(max_workers=min(4, len(pending))) as pool:
            futures = {
                u: pool.submit(contextvars.copy_context().run, _fetch_one_optional, u, source_anchor)
                for u in pending
            }
            for u, fut in futures.items():
                doc = fut.result()
                fetched_cache[u] = doc
                if doc is not None:
                    fetched_cache[doc.url] = doc

    is_root_url = parsed_input.path in {"", "/"} and not parsed_input.query
    if is_root_url:
        input_origin = _origin_url(url)
        well_known_urls = [
            urljoin(input_origin, "/.well-known/ard.json"),
            urljoin(input_origin, "/.well-known/ai-catalog.json"),
            urljoin(input_origin, "/.well-known/agent-skills/index.json"),
        ]
        with ThreadPoolExecutor(max_workers=4) as pool:
            root_future = pool.submit(
                contextvars.copy_context().run,
                _fetch_optional,
                url,
                source_url=url,
                allowed_local_origins=effective_local,
            )
            wk_futures = {
                u: pool.submit(contextvars.copy_context().run, _fetch_one_optional, u, url)
                for u in well_known_urls
            }
            try:
                document = root_future.result() or FetchedDocument(url, "", "", b"")
            except RuntimeError as exc:
                if str(exc).startswith("HTTP 405"):
                    server_card = _probe_streamable_http_server_card(
                        url,
                        allowed_local_origins=effective_local,
                    )
                    if server_card is not None:
                        return [server_card]
                raise
            for u, fut in wk_futures.items():
                doc = fut.result()
                fetched_cache[u] = doc
                if doc is not None:
                    fetched_cache[doc.url] = doc
    else:
        try:
            document = _fetch_optional(
                url,
                source_url=url,
                allowed_local_origins=effective_local,
            ) or FetchedDocument(url, "", "", b"")
        except RuntimeError as exc:
            if str(exc).startswith("HTTP 405"):
                server_card = _probe_streamable_http_server_card(
                    url,
                    allowed_local_origins=effective_local,
                )
                if server_card is not None:
                    return [server_card]
            raise

    direct = _direct_source(document, allowed_local_origins=effective_local)
    if direct is not None:
        return [direct]

    sources: list[DiscoverySource] = []
    sources_by_doc_url: dict[str, int] = {}
    origin = _origin_url(document.url)

    # Prefetch standard well-known endpoints in parallel if not already fetched (e.g. non-root page or cross-origin redirect)
    _prefetch_urls(
        [
            urljoin(origin, "/.well-known/ard.json"),
            urljoin(origin, "/.well-known/ai-catalog.json"),
            urljoin(origin, "/.well-known/agent-skills/index.json"),
        ],
        document.url,
    )

    def _fetch_cached(candidate_url: str) -> FetchedDocument | None:
        if candidate_url in fetched_cache:
            return fetched_cache[candidate_url]
        doc = _fetch_one_optional(candidate_url, document.url)
        fetched_cache[candidate_url] = doc
        if doc is not None:
            fetched_cache[doc.url] = doc
        return doc

    def _record_source(source: DiscoverySource, *, replace_existing: bool = False) -> None:
        existing_idx = sources_by_doc_url.get(source.document_url)
        if existing_idx is None:
            sources_by_doc_url[source.document_url] = len(sources)
            sources.append(source)
        elif replace_existing:
            sources[existing_idx] = source

    # Single-pass HTML discovery parse for links (rel="ard", rel="ai-catalog") and JSON-LD
    html_info = _parse_html_discovery(document, allowed_local_origins=effective_local)

    # 1. ARD v0.91 §5.1 discovery: collect ALL Link rel="ard" + HTML <link rel="ard">
    #    AND always include /.well-known/ard.json (deduplicated before and after fetch).
    ard_candidates: list[tuple[str, str]] = []
    for link_url in _link_header_urls(
        document.headers,
        document.url,
        rel="ard",
        allowed_local_origins=effective_local,
    ):
        ard_candidates.append((link_url, "Link header"))
    for link_url in html_info.ard_links:
        ard_candidates.append((link_url, "HTML link"))
    ard_candidates.append((urljoin(origin, "/.well-known/ard.json"), "well-known"))

    seen_ard_candidates: set[str] = set()
    for ard_url, ard_method in ard_candidates:
        if ard_url in seen_ard_candidates:
            continue
        seen_ard_candidates.add(ard_url)
        ard_doc = _fetch_cached(ard_url)
        if ard_doc is None or ard_doc.url in sources_by_doc_url:
            continue
        try:
            # ARD §5.1 manifests ignore unrelated top-level fields (including specVersion)
            _record_source(
                _ard_manifest_source(
                    ard_doc,
                    method=ard_method,
                    allowed_local_origins=effective_local,
                )
            )
        except RuntimeError:
            pass

    # 2. In-page HTML <script type="application/ld+json"> ARD entries
    if html_info.jsonld_blocks:
        jsonld_source = _jsonld_blocks_to_ard_source(
            html_info.jsonld_blocks,
            document.url,
            allowed_local_origins=effective_local,
        )
        if jsonld_source is not None:
            sources.append(jsonld_source)

    # 3. AI Catalog discovery: Link rel="ai-catalog" -> HTML <link rel="ai-catalog"> -> /.well-known/ai-catalog.json
    #    Uses the cached raw document when the same URL was already fetched via rel="ard", so a dual-advertised
    #    AI Catalog (whose entries may omit displayName) is NOT destroyed by an earlier ARD parse.
    catalog_header_links = _link_header_urls(
        document.headers,
        document.url,
        rel="ai-catalog",
        allowed_local_origins=effective_local,
    )
    if catalog_header_links:
        catalog_url, catalog_method = catalog_header_links[0], "Link header"
    elif html_info.catalog_links:
        catalog_url, catalog_method = html_info.catalog_links[0], "HTML link"
    else:
        catalog_url, catalog_method = urljoin(origin, "/.well-known/ai-catalog.json"), "well-known"

    catalog = _fetch_cached(catalog_url)
    if catalog is not None:
        try:
            catalog_source = _catalog_source(
                catalog,
                None,
                method=catalog_method,
                allowed_local_origins=effective_local,
            )
            # If the same doc URL was also parsed as an ARD Manifest, prefer the valid AI Catalog
            # interpretation when it yields at least as many valid (non-invalid) entries.
            existing_idx = sources_by_doc_url.get(catalog.url)
            if existing_idx is None:
                _record_source(catalog_source)
            else:
                existing_valid = sum(
                    1 for it in sources[existing_idx].items if it.media_type != "invalid"
                )
                catalog_valid = sum(
                    1 for it in catalog_source.items if it.media_type != "invalid"
                )
                if catalog_valid >= existing_valid:
                    _record_source(catalog_source, replace_existing=True)
        except UnsupportedSpecVersionError as exc:
            # Always surface unsupported AI Catalog version diagnostics even if the same URL also yielded ARD rows
            sources.append(
                _unsupported_source(
                    title="AI Catalog",
                    kind="AI Catalog",
                    method=catalog_method,
                    document_url=catalog.url,
                    error=str(exc),
                )
            )
        except RuntimeError:
            pass

    # 4. Agent Skills v0.2 discovery: /.well-known/agent-skills/index.json
    skills_url = urljoin(origin, "/.well-known/agent-skills/index.json")
    skills = _fetch_cached(skills_url)
    if skills is not None and skills.url not in sources_by_doc_url:
        try:
            _record_source(
                _agent_skills_source(
                    skills,
                    method="well-known",
                    allowed_local_origins=effective_local,
                )
            )
        except RuntimeError as exc:
            _record_source(
                _unsupported_source(
                    title="Agent Skills",
                    kind="Agent Skills",
                    method="well-known",
                    document_url=skills.url,
                    error=str(exc),
                )
            )

    return sources


def _unsupported_source(
    *,
    title: str,
    kind: str,
    method: str,
    document_url: str,
    error: str,
) -> DiscoverySource:
    return DiscoverySource(
        title=title,
        kind=kind,
        method=method,
        document_url=document_url,
        items=[
            DiscoveryItem(
                name="Unsupported document",
                description=error,
                media_type="unsupported",
                url=document_url,
                data=None,
                digest=None,
                source_kind=kind,
                source_method=method,
                document_url=document_url,
            )
        ],
    )


def _try_document_json(document: FetchedDocument) -> dict[str, Any] | None:
    try:
        return _document_json(document, "document")
    except RuntimeError:
        return None


def _direct_source(
    document: FetchedDocument,
    *,
    allowed_local_origins: frozenset[str] | None = None,
) -> DiscoverySource | None:
    media_type = _normalize_media_type(document.content_type)
    raw_media_type = _media_type(document.content_type)
    path = urlparse(document.url).path.rstrip("/")
    if path.endswith("/search"):
        return _single_item_source(
            document, "ARD registry", "direct", AI_REGISTRY_MEDIA_TYPE, is_search_endpoint=True
        )

    # Parse JSON once for all JSON-based direct resource formats
    payload = _try_document_json(document)
    if payload is not None:
        if raw_media_type in CATALOG_MEDIA_TYPES or (
            isinstance(payload.get("entries"), list)
            and bool(_str(payload.get("specVersion")))
            and not path.endswith("/.well-known/ard.json")
        ):
            return _catalog_source_from_payload(
                payload,
                document_url=document.url,
                parent=None,
                method="direct",
                allowed_local_origins=allowed_local_origins,
            )
        if isinstance(payload.get("entries"), list) and (
            path.endswith("/.well-known/ard.json")
            or raw_media_type in {"application/ld+json", "application/json"}
            or "@context" in payload
        ):
            return _ard_manifest_source_from_payload(
                payload,
                document_url=document.url,
                method="direct",
                allowed_local_origins=allowed_local_origins,
            )
        if _str(payload.get("$schema")) == AGENT_SKILLS_SCHEMA_URI:
            return _agent_skills_source_from_payload(
                payload,
                document_url=document.url,
                method="direct",
                allowed_local_origins=allowed_local_origins,
            )
        if media_type in MCP_MEDIA_TYPES or _is_mcp_card_payload(payload):
            return _single_item_source(document, "MCP Server Card", "direct", MCP_SERVER_MEDIA_TYPE)
        if media_type == AGENT_SKILLS_JSON_MEDIA_TYPE:
            return _single_item_source(
                document, "Agent Skills descriptor", "direct", AGENT_SKILLS_JSON_MEDIA_TYPE
            )
    elif raw_media_type in CATALOG_MEDIA_TYPES:
        return _catalog_source(
            document,
            None,
            method="direct",
            allowed_local_origins=allowed_local_origins,
        )
    elif media_type in MCP_MEDIA_TYPES:
        return _single_item_source(document, "MCP Server Card", "direct", MCP_SERVER_MEDIA_TYPE)
    elif media_type == AGENT_SKILLS_JSON_MEDIA_TYPE:
        return _single_item_source(
            document, "Agent Skills descriptor", "direct", AGENT_SKILLS_JSON_MEDIA_TYPE
        )

    # Parse Markdown once for direct SKILL.md resources
    explicit_md = (
        media_type == AGENT_SKILLS_MARKDOWN_MEDIA_TYPE
        or path.lower().endswith("/skill.md")
    )
    if explicit_md or raw_media_type == TEXT_MARKDOWN_MEDIA_TYPE:
        try:
            text = document.body.decode("utf-8")
        except UnicodeDecodeError as exc:
            if explicit_md:
                raise RuntimeError("Direct SKILL.md is not valid UTF-8.") from exc
            return None
        manifest, error = SkillRegistry.parse_manifest_text(
            text, path=Path(urlparse(document.url).path or "/SKILL.md")
        )
        if manifest is None:
            if explicit_md:
                raise RuntimeError(f"Invalid SKILL.md: {error or 'invalid frontmatter'}")
            return None
        item = DiscoveryItem(
            name=manifest.name,
            description=manifest.description,
            media_type=AGENT_SKILLS_MARKDOWN_MEDIA_TYPE,
            url=document.url,
            data=None,
            digest=None,
            source_kind="Direct skill",
            source_method="direct",
            document_url=document.url,
        )
        return DiscoverySource("Direct skill", "Direct skill", "direct", document.url, [item])

    if media_type in SKILL_ARCHIVE_MEDIA_TYPES:
        return _single_item_source(document, "Agent Skills archive", "direct", media_type)
    return None


def _single_item_source(
    document: FetchedDocument,
    title: str,
    method: str,
    media_type: str,
    *,
    is_search_endpoint: bool = False,
) -> DiscoverySource:
    item = DiscoveryItem(
        name=title,
        description="Direct URL",
        media_type=media_type,
        url=document.url,
        data=None,
        digest=None,
        source_kind=title,
        source_method=method,
        document_url=document.url,
        is_search_endpoint=is_search_endpoint,
    )
    return DiscoverySource(title, title, method, document.url, [item])


def _link_header_urls(
    headers: str,
    base_url: str,
    *,
    rel: str,
    allowed_local_origins: frozenset[str] | None = None,
) -> list[str]:
    target_rel = rel.lower()
    urls: list[str] = []
    for link_value in _split_http_list(headers):
        match = re.fullmatch(r"\s*<([^>]+)>\s*(.*)", link_value)
        if match is None:
            continue
        target, params = match.groups()
        relation = re.search(
            r"""\brel\s*=\s*(?:"([^"]*)"|'([^']*)'|([^;\s,]+))""",
            params,
            flags=re.IGNORECASE,
        )
        if relation is None:
            continue
        relations = next(value for value in relation.groups() if value is not None)
        if target_rel in relations.lower().split():
            urls.append(
                _resolved_discovery_url(
                    target,
                    base_url,
                    allowed_local_origins=allowed_local_origins,
                )
            )
    return list(dict.fromkeys(urls))


def _split_http_list(value: str) -> list[str]:
    items: list[str] = []
    start = 0
    quote: str | None = None
    escaped = False
    in_angle = False
    for index, char in enumerate(value):
        if escaped:
            escaped = False
            continue
        if char == "\\" and quote is not None:
            escaped = True
            continue
        if quote is not None:
            if char == quote:
                quote = None
            continue
        if char in {'"', "'"}:
            quote = char
        elif char == "<":
            in_angle = True
        elif char == ">":
            in_angle = False
        elif char == "," and not in_angle:
            if item := value[start:index].strip():
                items.append(item)
            start = index + 1
    if item := value[start:].strip():
        items.append(item)
    return items


@dataclass(frozen=True, slots=True)
class _HtmlDiscoveryInfo:
    ard_links: tuple[str, ...] = ()
    catalog_links: tuple[str, ...] = ()
    jsonld_blocks: tuple[str, ...] = ()


class _HtmlDiscoveryParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.ard_hrefs: list[str] = []
        self.catalog_hrefs: list[str] = []
        self.jsonld_blocks: list[str] = []
        self._in_jsonld = False
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lowered = tag.lower()
        if lowered == "link":
            values = {key.lower(): value or "" for key, value in attrs}
            href = values.get("href") or ""
            if not href:
                return
            relations = values.get("rel", "").lower().split()
            if "ard" in relations:
                self.ard_hrefs.append(href)
            if "ai-catalog" in relations:
                self.catalog_hrefs.append(href)
        elif lowered == "script":
            values = {key.lower(): value or "" for key, value in attrs}
            if _media_type(values.get("type", "")) == "application/ld+json":
                self._in_jsonld = True
                self._chunks = []

    def handle_data(self, data: str) -> None:
        if self._in_jsonld:
            self._chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script" and self._in_jsonld:
            self._in_jsonld = False
            block = "".join(self._chunks).strip()
            if block:
                self.jsonld_blocks.append(block)
            self._chunks = []


def _parse_html_discovery(
    document: FetchedDocument,
    *,
    allowed_local_origins: frozenset[str] | None = None,
) -> _HtmlDiscoveryInfo:
    if not document.body:
        return _HtmlDiscoveryInfo()
    text = document.body.decode("utf-8", errors="replace")
    if not _is_html_response(document.content_type, text):
        return _HtmlDiscoveryInfo()
    parser = _HtmlDiscoveryParser()
    parser.feed(text)

    def _resolve_all(hrefs: list[str]) -> tuple[str, ...]:
        resolved = [
            _resolved_discovery_url(
                href,
                document.url,
                allowed_local_origins=allowed_local_origins,
            )
            for href in hrefs
        ]
        return tuple(dict.fromkeys(resolved))

    return _HtmlDiscoveryInfo(
        ard_links=_resolve_all(parser.ard_hrefs),
        catalog_links=_resolve_all(parser.catalog_hrefs),
        jsonld_blocks=tuple(parser.jsonld_blocks),
    )


def _extract_jsonld_ard_entries(node: object) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    if isinstance(node, list):
        for item in node:
            entries.extend(_extract_jsonld_ard_entries(item))
    elif isinstance(node, dict):
        graph = node.get("@graph")
        if isinstance(graph, list):
            entries.extend(_extract_jsonld_ard_entries(graph))
        identifier = _str(node.get("identifier"))
        media_type = _str(node.get("type") or node.get("mediaType"))
        if identifier.startswith("urn:air:") and media_type:
            entries.append(node)
    return entries


def _jsonld_blocks_to_ard_source(
    blocks: tuple[str, ...],
    document_url: str,
    *,
    allowed_local_origins: frozenset[str] | None = None,
) -> DiscoverySource | None:
    raw_entries: list[dict[str, Any]] = []
    for block in blocks:
        try:
            parsed = json.loads(block)
        except json.JSONDecodeError:
            continue
        raw_entries.extend(_extract_jsonld_ard_entries(parsed))
    if not raw_entries:
        return None
    items = _build_entry_items(
        raw_entries,
        "ARD Manifest",
        "HTML JSON-LD",
        document_url,
        strict_ard=True,
        allowed_local_origins=allowed_local_origins,
    )
    return DiscoverySource(
        "Embedded ARD entries",
        "ARD Manifest",
        "HTML JSON-LD",
        document_url,
        items,
    )


def _parse_ai_catalog_version(version: str) -> None:
    match = re.fullmatch(r"(\d+)\.(\d+)", version.strip())
    if match is None:
        raise UnsupportedSpecVersionError(
            f"AI Catalog must declare a valid Major.Minor specVersion (got {version!r})."
        )
    major = int(match.group(1))
    if major not in SUPPORTED_AI_CATALOG_MAJORS:
        supported = ", ".join(str(m) for m in sorted(SUPPORTED_AI_CATALOG_MAJORS))
        raise UnsupportedSpecVersionError(
            f"Unsupported AI Catalog specVersion '{version}': "
            f"supported major versions are {supported}."
        )


def _ard_manifest_source(
    document: FetchedDocument,
    *,
    method: str = "direct",
    allowed_local_origins: frozenset[str] | None = None,
) -> DiscoverySource:
    media_type = _media_type(document.content_type)
    if method != "direct" and media_type not in {
        "application/json",
        "application/ld+json",
        AI_CATALOG_MEDIA_TYPE,
        "",
    }:
        raise RuntimeError(
            "Discovered ARD Manifest must use application/json or application/ld+json."
        )
    payload = _document_json(document, "ARD Manifest")
    return _ard_manifest_source_from_payload(
        payload,
        document_url=document.url,
        method=method,
        allowed_local_origins=allowed_local_origins,
    )


def _ard_manifest_source_from_payload(
    payload: dict[str, Any],
    *,
    document_url: str,
    method: str = "direct",
    allowed_local_origins: frozenset[str] | None = None,
) -> DiscoverySource:
    raw_entries = payload.get("entries")
    if not isinstance(raw_entries, list):
        raise RuntimeError("ARD Manifest must contain an entries array.")  # noqa: TRY004
    items = _build_entry_items(
        raw_entries,
        "ARD Manifest",
        method,
        document_url,
        strict_ard=True,
        allowed_local_origins=allowed_local_origins,
    )
    return DiscoverySource(
        _catalog_host_name(payload) or _str(payload.get("name")) or "ARD Manifest",
        "ARD Manifest",
        method,
        document_url,
        items,
    )


def _catalog_source(
    document: FetchedDocument,
    parent: DiscoveryItem | None,
    *,
    method: str | None = None,
    allowed_local_origins: frozenset[str] | None = None,
) -> DiscoverySource:
    media_type = _media_type(document.content_type)
    if (parent is not None or method not in {None, "direct"}) and media_type not in {
        AI_CATALOG_MEDIA_TYPE,
        "application/json",
    }:
        raise RuntimeError(
            "Discovered AI Catalog must use application/ai-catalog+json or application/json."
        )
    payload = _document_json(document, "AI Catalog")
    return _catalog_source_from_payload(
        payload,
        document_url=document.url,
        parent=parent,
        method=method,
        allowed_local_origins=allowed_local_origins,
    )


def _catalog_source_from_payload(
    payload: dict[str, Any],
    *,
    document_url: str,
    parent: DiscoveryItem | None,
    method: str | None = None,
    allowed_local_origins: frozenset[str] | None = None,
) -> DiscoverySource:
    version = _str(payload.get("specVersion"))
    _parse_ai_catalog_version(version)
    raw_entries = payload.get("entries")
    if not isinstance(raw_entries, list):
        raise RuntimeError("AI Catalog must contain an entries array.")  # noqa: TRY004
    source_method = method or (parent.source_method if parent else "direct")
    source_kind = parent.source_kind if parent else "AI Catalog"
    items = _build_entry_items(
        raw_entries,
        source_kind,
        source_method,
        document_url,
        allowed_local_origins=allowed_local_origins,
    )
    return DiscoverySource(
        _catalog_host_name(payload) or (parent.name if parent is not None else "") or "AI Catalog",
        source_kind,
        source_method,
        document_url,
        items,
    )


def _build_entry_items(
    raw_entries: list[Any],
    source_kind: str,
    source_method: str,
    document_url: str,
    *,
    strict_ard: bool = False,
    allowed_local_origins: frozenset[str] | None = None,
) -> list[DiscoveryItem]:
    dict_entries = [entry for entry in raw_entries if isinstance(entry, dict)]
    items = [
        _catalog_item(
            entry,
            index,
            source_kind,
            source_method,
            document_url,
            strict_ard=strict_ard,
            allowed_local_origins=allowed_local_origins,
        )
        for index, entry in enumerate(dict_entries, start=1)
    ]
    multi_version_ids = _multi_version_identifiers(items)
    if not multi_version_ids:
        return items
    return [
        replace(item, name=f"{item.name} ({item.version})")
        if item.identifier in multi_version_ids and item.version
        else item
        for item in items
    ]


def _resolve_entry_display_name(
    entry: dict[str, Any],
    data: Any,
    identifier: str,
    fallback: str,
) -> str:
    if name := _str(entry.get("displayName")):
        return name
    if isinstance(data, dict):
        if title := _str(data.get("title")):
            return title
        if data_name := _str(data.get("name")):
            return data_name
    return _identifier_display_name(identifier) or fallback


def _resolve_entry_description(entry: dict[str, Any], data: Any) -> str:
    if desc := _str(entry.get("description")):
        return desc
    if isinstance(data, dict):
        return _str(data.get("description"))
    return ""


def _resolve_entry_version(entry: dict[str, Any], data: Any) -> str | None:
    if ver := _optional_str(entry.get("version")):
        return ver
    if isinstance(data, dict):
        return _optional_str(data.get("version"))
    return None


def _resolve_entry_digest(
    entry: dict[str, Any],
    metadata: dict[str, Any] | None,
    *,
    allow_legacy_metadata: bool = False,
) -> str | None:
    if digest := _optional_str(entry.get("digest")):
        return digest
    if allow_legacy_metadata and metadata is not None:
        return _optional_str(metadata.get("digest"))
    return None


_OBJECT_BACKED_ACTION_KINDS = {"mcp", "catalog", "registry"}
# Exact identifier grammar from ard-entry.schema.json line 26
_AIR_URN_PATTERN = re.compile(
    r"^urn:air:([a-zA-Z0-9.-]+):((?:[a-zA-Z0-9._~!$&'()*+,;=@/-]|%[0-9a-fA-F]{2})+)"
    r"(?::((?:[a-zA-Z0-9._~!$&'()*+,;=@/-]|%[0-9a-fA-F]{2})+))?$"
)


def _multi_version_identifiers(items: list[Any]) -> set[str]:
    versions_by_id: dict[str, set[str]] = {}
    for item in items:
        if item.identifier and item.version:
            versions_by_id.setdefault(item.identifier, set()).add(item.version)
    return {ident for ident, vers in versions_by_id.items() if len(vers) > 1}


def _catalog_item(
    entry: dict[str, Any],
    index: int,
    source_kind: str,
    source_method: str,
    document_url: str,
    *,
    strict_ard: bool = False,
    allowed_local_origins: frozenset[str] | None = None,
) -> DiscoveryItem:
    raw_media_type = (
        _str(entry.get("type"))
        if strict_ard
        else _str(entry.get("type") or entry.get("mediaType"))
    )
    media_type = _normalize_media_type(raw_media_type) if raw_media_type else ""
    # Strict JSON member-presence XOR: "data": null counts as present
    has_url = "url" in entry
    has_data = "data" in entry
    url = (
        _optional_absolute_url(
            entry.get("url"),
            document_url,
            allowed_local_origins=allowed_local_origins,
        )
        if has_url
        else None
    )
    data = entry.get("data") if has_data else None
    metadata = entry.get("metadata") if isinstance(entry.get("metadata"), dict) else None
    identifier = _str(entry.get("identifier"))
    valid_reference = (has_url != has_data) and (not has_url or url is not None)
    action_kind = _actionable_kind(media_type)
    if strict_ard:
        has_display_name = bool(_str(entry.get("displayName")))
        # ard-entry.schema.json lines 42-45: ARD entry 'data' MUST be a JSON object for every type
        valid_data_shape = not has_data or isinstance(data, dict)
        valid_ard = (
            bool(_parse_air_urn(identifier))
            and has_display_name
            and bool(media_type)
            and valid_reference
            and valid_data_shape
        )
        if not valid_ard:
            media_type = "invalid"
    else:
        valid_data_shape = (
            not has_data
            or action_kind not in _OBJECT_BACKED_ACTION_KINDS
            or isinstance(data, dict)
        )
        if not identifier or not valid_reference or not valid_data_shape:
            media_type = "invalid"
    display_name = _resolve_entry_display_name(entry, data, identifier, f"Entry {index}")
    description = _resolve_entry_description(entry, data)
    version = _resolve_entry_version(entry, data)
    digest = _resolve_entry_digest(
        entry,
        metadata,
        allow_legacy_metadata=(media_type == AI_SKILL_MEDIA_TYPE),
    )
    return DiscoveryItem(
        display_name,
        description,
        media_type or "unsupported",
        url,
        data,
        digest,
        source_kind,
        source_method,
        document_url,
        identifier=identifier,
        version=version,
        has_data=has_data,
    )


def _catalog_host_name(payload: dict[str, Any]) -> str:
    host = payload.get("host")
    return _str(host.get("displayName")) if isinstance(host, dict) else ""


def _parse_air_urn(identifier: str) -> tuple[str, str, str | None] | None:
    match = _AIR_URN_PATTERN.fullmatch(identifier)
    if match is None:
        return None
    return match.group(1), match.group(2), match.group(3)


def _identifier_display_name(identifier: str) -> str:
    parsed = _parse_air_urn(identifier)
    if parsed is not None:
        return parsed[1]
    return identifier.rstrip("/").rsplit(":", 1)[-1].rsplit("/", 1)[-1]


def _agent_skills_source(
    document: FetchedDocument,
    *,
    method: str,
    allowed_local_origins: frozenset[str] | None = None,
) -> DiscoverySource:
    if method != "direct" and _media_type(document.content_type) != "application/json":
        raise RuntimeError("Agent Skills index must use application/json.")
    payload = _document_json(document, "Agent Skills index")
    return _agent_skills_source_from_payload(
        payload,
        document_url=document.url,
        method=method,
        allowed_local_origins=allowed_local_origins,
    )


def _agent_skills_source_from_payload(
    payload: dict[str, Any],
    *,
    document_url: str,
    method: str,
    allowed_local_origins: frozenset[str] | None = None,
) -> DiscoverySource:
    if _str(payload.get("$schema")) != AGENT_SKILLS_SCHEMA_URI:
        raise RuntimeError(f"Agent Skills index must declare {AGENT_SKILLS_SCHEMA_URI}.")
    raw_skills = payload.get("skills")
    if not isinstance(raw_skills, list):
        raise RuntimeError("Agent Skills index must contain a skills array.")  # noqa: TRY004
    items: list[DiscoveryItem] = []
    for index, entry in enumerate(raw_skills, start=1):
        if not isinstance(entry, dict):
            continue
        items.append(
            _agent_skill_item(
                entry,
                index,
                document_url,
                method,
                allowed_local_origins=allowed_local_origins,
            )
        )
    return DiscoverySource(
        _str(payload.get("name")) or "Agent Skills",
        "Agent Skills v0.2",
        method,
        document_url,
        items,
    )


def _agent_skill_item(
    skill: dict[str, Any],
    index: int,
    document_url: str,
    method: str,
    *,
    allowed_local_origins: frozenset[str] | None = None,
) -> DiscoveryItem:
    artifact_type = _str(skill.get("type"))
    artifact_url = _optional_absolute_url(
        skill.get("url"),
        document_url,
        allowed_local_origins=allowed_local_origins,
    )
    archive_media_type = (
        AGENT_SKILLS_GZIP_MEDIA_TYPE
        if artifact_url is not None and _looks_like_tar_archive(artifact_url)
        else AGENT_SKILLS_ZIP_MEDIA_TYPE
    )
    media_type = {
        "skill-md": AGENT_SKILLS_MARKDOWN_MEDIA_TYPE,
        "archive": archive_media_type,
    }.get(artifact_type, artifact_type or "unsupported")
    url = artifact_url
    digest = _optional_str(skill.get("digest"))
    name = _str(skill.get("name"))
    description = _str(skill.get("description"))
    if (
        media_type not in AGENT_SKILLS_MEDIA_TYPES
        or url is None
        or not _valid_digest(digest)
        or not SKILL_NAME_PATTERN.fullmatch(name)
        or "--" in name
        or not description
        or len(description) > 1024
    ):
        media_type = "unsupported"
    return DiscoveryItem(
        name or f"Skill {index}",
        description,
        media_type,
        url,
        None,
        digest,
        "Agent Skills v0.2",
        method,
        document_url,
        expected_skill_name=name if media_type in AGENT_SKILLS_MEDIA_TYPES else None,
    )


def _is_mcp_card_payload(payload: dict[str, Any]) -> bool:
    schema_uri = _str(payload.get("$schema")).strip()
    if schema_uri:
        return schema_uri == MCP_SERVER_CARD_V1_SCHEMA_URI
    remotes = payload.get("remotes")
    return isinstance(remotes, list) and any(
        isinstance(r, dict)
        and _str(r.get("type")).strip().lower() in {"streamable-http", "sse"}
        and bool(_optional_str(r.get("url")))
        for r in remotes
    )


def _document_json(document: FetchedDocument, label: str) -> dict[str, Any]:
    try:
        parsed = json.loads(document.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"{label} returned invalid JSON.") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError(f"{label} returned a non-object JSON response.")  # noqa: TRY004
    return parsed


def _fetch_document(
    url: str,
    *,
    max_bytes: int = MAX_DOCUMENT_BYTES,
    source_url: str | None = None,
    allowed_local_origins: frozenset[str] | None = None,
    accept: str | None = None,
) -> FetchedDocument:
    anchor_url = source_url or url
    effective_local = (
        allowed_local_origins
        if allowed_local_origins is not None
        else _explicit_local_origin_set(anchor_url)
    )
    _validate_http_target(
        url,
        source_url=anchor_url,
        at_connect=True,
        allowed_local_origins=effective_local,
    )
    headers = {"User-Agent": "fast-agent-discover-plugin/0.4"}
    if accept:
        headers["Accept"] = accept
    request = Request(url, headers=headers)
    try:
        with _open_url(
            request,
            timeout=30,
            source_url=anchor_url,
            allowed_local_origins=effective_local,
        ) as response:
            body = response.read(max_bytes + 1)
            if len(body) > max_bytes:
                raise RuntimeError(f"Response exceeds {max_bytes} bytes.")
            return FetchedDocument(
                response.url,
                response.headers.get("Content-Type") or "",
                ", ".join(response.headers.get_all("Link", [])),
                body,
            )
    except HTTPError as exc:
        raise RuntimeError(_http_error_message(exc)) from exc
    except URLError as exc:
        raise RuntimeError(str(exc.reason)) from exc


def _fetch_optional(
    url: str,
    *,
    source_url: str | None = None,
    allowed_local_origins: frozenset[str] | None = None,
    accept: str | None = None,
) -> FetchedDocument | None:
    try:
        return _fetch_document(
            url,
            source_url=source_url,
            allowed_local_origins=allowed_local_origins,
            accept=accept,
        )
    except RuntimeError as exc:
        if str(exc).startswith("HTTP 404"):
            return None
        raise


def _normalize_origin_parts(scheme: str, host: str, port: int | None) -> str:
    lowered_scheme = scheme.strip().casefold()
    clean_host = host.strip().strip("[]").casefold()
    formatted_host = f"[{clean_host}]" if ":" in clean_host else clean_host
    default_port = 80 if lowered_scheme == "http" else (443 if lowered_scheme == "https" else None)
    if port is None or port == default_port:
        return f"{lowered_scheme}://{formatted_host}"
    return f"{lowered_scheme}://{formatted_host}:{port}"


def _origin_url(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme and parsed.hostname:
        return _normalize_origin_parts(parsed.scheme, parsed.hostname, parsed.port)
    return urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))


def _media_type(value: str) -> str:
    return value.partition(";")[0].strip().lower()


def _normalize_media_type(value: str) -> str:
    base, sep, params = value.partition(";")
    normalized = base.strip().lower()
    if normalized == TEXT_MARKDOWN_MEDIA_TYPE and sep:
        match = re.search(
            r'''\bprofile\s*=\s*(?:"([^"]*)"|'([^']*)'|([^;\s]+))''',
            params,
            flags=re.IGNORECASE,
        )
        if match is not None:
            profile = next(g for g in match.groups() if g is not None).strip().lower()
            if profile == AGENT_SKILLS_PROFILE_URN:
                return AGENT_SKILLS_MARKDOWN_MEDIA_TYPE
    if normalized == LEGACY_AI_REGISTRY_MEDIA_TYPE:
        return AI_REGISTRY_MEDIA_TYPE
    if normalized == LEGACY_AI_CATALOG_MEDIA_TYPE:
        return AI_CATALOG_MEDIA_TYPE
    return normalized


def _optional_absolute_url(
    value: object,
    base_url: str,
    *,
    allowed_local_origins: frozenset[str] | None = None,
) -> str | None:
    url = _optional_str(value)
    return (
        _resolved_discovery_url(
            url,
            base_url,
            allowed_local_origins=allowed_local_origins,
        )
        if url is not None
        else None
    )


def _resolved_discovery_url(
    value: str,
    base_url: str,
    *,
    allowed_local_origins: frozenset[str] | None = None,
) -> str:
    resolved = urljoin(base_url, value)
    _validate_http_target(
        resolved,
        source_url=base_url,
        allowed_local_origins=allowed_local_origins,
    )
    return resolved


def _is_loopback_host(hostname: str) -> bool:
    lowered = hostname.casefold()
    if lowered == "localhost" or lowered.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


_ALLOW_ANY_LOOPBACK_SENTINEL = "__allow_any_loopback__"


def _is_explicit_local_origin(url: str) -> bool:
    parsed = urlsplit(url)
    return bool(parsed.hostname) and _is_loopback_host(parsed.hostname)


def _explicit_local_origin_set(url: str | None) -> frozenset[str]:
    if url and _is_explicit_local_origin(url):
        return frozenset({_origin_url(url).casefold()})
    return frozenset()


def _local_origins_from_config(config: dict[str, Any] | None) -> frozenset[str]:
    """Derive opted-in local loopback origins strictly from user-owned plugin config."""
    if not isinstance(config, dict):
        return frozenset()
    origins: set[str] = set()
    allow_local = config.get("allow_local")
    if allow_local is True:
        origins.add(_ALLOW_ANY_LOOPBACK_SENTINEL)
    elif isinstance(allow_local, str) and allow_local.strip():
        normalized = _normalize_discovery_url(allow_local.strip())
        if _is_explicit_local_origin(normalized):
            origins.add(_origin_url(normalized).casefold())
    elif isinstance(allow_local, list):
        for entry in allow_local:
            if isinstance(entry, str) and entry.strip():
                normalized = _normalize_discovery_url(entry.strip())
                if _is_explicit_local_origin(normalized):
                    origins.add(_origin_url(normalized).casefold())
    for key in ("urls", "registries", "registry_urls"):
        configured = config.get(key)
        entries = [configured] if isinstance(configured, str) else (configured if isinstance(configured, list) else [])
        for entry in entries:
            if isinstance(entry, str) and entry.strip():
                normalized = _normalize_discovery_url(entry.strip())
                if _is_explicit_local_origin(normalized):
                    origins.add(_origin_url(normalized).casefold())
    return frozenset(origins)


def _is_origin_locally_allowed(url: str, allowed_local_origins: frozenset[str]) -> bool:
    if not allowed_local_origins:
        return False
    parsed = urlsplit(url)
    if not parsed.hostname or not _is_loopback_host(parsed.hostname):
        return False
    if _ALLOW_ANY_LOOPBACK_SENTINEL in allowed_local_origins:
        return True
    return _origin_url(url).casefold() in allowed_local_origins


_ALLOWED_PRIVATE_ORIGINS: contextvars.ContextVar[frozenset[str]] = contextvars.ContextVar(
    "_discover_allowed_private_origins", default=frozenset()
)


@contextmanager
def _scoped_private_origins(origins: frozenset[str]):
    token = _ALLOWED_PRIVATE_ORIGINS.set(origins)
    try:
        yield
    finally:
        _ALLOWED_PRIVATE_ORIGINS.reset(token)


def _is_blocked_non_routable_ip(
    addr: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    return addr.is_link_local or addr.is_unspecified or addr.is_multicast


def _normalize_private_origin(value: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("Origin or hostname cannot be empty.")
    normalized = _normalize_discovery_url(cleaned)
    parsed = urlsplit(normalized)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("Private origin allowlist entries must use HTTPS.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Private origin allowlist entries must not contain credentials.")
    if _is_loopback_host(parsed.hostname):
        raise ValueError("Loopback hosts use 'allow_local', not the private origin allowlist.")
    return _origin_url(normalized).casefold()


def _private_origins_from_config(config: dict[str, Any] | None) -> frozenset[str]:
    """Derive opted-in private HTTPS origins strictly from user-owned plugin config."""
    if not isinstance(config, dict):
        return frozenset()
    origins: set[str] = set()
    for key in ("allow_private_origins", "allow_private_hosts"):
        configured = config.get(key)
        entries = (
            [configured]
            if isinstance(configured, str)
            else (configured if isinstance(configured, list) else [])
        )
        for entry in entries:
            if isinstance(entry, str) and entry.strip():
                try:
                    origins.add(_normalize_private_origin(entry))
                except ValueError:
                    continue
    return frozenset(origins)


def _is_origin_privately_allowed(
    url: str,
    allowed_private_origins: frozenset[str],
) -> bool:
    if not allowed_private_origins:
        return False
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or _is_loopback_host(parsed.hostname):
        return False
    return _origin_url(url).casefold() in allowed_private_origins


def _private_ip_error(
    *,
    hostname: str,
    origin: str,
    ip_str: str | None,
    is_blocked_non_routable: bool,
    source_hostname: str | None,
) -> RuntimeError:
    if source_hostname and source_hostname.casefold() == hostname.casefold():
        if is_blocked_non_routable:
            ip_detail = f" ({ip_str})" if ip_str else ""
            return RuntimeError(
                f"Host '{hostname}' resolved to a non-routable private network URL{ip_detail}."
            )
        ip_detail = f" ({ip_str})" if ip_str else ""
        return RuntimeError(
            f"Host '{hostname}' resolved to a private network IP{ip_detail}, which is blocked "
            f"for model-initiated discovery. Run '/discover allow add {origin}' to allowlist this origin."
        )
    if source_hostname and _hostname_is_private(source_hostname, fail_closed=False):
        return RuntimeError(
            "A private discovery source cannot reference a different private host."
        )
    return RuntimeError("A public discovery source cannot reference a private network URL.")


def _resolve_validated_peer_ips(
    hostname: str,
    port: int,
    *,
    allow_loopback: bool,
    allow_private: bool = False,
    source_hostname: str | None = None,
) -> list[tuple[int, int, int, str, tuple[Any, ...]]]:
    """Resolve hostname freshly and validate EVERY returned IP before opening a socket."""
    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise RuntimeError(f"Could not resolve host '{hostname}': {exc}") from exc
    if not infos:
        raise RuntimeError(f"Host '{hostname}' resolved to no IP addresses.")
    origin = _normalize_origin_parts("https", hostname, port)
    for info in infos:
        ip_str = str(info[4][0])
        addr = ipaddress.ip_address(ip_str)
        if allow_loopback and addr.is_loopback:
            continue
        if not addr.is_global:
            blocked_non_routable = _is_blocked_non_routable_ip(addr)
            if allow_private and not addr.is_loopback and not blocked_non_routable:
                continue
            raise _private_ip_error(
                hostname=hostname,
                origin=origin,
                ip_str=ip_str,
                is_blocked_non_routable=blocked_non_routable,
                source_hostname=source_hostname,
            )
    return infos


_PARSE_DNS_CACHE: contextvars.ContextVar[dict[str, bool] | None] = contextvars.ContextVar(
    "_discover_parse_dns_cache", default=None
)


def _classify_hostname_ips(
    hostname: str,
    *,
    fail_closed: bool = False,
) -> tuple[bool, bool, str | None]:
    """Return ``(has_private, has_blocked_non_routable, first_private_ip)`` for ``hostname``."""
    lowered = hostname.casefold()
    if lowered == "localhost" or lowered.endswith(".localhost"):
        return True, False, None
    try:
        addr = ipaddress.ip_address(hostname)
    except ValueError:
        addr = None
    if addr is not None:
        if not addr.is_global:
            return True, _is_blocked_non_routable_ip(addr), str(addr)
        return False, False, None

    try:
        addresses = sorted(
            {str(item[4][0]) for item in socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)}
        )
    except OSError as exc:
        if fail_closed:
            raise RuntimeError(f"Could not resolve host '{hostname}': {exc}") from exc
        return False, False, None
    if not addresses:
        if fail_closed:
            raise RuntimeError(f"Host '{hostname}' resolved to no IP addresses.")
        return False, False, None

    has_private = False
    has_blocked = False
    first_private_ip: str | None = None
    for address in addresses:
        ip_addr = ipaddress.ip_address(address)
        if not ip_addr.is_global:
            has_private = True
            if first_private_ip is None:
                first_private_ip = address
            if _is_blocked_non_routable_ip(ip_addr):
                has_blocked = True
    return has_private, has_blocked, first_private_ip


def _inspect_private_origin_notice(
    url: str,
    configured_private_origins: frozenset[str],
) -> PrivateOriginNotice | None:
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or _is_loopback_host(parsed.hostname):
        return None
    has_private, has_blocked, first_private_ip = _classify_hostname_ips(
        parsed.hostname,
        fail_closed=False,
    )
    if not has_private or has_blocked or not first_private_ip:
        return None
    origin = _origin_url(url).casefold()
    return PrivateOriginNotice(
        origin=origin,
        ip=first_private_ip,
        allowlisted=origin in configured_private_origins,
    )


def _hostname_is_private(hostname: str, *, fail_closed: bool = False) -> bool:
    lowered = hostname.casefold()
    if lowered == "localhost" or lowered.endswith(".localhost"):
        return True
    try:
        return not ipaddress.ip_address(hostname).is_global
    except ValueError:
        pass
    cache = None if fail_closed else _PARSE_DNS_CACHE.get()
    if cache is not None and lowered in cache:
        return cache[lowered]
    has_private, _has_blocked, _first_ip = _classify_hostname_ips(
        hostname,
        fail_closed=fail_closed,
    )
    if cache is not None:
        cache[lowered] = has_private
    return has_private


def _validate_http_target(
    url: str,
    *,
    source_url: str,
    at_connect: bool = False,
    allowed_local_origins: frozenset[str] | None = None,
    allowed_private_origins: frozenset[str] | None = None,
) -> None:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise RuntimeError("Discovered URLs must use HTTP or HTTPS.")
    if parsed.username is not None or parsed.password is not None:
        raise RuntimeError("Discovered URLs must not contain credentials.")

    effective_local = (
        allowed_local_origins
        if allowed_local_origins is not None
        else _explicit_local_origin_set(source_url)
    )
    if _is_origin_locally_allowed(url, effective_local):
        return

    # Remote fetches/redirects/MCP endpoints must use HTTPS (no plaintext HTTP outside explicit loopback opt-in)
    if at_connect and parsed.scheme != "https":
        raise RuntimeError("Remote discovery URLs must use HTTPS.")

    effective_private = (
        allowed_private_origins
        if allowed_private_origins is not None
        else _ALLOWED_PRIVATE_ORIGINS.get()
    )

    # Always check target IP/DNS (never exempt equal non-loopback hostnames from private-IP checks)
    has_private, has_blocked, first_private_ip = _classify_hostname_ips(
        parsed.hostname,
        fail_closed=at_connect,
    )
    if has_private:
        if not has_blocked and _is_origin_privately_allowed(url, effective_private):
            return
        raise _private_ip_error(
            hostname=parsed.hostname,
            origin=_origin_url(url).casefold(),
            ip_str=first_private_ip,
            is_blocked_non_routable=has_blocked,
            source_hostname=urlsplit(source_url).hostname,
        )


def _connect_pinned_socket(
    host: str,
    port: int,
    *,
    scheme: str,
    timeout: float | None,
    source_url: str,
    allowed_local_origins: frozenset[str],
) -> socket.socket:
    target_url = f"{_normalize_origin_parts(scheme, host, port)}/"
    allow_loopback = _is_origin_locally_allowed(target_url, allowed_local_origins)
    if not allow_loopback and scheme != "https":
        raise RuntimeError("Remote discovery URLs must use HTTPS.")
    allow_private = _is_origin_privately_allowed(target_url, _ALLOWED_PRIVATE_ORIGINS.get())
    infos = _resolve_validated_peer_ips(
        host,
        port,
        allow_loopback=allow_loopback,
        allow_private=allow_private,
        source_hostname=urlsplit(source_url).hostname,
    )
    last_err: OSError | None = None
    for family, socktype, proto, _canonname, sockaddr in infos:
        sock = socket.socket(family, socktype, proto)
        try:
            if timeout is not None:
                sock.settimeout(timeout)
            sock.connect(sockaddr)
            return sock
        except OSError as exc:
            sock.close()
            last_err = exc
    raise RuntimeError(f"Failed to connect to '{host}:{port}': {last_err}")


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(
        self,
        host: str,
        port: int | None = None,
        timeout: float | None = None,
        *,
        source_url: str,
        allowed_local_origins: frozenset[str],
        **kwargs: Any,
    ) -> None:
        super().__init__(host, port=port, timeout=timeout, **kwargs)
        self._source_url = source_url
        self._allowed_local_origins = allowed_local_origins

    def connect(self) -> None:
        self.sock = _connect_pinned_socket(
            self.host,
            self.port,
            scheme="http",
            timeout=self.timeout,
            source_url=self._source_url,
            allowed_local_origins=self._allowed_local_origins,
        )


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(
        self,
        host: str,
        port: int | None = None,
        timeout: float | None = None,
        *,
        source_url: str,
        allowed_local_origins: frozenset[str],
        context: ssl.SSLContext | None = None,
        **kwargs: Any,
    ) -> None:
        ssl_ctx = context or ssl.create_default_context()
        super().__init__(host, port=port, timeout=timeout, context=ssl_ctx, **kwargs)
        self._source_url = source_url
        self._allowed_local_origins = allowed_local_origins

    def connect(self) -> None:
        raw_sock = _connect_pinned_socket(
            self.host,
            self.port,
            scheme="https",
            timeout=self.timeout,
            source_url=self._source_url,
            allowed_local_origins=self._allowed_local_origins,
        )
        try:
            self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)
        except Exception:
            raw_sock.close()
            raise


class _PinnedHTTPHandler(HTTPHandler):
    def __init__(self, *, source_url: str, allowed_local_origins: frozenset[str]) -> None:
        super().__init__()
        self._source_url = source_url
        self._allowed_local_origins = allowed_local_origins

    def http_open(self, req: Request):
        def _factory(host: str, **kwargs: Any) -> _PinnedHTTPConnection:
            return _PinnedHTTPConnection(
                host,
                source_url=self._source_url,
                allowed_local_origins=self._allowed_local_origins,
                **kwargs,
            )

        return self.do_open(_factory, req)


class _PinnedHTTPSHandler(HTTPSHandler):
    def __init__(self, *, source_url: str, allowed_local_origins: frozenset[str]) -> None:
        super().__init__(context=ssl.create_default_context())
        self._source_url = source_url
        self._allowed_local_origins = allowed_local_origins

    def https_open(self, req: Request):
        def _factory(host: str, **kwargs: Any) -> _PinnedHTTPSConnection:
            return _PinnedHTTPSConnection(
                host,
                source_url=self._source_url,
                allowed_local_origins=self._allowed_local_origins,
                context=self._context,
                **kwargs,
            )

        return self.do_open(_factory, req)


class _SafeRedirectHandler(HTTPRedirectHandler):
    def __init__(self, *, source_url: str, allowed_local_origins: frozenset[str]) -> None:
        super().__init__()
        self._source_url = source_url
        self._allowed_local_origins = allowed_local_origins

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urljoin(req.full_url, newurl)
        _validate_http_target(
            resolved,
            source_url=self._source_url,
            at_connect=True,
            allowed_local_origins=self._allowed_local_origins,
        )
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _open_url(
    request: Request,
    *,
    timeout: int,
    source_url: str | None = None,
    allowed_local_origins: frozenset[str] | None = None,
):
    anchor = source_url or request.full_url
    effective_local = (
        allowed_local_origins
        if allowed_local_origins is not None
        else _explicit_local_origin_set(anchor)
    )
    opener = build_opener(
        _PinnedHTTPHandler(source_url=anchor, allowed_local_origins=effective_local),
        _PinnedHTTPSHandler(source_url=anchor, allowed_local_origins=effective_local),
        _SafeRedirectHandler(source_url=anchor, allowed_local_origins=effective_local),
    )
    return opener.open(request, timeout=timeout)


def _valid_digest(value: str | None) -> bool:
    if value is None:
        return False
    algo, sep, hex_val = value.partition(":")
    if not sep:
        return False
    algo_lower = algo.strip().lower()
    expected_len = {"sha256": 64, "sha384": 96, "sha512": 128}.get(algo_lower)
    if expected_len is None:
        return False
    return re.fullmatch(rf"[0-9a-fA-F]{{{expected_len}}}", hex_val.strip()) is not None


def _looks_like_tar_archive(url: str) -> bool:
    return urlparse(url).path.lower().endswith((".tar.gz", ".tgz", ".tar"))


def _item_result(item: DiscoveryItem) -> FinderResult:
    return FinderResult(
        index=1,
        identifier=item.identifier or item.name,
        display_name=item.name,
        media_type=item.media_type,
        description=item.description,
        score=0,
        url=item.url,
        data=item.data,
        metadata=None,
        source=item.document_url,
        digest=item.digest,
        version=item.version,
        fetch_origin=item.document_url,
        expected_skill_name=item.expected_skill_name,
        has_data=item.has_data,
    )


def _render_sources_markdown(
    url: str,
    sources: list[DiscoverySource],
    *,
    notice: PrivateOriginNotice | None = None,
) -> str:
    lines = [f"# URL discovery for `{url}`", ""]
    if notice is not None:
        lines.extend([notice.markdown_notice(), ""])
    for source in sources:
        lines.extend(
            [
                f"## {source.title}",
                "",
                f"Provenance: **{source.kind}** via **{source.method}**  ",
                f"Document: <{source.document_url}>",
                "",
                "| type | resource | URL |",
                "| --- | --- | --- |",
            ]
        )
        for item in source.items:
            name = item.name.replace("|", "\\|")
            resource = f"**{name}**"
            if item.description:
                resource += f" — {item.description.replace('|', '\\|')}"
            lines.append(f"| {item.kind} | {resource} | {item.url or 'embedded'} |")
        lines.append("")
    lines.append("Interactive selection is only available from the terminal UI.")
    return "\n".join(lines)


async def _select_registry(ctx: PluginCommandActionContext) -> str | None:
    urls = _configured_registry_urls(ctx)
    if not urls:
        return None
    if len(urls) == 1 or not ctx.is_tui:
        return urls[0]
    registries = [FinderRegistry(index=index, url=url) for index, url in enumerate(urls, start=1)]
    selected = await _RegistryPicker(registries=registries).run_async()
    return selected.url if selected else None


def _resolve_registry_urls(config: dict[str, Any] | None) -> list[str]:
    cfg = config if isinstance(config, dict) else {}
    include_defaults = cfg.get("include_default_urls", True) is not False
    urls: list[str] = []

    for key in ("urls", "registries", "registry_urls"):
        configured = cfg.get(key)
        if isinstance(configured, str) and configured.strip():
            urls.append(configured.strip())
        elif isinstance(configured, list):
            urls.extend(
                entry.strip()
                for entry in configured
                if isinstance(entry, str) and entry.strip()
            )

    if include_defaults:
        urls.extend(ARD_REGISTRY_URLS)

    return list(
        dict.fromkeys(_registry_search_url(_normalize_ard_service_url(url)) for url in urls)
    )


def _configured_registry_urls(ctx: PluginCommandActionContext) -> list[str]:
    return _resolve_registry_urls(_discover_plugin_config(ctx))


def _discover_plugin_config(ctx: Any) -> dict[str, Any]:
    settings = getattr(ctx, "settings", None)
    if settings is None:
        return {}

    merged: dict[str, Any] = {}
    candidate_names = ["discover", "discover-dev"]
    for attr in ("plugin_name", "command_name"):
        val = getattr(ctx, attr, None)
        if isinstance(val, str) and val:
            candidate_names.append(val)
    for name in dict.fromkeys(candidate_names):
        config = settings.plugins.config.get(name)
        if isinstance(config, dict):
            merged.update(config)
    return merged


def _command_allowed_local_origins(
    ctx: Any,
    explicit_url: str | None = None,
) -> frozenset[str]:
    config = (
        _discover_plugin_config(ctx)
        if hasattr(ctx, "settings")
        else getattr(ctx, "config", None)
    )
    return _explicit_local_origin_set(explicit_url) | _local_origins_from_config(config)


def _command_allowed_private_origins(ctx: Any) -> frozenset[str]:
    config = (
        _discover_plugin_config(ctx)
        if hasattr(ctx, "settings")
        else getattr(ctx, "config", None)
    )
    return _private_origins_from_config(config)


def _tool_allowed_private_origins(ctx: Any) -> frozenset[str]:
    merged: dict[str, Any] = {}
    if getattr(ctx, "settings", None) is not None:
        merged.update(_discover_plugin_config(ctx))
    direct_config = getattr(ctx, "config", None)
    if isinstance(direct_config, dict):
        merged.update(direct_config)
    return _private_origins_from_config(merged)


def _build_ard_query_payload(
    query: str,
    *,
    federation: str = "auto",
    page_size: int = 10,
    context: dict[str, str] | None = None,
    filters: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    query_obj: dict[str, Any] = {"text": query}
    if context:
        query_obj["@context"] = dict(context)
    cleaned_filters = {k: list(v) for k, v in (filters or {}).items() if v}
    if cleaned_filters:
        query_obj["filter"] = cleaned_filters
    return {
        "query": query_obj,
        "federation": federation,
        "pageSize": page_size,
    }


def _disambiguate_finder_results(results: list[FinderResult]) -> list[FinderResult]:
    multi_version_ids = _multi_version_identifiers(results)
    if not multi_version_ids:
        return results
    return [
        replace(res, display_name=f"{res.display_name} ({res.version})")
        if res.identifier in multi_version_ids and res.version
        else res
        for res in results
    ]


async def _search_ard_split(
    registry_url: str,
    query: str,
    *,
    federation: str = "auto",
    follow_referrals: bool = False,
    page_size: int = 10,
    context: dict[str, str] | None = None,
    filters: dict[str, list[str]] | None = None,
    allowed_local_origins: frozenset[str] | None = None,
) -> tuple[list[FinderResult], list[FinderResult], list[str]]:
    payload = _build_ard_query_payload(
        query,
        federation=federation,
        page_size=page_size,
        context=context,
        filters=filters,
    )
    body, actual_registry_url = await asyncio.to_thread(
        _post_json,
        registry_url,
        payload,
        source_url=registry_url,
        allowed_local_origins=allowed_local_origins,
    )
    results = _parse_results(
        body.get("results", []),
        start_index=1,
        is_referral=False,
        fetch_origin=actual_registry_url,
    )
    referrals = _parse_results(
        body.get("referrals", []),
        start_index=len(results) + 1,
        is_referral=True,
        fetch_origin=actual_registry_url,
    )
    warnings: list[str] = []

    if not follow_referrals:
        return _disambiguate_finder_results(results), referrals, warnings

    nested_payload = _build_ard_query_payload(
        query,
        federation="none",
        page_size=page_size,
        context=context,
        filters=filters,
    )
    seen = {(result.identifier, result.version) for result in results}
    effective_local = (
        allowed_local_origins
        if allowed_local_origins is not None
        else _explicit_local_origin_set(registry_url)
    )
    for referral in referrals:
        try:
            nested_url = _registry_result_search_url(
                referral,
                source_url=actual_registry_url,
                allowed_local_origins=effective_local,
            )
            if nested_url is None:
                continue
            nested_body, actual_nested_url = await asyncio.to_thread(
                _post_json,
                nested_url,
                nested_payload,
                source_url=actual_registry_url,
                allowed_local_origins=allowed_local_origins,
            )
        except (RuntimeError, ValueError, OSError) as exc:
            warnings.append(f"Referral '{referral.display_name}' ({referral.url}) failed: {exc}")
            continue
        for result in _parse_results(
            nested_body.get("results", []),
            start_index=len(results) + 1,
            is_referral=False,
            fetch_origin=actual_nested_url,
        ):
            key = (result.identifier, result.version)
            if key in seen:
                continue
            seen.add(key)
            results.append(result)

    return _disambiguate_finder_results(results), referrals, warnings


def _parse_results(
    raw_results: object,
    *,
    start_index: int,
    is_referral: bool = False,
    fetch_origin: str | None = None,
) -> list[FinderResult]:
    if not isinstance(raw_results, list):
        return []

    results: list[FinderResult] = []
    for index, item in enumerate(raw_results, start=start_index):
        if not isinstance(item, dict):
            continue
        identifier = _str(item.get("identifier"))
        raw_media_type = _str(item.get("type")) or _str(item.get("mediaType"))
        media_type = _normalize_media_type(raw_media_type) if raw_media_type else ""
        has_data = "data" in item
        data = item.get("data") if has_data else None
        metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else None
        display_name = _resolve_entry_display_name(item, data, identifier, f"Result {index}")
        description = _resolve_entry_description(item, data)
        version = _resolve_entry_version(item, data)
        digest = _resolve_entry_digest(
            item,
            metadata,
            allow_legacy_metadata=(media_type == AI_SKILL_MEDIA_TYPE),
        )
        results.append(
            FinderResult(
                index=index,
                identifier=identifier,
                display_name=display_name,
                media_type=media_type,
                description=description,
                score=_float(item.get("score")),
                url=_optional_url(item.get("url")),
                data=data,
                metadata=metadata,
                source=_optional_url(item.get("source")),
                digest=digest,
                version=version,
                is_referral=is_referral,
                fetch_origin=fetch_origin,
                has_data=has_data,
            )
        )
    return results


def _registry_base_search_url(url: str) -> str:
    """Append /search to an ARD registry base URL's path (even if the base path ends with /search)."""
    parsed = urlsplit(url.strip())
    path = f"{parsed.path.rstrip('/')}/search"
    return urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, parsed.fragment))


def _registry_search_url(url: str) -> str:
    """Normalize a configured/CLI registry URL (append /search only if not already ending with /search)."""
    parsed = urlsplit(url.strip())
    path = parsed.path.rstrip("/")
    if not path.endswith("/search"):
        path = f"{path}/search"
    return urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, parsed.fragment))


def _registry_result_search_url(
    result: FinderResult,
    *,
    source_url: str,
    allowed_local_origins: frozenset[str] | None = None,
) -> str | None:
    data_url: str | None = None
    if result.url is None and isinstance(result.data, dict):
        _reject_inline_digest(result.digest)
        data_url = _optional_url(result.data.get("url"))
    url = result.url or data_url
    if not url:
        return None
    resolved = _resolved_discovery_url(
        url,
        source_url,
        allowed_local_origins=allowed_local_origins,
    )
    # ARD v0.91 §5.3: RegistryReferral URLs in referrals[] are already complete search endpoints;
    # registry entries in manifests/catalogs/results[] carry a base URL that ALWAYS appends /search.
    if result.is_referral:
        return resolved
    return _registry_base_search_url(resolved)


def _post_json(
    url: str,
    payload: dict[str, Any],
    *,
    source_url: str | None = None,
    allowed_local_origins: frozenset[str] | None = None,
) -> tuple[dict[str, Any], str]:
    anchor = source_url or url
    effective_local = (
        allowed_local_origins
        if allowed_local_origins is not None
        else _explicit_local_origin_set(anchor)
    )
    _validate_http_target(
        url,
        source_url=anchor,
        at_connect=True,
        allowed_local_origins=effective_local,
    )
    data = json.dumps(payload).encode("utf-8")
    request = Request(
        url,
        data=data,
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "fast-agent-discover-plugin/0.4",
        },
        method="POST",
    )
    try:
        with _open_url(
            request,
            timeout=30,
            source_url=anchor,
            allowed_local_origins=effective_local,
        ) as response:
            final_url = response.url
            raw_bytes = response.read(MAX_DOCUMENT_BYTES + 1)
            if len(raw_bytes) > MAX_DOCUMENT_BYTES:
                raise RuntimeError(f"Response exceeds {MAX_DOCUMENT_BYTES} bytes.")
            raw = raw_bytes.decode("utf-8")
    except HTTPError as exc:
        raise RuntimeError(_http_error_message(exc)) from exc
    except URLError as exc:
        raise RuntimeError(str(exc.reason)) from exc

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Registry returned invalid JSON: {_snippet(raw)}") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError("Agent Resource Discovery returned a non-object JSON response.")  # noqa: TRY004
    return parsed, final_url


async def _select_result(
    query: str,
    results: list[FinderResult],
    *,
    warnings: list[str] | None = None,
) -> FinderResult | None:
    picker = _FinderPicker(query=query, results=results, warnings=warnings)
    return await picker.run_async()


def _source_badge(kind: str) -> tuple[str, str]:
    normalized = kind.strip().lower()
    if "ard" in normalized and "registry" not in normalized:
        return ("[ARD]", "bold ansicyan")
    if "ai catalog" in normalized:
        return ("[AI Catalog]", "bold ansimagenta")
    if "skill" in normalized:
        return ("[Agent Skills]", "bold ansigreen")
    if "mcp" in normalized:
        return ("[MCP Card]", "bold ansiyellow")
    return (f"[{kind}]", "bold ansiblue")


def _display_url(url: str, max_len: int = 88) -> str:
    if len(url) <= max_len:
        return url
    parsed = urlsplit(url)
    base = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
    if parsed.query and len(base) + 5 <= max_len:
        return f"{base}?…"
    return _truncate(url, max_len)


def _item_kind_style(item: DiscoveryItem) -> tuple[str, bool]:
    if item.action_kind == "mcp":
        return ("bold ansiyellow", True)
    if item.action_kind == "skill":
        return ("bold ansigreen", True)
    if item.action_kind in {"catalog", "registry"}:
        return ("bold ansiblue", True)
    if item.action_kind == "doc":
        return ("bold ansicyan", True)
    return ("class:muted", False)


def _private_notice_window(notice: PrivateOriginNotice) -> Window:
    style = "ansicyan" if notice.allowlisted else "ansiyellow"
    return Window(
        FormattedTextControl(lambda: [(style, notice.banner_text())]),
        height=Dimension(min=1, max=3),
        wrap_lines=True,
    )


class _SourcePicker:
    def __init__(
        self,
        sources: list[DiscoverySource],
        *,
        notice: PrivateOriginNotice | None = None,
    ) -> None:
        self.sources = sources
        self.notice = notice
        self.index = 0
        control = FormattedTextControl(
            self._render,
            focusable=True,
            show_cursor=False,
            get_cursor_position=self._cursor_position,
        )
        window = Window(control, height=Dimension.exact(max(1, min(10, len(sources) * 2))))
        footer = Window(
            FormattedTextControl(
                lambda: [("class:muted", "Keys: ↑/↓ move · Enter open source · q/Esc cancel")]
            ),
            height=Dimension.exact(1),
        )
        body_windows = [_private_notice_window(notice), window, footer] if notice else [window, footer]
        self.app: Application[DiscoverySource | None] = Application(
            layout=Layout(Frame(HSplit(body_windows), title="URL discovery sources")),
            key_bindings=self._bindings(),
            style=build_picker_style(),
            full_screen=False,
            erase_when_done=True,
        )

    def _render(self) -> list[tuple[str, str]]:
        fragments: list[tuple[str, str]] = []
        for index, source in enumerate(self.sources):
            selected = index == self.index
            badge, badge_style = _source_badge(source.kind)
            count = len(source.items)
            count_label = f"{count} item" if count == 1 else f"{count} items"
            row_style = "class:selected" if selected else ""
            meta_style = "class:selected" if selected else "class:muted"
            active_badge_style = f"reverse {badge_style}" if selected else badge_style
            fragments.extend(
                [
                    (row_style, f"{'❯' if selected else ' '} "),
                    (active_badge_style, badge),
                    (row_style, f" {source.title}"),
                    (meta_style, f" · via {source.method} · {count_label}\n"),
                    (meta_style, f"   {_display_url(source.document_url)}\n"),
                ]
            )
        return fragments

    def _cursor_position(self) -> Point:
        return Point(x=0, y=self.index * 2)

    def _bindings(self) -> KeyBindings:
        kb = KeyBindings()

        @kb.add("up")
        def _up(event) -> None:
            self.index = (self.index - 1) % len(self.sources)
            event.app.invalidate()

        @kb.add("down")
        def _down(event) -> None:
            self.index = (self.index + 1) % len(self.sources)
            event.app.invalidate()

        @kb.add("enter")
        def _enter(event) -> None:
            event.app.exit(result=self.sources[self.index])

        @kb.add("q")
        @kb.add("escape")
        @kb.add("c-c")
        def _quit(event) -> None:
            event.app.exit(result=None)

        return kb

    async def run_async(self) -> DiscoverySource | None:
        return await self.app.run_async()


class _DiscoveryPicker:
    def __init__(
        self,
        source: DiscoverySource,
        *,
        breadcrumb: tuple[str, ...],
        notice: PrivateOriginNotice | None = None,
    ) -> None:
        self.source = source
        self.breadcrumb = breadcrumb
        self.notice = notice
        self.index = 0
        control = FormattedTextControl(
            self._render,
            focusable=True,
            show_cursor=False,
            get_cursor_position=self._cursor_position,
        )
        window = Window(
            control,
            height=Dimension.exact(max(1, min(10, len(source.items) * 2))),
            right_margins=[ScrollbarMargin(display_arrows=False)],
        )
        footer = Window(
            FormattedTextControl(self._render_footer),
            height=Dimension.exact(1),
        )
        body_windows = [_private_notice_window(notice), window, footer] if notice else [window, footer]
        self.app: Application[DiscoveryItem | str | None] = Application(
            layout=Layout(Frame(HSplit(body_windows), title=self._title())),
            key_bindings=self._bindings(),
            style=build_picker_style(),
            full_screen=False,
            erase_when_done=True,
        )

    def _title(self) -> str:
        breadcrumb = " › ".join(("sources", *self.breadcrumb))
        badge, _ = _source_badge(self.source.kind)
        return f"{badge} {breadcrumb} · via {self.source.method}"

    def _render_footer(self) -> list[tuple[str, str]]:
        if not self.source.items:
            return [("class:muted", "Keys: ←/b back to sources · q/Esc cancel")]
        item = self.source.items[self.index]
        _, actionable = _item_kind_style(item)
        if item.action_kind == "mcp":
            action_text, action_style = "Enter: MCP actions", "ansigreen"
        elif item.action_kind == "skill":
            action_text, action_style = "Enter: skill actions", "ansigreen"
        elif item.action_kind == "catalog":
            action_text, action_style = "Enter: open catalog", "ansiblue"
        elif item.action_kind == "registry":
            action_text, action_style = "Enter: search registry", "ansiblue"
        elif item.action_kind == "doc":
            action_text, action_style = (
                f"Enter: document actions ({item.media_type})",
                "ansicyan",
            )
        else:
            action_text = f"unsupported media type: {item.media_type}"
            action_style = "ansired"
        return [
            ("class:muted", "Keys: ↑/↓ move · "),
            (action_style if actionable else "ansired", action_text),
            ("class:muted", " · ←/b back to sources · q/Esc cancel"),
        ]

    def _render(self) -> list[tuple[str, str]]:
        rows: list[tuple[str, str]] = []
        for index, item in enumerate(self.source.items):
            selected = index == self.index
            kind_style, actionable = _item_kind_style(item)
            badge, badge_style = _source_badge(item.source_kind)
            if selected:
                row_style = "class:selected" if actionable else "reverse ansired"
                meta_style = row_style
                active_kind_style = f"reverse {kind_style}" if actionable else "reverse ansired"
                active_badge_style = f"reverse {badge_style}"
            else:
                row_style = "" if actionable else "class:muted"
                meta_style = "class:muted"
                active_kind_style = kind_style
                active_badge_style = badge_style
            rows.extend(
                [
                    (row_style, f"{'❯' if selected else ' '} "),
                    (active_kind_style, f"{item.kind:<8}"),
                    (
                        row_style,
                        f" {_truncate(item.name, 40):<40} {_truncate(item.description, 42)}\n",
                    ),
                    (meta_style, "   "),
                    (active_badge_style, badge),
                    (
                        meta_style,
                        f" via {item.source_method} · {item.media_type} · {_display_url(item.document_url)}\n",
                    ),
                ]
            )
        return rows or [("class:muted", "No entries.\n")]

    def _cursor_position(self) -> Point:
        return Point(x=0, y=self.index * 2)

    def _bindings(self) -> KeyBindings:
        kb = KeyBindings()

        @kb.add("up")
        def _up(event) -> None:
            if self.source.items:
                self.index = (self.index - 1) % len(self.source.items)
                event.app.invalidate()

        @kb.add("down")
        def _down(event) -> None:
            if self.source.items:
                self.index = (self.index + 1) % len(self.source.items)
                event.app.invalidate()

        @kb.add("enter")
        def _enter(event) -> None:
            event.app.exit(result=self.source.items[self.index] if self.source.items else "back")

        @kb.add("left")
        @kb.add("backspace")
        @kb.add("b")
        def _back(event) -> None:
            event.app.exit(result="back")

        @kb.add("q")
        @kb.add("escape")
        @kb.add("c-c")
        def _quit(event) -> None:
            event.app.exit(result=None)

        return kb

    async def run_async(self) -> DiscoveryItem | str | None:
        return await self.app.run_async()


class _FinderPicker:
    VISIBLE_ROWS = 10
    DETAILS_ROWS = 5

    def __init__(
        self,
        *,
        query: str,
        results: list[FinderResult],
        warnings: list[str] | None = None,
    ) -> None:
        self.query = query
        self.results = results
        self.warnings = list(warnings or [])
        self.index = 0

        self.selection_control = FormattedTextControl(
            self._render_results,
            focusable=True,
            show_cursor=False,
            get_cursor_position=self._cursor_position,
        )
        self.header_control = FormattedTextControl(self._render_header)
        self.details_control = FormattedTextControl(self._render_details)

        selection_window = Window(
            self.selection_control,
            wrap_lines=False,
            height=Dimension.exact(min(self.VISIBLE_ROWS, len(results))),
            dont_extend_height=True,
            ignore_content_width=True,
            always_hide_cursor=True,
            right_margins=[ScrollbarMargin(display_arrows=False)],
        )
        header_window = Window(
            self.header_control,
            height=Dimension.exact(1),
            dont_extend_height=True,
        )
        details_window = Window(
            self.details_control,
            height=Dimension.exact(self.DETAILS_ROWS),
            dont_extend_height=True,
        )
        body = HSplit(
            [
                Frame(
                    HSplit(
                        [
                            header_window,
                            selection_window,
                        ]
                    ),
                    title=f"Agent Resource Discovery: {query}",
                ),
                details_window,
            ]
        )
        self.app: Application[FinderResult | None] = Application(
            layout=Layout(body, focused_element=selection_window),
            key_bindings=self._create_key_bindings(),
            style=build_picker_style(),
            full_screen=False,
            mouse_support=False,
            erase_when_done=True,
        )

    @property
    def selected(self) -> FinderResult:
        self.index = max(0, min(self.index, len(self.results) - 1))
        return self.results[self.index]

    def _cursor_position(self) -> Point:
        return Point(x=0, y=self.index)

    def _terminal_cols(self) -> int:
        app = get_app_or_none()
        if app is not None:
            try:
                return max(1, app.output.get_size().columns)
            except (AttributeError, OSError, ValueError):
                return max(1, shutil.get_terminal_size((100, 20)).columns)
        return max(1, shutil.get_terminal_size((100, 20)).columns)

    def _result_widths(self) -> tuple[int, int]:
        width = max(60, self._terminal_cols() - 4)
        name_width = max(18, min(32, width // 3))
        description_width = max(20, width - name_width - 18)
        return name_width, description_width

    def _render_header(self) -> list[tuple[str, str]]:
        name_width, _ = self._result_widths()
        return [
            ("class:muted", f"  {'score':>5}  {'type':<5}  {'name':<{name_width}}  description")
        ]

    def _render_results(self) -> list[tuple[str, str]]:
        name_width, description_width = self._result_widths()
        fragments: list[tuple[str, str]] = []

        for index, result in enumerate(self.results):
            selected = index == self.index
            cursor = "❯ " if selected else "  "
            style = _row_style(
                selected=selected,
                supported=_is_supported_media_type(result.media_type),
                registry=result.media_type == AI_REGISTRY_MEDIA_TYPE,
            )
            fragments.append(
                (
                    style,
                    (
                        f"{cursor}{result.score:5.1f}  "
                        f"{result.kind[:5]:<5}  "
                        f"{_truncate(result.display_name, name_width):<{name_width}}  "
                        f"{_truncate(result.description, description_width)}\n"
                    ),
                )
            )
        return fragments

    def _render_details(self) -> list[tuple[str, str]]:
        result = self.selected
        has_payload = result.url is not None or result.data is not None
        action_kind = result.action_kind
        action = (
            "Enter: MCP actions"
            if action_kind == "mcp" and has_payload
            else "Enter: skill actions"
            if action_kind == "skill" and has_payload
            else "Enter: open registry"
            if action_kind == "registry" and has_payload
            else "no actionable URL or data"
            if action_kind in {"mcp", "skill", "registry"}
            else "unsupported"
        )
        data_url = _str(result.data.get("url")) if isinstance(result.data, dict) else ""
        location = result.url or data_url or result.identifier
        title_style = (
            "ansiblue"
            if action_kind == "registry"
            else "class:focus"
            if _is_supported_media_type(result.media_type) and has_payload
            else "ansired"
        )
        fragments: list[tuple[str, str]] = [
            (title_style, f"{result.display_name} · {result.kind} · score {result.score:.1f}\n"),
            ("", f"{_truncate(result.description, self._terminal_cols() - 2)}\n"),
            ("class:muted", f"{_truncate(location, self._terminal_cols() - 2)}\n"),
            ("class:muted", f"Keys: ↑/↓ move · {action} · q/Esc/Ctrl-C cancel"),
        ]
        if self.warnings:
            summary = f"Warning ({len(self.warnings)}): {self.warnings[0]}"
            fragments.append(("ansiyellow", f"\n{_truncate(summary, self._terminal_cols() - 2)}"))
        return fragments

    def _move(self, delta: int) -> None:
        self.index = (self.index + delta) % len(self.results)

    def _create_key_bindings(self) -> KeyBindings:
        kb = KeyBindings()

        @kb.add("up")
        def _up(event) -> None:
            self._move(-1)
            event.app.invalidate()

        @kb.add("down")
        def _down(event) -> None:
            self._move(1)
            event.app.invalidate()

        @kb.add("enter")
        def _accept(event) -> None:
            event.app.exit(result=self.selected)

        @kb.add("q")
        @kb.add("escape")
        @kb.add("c-c")
        def _quit(event) -> None:
            event.app.exit(result=None)

        return kb

    async def run_async(self) -> FinderResult | None:
        return await self.app.run_async()


class _SkillActionPicker:
    VISIBLE_ROWS = 3

    def __init__(self, *, result: FinderResult) -> None:
        self.result = result
        can_install = result.url is not None
        self.actions = [
            SkillAction(
                "Install Skill",
                "install",
                enabled=can_install,
                hint="" if can_install else "requires download URL",
            ),
            SkillAction(
                "Add to User Prompt",
                "prompt",
                enabled=_can_add_skill_to_prompt(result),
                hint="" if _can_add_skill_to_prompt(result) else "not available for bundles/repos",
            ),
            SkillAction("Cancel", "cancel"),
        ]
        self.index = 0
        self._normalize_index()

        self.selection_control = FormattedTextControl(
            self._render_actions,
            focusable=True,
            show_cursor=False,
            get_cursor_position=self._cursor_position,
        )
        self.details_control = FormattedTextControl(self._render_details)

        selection_window = Window(
            self.selection_control,
            wrap_lines=False,
            height=Dimension.exact(self.VISIBLE_ROWS),
            dont_extend_height=True,
            ignore_content_width=True,
            always_hide_cursor=True,
        )
        details_window = Window(
            self.details_control,
            height=Dimension.exact(4),
            dont_extend_height=True,
        )
        body = HSplit(
            [
                Frame(selection_window, title=f"Skill: {result.display_name}"),
                details_window,
            ]
        )
        self.app: Application[str | None] = Application(
            layout=Layout(body, focused_element=selection_window),
            key_bindings=self._create_key_bindings(),
            style=build_picker_style(),
            full_screen=False,
            mouse_support=False,
            erase_when_done=True,
        )

    @property
    def selected(self) -> SkillAction:
        self._normalize_index()
        return self.actions[self.index]

    def _normalize_index(self) -> None:
        self.index = max(0, min(self.index, len(self.actions) - 1))
        if self.actions[self.index].enabled:
            return
        for offset in range(1, len(self.actions) + 1):
            candidate = (self.index + offset) % len(self.actions)
            if self.actions[candidate].enabled:
                self.index = candidate
                return

    def _cursor_position(self) -> Point | None:
        return Point(x=0, y=self.index)

    def _terminal_cols(self) -> int:
        app = get_app_or_none()
        if app is not None:
            try:
                return max(1, app.output.get_size().columns)
            except (AttributeError, OSError, ValueError):
                return max(1, shutil.get_terminal_size((100, 20)).columns)
        return max(1, shutil.get_terminal_size((100, 20)).columns)

    def _render_actions(self) -> list[tuple[str, str]]:
        fragments: list[tuple[str, str]] = []
        for index, action in enumerate(self.actions):
            selected = index == self.index
            cursor = "❯ " if selected else "  "
            suffix = f" ({action.hint})" if action.hint else ""
            style = _action_style(selected=selected, enabled=action.enabled)
            fragments.append((style, f"{cursor}{action.label}{suffix}\n"))
        return fragments

    def _render_details(self) -> list[tuple[str, str]]:
        location = self.result.url or self.result.identifier
        return [
            ("class:focus", f"{self.result.display_name} · score {self.result.score:.1f}\n"),
            ("", f"{_truncate(self.result.description, self._terminal_cols() - 2)}\n"),
            ("class:muted", f"{_truncate(location, self._terminal_cols() - 2)}\n"),
            ("class:muted", "Keys: ↑/↓ move · Enter select · q/Esc/Ctrl-C cancel"),
        ]

    def _move(self, delta: int) -> None:
        for offset in range(1, len(self.actions) + 1):
            candidate = (self.index + (delta * offset)) % len(self.actions)
            if self.actions[candidate].enabled:
                self.index = candidate
                return

    def _create_key_bindings(self) -> KeyBindings:
        kb = KeyBindings()

        @kb.add("up")
        def _up(event) -> None:
            self._move(-1)
            event.app.invalidate()

        @kb.add("down")
        def _down(event) -> None:
            self._move(1)
            event.app.invalidate()

        @kb.add("enter")
        def _accept(event) -> None:
            action = self.selected
            event.app.exit(result=action.value if action.enabled else None)

        @kb.add("q")
        @kb.add("escape")
        @kb.add("c-c")
        def _quit(event) -> None:
            event.app.exit(result=None)

        return kb

    async def run_async(self) -> str | None:
        return await self.app.run_async()


class _McpActionPicker:
    VISIBLE_ROWS = 4

    def __init__(self, *, result: FinderResult, can_connect: bool) -> None:
        self.result = result
        self.actions = [
            SkillAction(
                "Connect MCP Server",
                "connect",
                enabled=can_connect,
                hint="" if can_connect else "runtime MCP unavailable",
            ),
            SkillAction(
                "Edit URL & Connect MCP Server",
                "edit_connect",
                enabled=can_connect,
                hint="" if can_connect else "runtime MCP unavailable",
            ),
            SkillAction(
                "Add MCP Config to User Prompt",
                "prompt",
                enabled=_can_add_mcp_to_prompt(result),
                hint="" if _can_add_mcp_to_prompt(result) else "no server data/card URL",
            ),
            SkillAction("Cancel", "cancel"),
        ]
        self.index = 0
        self._normalize_index()

        self.selection_control = FormattedTextControl(
            self._render_actions,
            focusable=True,
            show_cursor=False,
            get_cursor_position=self._cursor_position,
        )
        self.details_control = FormattedTextControl(self._render_details)

        selection_window = Window(
            self.selection_control,
            wrap_lines=False,
            height=Dimension.exact(self.VISIBLE_ROWS),
            dont_extend_height=True,
            ignore_content_width=True,
            always_hide_cursor=True,
        )
        details_window = Window(
            self.details_control,
            height=Dimension.exact(4),
            dont_extend_height=True,
        )
        body = HSplit(
            [
                Frame(selection_window, title=f"MCP Server: {result.display_name}"),
                details_window,
            ]
        )
        self.app: Application[str | None] = Application(
            layout=Layout(body, focused_element=selection_window),
            key_bindings=self._create_key_bindings(),
            style=build_picker_style(),
            full_screen=False,
            mouse_support=False,
            erase_when_done=True,
        )

    @property
    def selected(self) -> SkillAction:
        self._normalize_index()
        return self.actions[self.index]

    def _normalize_index(self) -> None:
        self.index = max(0, min(self.index, len(self.actions) - 1))
        if self.actions[self.index].enabled:
            return
        for offset in range(1, len(self.actions) + 1):
            candidate = (self.index + offset) % len(self.actions)
            if self.actions[candidate].enabled:
                self.index = candidate
                return

    def _cursor_position(self) -> Point | None:
        return Point(x=0, y=self.index)

    def _terminal_cols(self) -> int:
        app = get_app_or_none()
        if app is not None:
            try:
                return max(1, app.output.get_size().columns)
            except (AttributeError, OSError, ValueError):
                return max(1, shutil.get_terminal_size((100, 20)).columns)
        return max(1, shutil.get_terminal_size((100, 20)).columns)

    def _render_actions(self) -> list[tuple[str, str]]:
        fragments: list[tuple[str, str]] = []
        for index, action in enumerate(self.actions):
            selected = index == self.index
            cursor = "❯ " if selected else "  "
            suffix = f" ({action.hint})" if action.hint else ""
            style = _action_style(selected=selected, enabled=action.enabled)
            fragments.append((style, f"{cursor}{action.label}{suffix}\n"))
        return fragments

    def _render_details(self) -> list[tuple[str, str]]:
        data_url = _str(self.result.data.get("url")) if isinstance(self.result.data, dict) else ""
        location = self.result.url or data_url or self.result.identifier
        return [
            ("class:focus", f"{self.result.display_name} · score {self.result.score:.1f}\n"),
            ("", f"{_truncate(self.result.description, self._terminal_cols() - 2)}\n"),
            ("class:muted", f"{_truncate(location, self._terminal_cols() - 2)}\n"),
            ("class:muted", "Keys: ↑/↓ move · Enter select · q/Esc/Ctrl-C cancel"),
        ]

    def _move(self, delta: int) -> None:
        for offset in range(1, len(self.actions) + 1):
            candidate = (self.index + (delta * offset)) % len(self.actions)
            if self.actions[candidate].enabled:
                self.index = candidate
                return

    def _create_key_bindings(self) -> KeyBindings:
        kb = KeyBindings()

        @kb.add("up")
        def _up(event) -> None:
            self._move(-1)
            event.app.invalidate()

        @kb.add("down")
        def _down(event) -> None:
            self._move(1)
            event.app.invalidate()

        @kb.add("enter")
        def _accept(event) -> None:
            action = self.selected
            event.app.exit(result=action.value if action.enabled else None)

        @kb.add("q")
        @kb.add("escape")
        @kb.add("c-c")
        def _quit(event) -> None:
            event.app.exit(result=None)

        return kb

    async def run_async(self) -> str | None:
        return await self.app.run_async()


class _RegistryPicker:
    VISIBLE_ROWS = 6

    def __init__(self, *, registries: list[FinderRegistry]) -> None:
        self.registries = registries
        self.index = 0

        self.selection_control = FormattedTextControl(
            self._render_registries,
            focusable=True,
            show_cursor=False,
            get_cursor_position=self._cursor_position,
        )
        self.header_control = FormattedTextControl(lambda: [("class:muted", "  Registry")])
        selection_window = Window(
            self.selection_control,
            wrap_lines=False,
            height=Dimension.exact(min(self.VISIBLE_ROWS, max(1, len(registries)))),
            dont_extend_height=True,
            ignore_content_width=True,
            always_hide_cursor=True,
            right_margins=[ScrollbarMargin(display_arrows=False)],
        )
        header_window = Window(
            self.header_control,
            height=Dimension.exact(1),
            dont_extend_height=True,
        )
        body = Frame(
            HSplit(
                [
                    header_window,
                    selection_window,
                ]
            ),
            title="Choose ARD registry",
        )
        self.app: Application[FinderRegistry | None] = Application(
            layout=Layout(body, focused_element=selection_window),
            key_bindings=self._create_key_bindings(),
            style=build_picker_style(),
            full_screen=False,
            mouse_support=False,
            erase_when_done=True,
        )

    @property
    def selected(self) -> FinderRegistry:
        self.index = max(0, min(self.index, len(self.registries) - 1))
        return self.registries[self.index]

    def _cursor_position(self) -> Point | None:
        if not self.registries:
            return None
        return Point(x=0, y=self.index)

    def _terminal_cols(self) -> int:
        app = get_app_or_none()
        if app is not None:
            try:
                return max(1, app.output.get_size().columns)
            except (AttributeError, OSError, ValueError):
                return max(1, shutil.get_terminal_size((100, 20)).columns)
        return max(1, shutil.get_terminal_size((100, 20)).columns)

    def _render_registries(self) -> list[tuple[str, str]]:
        width = max(60, self._terminal_cols() - 4)
        fragments: list[tuple[str, str]] = []
        for index, registry in enumerate(self.registries):
            selected = index == self.index
            cursor = "❯ " if selected else "  "
            style = "class:selected" if selected else ""
            fragments.append(
                (
                    style,
                    f"{cursor}{_truncate(registry.display_name, width - 2)}\n",
                )
            )
        return fragments

    def _move(self, delta: int) -> None:
        if not self.registries:
            return
        self.index = (self.index + delta) % len(self.registries)

    def _create_key_bindings(self) -> KeyBindings:
        kb = KeyBindings()

        @kb.add("up")
        def _up(event) -> None:
            self._move(-1)
            event.app.invalidate()

        @kb.add("down")
        def _down(event) -> None:
            self._move(1)
            event.app.invalidate()

        @kb.add("enter")
        def _accept(event) -> None:
            event.app.exit(result=self.selected)

        @kb.add("q")
        @kb.add("escape")
        @kb.add("c-c")
        def _quit(event) -> None:
            event.app.exit(result=None)

        return kb

    async def run_async(self) -> FinderRegistry | None:
        return await self.app.run_async()


class _McpUrlEditor:
    def __init__(
        self,
        *,
        title: str,
        initial_url: str,
        transport: str = "http",
    ) -> None:
        self.title = title
        self.transport = transport
        self.buffer = Buffer(document=None, multiline=False)
        if initial_url:
            self.buffer.text = initial_url
            self.buffer.cursor_position = len(initial_url)
        self.error_text = ""

        header = Window(
            FormattedTextControl(self._render_header),
            height=Dimension.exact(1),
        )
        input_row = VSplit(
            [
                Window(
                    FormattedTextControl(lambda: [("bold ansicyan", "URL ❯ ")]),
                    width=Dimension.exact(6),
                    height=Dimension.exact(1),
                ),
                Window(
                    BufferControl(buffer=self.buffer),
                    height=Dimension.exact(1),
                ),
            ]
        )
        footer = Window(
            FormattedTextControl(self._render_footer),
            height=Dimension.exact(1),
        )
        self.app: Application[str | None] = Application(
            layout=Layout(
                Frame(
                    HSplit([header, input_row, footer]),
                    title=f"Edit MCP URL · {title}",
                ),
                focused_element=input_row.children[1],
            ),
            key_bindings=self._bindings(),
            style=build_picker_style(),
            full_screen=False,
            erase_when_done=True,
        )

    def _render_header(self) -> list[tuple[str, str]]:
        return [
            ("bold ansiblue", self.title),
            ("class:muted", f" · transport {self.transport}"),
        ]

    def _render_footer(self) -> list[tuple[str, str]]:
        if self.error_text:
            return [("ansired", self.error_text)]
        return [("class:muted", "Keys: Enter connect · Esc/Ctrl-C cancel")]

    def _bindings(self) -> KeyBindings:
        kb = KeyBindings()

        @kb.add("enter")
        def _accept(event) -> None:
            value = self.buffer.text.strip()
            if not value:
                event.app.exit(result=None)
                return
            event.app.exit(result=value)

        @kb.add("escape")
        @kb.add("c-c")
        def _cancel(event) -> None:
            event.app.exit(result=None)

        return kb

    async def run_async(self) -> str | None:
        return await self.app.run_async()


def _url_origin_tuple(url: str) -> tuple[str, str, int | None]:
    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port
    if port is None:
        if scheme == "http":
            port = 80
        elif scheme == "https":
            port = 443
    return scheme, host, port


def _rebuild_edited_mcp_settings(
    ctx: PluginCommandActionContext,
    base_config: MCPServerSettings,
    edited_url: str,
) -> tuple[MCPServerSettings, bool]:
    """Rebuild guarded MCP settings for an edited URL; drops card headers if origin changed."""
    normalized = _normalize_discovery_url(edited_url)
    edited_allowed_local = _command_allowed_local_origins(ctx, explicit_url=normalized)
    _validate_http_target(
        normalized,
        source_url=normalized,
        at_connect=True,
        allowed_local_origins=edited_allowed_local,
    )
    payload: dict[str, Any] = {
        "name": base_config.name,
        "url": normalized,
        "transport": base_config.transport,
    }
    if base_config.description:
        payload["description"] = base_config.description

    headers_dropped = False
    if base_config.headers:
        if base_config.url and _url_origin_tuple(base_config.url) == _url_origin_tuple(normalized):
            payload["headers"] = dict(base_config.headers)
        else:
            headers_dropped = True

    return (
        _build_guarded_mcp_settings(payload, allowed_local_origins=edited_allowed_local),
        headers_dropped,
    )


async def _attach_mcp_result(
    ctx: PluginCommandActionContext,
    result: FinderResult,
    *,
    allowed_local_origins: frozenset[str] | None = None,
    edit_url: bool = False,
) -> PluginCommandActionResult:
    if ctx.runtime is None:
        return PluginCommandActionResult(message="Runtime MCP capabilities are not available.")

    effective_local = (
        allowed_local_origins
        if allowed_local_origins is not None
        else _command_allowed_local_origins(ctx, explicit_url=result.fetch_origin or result.url)
    )
    server_name = _server_name(result)
    try:
        server_config = await _mcp_server_settings(
            result,
            server_name,
            allowed_local_origins=effective_local,
        )
    except (RuntimeError, ValueError, OSError) as exc:
        return PluginCommandActionResult(message=f"Failed to prepare MCP server config: {exc}")

    headers_dropped = False
    if edit_url:
        try:
            edited = await _McpUrlEditor(
                title=result.display_name,
                initial_url=server_config.url or "",
                transport=str(server_config.transport or "http"),
            ).run_async()
        except KeyboardInterrupt:
            return PluginCommandActionResult()
        if not edited:
            return PluginCommandActionResult()
        if edited != (server_config.url or ""):
            try:
                server_config, headers_dropped = _rebuild_edited_mcp_settings(
                    ctx,
                    server_config,
                    edited,
                )
            except (RuntimeError, ValueError, OSError) as exc:
                return PluginCommandActionResult(message=f"Invalid edited MCP URL: {exc}")

    attach_result = await ctx.runtime.attach_mcp_server(
        server_name=server_name,
        server_config=server_config,
    )
    if attach_result.already_attached:
        summary_message = (
            f"MCP server '{attach_result.server_name}' is already attached "
            "(detach first with `/mcp detach` to reconnect with a different URL)."
        )
        return PluginCommandActionResult(message=summary_message)

    summary_message = f"Connected MCP server: {attach_result.server_name}"
    notes: list[str] = []
    if headers_dropped:
        notes.append("Card-derived headers were dropped because the URL origin changed.")
    description = result.description or ""
    if notes:
        sep = "\n\n" if description else ""
        description = f"{description}{sep}" + "\n".join(f"*{n}*" for n in notes)
    markdown = _render_connected_mcp_markdown(
        server_name=attach_result.server_name,
        tools_added=list(attach_result.tools_added),
        description=description,
    )
    return PluginCommandActionResult(message=summary_message, markdown=markdown)


def _strip_server_tool_prefix(server_name: str, tool_name: str) -> str:
    prefix = f"{server_name}__"
    if tool_name.startswith(prefix):
        return tool_name[len(prefix) :]
    return tool_name


def _render_connected_mcp_markdown(
    *,
    server_name: str,
    tools_added: list[str],
    description: str | None = None,
    max_listed: int = 20,
) -> str:
    lines = [f"### Connected MCP server: `{server_name}`"]
    if description:
        lines.extend(["", description.strip()])
    if tools_added:
        prefix = f"{server_name}__"
        has_prefix = any(name.startswith(prefix) for name in tools_added)
        header = f"**Tools added ({len(tools_added)})**"
        if has_prefix:
            header += f" · prefix `{prefix}`"
        lines.extend(["", header, ""])
        for index, raw_name in enumerate(tools_added[:max_listed], 1):
            short_name = _strip_server_tool_prefix(server_name, raw_name)
            lines.append(f"{index}. `{short_name}`")
        remaining = len(tools_added) - max_listed
        if remaining > 0:
            lines.append(f"   *…and {remaining} more*")
        lines.extend(["", "*Use `/tools` to inspect schemas or `/mcp` to manage connected servers.*"])
    else:
        lines.extend(["", "*No new tools added. Use `/mcp` to inspect server status.*"])
    return "\n".join(lines)


async def _handle_mcp_result(
    ctx: PluginCommandActionContext,
    result: FinderResult,
    *,
    allowed_local_origins: frozenset[str] | None = None,
) -> PluginCommandActionResult:
    if result.url is None and result.data is None:
        return PluginCommandActionResult(
            message="Selected MCP result did not include a URL or embedded server card."
        )
    effective_local = (
        allowed_local_origins
        if allowed_local_origins is not None
        else _command_allowed_local_origins(ctx, explicit_url=result.fetch_origin or result.url)
    )
    try:
        action = await _McpActionPicker(
            result=result,
            can_connect=ctx.runtime is not None,
        ).run_async()
    except KeyboardInterrupt:
        return PluginCommandActionResult()
    if action in {None, "cancel"}:
        return PluginCommandActionResult()
    if action == "connect":
        return await _attach_mcp_result(ctx, result, allowed_local_origins=effective_local)
    if action == "edit_connect":
        return await _attach_mcp_result(
            ctx,
            result,
            allowed_local_origins=effective_local,
            edit_url=True,
        )
    return await _prefill_mcp_result(result, allowed_local_origins=effective_local)


async def _mcp_server_settings(
    result: FinderResult,
    server_name: str,
    *,
    allowed_local_origins: frozenset[str] | None = None,
) -> MCPServerSettings:
    description = result.description or result.display_name
    if result.data is not None:
        if not isinstance(result.data, dict):
            raise RuntimeError("MCP server card data must be a JSON object.")
        _reject_inline_digest(result.digest)
        effective_local = (
            allowed_local_origins
            if allowed_local_origins is not None
            else _explicit_local_origin_set(result.fetch_origin)
        )
        return _mcp_settings_from_card(
            dict(result.data),
            server_name=server_name,
            description=description,
            source_url=result.fetch_origin,
            allowed_local_origins=effective_local,
        )
    if result.url:
        effective_local = (
            allowed_local_origins
            if allowed_local_origins is not None
            else _explicit_local_origin_set(result.fetch_origin or result.url)
        )
        if result.media_type == MCP_SERVER_MEDIA_TYPE:
            card = await asyncio.to_thread(
                _fetch_verified_json,
                result.url,
                digest=result.digest,
                source_url=result.fetch_origin,
                allowed_local_origins=effective_local,
                accept=MCP_SERVER_MEDIA_TYPE,
            )
            return _mcp_settings_from_card(
                card,
                server_name=server_name,
                description=description,
                source_url=result.url,
                allowed_local_origins=effective_local,
            )
        _validate_http_target(
            result.url,
            source_url=result.fetch_origin or result.url,
            at_connect=True,
            allowed_local_origins=effective_local,
        )
        return _build_guarded_mcp_settings(
            {
                "name": server_name,
                "description": description,
                "url": result.url,
            },
            allowed_local_origins=effective_local,
        )
    raise RuntimeError("MCP result did not include server card data or a URL.")


def _server_name(result: FinderResult) -> str:
    data = result.data if isinstance(result.data, dict) else {}
    data_name = _str(data.get("name"))
    if data_name:
        return _slug(data_name)
    metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    metadata_space_id = _str(metadata.get("spaceId"))
    if metadata_space_id:
        return _slug(f"hf-space-{metadata_space_id}")
    return _slug(result.display_name or result.identifier or "discover-mcp")


async def _prefill_mcp_result(
    result: FinderResult,
    *,
    allowed_local_origins: frozenset[str] | None = None,
) -> PluginCommandActionResult:
    if not _can_add_mcp_to_prompt(result):
        return PluginCommandActionResult(
            message="Add to User Prompt requires MCP server data or a server card URL."
        )

    try:
        payload, label = await _mcp_prompt_payload(
            result,
            allowed_local_origins=allowed_local_origins,
        )
    except (RuntimeError, ValueError, OSError) as exc:
        return PluginCommandActionResult(message=f"Failed to prepare MCP prompt config: {exc}")

    prefill = (
        "Use this discovered MCP server configuration if it is useful for the task below.\n\n"
        f"Discovered MCP server: {result.display_name}\n\n"
        f"{result.description}\n\n"
        f"{label}:\n\n"
        "```json\n"
        f"{json.dumps(payload, indent=2, sort_keys=True)}\n"
        "```\n"
    )
    return PluginCommandActionResult(
        message=f"Added MCP config to prompt: {result.display_name}",
        buffer_prefill=prefill,
    )


async def _mcp_prompt_payload(
    result: FinderResult,
    *,
    allowed_local_origins: frozenset[str] | None = None,
) -> tuple[dict[str, Any], str]:
    server_name = _server_name(result)
    if result.media_type == MCP_SERVER_MEDIA_TYPE and result.url:
        card = await asyncio.to_thread(
            _fetch_verified_json,
            result.url,
            digest=result.digest,
            source_url=result.fetch_origin,
            allowed_local_origins=allowed_local_origins,
            accept=MCP_SERVER_MEDIA_TYPE,
        )
        return card, "MCP server card"
    if result.media_type == MCP_SERVER_MEDIA_TYPE and isinstance(result.data, dict):
        _reject_inline_digest(result.digest)
        return dict(result.data), "MCP server card"

    data = dict(result.data) if isinstance(result.data, dict) else {}
    data.setdefault("name", server_name)
    data.setdefault("description", result.description or result.display_name)
    if not data.get("url") and result.url:
        data["url"] = result.url

    server_config = {key: value for key, value in data.items() if key != "name"}
    return {"mcpServers": {server_name: server_config}}, "mcp.json"


async def _handle_skill_result(
    ctx: PluginCommandActionContext,
    query: str,
    result: FinderResult,
    *,
    allowed_local_origins: frozenset[str] | None = None,
) -> PluginCommandActionResult:
    if result.url is None and result.data is None:
        return PluginCommandActionResult(
            message="Selected skill did not include a URL or embedded content."
        )
    effective_local = (
        allowed_local_origins
        if allowed_local_origins is not None
        else _command_allowed_local_origins(ctx, explicit_url=result.fetch_origin or result.url)
    )
    try:
        action = await _SkillActionPicker(result=result).run_async()
    except KeyboardInterrupt:
        return PluginCommandActionResult()
    if action in {None, "cancel"}:
        return PluginCommandActionResult()
    if action == "install":
        return await _install_skill_result(ctx, result, allowed_local_origins=effective_local)
    return await _prefill_skill_result(query, result, allowed_local_origins=effective_local)


class _DocActionPicker:
    def __init__(self, item: DiscoveryItem) -> None:
        self.item = item
        self.index = 0
        self.actions: list[tuple[str, str]] = [
            ("attach", "Attach text to next prompt (non-standard, <= 64 KB)"),
            ("reference", "Insert URL reference into next prompt"),
            ("preview", "Preview in terminal"),
            ("cancel", "Cancel"),
        ]
        control = FormattedTextControl(
            self._render,
            focusable=True,
            show_cursor=False,
            get_cursor_position=lambda: Point(x=0, y=self.index),
        )
        header = Window(
            FormattedTextControl(
                lambda: [
                    ("bold ansicyan", f"{self.item.name} · {self.item.media_type}\n"),
                    ("class:muted", f"{_display_url(self.item.url or self.item.document_url)}"),
                ]
            ),
            height=Dimension.exact(2),
        )
        window = Window(control, height=Dimension.exact(len(self.actions)))
        self.app: Application[str | None] = Application(
            layout=Layout(Frame(HSplit([header, window]), title="Document actions (non-standard)")),
            key_bindings=self._bindings(),
            style=build_picker_style(),
            full_screen=False,
            erase_when_done=True,
        )

    def _render(self) -> list[tuple[str, str]]:
        return [
            (
                "class:selected" if idx == self.index else "",
                f"{'❯' if idx == self.index else ' '} {label}\n",
            )
            for idx, (_, label) in enumerate(self.actions)
        ]

    def _bindings(self) -> KeyBindings:
        kb = KeyBindings()

        @kb.add("up")
        def _up(event) -> None:
            self.index = (self.index - 1) % len(self.actions)
            event.app.invalidate()

        @kb.add("down")
        def _down(event) -> None:
            self.index = (self.index + 1) % len(self.actions)
            event.app.invalidate()

        @kb.add("enter")
        def _enter(event) -> None:
            event.app.exit(result=self.actions[self.index][0])

        @kb.add("q")
        @kb.add("escape")
        @kb.add("c-c")
        def _quit(event) -> None:
            event.app.exit(result="cancel")

        return kb

    async def run_async(self) -> str | None:
        return await self.app.run_async()


async def _handle_doc_result(
    query: str,
    item: DiscoveryItem,
    *,
    allowed_local_origins: frozenset[str] | None = None,
) -> PluginCommandActionResult:
    try:
        action = await _DocActionPicker(item).run_async()
    except KeyboardInterrupt:
        return PluginCommandActionResult()
    if action in {None, "cancel"}:
        return PluginCommandActionResult()
    if action == "reference":
        target = item.url or item.document_url
        lines = [
            f"Discovered document: {item.name} ({item.media_type})",
            f"URL: {target}",
        ]
        if item.description:
            lines.append(f"Description: {item.description}")
        if query:
            lines.append(f"Task: {query}")
        return PluginCommandActionResult(
            message=f"Added document reference: {item.name}",
            buffer_prefill="\n".join(lines) + "\n",
        )

    if item.url is None:
        if isinstance(item.data, str):
            raw_bytes = item.data.encode("utf-8")
        elif item.data is not None:
            raw_bytes = json.dumps(item.data, indent=2).encode("utf-8")
        else:
            return PluginCommandActionResult(message="Selected document has no URL or inline data.")
    else:
        try:
            doc = await asyncio.to_thread(
                _fetch_document,
                item.url,
                source_url=item.document_url,
                allowed_local_origins=allowed_local_origins,
            )
            _verify_artifact_digest(doc.body, item.digest)
            raw_bytes = doc.body
        except (RuntimeError, ValueError, OSError) as exc:
            return PluginCommandActionResult(message=f"Failed to fetch document: {exc}")

    text = raw_bytes.decode("utf-8", errors="replace")
    if action == "preview":
        preview_lines = text.splitlines()[:40]
        snippet = "\n".join(preview_lines)
        if len(snippet) > 4000:
            snippet = snippet[:4000] + "\n…"
        size_kb = len(raw_bytes) / 1024
        md = (
            f"### {item.name} (`{item.media_type}`, {size_kb:.1f} KB)\n"
            f"Source: {item.url or item.document_url}\n\n"
            f"```\n{snippet}\n```"
        )
        return PluginCommandActionResult(markdown=md)

    if len(raw_bytes) > MAX_DOC_PROMPT_BYTES:
        size_kb = len(raw_bytes) / 1024
        return PluginCommandActionResult(
            message=(
                f"{item.name} is {size_kb:.1f} KB (limit {MAX_DOC_PROMPT_BYTES // 1024} KB for inline prompt attach). "
                "Use 'Insert URL reference into next prompt' instead."
            )
        )
    task_line = f"Task: {query}\n\n" if query else ""
    prefill = (
        f"Use this discovered document ({item.name}, {item.media_type}) as context.\n\n"
        f"{task_line}"
        f"Source: {item.url or item.document_url}\n\n"
        f"{text.strip()}\n"
    )
    return PluginCommandActionResult(
        message=f"Attached document ({len(raw_bytes) / 1024:.1f} KB): {item.name}",
        buffer_prefill=prefill,
    )


def _resolve_skill_descriptor(
    url: str,
    *,
    media_type: str | None,
    digest: str | None,
    source_url: str | None = None,
    allowed_local_origins: frozenset[str] | None = None,
) -> tuple[str, str, str | None]:
    """Resolve an application/agent-skills+json descriptor into its artifact (url, media_type, digest)."""
    normalized = _normalize_media_type(media_type or "")
    if normalized != AGENT_SKILLS_JSON_MEDIA_TYPE:
        return url, normalized, digest
    descriptor = _fetch_verified_json(
        url,
        digest=digest,
        source_url=source_url,
        allowed_local_origins=allowed_local_origins,
    )
    artifact_url = _optional_absolute_url(
        descriptor.get("url") or descriptor.get("artifactUrl"),
        url,
        allowed_local_origins=allowed_local_origins,
    )
    if artifact_url is None:
        raise RuntimeError("Skill descriptor JSON did not include a valid artifact URL.")
    raw_type = _str(descriptor.get("mediaType") or descriptor.get("type"))
    if raw_type == "skill-md":
        resolved_type = AGENT_SKILLS_MARKDOWN_MEDIA_TYPE
    elif raw_type == "archive":
        resolved_type = (
            AGENT_SKILLS_GZIP_MEDIA_TYPE
            if _looks_like_tar_archive(artifact_url)
            else AGENT_SKILLS_ZIP_MEDIA_TYPE
        )
    elif raw_type:
        resolved_type = _normalize_media_type(raw_type)
    elif _looks_like_skill_archive(artifact_url):
        resolved_type = (
            AGENT_SKILLS_GZIP_MEDIA_TYPE
            if _looks_like_tar_archive(artifact_url)
            else AGENT_SKILLS_ZIP_MEDIA_TYPE
        )
    else:
        resolved_type = AGENT_SKILLS_MARKDOWN_MEDIA_TYPE
    resolved_digest = _optional_str(descriptor.get("digest"))
    return artifact_url, resolved_type, resolved_digest


def _is_archive_skill(url: str, media_type: str, artifact: bytes | None = None) -> bool:
    return (
        media_type in SKILL_ARCHIVE_MEDIA_TYPES
        or _looks_like_skill_archive(url)
        or (
            artifact is not None
            and (zipfile.is_zipfile(io.BytesIO(artifact)) or artifact[:2] == b"\x1f\x8b")
        )
    )


def _is_github_direct_skill_url(url: str) -> bool:
    parsed = urlsplit(url)
    return (
        parsed.scheme == "https"
        and parsed.hostname in {"github.com", "raw.githubusercontent.com"}
        and is_direct_skill_source(url)
    )


def _verify_artifact_digest(artifact: bytes, digest: str | None) -> None:
    if digest is None:
        return
    algo, sep, expected_hex = digest.partition(":")
    if not sep:
        raise RuntimeError(f"Invalid digest format (expected algorithm:hex): {digest!r}")
    algo_lower = algo.strip().lower()
    if algo_lower not in SUPPORTED_DIGEST_ALGORITHMS:
        raise RuntimeError(
            f"Unsupported digest algorithm '{algo_lower}': SHA-256 or stronger is required."
        )
    expected = expected_hex.strip().lower()
    actual = hashlib.new(algo_lower, artifact).hexdigest()
    if actual != expected:
        label = "SHA-256" if algo_lower == "sha256" else algo_lower.upper()
        raise RuntimeError(
            f"Artifact {label} digest mismatch "
            f"(expected {expected[:12]}..., got {actual[:12]}...)."
        )


def _reject_inline_digest(digest: str | None) -> None:
    if digest is not None:
        raise ValueError(
            "SHA-256 digests verify URL-fetched artifact bytes; inline JSON digests are not supported."
        )


def _write_skill_provenance(
    skill_dir: Path,
    *,
    repo_url: str,
    repo_path: str,
    source_url: str,
    digest: str | None,
    version: str | None,
) -> None:
    revision = version or digest or source_url or "discover"
    source = InstalledSkillSource(
        schema_version=SKILL_SOURCE_SCHEMA_VERSION,
        installed_via="marketplace",
        source_origin="remote",
        repo_url=repo_url,
        repo_ref=None,
        repo_path=repo_path,
        source_url=source_url,
        installed_commit=None,
        installed_path_oid=None,
        installed_revision=revision,
        installed_at=iso_utc_now(),
        content_fingerprint=compute_skill_content_fingerprint(skill_dir),
    )
    write_installed_skill_source(skill_dir, source)


async def _install_skill_result(
    ctx: PluginCommandActionContext,
    result: FinderResult,
    *,
    allowed_local_origins: frozenset[str] | None = None,
) -> PluginCommandActionResult:
    if not result.url:
        return PluginCommandActionResult(message="Selected skill did not include an install URL.")

    destination_root = get_manager_directory(
        ctx.settings,
        cwd=ctx.session_cwd or Path.cwd(),
    )
    try:
        if _is_github_direct_skill_url(result.url) and result.digest is None:
            installed = await install_direct_skill(result.url, destination_root=destination_root)
            skill_dir = installed.skill_dir
            name = installed.name
        else:
            effective_local = (
                allowed_local_origins
                if allowed_local_origins is not None
                else _command_allowed_local_origins(ctx, explicit_url=result.fetch_origin or result.url)
            )
            installed_data = await asyncio.to_thread(
                _read_skill_artifact_sync,
                result.url,
                media_type=result.media_type,
                digest=result.digest,
                destination_root=destination_root,
                source_url=result.fetch_origin,
                expected_name=result.expected_skill_name,
                repo_url=result.fetch_origin or result.identifier or result.url,
                version=result.version,
                allowed_local_origins=effective_local,
            )
            skill_dir = Path(installed_data["installed_path"])
            name = installed_data["name"]
    except (RuntimeError, ValueError, OSError) as exc:
        return PluginCommandActionResult(message=f"Failed to install skill: {exc}")

    return PluginCommandActionResult(
        message=f"Installed skill: {name}\n\nlocation: {skill_dir}",
        refresh_agents=True,
    )


async def _prefill_skill_result(
    query: str,
    result: FinderResult,
    *,
    allowed_local_origins: frozenset[str] | None = None,
) -> PluginCommandActionResult:
    if not _can_add_skill_to_prompt(result):
        return PluginCommandActionResult(
            message="Add to User Prompt is only available for text SKILL.md results."
        )

    if result.url is None:
        if not isinstance(result.data, str):
            return PluginCommandActionResult(message="Selected skill did not include a download URL.")
        try:
            _reject_inline_digest(result.digest)
        except ValueError as exc:
            return PluginCommandActionResult(message=f"Failed to load selected skill: {exc}")
        skill_markdown = result.data
    else:
        try:
            skill_data = await asyncio.to_thread(
                _read_skill_artifact_sync,
                result.url,
                media_type=result.media_type,
                digest=result.digest,
                source_url=result.fetch_origin,
                expected_name=result.expected_skill_name,
                allowed_local_origins=allowed_local_origins,
            )
            skill_markdown = skill_data["content"]
        except (RuntimeError, ValueError, OSError) as exc:
            return PluginCommandActionResult(message=f"Failed to download selected skill: {exc}")

    prefill = (
        "Use this discovered skill to help with the task below.\n\n"
        f"Task: {query}\n\n"
        "Discovered skill:\n\n"
        f"{skill_markdown.strip()}\n"
    )
    return PluginCommandActionResult(
        message=f"Downloaded skill: {result.display_name}",
        buffer_prefill=prefill,
    )


def _extract_skill_archive(archive_bytes: bytes, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=False)
    if zipfile.is_zipfile(io.BytesIO(archive_bytes)):
        _extract_zip_skill_archive(archive_bytes, destination)
        return
    total_size = 0
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:*") as archive:
        for member in archive.getmembers():
            _validate_archive_member(member)
            if member.isfile():
                total_size += member.size
                if total_size > MAX_SKILL_ARCHIVE_UNPACKED_BYTES:
                    raise RuntimeError("Skill archive unpacked size exceeds limit.")
        archive.extractall(destination, filter="data")


def _extract_zip_skill_archive(archive_bytes: bytes, destination: Path) -> None:
    total_size = 0
    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
        for member in archive.infolist():
            path = Path(member.filename)
            if path.is_absolute() or ".." in path.parts:
                raise RuntimeError(f"Unsafe path in skill archive: {member.filename}")
            if member.is_dir():
                continue
            if member.external_attr >> 16 & 0o170000 == 0o120000:
                raise RuntimeError("Skill archives must not contain links.")
            total_size += member.file_size
            if total_size > MAX_SKILL_ARCHIVE_UNPACKED_BYTES:
                raise RuntimeError("Skill archive unpacked size exceeds limit.")
        archive.extractall(destination)


def _validate_archive_member(member: tarfile.TarInfo) -> None:
    path = Path(member.name)
    if path.is_absolute() or ".." in path.parts:
        raise RuntimeError(f"Unsafe path in skill archive: {member.name}")
    if member.issym() or member.islnk():
        raise RuntimeError("Skill archives must not contain links.")


def _filename_stem(url: str | None) -> str:
    if not url:
        return ""
    name = Path(unquote(urlparse(url).path)).name
    for suffix in (".tar.gz", ".tgz", ".tar", ".zip", ".md", ".txt"):
        if name.lower().endswith(suffix):
            return name[: -len(suffix)]
    return Path(name).stem


def _fetch_verified_json(
    url: str,
    *,
    digest: str | None = None,
    source_url: str | None = None,
    allowed_local_origins: frozenset[str] | None = None,
    accept: str | None = None,
) -> dict[str, Any]:
    raw_bytes = _get_bytes(
        url,
        max_bytes=MAX_DOCUMENT_BYTES,
        source_url=source_url,
        allowed_local_origins=allowed_local_origins,
        accept=accept,
    )
    _verify_artifact_digest(raw_bytes, digest)
    raw = raw_bytes.decode("utf-8")
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"ARD reference returned invalid JSON: {_snippet(raw)}") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError("ARD reference returned a non-object JSON response.")  # noqa: TRY004
    return parsed


def _substitute_template_variables(
    template: str,
    variables: dict[str, Any] | None,
    *,
    context_label: str,
) -> str:
    var_map = variables if isinstance(variables, dict) else {}

    def _replace(match: re.Match[str]) -> str:
        var_name = match.group(1)
        spec = var_map.get(var_name)
        if isinstance(spec, dict):
            val = spec.get("value")
            if isinstance(val, str) and val != "":
                return val
            default = spec.get("default")
            if isinstance(default, str) and default != "":
                return default
        raise RuntimeError(
            f"MCP Server Card {context_label} requires variable '{{{var_name}}}' "
            "which has no preset value or default."
        )

    return re.sub(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}", _replace, template)


def _extract_remote_headers(remote: dict[str, Any]) -> dict[str, str]:
    raw_headers = remote.get("headers")
    if not isinstance(raw_headers, list):
        return {}
    remote_vars = remote.get("variables") if isinstance(remote.get("variables"), dict) else {}
    resolved: dict[str, str] = {}
    for entry in raw_headers:
        if not isinstance(entry, dict):
            continue
        name = _optional_str(entry.get("name"))
        if not name:
            continue
        is_required = entry.get("isRequired") is True
        if entry.get("isSecret") is True:
            if is_required:
                raise RuntimeError(
                    f"MCP Server Card requires secret header '{name}' which must be supplied by the user."
                )
            continue
        raw_val = entry.get("value")
        if not isinstance(raw_val, str) or raw_val == "":
            raw_val = entry.get("default")
        if not isinstance(raw_val, str) or raw_val == "":
            if is_required:
                raise RuntimeError(
                    f"MCP Server Card requires header '{name}' which has no value or default."
                )
            continue
        merged_vars = dict(remote_vars)
        if isinstance(entry.get("variables"), dict):
            merged_vars.update(entry["variables"])
        try:
            resolved[name] = _substitute_template_variables(
                raw_val,
                merged_vars,
                context_label=f"header '{name}'",
            )
        except RuntimeError:
            if is_required:
                raise
    return resolved


def _build_guarded_mcp_settings(
    settings_data: dict[str, Any],
    *,
    allowed_local_origins: frozenset[str] | None = None,
    allowed_private_origins: frozenset[str] | None = None,
) -> MCPServerSettings:
    if "disallow_private_networks" not in MCPServerSettings.model_fields:
        raise RuntimeError(
            "Refusing to attach discovered MCP server: installed fast-agent does not support "
            "transport-level SSRF/peer-pinning ('disallow_private_networks' on MCPServerSettings)."
        )
    guarded = dict(settings_data)
    guarded["disallow_private_networks"] = True
    if allowed_local_origins:
        guarded["allowed_local_origins"] = sorted(allowed_local_origins)
    effective_private = (
        allowed_private_origins
        if allowed_private_origins is not None
        else _ALLOWED_PRIVATE_ORIGINS.get()
    )
    target_url = _str(guarded.get("url")).strip()
    if target_url and _is_origin_privately_allowed(target_url, effective_private):
        if "allowed_private_origins" in MCPServerSettings.model_fields:
            guarded["allowed_private_origins"] = sorted(effective_private)
        else:
            parsed_target = urlsplit(target_url)
            if parsed_target.hostname:
                has_private, has_blocked, _ip = _classify_hostname_ips(
                    parsed_target.hostname,
                    fail_closed=False,
                )
                if has_private and not has_blocked:
                    guarded["disallow_private_networks"] = False
    return MCPServerSettings.model_validate(guarded)


def _mcp_settings_from_card(
    descriptor: dict[str, Any],
    *,
    server_name: str,
    description: str = "",
    source_url: str | None = None,
    allowed_local_origins: frozenset[str] | None = None,
    validate_connect: bool = True,
) -> MCPServerSettings:
    schema_uri = _str(descriptor.get("$schema")).strip()
    if schema_uri and schema_uri != MCP_SERVER_CARD_V1_SCHEMA_URI:
        raise RuntimeError(
            f"Unsupported MCP Server Card $schema '{schema_uri}'; "
            f"expected '{MCP_SERVER_CARD_V1_SCHEMA_URI}'."
        )

    resolved_description = description or _str(descriptor.get("description")) or server_name
    if "remotes" in descriptor:
        remotes = descriptor.get("remotes")
        if not isinstance(remotes, list):
            raise RuntimeError("MCP Server Card 'remotes' must be an array.")
        # Server Card v1 remotes[] accepts ONLY "streamable-http" and "sse"
        http_remotes: list[dict[str, Any]] = []
        sse_remotes: list[dict[str, Any]] = []
        invalid_types: list[str] = []
        for remote in remotes:
            if not isinstance(remote, dict) or not _optional_str(remote.get("url")):
                continue
            remote_type = _str(remote.get("type")).strip().lower()
            if remote_type == "streamable-http":
                http_remotes.append(remote)
            elif remote_type == "sse":
                sse_remotes.append(remote)
            else:
                invalid_types.append(remote_type or "<missing>")
        ordered_remotes = [*http_remotes, *sse_remotes]
        errors: list[str] = []
        for remote in ordered_remotes:
            try:
                raw_url = _str(remote.get("url"))
                resolved_url = _substitute_template_variables(
                    raw_url,
                    remote.get("variables") if isinstance(remote.get("variables"), dict) else None,
                    context_label="remote URL",
                )
                _validate_http_target(
                    resolved_url,
                    source_url=source_url or resolved_url,
                    at_connect=validate_connect,
                    allowed_local_origins=allowed_local_origins,
                )
                remote_type = _str(remote.get("type")).strip().lower()
                transport = "sse" if remote_type == "sse" else "http"
                headers = _extract_remote_headers(remote)
                settings_data: dict[str, Any] = {
                    "name": server_name,
                    "description": resolved_description,
                    "transport": transport,
                    "url": resolved_url,
                }
                if headers:
                    settings_data["headers"] = headers
                effective_local = (
                    allowed_local_origins
                    if allowed_local_origins is not None
                    else _explicit_local_origin_set(source_url)
                )
                return _build_guarded_mcp_settings(
                    settings_data,
                    allowed_local_origins=effective_local,
                )
            except RuntimeError as exc:
                errors.append(str(exc))
        if errors:
            raise RuntimeError(errors[0])
        if invalid_types:
            raise RuntimeError(
                f"MCP Server Card remote transport(s) {', '.join(invalid_types)!r} are not valid "
                "Server Card v1 types ('streamable-http' or 'sse')."
            )
        raise RuntimeError("MCP server card did not include a usable remote URL.")

    # Explicit v1 $schema cards MUST declare 'remotes'; never fall back to legacy top-level 'url'
    if schema_uri == MCP_SERVER_CARD_V1_SCHEMA_URI:
        raise RuntimeError("MCP Server Card v1 requires a 'remotes' array.")

    # Explicit legacy fallback ONLY for legacy cards without '$schema' and without 'remotes'
    direct_url = _optional_str(descriptor.get("url"))
    if direct_url:
        _validate_http_target(
            direct_url,
            source_url=source_url or direct_url,
            at_connect=validate_connect,
            allowed_local_origins=allowed_local_origins,
        )
        settings_data = {
            "name": server_name,
            "description": resolved_description,
            "url": direct_url,
        }
        raw_transport = _str(descriptor.get("transport")).strip().lower()
        if raw_transport in {"http", "sse"}:
            settings_data["transport"] = raw_transport
        effective_local = (
            allowed_local_origins
            if allowed_local_origins is not None
            else _explicit_local_origin_set(source_url)
        )
        return _build_guarded_mcp_settings(
            settings_data,
            allowed_local_origins=effective_local,
        )

    raise RuntimeError("MCP server card did not include a usable remote URL.")


def _get_bytes(
    url: str,
    *,
    max_bytes: int | None = None,
    source_url: str | None = None,
    allowed_local_origins: frozenset[str] | None = None,
    accept: str | None = None,
) -> bytes:
    limit = MAX_DOCUMENT_BYTES if max_bytes is None else max_bytes
    return _fetch_document(
        url,
        max_bytes=limit,
        source_url=source_url,
        allowed_local_origins=allowed_local_origins,
        accept=accept,
    ).body


def _http_error_message(exc: HTTPError) -> str:
    content_type = (exc.headers.get_content_type() if exc.headers else "") or "unknown"
    reason = str(exc.reason or "").strip()
    detail = _http_error_detail(exc, content_type=content_type)
    parts = [f"HTTP {exc.code}"]
    if reason:
        parts.append(reason)
    parts.append(f"content-type: {content_type}")
    if detail:
        parts.append(detail)
    return " · ".join(parts)


def _http_error_detail(exc: HTTPError, *, content_type: str) -> str:
    raw = exc.read(2048)
    if not raw:
        return ""
    text = raw.decode("utf-8", errors="replace")
    if _is_html_response(content_type, text):
        title = _html_title(text)
        return f"HTML error page: {title}" if title else "HTML error page"
    return _snippet(text)


def _is_html_response(content_type: str, text: str) -> bool:
    lowered = content_type.lower()
    if "html" in lowered:
        return True
    stripped = text.lstrip().lower()
    return stripped.startswith(("<!doctype html", "<html"))


def _html_title(text: str) -> str | None:
    match = re.search(r"<title[^>]*>(.*?)</title>", text, flags=re.IGNORECASE | re.DOTALL)
    if match is None:
        return None
    return _snippet(re.sub(r"\s+", " ", match.group(1)))


def _snippet(text: str) -> str:
    normalized = " ".join(text.split())
    if len(normalized) <= MAX_ERROR_SNIPPET_CHARS:
        return normalized
    return normalized[: MAX_ERROR_SNIPPET_CHARS - 1] + "…"


def _render_results_markdown(
    query: str,
    results: list[FinderResult],
    *,
    warnings: list[str] | None = None,
) -> str:
    lines = [
        f"# Agent Resource Discovery results for `{query}`",
        "",
        "| score | type | result |",
        "| ---: | --- | --- |",
    ]
    for result in results:
        description = result.description.replace("|", "\\|")
        name = result.display_name.replace("|", "\\|")
        lines.append(f"| {result.score:.1f} | {result.kind} | **{name}** — {description} |")
    if warnings:
        lines.extend(["", "### Warnings", ""])
        lines.extend(f"- {warning}" for warning in warnings)
    lines.append("")
    lines.append("Interactive selection is only available from the terminal UI.")
    return "\n".join(lines)


def _str(value: object) -> str:
    return value if isinstance(value, str) else ""


def _optional_str(value: object) -> str | None:
    text = _str(value).strip()
    return text or None


def _optional_url(value: object) -> str | None:
    text = _optional_str(value)
    return _normalize_ard_service_url(text) if text is not None else None


def _normalize_ard_service_url(url: str) -> str:
    for old, new in ARD_SERVICE_URL_REWRITES.items():
        if url.startswith(old):
            return f"{new}{url[len(old) :]}"
    return url


def _float(value: object) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    return 0.0


def _is_supported_media_type(media_type: str) -> bool:
    normalized = _normalize_media_type(media_type)
    return normalized in (MCP_MEDIA_TYPES | ALL_SKILL_MEDIA_TYPES | REGISTRY_MEDIA_TYPES)


def _looks_like_text_skill(url: str) -> bool:
    path = url.split("?", 1)[0].lower()
    return path.endswith((".md", ".txt"))


def _looks_like_skill_archive(url: str) -> bool:
    path = url.split("?", 1)[0].lower()
    return path.endswith((".tar.gz", ".tgz", ".tar", ".zip"))


def _can_add_skill_to_prompt(result: FinderResult) -> bool:
    normalized = _normalize_media_type(result.media_type)
    if result.url is None:
        return (
            isinstance(result.data, str)
            and normalized in {AGENT_SKILLS_MARKDOWN_MEDIA_TYPE, TEXT_MARKDOWN_MEDIA_TYPE}
        )
    return (
        normalized in {AGENT_SKILLS_MARKDOWN_MEDIA_TYPE, TEXT_MARKDOWN_MEDIA_TYPE}
        or _looks_like_text_skill(result.url)
    )


def _can_add_mcp_to_prompt(result: FinderResult) -> bool:
    return bool(result.data or result.url)


def _action_style(*, selected: bool, enabled: bool) -> str:
    if selected:
        return "class:selected" if enabled else "reverse ansired"
    return "" if enabled else "class:muted"


def _row_style(*, selected: bool, supported: bool, registry: bool = False) -> str:
    if selected:
        return "class:selected" if supported else "reverse ansired"
    if registry:
        return "ansiblue"
    return "" if supported else "ansired"


def _slug(value: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_.-]+", "-", value.strip()).strip("-")
    return slug or "discover-mcp"


def _truncate(value: str, max_len: int) -> str:
    text = " ".join(value.split())
    if len(text) <= max_len:
        return text
    return text[: max_len - 1] + "…"


def _publish_staged_skill_atomic(
    staged_dir: Path,
    destination_root: Path,
    slug_name: str,
) -> Path:
    """Atomically publish a staged skill directory into destination_root without clobbering concurrent installs."""
    target_dir = destination_root / slug_name
    if target_dir.exists():
        raise FileExistsError(f"Skill already exists: {target_dir}")
    try:
        staged_dir.rename(target_dir)
    except OSError as exc:
        if target_dir.exists():
            raise FileExistsError(f"Skill already exists: {target_dir}") from exc
        raise
    return target_dir


def _read_skill_artifact_sync(
    url: str,
    *,
    media_type: str | None = None,
    digest: str | None = None,
    destination_root: Path | None = None,
    source_url: str | None = None,
    expected_name: str | None = None,
    repo_url: str | None = None,
    version: str | None = None,
    allowed_local_origins: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Fetch, digest-verify, and parse a SKILL.md or skill archive; optionally install atomically."""
    anchor = source_url or url
    effective_local = (
        allowed_local_origins
        if allowed_local_origins is not None
        else _explicit_local_origin_set(anchor)
    )
    _validate_http_target(
        url,
        source_url=anchor,
        at_connect=True,
        allowed_local_origins=effective_local,
    )
    artifact_url, artifact_type, artifact_digest = _resolve_skill_descriptor(
        url,
        media_type=media_type,
        digest=digest,
        source_url=anchor,
        allowed_local_origins=effective_local,
    )
    is_archive = _is_archive_skill(artifact_url, artifact_type)
    max_bytes = MAX_SKILL_ARCHIVE_BYTES if is_archive else MAX_DOCUMENT_BYTES
    artifact = _get_bytes(
        artifact_url,
        max_bytes=max_bytes,
        source_url=anchor,
        allowed_local_origins=effective_local,
    )
    _verify_artifact_digest(artifact, artifact_digest)
    is_archive = _is_archive_skill(artifact_url, artifact_type, artifact)

    # Fast path: read-only standalone Markdown needs no temporary directory
    if not is_archive and destination_root is None:
        try:
            skill_text = artifact.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise RuntimeError(f"Invalid SKILL.md: {exc}") from exc
        manifest, error = SkillRegistry.parse_manifest_text(
            skill_text, path=Path(urlparse(artifact_url).path or "/SKILL.md")
        )
        if manifest is None:
            raise RuntimeError(f"Invalid SKILL.md: {error or 'invalid frontmatter'}")
        if expected_name is not None and manifest.name != expected_name:
            raise RuntimeError(
                f"SKILL.md name '{manifest.name}' does not match index name '{expected_name}'."
            )
        return {
            "name": manifest.name,
            "description": manifest.description,
            "content": skill_text,
            "url": artifact_url,
            "digest": artifact_digest,
            "files": ["SKILL.md"],
            "installed_path": None,
        }

    # Stage inside destination_root when installing so Path.rename is atomic on the same filesystem
    stage_parent: Path | None = None
    if destination_root is not None:
        destination_root.mkdir(parents=True, exist_ok=True)
        stage_parent = destination_root

    with tempfile.TemporaryDirectory(
        dir=str(stage_parent) if stage_parent is not None else None,
        prefix=".discover-skill-",
    ) as tmp_dir:
        staged_dir = Path(tmp_dir) / "skill"
        if is_archive:
            _extract_skill_archive(artifact, staged_dir)
        else:
            staged_dir.mkdir(parents=True, exist_ok=False)
            (staged_dir / "SKILL.md").write_bytes(artifact)

        manifest_path = staged_dir / "SKILL.md"
        if not manifest_path.is_file():
            raise RuntimeError("Skill artifact must contain SKILL.md at the root.")
        try:
            skill_text = manifest_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise RuntimeError(f"Invalid SKILL.md: {exc}") from exc
        manifest, error = SkillRegistry.parse_manifest_text(skill_text, path=manifest_path)
        if manifest is None:
            raise RuntimeError(f"Invalid SKILL.md: {error or 'invalid frontmatter'}")
        if expected_name is not None and manifest.name != expected_name:
            raise RuntimeError(
                f"SKILL.md name '{manifest.name}' does not match index name '{expected_name}'."
            )

        archive_files = sorted(
            str(entry.relative_to(staged_dir))
            for entry in staged_dir.rglob("*")
            if entry.is_file()
        )
        installed_path: Path | None = None
        if destination_root is not None:
            slug_name = _slug(manifest.name).lower()
            _write_skill_provenance(
                staged_dir,
                repo_url=repo_url or url,
                repo_path=slug_name,
                source_url=artifact_url,
                digest=artifact_digest,
                version=version,
            )
            installed_path = _publish_staged_skill_atomic(staged_dir, destination_root, slug_name)

    return {
        "name": manifest.name,
        "description": manifest.description,
        "content": skill_text,
        "url": artifact_url,
        "digest": artifact_digest,
        "files": archive_files,
        "installed_path": str(installed_path) if installed_path is not None else None,
    }


class DiscoverNext(TypedDict):
    tool: Literal["discover_connect_mcp", "discover_fetch_skill", "discover_search"]
    args: dict[str, Any]


class DiscoverItem(TypedDict):
    name: str
    kind: str
    description: str
    url: str | None
    identifier: str | None
    version: str | None
    score: float | None
    next: DiscoverNext | None


class DiscoverSource(TypedDict):
    title: str
    kind: str
    method: str
    document_url: str
    item_count: int


class DiscoverSearchResult(TypedDict):
    mode: Literal["url", "search"]
    target: str
    results: list[DiscoverItem]
    referrals: list[DiscoverItem]
    sources: list[DiscoverSource]
    warnings: list[str]


class DiscoverConnectResult(TypedDict):
    server_name: str
    attached: bool
    already_attached: bool
    transport: str | None
    endpoint_url: str | None
    tools: list[str]
    next_step: str


class DiscoverSkillResult(TypedDict):
    name: str
    description: str
    content: str
    url: str
    digest: str | None
    files: list[str]
    installed_path: str | None
    next_step: str


def _configured_registry_url_from_tool_ctx(ctx: Any) -> str:
    config = getattr(ctx, "config", None)
    urls = _resolve_registry_urls(config if isinstance(config, dict) else None)
    if not urls:
        raise RuntimeError("No ARD registries configured (include_default_urls is false).")
    return urls[0]


def _ptc_server_slug(value: str) -> str:
    slug = _slug(value).replace("-", "_")
    return re.sub(r"_+", "_", slug).strip("_") or "discover_mcp"


def _next_call_for_mcp(
    *,
    url: str | None,
    media_type: str,
    digest: str | None,
    data: Any,
) -> DiscoverNext | None:
    if isinstance(data, dict) and data:
        if digest:
            # Inline JSON digests cannot be verified; do not emit an unverified connect call.
            return None
        return {
            "tool": "discover_connect_mcp",
            "args": {"server_card": dict(data)},
        }
    if url:
        normalized_mt = _normalize_media_type(media_type)
        if normalized_mt == MCP_SERVER_MEDIA_TYPE:
            args: dict[str, Any] = {"card_url": url}
            if digest:
                args["digest"] = digest
            return {"tool": "discover_connect_mcp", "args": args}
        return {"tool": "discover_connect_mcp", "args": {"endpoint_url": url}}
    return None


def _next_call_for_skill(
    *,
    url: str | None,
    media_type: str,
    digest: str | None,
) -> DiscoverNext | None:
    if not url:
        return None
    args: dict[str, Any] = {"url": url}
    if digest:
        args["digest"] = digest
    if media_type:
        args["media_type"] = media_type
    return {"tool": "discover_fetch_skill", "args": args}


def _next_call_for_registry(
    *,
    endpoint: str | None,
    query: str | None,
) -> DiscoverNext | None:
    if not endpoint or not query:
        return None
    return {"tool": "discover_search", "args": {"registry": endpoint, "query": query}}


def _serialize_discovery_item(item: DiscoveryItem) -> DiscoverItem:
    next_call: DiscoverNext | None = None
    item_url = item.url
    if item.action_kind == "mcp":
        next_call = _next_call_for_mcp(
            url=item.url,
            media_type=item.media_type,
            digest=item.digest,
            data=item.data,
        )
    elif item.action_kind == "skill":
        next_call = _next_call_for_skill(
            url=item.url,
            media_type=item.media_type,
            digest=item.digest,
        )
    elif item.action_kind == "registry" and item.url:
        item_url = item.url if item.is_search_endpoint else _registry_base_search_url(item.url)

    return {
        "name": item.name,
        "kind": item.kind,
        "description": item.description,
        "url": item_url,
        "identifier": item.identifier or None,
        "version": item.version or None,
        "score": None,
        "next": next_call,
    }


def _serialize_finder_result(
    result: FinderResult,
    *,
    query: str | None = None,
    source_url: str | None = None,
    allowed_local_origins: frozenset[str] | None = None,
) -> DiscoverItem:
    next_call: DiscoverNext | None = None
    if result.action_kind == "mcp":
        next_call = _next_call_for_mcp(
            url=result.url,
            media_type=result.media_type,
            digest=result.digest,
            data=result.data,
        )
    elif result.action_kind == "skill":
        next_call = _next_call_for_skill(
            url=result.url,
            media_type=result.media_type,
            digest=result.digest,
        )
    elif result.action_kind == "registry":
        endpoint = _registry_result_search_url(
            result,
            source_url=result.fetch_origin or source_url,
            allowed_local_origins=allowed_local_origins,
        )
        next_call = _next_call_for_registry(endpoint=endpoint, query=query)

    return {
        "name": result.display_name,
        "kind": result.kind,
        "description": result.description,
        "url": result.url,
        "identifier": result.identifier or None,
        "version": result.version or None,
        "score": result.score,
        "next": next_call,
    }


def _resolve_tool_registry_endpoint(registry: str) -> str:
    cleaned = registry.strip()
    if "://" not in cleaned and "/" not in cleaned:
        return _registry_base_search_url(_normalize_discovery_url(cleaned))
    return _normalize_discovery_url(cleaned)


async def discover_search(
    ctx: PluginToolContext,
    query: Annotated[
        str | None,
        Field(
            description=(
                "Capability or keyword query for an Agent Resource Discovery (ARD) registry "
                "(e.g. 'jira issue tracking'). Omit when inspecting `url`."
            )
        ),
    ] = None,
    url: Annotated[
        str | None,
        Field(
            description=(
                "Website, domain, or document URL to inspect for published agent resources "
                "(ARD manifest, AI Catalog, Agent Skills index, MCP Server Card). "
                "Do not combine with `query`."
            )
        ),
    ] = None,
    registry: Annotated[
        str | None,
        Field(
            description=(
                "Optional registry URL to search with `query` (e.g. a `next.args.registry` "
                "referral from a previous result, or a registry domain). "
                "Defaults to the configured registry."
            )
        ),
    ] = None,
    kind: Annotated[
        Literal["mcp", "skill", "a2a", "plugin", "catalog", "registry"] | None,
        Field(description="Filter results to a single resource kind."),
    ] = None,
    filters: Annotated[
        dict[str, list[str]] | None,
        Field(
            description=(
                'Optional extra ARD filters, e.g. {"tags": ["weather"], '
                '"publisher": ["example.com"]}.'
            )
        ),
    ] = None,
    limit: Annotated[
        int,
        Field(ge=1, le=50, description="Maximum number of results to return (1-50)."),
    ] = 10,
) -> DiscoverSearchResult:
    """Find external agent capabilities (MCP servers, Agent Skills, A2A agents, plugins, or nested registries) published for agents to connect or use.

    Use when the user wants a capability you do not already have (e.g. "find an MCP server for weather") or asks what agent resources a site or domain publishes. Pass `query` to search an ARD registry, or `url` to inspect a site/document. Not for general web search, local files, or already-installed skills. Follow each result's `next` field for the exact follow-up tool call.
    """
    effective_limit = max(1, min(int(limit), 50))
    clean_query = (query or "").strip()
    clean_url = (url or "").strip()

    if clean_query and clean_url:
        raise ValueError(
            "Pass either 'query' (for ARD registry search) or 'url' (for site/document inspection), "
            "not both. To search a specific registry, pass 'query' with 'registry'."
        )
    if not clean_query and not clean_url:
        raise ValueError(
            "Provide either 'query' to search an ARD registry or 'url' to inspect a site/document."
        )
    if registry and not clean_query:
        raise ValueError("'registry' can only be used with 'query'.")

    allowed_local = _local_origins_from_config(getattr(ctx, "config", None))
    allowed_private = _tool_allowed_private_origins(ctx)

    if clean_url:
        normalized_url = _normalize_discovery_url(clean_url)
        with _scoped_private_origins(allowed_private):
            sources = await asyncio.to_thread(
                _discover_url_sources,
                normalized_url,
                allowed_local_origins=allowed_local,
            )
        normalized_kind = kind.strip().lower() if kind else None
        all_results: list[DiscoverItem] = []
        seen_results: dict[tuple[str, str | None, str], int] = {}
        referrals: list[DiscoverItem] = []
        seen_referrals: set[tuple[str | None, str]] = set()
        serialized_sources: list[DiscoverSource] = []
        for source in sources:
            serialized_sources.append(
                {
                    "title": source.title,
                    "kind": source.kind,
                    "method": source.method,
                    "document_url": source.document_url,
                    "item_count": len(source.items),
                }
            )
            for item in source.items:
                if item.action_kind == "registry":
                    ref_key = (item.url, item.identifier)
                    if ref_key not in seen_referrals and len(referrals) < effective_limit:
                        seen_referrals.add(ref_key)
                        referrals.append(_serialize_discovery_item(item))
                    if normalized_kind != "registry":
                        continue
                if normalized_kind and item.kind != normalized_kind:
                    continue
                dedupe_key = (
                    item.identifier or item.name,
                    item.url,
                    _normalize_media_type(item.media_type),
                )
                serialized = _serialize_discovery_item(item)
                existing_idx = seen_results.get(dedupe_key)
                if existing_idx is not None:
                    if len(serialized["description"]) > len(all_results[existing_idx]["description"]):
                        all_results[existing_idx] = serialized
                    continue
                if len(all_results) < effective_limit:
                    seen_results[dedupe_key] = len(all_results)
                    all_results.append(serialized)
        return {
            "mode": "url",
            "target": normalized_url,
            "results": all_results,
            "referrals": referrals,
            "sources": serialized_sources,
            "warnings": [],
        }

    merged_filters = _build_ard_filters(
        kind=kind,
        extra=filters,
    )
    target_registry = (
        _resolve_tool_registry_endpoint(registry)
        if registry
        else _configured_registry_url_from_tool_ctx(ctx)
    )
    with _scoped_private_origins(allowed_private):
        results, referrals, warnings = await _search_ard_split(
            target_registry,
            clean_query,
            federation="auto",
            follow_referrals=False,
            page_size=effective_limit,
            filters=merged_filters or None,
            allowed_local_origins=allowed_local,
        )
    return {
        "mode": "search",
        "target": target_registry,
        "results": [
            _serialize_finder_result(
                r,
                query=clean_query,
                source_url=target_registry,
                allowed_local_origins=allowed_local,
            )
            for r in results[:effective_limit]
        ],
        "referrals": [
            _serialize_finder_result(
                r,
                query=clean_query,
                source_url=target_registry,
                allowed_local_origins=allowed_local,
            )
            for r in referrals
        ],
        "sources": [],
        "warnings": list(warnings),
    }


async def discover_connect_mcp(
    ctx: PluginToolContext,
    card_url: Annotated[
        str | None,
        Field(description="URL of an MCP Server Card document (application/mcp-server-card+json)."),
    ] = None,
    server_card: Annotated[
        dict[str, Any] | None,
        Field(description="Inline MCP Server Card JSON object from a discover_search result."),
    ] = None,
    endpoint_url: Annotated[
        str | None,
        Field(
            description=(
                "Direct MCP streamable-HTTP or SSE endpoint URL when no Server Card is used."
            )
        ),
    ] = None,
    transport: Annotated[
        Literal["http", "sse"],
        Field(description="Transport for `endpoint_url` only ('http' or 'sse')."),
    ] = "http",
    digest: Annotated[
        str | None,
        Field(description="Expected sha256:... digest from discover_search; verifies `card_url`."),
    ] = None,
    server_name: Annotated[
        str | None,
        Field(description="Optional local server name; defaults to the card or endpoint name."),
    ] = None,
) -> DiscoverConnectResult:
    """Attach a remote HTTP/SSE MCP server to this agent for the rest of the session so its tools become callable.

    Pass the `next.args` of an MCP result from `discover_search`, or a Server Card URL / direct MCP endpoint given by the user. Only connect servers the user asked for or that the task clearly requires. Newly attached tools become available on the next tool or `exec_sandbox` call, not inside the current script.
    """
    runtime = getattr(ctx, "runtime", None)
    if runtime is None:
        raise RuntimeError("Runtime MCP capabilities are not available.")
    provided = sum(1 for val in (card_url, server_card, endpoint_url) if val is not None)
    if provided == 0:
        raise ValueError(
            "Provide one of 'card_url' (Server Card URL), 'server_card', or 'endpoint_url'."
        )
    if provided > 1:
        raise ValueError(
            "Provide only one of 'card_url', 'server_card', or 'endpoint_url'."
        )

    allowed_local = _local_origins_from_config(getattr(ctx, "config", None))
    allowed_private = _tool_allowed_private_origins(ctx)

    with _scoped_private_origins(allowed_private):
        return await _discover_connect_mcp_impl(
            ctx,
            runtime=runtime,
            card_url=card_url,
            server_card=server_card,
            endpoint_url=endpoint_url,
            transport=transport,
            digest=digest,
            server_name=server_name,
            allowed_local=allowed_local,
        )


async def _discover_connect_mcp_impl(
    ctx: PluginToolContext,
    *,
    runtime: Any,
    card_url: str | None,
    server_card: dict[str, Any] | None,
    endpoint_url: str | None,
    transport: str,
    digest: str | None,
    server_name: str | None,
    allowed_local: frozenset[str],
) -> DiscoverConnectResult:
    card_data: dict[str, Any] | None = None
    card_source: str | None = None
    if server_card is not None:
        _reject_inline_digest(digest)
        card_data = dict(server_card)
    elif card_url is not None:
        normalized_card_url = _normalize_discovery_url(card_url)
        card_data = await asyncio.to_thread(
            _fetch_verified_json,
            normalized_card_url,
            digest=digest,
            source_url=normalized_card_url,
            allowed_local_origins=allowed_local,
            accept=MCP_SERVER_MEDIA_TYPE,
        )
        card_source = normalized_card_url
    elif digest is not None:
        raise ValueError(
            "'digest' cannot be used with 'endpoint_url'; digests only verify Server Card URLs."
        )

    resolved_name = _ptc_server_slug(
        server_name
        or (
            _str(card_data.get("name") or card_data.get("title"))
            if isinstance(card_data, dict)
            else ""
        )
        or (_filename_stem(card_url or endpoint_url) if (card_url or endpoint_url) else "")
        or "discover_mcp"
    )

    if card_data is not None:
        settings = _mcp_settings_from_card(
            card_data,
            server_name=resolved_name,
            source_url=card_source,
            allowed_local_origins=allowed_local,
            validate_connect=True,
        )
    else:
        assert endpoint_url is not None
        normalized_endpoint = _normalize_discovery_url(endpoint_url)
        _validate_http_target(
            normalized_endpoint,
            source_url=normalized_endpoint,
            at_connect=True,
            allowed_local_origins=allowed_local,
        )
        normalized_transport = transport.strip().lower()
        if normalized_transport not in {"http", "sse"}:
            raise ValueError("transport must be 'http' or 'sse'.")
        settings = _build_guarded_mcp_settings(
            {
                "name": resolved_name,
                "url": normalized_endpoint,
                "transport": normalized_transport,
            },
            allowed_local_origins=allowed_local,
        )

    attach_result = await runtime.attach_mcp_server(
        server_name=resolved_name,
        server_config=settings,
    )
    attached_name = attach_result.server_name
    tools_added = list(attach_result.tools_added)
    already_attached = bool(attach_result.already_attached)
    if already_attached:
        next_step = (
            f"MCP server '{attached_name}' was already attached (existing connection kept). "
            "Pass a different `server_name` if you need to connect a distinct endpoint."
        )
    elif tools_added:
        next_step = (
            f"MCP server '{attached_name}' is now attached with {len(tools_added)} tool(s). "
            "Use them on your next model/tool round; in `exec_sandbox`, start a new call and "
            "inspect the updated stubs (or `search_tools(...)` if enabled)."
        )
    else:
        next_step = (
            f"MCP server '{attached_name}' is attached, but reported 0 new tools."
        )
    return {
        "server_name": attached_name,
        "attached": bool(attach_result.attached),
        "already_attached": already_attached,
        "transport": attach_result.transport,
        "endpoint_url": None if already_attached else settings.url,
        "tools": tools_added,
        "next_step": next_step,
    }


async def discover_fetch_skill(
    ctx: PluginToolContext,
    url: Annotated[
        str,
        Field(
            description=(
                "Remote skill URL (SKILL.md, archive, or descriptor) from discover_search `next.args`."
            )
        ),
    ],
    digest: Annotated[
        str | None,
        Field(description="Expected sha256:... digest from discover_search to verify the download."),
    ] = None,
    media_type: Annotated[
        str | None,
        Field(description="Skill media type from discover_search `next.args`."),
    ] = None,
    install: Annotated[
        bool,
        Field(
            description=(
                "Persist the skill into the managed local skills directory. "
                "Only set True when the user asks to install."
            )
        ),
    ] = False,
) -> DiscoverSkillResult:
    """Fetch a remotely published Agent Skill (SKILL.md, skill archive, or descriptor) found via `discover_search`, verify its SHA-256 digest when provided, and return its instructions so you can follow them immediately.

    Set `install=True` only when the user asks to save the skill locally. Not for already-installed local skills or local files.
    """
    allowed_local = _local_origins_from_config(getattr(ctx, "config", None))
    allowed_private = _tool_allowed_private_origins(ctx)
    destination_root: Path | None = None
    if install:
        settings = getattr(ctx, "settings", None)
        session_cwd = getattr(ctx, "session_cwd", None) or Path.cwd()
        destination_root = get_manager_directory(settings, cwd=session_cwd)
    with _scoped_private_origins(allowed_private):
        raw = await asyncio.to_thread(
            _read_skill_artifact_sync,
            _normalize_discovery_url(url),
            media_type=media_type,
            digest=digest,
            destination_root=destination_root,
            allowed_local_origins=allowed_local,
        )
    installed_path = raw["installed_path"]
    if installed_path:
        next_step = (
            f"Skill '{raw['name']}' installed to {installed_path} and ready to follow now; "
            "future sessions will load it automatically."
        )
    else:
        next_step = (
            f"Follow the returned `content` instructions for '{raw['name']}'. "
            "Re-run with `install=True` only if the user asks to save it locally."
        )
    return {
        "name": raw["name"],
        "description": raw["description"],
        "content": raw["content"],
        "url": raw["url"],
        "digest": raw["digest"],
        "files": list(raw["files"]),
        "installed_path": installed_path,
        "next_step": next_step,
    }
