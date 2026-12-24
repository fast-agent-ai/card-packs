import asyncio
import importlib.util
import json
import sys
import types
import unittest
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


def _real_turn_usage_has_field(name):
    try:
        from fast_agent.llm.usage_tracking import TurnUsage
    except ImportError:
        return False
    return name in TurnUsage.model_fields


# History reconstruction yields real TurnUsage objects when fast-agent is importable,
# so the fake must dump the same keys for live/history attempt signatures to match.
_DUMP_TIMING = _real_turn_usage_has_field("timing")
_DUMP_CONTEXT_TOKENS = _real_turn_usage_has_field("context_tokens")


class _Turn(SimpleNamespace):
    def model_dump(self, *, mode):
        del mode
        prompt_total = self.prompt.total
        completion_total = self.completion.total
        timing = {"timing": self.timing} if _DUMP_TIMING else {}
        return {
            "provider": self.provider,
            "upstream_provider": self.upstream_provider,
            "usage_schema": self.usage_schema,
            "model": self.model,
            "prompt": {
                "total": prompt_total,
                "uncached": self.prompt.uncached,
                "cache_read": self.prompt.cache_read,
                "cache_write": self.prompt.cache_write,
                "tool_use": self.prompt.tool_use,
            },
            "completion": {
                "total": completion_total,
                "reasoning": self.completion.reasoning,
            },
            "tool_calls": self.tool_calls,
            "reasoning_effort": self.reasoning_effort,
            "requested_service_tier": self.requested_service_tier,
            "service_tier": self.service_tier,
            "cost_usd": self.cost_usd,
            "timestamp": self.timestamp,
            **timing,
            **({"context_tokens": self.context_tokens} if _DUMP_CONTEXT_TOKENS else {}),
            "raw_usage": self.raw_usage,
            "total": (
                prompt_total + completion_total
                if prompt_total is not None and completion_total is not None
                else None
            ),
        }


def _turn_from_payload(value):
    prompt = value["prompt"]
    completion = value["completion"]
    return _Turn(
        provider=value["provider"],
        upstream_provider=value.get("upstream_provider"),
        usage_schema=value["usage_schema"],
        model=value["model"],
        requested_service_tier=value.get("requested_service_tier"),
        service_tier=value.get("service_tier"),
        cost_usd=value.get("cost_usd"),
        prompt=SimpleNamespace(
            total=prompt.get("total"),
            uncached=prompt.get("uncached"),
            cache_read=prompt.get("cache_read"),
            cache_write=prompt.get("cache_write"),
            tool_use=prompt.get("tool_use"),
        ),
        completion=SimpleNamespace(
            total=completion.get("total"),
            reasoning=completion.get("reasoning"),
        ),
        tool_calls=value.get("tool_calls", 0),
        reasoning_effort=value.get("reasoning_effort"),
        timestamp=value.get("timestamp", 0.0),
        timing=value.get("timing"),
        context_tokens=value.get("context_tokens"),
        raw_usage=value.get("raw_usage"),
    )


def _install_fast_agent_stub():
    try:
        import fast_agent.command_actions

        return
    except ImportError:
        pass

    fast_agent = types.ModuleType("fast_agent")
    command_actions = types.ModuleType("fast_agent.command_actions")
    constants = types.ModuleType("fast_agent.constants")
    llm = types.ModuleType("fast_agent.llm")
    usage_tracking = types.ModuleType("fast_agent.llm.usage_tracking")
    mcp = types.ModuleType("fast_agent.mcp")
    helpers = types.ModuleType("fast_agent.mcp.helpers")
    content_helpers = types.ModuleType("fast_agent.mcp.helpers.content_helpers")
    fast_agent_types = types.ModuleType("fast_agent.types")
    plugins = types.ModuleType("fast_agent.plugins")

    class PluginPostUserTurnOutput:
        def __init__(self, *, display=None, session_usage=None):
            self.display = display
            self.session_usage = session_usage

    plugins.PluginPostUserTurnOutput = PluginPostUserTurnOutput

    class PluginCommandActionContext:
        pass

    class PluginCommandActionResult:
        def __init__(self, *, markdown=None, message=None, markdown_styles=()):
            self.markdown = markdown
            self.message = message
            self.markdown_styles = markdown_styles

    class MarkdownTextStyle:
        def __init__(self, *, text, style):
            self.text = text
            self.style = style

    class PluginCommandCompletion:
        def __init__(self, value, *, display=None, detail=None):
            self.value = value
            self.display = display
            self.detail = detail

    class PluginCommandCompletionContext:
        pass

    class UsageReport:
        @classmethod
        def model_validate(cls, payload):
            if payload.get("schema") != "fast-agent.usage/v2":
                raise ValueError("unsupported usage schema")
            attempts = payload.get("provider_attempts")
            if not isinstance(attempts, list) or not attempts:
                raise ValueError("provider_attempts must not be empty")
            return SimpleNamespace(
                provider_attempts=[_turn_from_payload(attempt) for attempt in attempts]
            )

    class LlmStopReason(str, Enum):
        END_TURN = "endTurn"
        TOOL_USE = "toolUse"

    def get_text(block):
        return block.text if block.type == "text" else None

    command_actions.PluginCommandActionContext = PluginCommandActionContext
    command_actions.PluginCommandActionResult = PluginCommandActionResult
    command_actions.MarkdownTextStyle = MarkdownTextStyle
    command_actions.PluginCommandCompletion = PluginCommandCompletion
    command_actions.PluginCommandCompletionContext = PluginCommandCompletionContext
    constants.FAST_AGENT_SYNTHETIC_FINAL_CHANNEL = "fast-agent-synthetic-final"
    constants.FAST_AGENT_USAGE = "fast-agent-usage"
    usage_tracking.UsageReport = UsageReport
    content_helpers.get_text = get_text
    fast_agent_types.LlmStopReason = LlmStopReason
    fast_agent.command_actions = command_actions
    fast_agent.constants = constants
    fast_agent.llm = llm
    fast_agent.mcp = mcp
    fast_agent.types = fast_agent_types
    fast_agent.plugins = plugins
    llm.usage_tracking = usage_tracking
    mcp.helpers = helpers
    helpers.content_helpers = content_helpers
    sys.modules["fast_agent"] = fast_agent
    sys.modules["fast_agent.command_actions"] = command_actions
    sys.modules["fast_agent.constants"] = constants
    sys.modules["fast_agent.llm"] = llm
    sys.modules["fast_agent.llm.usage_tracking"] = usage_tracking
    sys.modules["fast_agent.mcp"] = mcp
    sys.modules["fast_agent.mcp.helpers"] = helpers
    sys.modules["fast_agent.mcp.helpers.content_helpers"] = content_helpers
    sys.modules["fast_agent.types"] = fast_agent_types
    sys.modules["fast_agent.plugins"] = plugins


def _load_plugin():
    _install_fast_agent_stub()
    path = (
        Path(__file__).resolve().parents[1]
        / "plugins"
        / "price-calculator"
        / "price_calculator.py"
    )
    spec = importlib.util.spec_from_file_location("test_price_calculator_plugin", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _turn(
    model,
    *,
    prompt,
    output,
    cached=0,
    cache_write=0,
    uncached=None,
    tier=None,
    service_tier=None,
    cost_usd=None,
    tool_calls=0,
    timestamp=0.0,
    provider="codexresponses",
    upstream_provider=None,
    raw_usage=None,
):
    return _Turn(
        provider=provider,
        upstream_provider=upstream_provider,
        usage_schema="openai-responses",
        model=model,
        requested_service_tier=tier,
        service_tier=service_tier,
        cost_usd=cost_usd,
        prompt=SimpleNamespace(
            total=prompt,
            uncached=uncached,
            cache_read=cached,
            cache_write=cache_write,
            tool_use=None,
        ),
        completion=SimpleNamespace(total=output, reasoning=None),
        tool_calls=tool_calls,
        reasoning_effort=None,
        timestamp=timestamp,
        timing=None,
        context_tokens=None,
        raw_usage=raw_usage,
    )


def _text_block(text):
    try:
        from mcp_types import TextContent

        return TextContent(type="text", text=text)
    except ImportError:
        return SimpleNamespace(type="text", text=text)


def _message(
    role,
    *,
    attempts=(),
    stop_reason=None,
    tool_results=None,
    is_template=False,
    synthetic=False,
):
    channels = {}
    if attempts:
        channels["fast-agent-usage"] = [
            _text_block(
                json.dumps(
                    {
                        "schema": "fast-agent.usage/v2",
                        "provider_attempts": [
                            attempt.model_dump(mode="json") for attempt in attempts
                        ],
                    }
                )
            )
        ]
    if synthetic:
        channels["fast-agent-synthetic-final"] = [
            _text_block("tool_result_passthrough")
        ]
    return SimpleNamespace(
        role=role,
        channels=channels,
        stop_reason=stop_reason,
        tool_results=tool_results,
        is_template=is_template,
    )


class PriceCalculatorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.plugin = _load_plugin()

    def test_gpt_56_flex_cache_partitions(self):
        turn = _turn(
            "gpt-5.6-terra",
            prompt=130_000,
            output=10_000,
            cached=20_000,
            cache_write=10_000,
            tier="flex",
        )

        price = self.plugin.calculate_price((turn,))

        self.assertEqual(0, price.unpriced_calls)
        self.assertAlmostEqual(0.100 + 0.002 + 0.0125 + 0.060, price.usd)

    def test_bundled_pricing_catalog_loads(self):
        catalog_path = (
            Path(__file__).resolve().parents[1]
            / "plugins"
            / "price-calculator"
            / "pricing_catalog.json"
        )

        self.assertTrue(catalog_path.is_file())
        self.assertRegex(self.plugin._PRICING_CATALOG.version, r"^\d{4}-\d{2}-\d{2}\.\d+$")
        self.assertTrue(self.plugin._PRICING_CATALOG.rules)

    def test_copilot_uses_list_pricing_of_associated_models(self):
        for model, reference_model, reference_provider in (
            ("gpt-6-astra", "gpt-6-astra", "openai"),
            ("gpt-6.1-sol", "gpt-6.1-sol", "openai"),
            ("gpt-6-sol", "gpt-6-sol", "openai"),
            ("gpt-6-luna", "gpt-6-luna", "openai"),
            ("gpt-5.6-sol", "gpt-5.6-sol", "openai"),
            ("gpt-5.6-terra", "gpt-5.6-terra", "openai"),
            ("gpt-5.6-luna", "gpt-5.6-luna", "openai"),
            ("claude-opus-5", "claude-opus-5", "anthropic"),
            ("claude-opus-5.5", "claude-opus-5-5", "anthropic"),
            ("claude-opus-5.6", "claude-opus-5-6", "anthropic"),
            ("claude-sonnet-5", "claude-sonnet-5", "anthropic"),
            ("claude-sonnet-5.5", "claude-sonnet-5-5", "anthropic"),
            ("claude-sonnet-5.6", "claude-sonnet-5-6", "anthropic"),
            ("claude-fable-5", "claude-fable-5", "anthropic"),
            ("claude-fable-5.1", "claude-fable-5-1", "anthropic"),
            ("claude-fable-5.2", "claude-fable-5-2", "anthropic"),
            ("claude-haiku-4.5", "claude-haiku-4-5", "anthropic"),
            ("claude-haiku-5.5", "claude-haiku-5-5", "anthropic"),
        ):
            with self.subTest(model=model):
                copilot = self.plugin.calculate_price(
                    (
                        _turn(
                            model,
                            prompt=100_000,
                            output=10_000,
                            cached=20_000,
                            provider="copilot",
                        ),
                    )
                )
                reference = self.plugin.calculate_price(
                    (
                        _turn(
                            reference_model,
                            prompt=100_000,
                            output=10_000,
                            cached=20_000,
                            provider=reference_provider,
                        ),
                    )
                )

                self.assertEqual(0, copilot.unpriced_calls)
                self.assertEqual(reference.usd, copilot.usd)

    def test_gemini_helium_prices_cached_input_and_limits_discounted_tiers(self):
        # 100k uncached, 20k cached and 10k output tokens.
        for provider, tier, expected in (
            ("google", "standard", 0.2265),
            ("copilot", "default", 0.2265),
            ("google", "batch", 0.11325),
            ("google", "flex", 0.11325),
            ("google", "priority", 0.4077),
            ("google", "contributor", None),
            ("copilot", "flex", None),
            ("copilot", "priority", None),
        ):
            with self.subTest(provider=provider, tier=tier):
                turn = _turn(
                    "gemini-helium", prompt=120_000, cached=20_000, output=10_000,
                    provider=provider, tier=tier,
                )
                price = self.plugin.calculate_price((turn,))
                if expected is None:
                    self.assertEqual(1, price.unpriced_calls)
                else:
                    self.assertEqual(0, price.unpriced_calls)
                    self.assertAlmostEqual(expected, price.usd)

    def test_gemini4_rates_respect_route_tier_and_promotion_end(self):
        boundary = datetime(2026, 12, 1, tzinfo=UTC).timestamp()
        # One million each of uncached, cached and output tokens.
        cases = [
            ("argon", "google", "standard", -1, 12.10),
            ("argon", "google", "standard", 0, 24.20),
            ("carbon", "google", "flex", -1, 6.05),
            ("carbon", "google", "batch", 0, 12.10),
            ("argon", "google", "priority", 0, 43.56),
            ("argon", "copilot", "default", -1, 12.10),
            ("argon", "copilot", "default", 0, None),
            ("carbon", "copilot", "standard", 0, 24.20),
            ("hydrogen", "google", "flex", 0, 4.5375),
            ("hydrogen", "copilot", "standard", 0, 9.075),
            ("hydrogen", "copilot", "flex", 0, None),
            ("neon", "google", "standard", 0, 18.15),
            ("neon", "copilot", "default", 0, 18.15),
            ("neon", "google", "flex", 0, 9.075),
            ("neon", "google", "batch", -1, 9.075),
            ("neon", "google", "priority", 0, 32.67),
            ("neon", "google", "contributor", 0, None),
            ("neon", "copilot", "flex", 0, None),
            ("carbon", "responses", "default", -1, None),
        ]
        for variant, provider, tier, offset, expected in cases:
            with self.subTest(variant=variant, provider=provider, tier=tier, offset=offset):
                turn = _turn(
                    f"gemini-4-{variant}", prompt=2_000_000, cached=1_000_000,
                    output=1_000_000, provider=provider, tier=tier, timestamp=boundary + offset,
                )
                price = self.plugin.calculate_price((turn,))
                if expected is None:
                    self.assertEqual(1, price.unpriced_calls)
                else:
                    self.assertEqual(0, price.unpriced_calls)
                    self.assertAlmostEqual(expected, price.usd)

    def test_zai_glm_53_family_rates_and_flash_promotion(self):
        promotion_end = datetime(2026, 9, 9, 16, tzinfo=UTC).timestamp()

        def priced_turn(model, *, timestamp):
            return _turn(
                model,
                prompt=1_000_000,
                output=1_000_000,
                cached=200_000,
                cache_write=100_000,
                provider="zai",
                timestamp=timestamp,
            )

        flash_promotion = self.plugin.calculate_price(
            (
                priced_turn(
                    "zai.glm-5.3-flash",
                    timestamp=promotion_end - 1,
                ),
            )
        )
        flash_list = self.plugin.calculate_price(
            (
                priced_turn(
                    "glm-5.3-flash",
                    timestamp=promotion_end,
                ),
            )
        )
        glm_53 = self.plugin.calculate_price(
            (priced_turn("glm-5.3", timestamp=promotion_end),)
        )
        glm_52 = self.plugin.calculate_price(
            (priced_turn("glm-5.2", timestamp=promotion_end),)
        )

        self.assertEqual(0, flash_promotion.unpriced_calls)
        self.assertEqual(0, flash_list.unpriced_calls)
        self.assertEqual(0, glm_53.unpriced_calls)
        self.assertEqual(0, glm_52.unpriced_calls)
        self.assertAlmostEqual(0.313, flash_promotion.usd)
        self.assertAlmostEqual(0.626, flash_list.usd)
        self.assertAlmostEqual(5.572, glm_53.usd)
        self.assertAlmostEqual(5.572, glm_52.usd)

    def test_zai_prices_do_not_cross_provider_boundaries(self):
        price = self.plugin.calculate_price(
            (
                _turn(
                    "glm-5.3",
                    prompt=1_000_000,
                    output=1_000_000,
                    provider="hf",
                ),
            )
        )

        self.assertEqual(0, price.usd)
        self.assertEqual(1, price.unpriced_calls)

    def test_hf_route_pricing(self):
        # prompt 1M with 200k cached reads and 100k cache writes: 800k billed as input.
        # Writes use the ordinary input rate except with a separate write tariff
        # (GLM-5.4 on Amazon Bedrock).
        glm53 = ("zai-org/GLM-5.3", "zai-org/GLM-5.3:together", "ZAI-ORG/GLM-5.3")
        flash = ("zai-org/GLM-5.3-Flash", "zai-org/GLM-5.3-Flash:novita")
        cases = (
            *((m, u, 5.572) for m in glm53 for u in ("zai-org", "together", "novita")),
            *((m, u, 0.626) for m in flash for u in ("zai-org", "together", "novita")),
            ("zai-org/GLM-5.2", "zai-org", 5.572),
            ("zai-org/GLM-5.2:novita", "novita", 5.572),
            ("zai-org/GLM-5.2", "deepinfra", 2.271),
            ("zai-org/GLM-5.3", "deepinfra", 2.975),
            ("zai-org/GLM-5.4:primeintellect", "primeintellect", 5.004),
            ("zai-org/GLM-5.4", "modal", 5.572),
            ("zai-org/GLM-5.4", "amazon-bedrock", 5.607),
            ("zai-org/GLM-5.4", "inference-net", 5.322),
            ("zai-org/GLM-5.4", "inferact-vllm", 7.712),
            ("zai-org/GLM-5.4", "mistral", 5.556),
            ("zai-org/GLM-5.3-Flash", "deepinfra", 0.626),
            ("moonshotai/Kimi-K3.1-Pro", "fireworks-ai", 5.82),
            ("moonshotai/Kimi-K3", "fireworks-ai", 8.73),
            ("deepseek-ai/DeepSeek-V4.1-Flash", "fireworks-ai", 0.7206),
            ("moonshotai/Kimi-K3", "together", 17.46),
            ("moonshotai/Kimi-K3:baseten", "baseten", 17.46),
            ("moonshotai/Kimi-K3", "deepinfra", 16.587),
        )
        for model, upstream, expected in cases:
            with self.subTest(model=model, upstream=upstream):
                turn = _turn(
                    model,
                    prompt=1_000_000,
                    output=1_000_000,
                    cached=200_000,
                    cache_write=100_000,
                    provider="hf",
                    upstream_provider=upstream,
                )
                price = self.plugin.calculate_price((turn,))
                self.assertEqual(0, price.unpriced_calls)
                self.assertAlmostEqual(expected, price.usd)

    def test_cache_population_keeps_the_input_processing_charge(self):
        try:
            from openai.types.completion_usage import CompletionUsage

            from fast_agent.llm.provider_types import Provider
            from fast_agent.llm.usage_tracking import usage_from_openai_chat
        except ImportError:
            self.skipTest("requires fast-agent and the OpenAI SDK")

        timestamp = datetime(2026, 10, 27, tzinfo=UTC).timestamp()
        routes = [
            (Provider.ZAI, "glm-5.2", None),
            (Provider.ZAI, "glm-5.3", None),
            (Provider.ZAI, "glm-5.3-flash", None),
            (Provider.MOONSHOT, "kimi-k3.1-pro", None),
            (Provider.HUGGINGFACE, "moonshotai/Kimi-K3.1-Pro:together", "together"),
            *(
                (Provider.HUGGINGFACE, model, upstream)
                for model in ("zai-org/GLM-5.3", "zai-org/GLM-5.3-Flash")
                for upstream in ("zai-org", "together", "novita")
            ),
            *(
                (Provider.HUGGINGFACE, "zai-org/GLM-5.2", upstream)
                for upstream in ("zai-org", "novita", "deepinfra")
            ),
            *(
                (Provider.HUGGINGFACE, "moonshotai/Kimi-K3", upstream)
                for upstream in ("together", "baseten", "deepinfra")
            ),
        ]
        for provider, model, upstream in routes:
            prices = []
            for writes in (0, 100_000, 800_000):
                with self.subTest(model=model, upstream=upstream, writes=writes):
                    usage = CompletionUsage.model_validate({
                        "prompt_tokens": 1_000_000,
                        "completion_tokens": 1_000_000,
                        "total_tokens": 2_000_000,
                        "prompt_tokens_details": {
                            "cached_tokens": 200_000,
                            "cache_write_tokens": writes,
                        },
                    })
                    turn = usage_from_openai_chat(
                        usage, provider=provider, model=model, upstream_provider=upstream
                    ).model_copy(update={"timestamp": timestamp})
                    self.assertEqual(writes, turn.prompt.cache_write)
                    price = self.plugin.calculate_price((turn,))
                    self.assertEqual(0, price.unpriced_calls)
                    prices.append(price.usd)
            self.assertGreater(prices[0], 0)
            for price in prices[1:]:
                self.assertAlmostEqual(prices[0], price)

    def test_hf_routes_do_not_cross_boundaries(self):
        for model, provider, upstream in (
            ("zai-org/GLM-5.4", "hf", None),
            ("zai-org/GLM-5.4", "hf", "deepinfra"),
            ("zai-org/GLM-5.3", "hf", None),
            ("zai-org/GLM-5.3", "hf", "nscale"),
            ("zai-org/GLM-5.3", "hf", "baseten"),
            ("zai-org/GLM-5.3", "hf", "auto"),
            ("zai-org/GLM-5.3", "zai", "together"),
            ("glm-5.3", "hf", "zai-org"),
            ("zai-org/GLM-5.3-Flash-BF16", "hf", "zai-org"),
            ("zai-org/GLM-5.2", "hf", "scaleway"),
            ("zai-org/GLM-5.2", "hf", "baseten"),
            ("moonshotai/Kimi-K3", "hf", None),
            ("moonshotai/Kimi-K3", "hf", "featherless-ai"),
        ):
            with self.subTest(model=model, provider=provider, upstream=upstream):
                price = self.plugin.calculate_price(
                    (
                        _turn(
                            model,
                            prompt=1_000_000,
                            output=1_000_000,
                            cached=200_000,
                            provider=provider,
                            upstream_provider=upstream,
                        ),
                    )
                )
                self.assertEqual(1, price.unpriced_calls)
                self.assertEqual(0, price.usd)

    def test_bundled_catalog_does_not_cross_provider_boundaries(self):
        price = self.plugin.calculate_price(
            (
                _turn(
                    "gpt-5.6-terra",
                    prompt=100_000,
                    output=10_000,
                    provider="hf",
                    upstream_provider="fireworks-ai",
                ),
            )
        )

        self.assertEqual(0, price.usd)
        self.assertEqual(1, price.unpriced_calls)

    def test_hf_novita_deepseek_routing_and_cost(self):
        from fast_agent.config import Settings
        from fast_agent.context import Context
        from fast_agent.llm.model_factory import ModelFactory
        from fast_agent.llm.provider.openai.llm_huggingface import HuggingFaceLLM
        from fast_agent.llm.provider_types import Provider
        from fast_agent.llm.usage_tracking import TurnUsage

        parsed = ModelFactory.parse_model_string(
            "hf.deepseek-ai/DeepSeek-V4.1-Flash:novita"
        )
        self.assertIs(Provider.HUGGINGFACE, parsed.provider)
        llm = HuggingFaceLLM(
            context=Context(config=Settings()), model=parsed.model_name
        )
        arguments = llm._prepare_api_request(
            [{"role": "user", "content": "hello"}], None, llm.default_request_params
        )
        self.assertEqual("deepseek-ai/DeepSeek-V4.1-Flash:novita", arguments["model"])
        model, upstream = llm._resolve_usage_attribution(parsed.model_name, arguments)
        self.assertEqual("deepseek-ai/DeepSeek-V4.1-Flash", model)
        self.assertEqual("novita", upstream)

        for usage_model in (model, arguments["model"], model.upper()):
            for cached, expected in ((0, 0.975), (200_000, 0.93678), (1_000_000, 0.7839)):
                for hour in (2, 12):
                    with self.subTest(model=usage_model, cached=cached, hour=hour):
                        turn = TurnUsage.model_validate(
                            _turn(
                                usage_model,
                                prompt=1_000_000,
                                output=1_000_000,
                                cached=cached,
                                provider=parsed.provider.config_name,
                                upstream_provider=upstream,
                                timestamp=datetime(
                                    2026, 9, 11, hour, tzinfo=UTC
                                ).timestamp(),
                            ).model_dump(mode="json")
                        )
                        price = self.plugin.calculate_price((turn,))
                        self.assertEqual(0, price.unpriced_calls)
                        self.assertAlmostEqual(expected, price.usd)

    def test_hf_deepseek_flash_pricing_depends_on_checkpoint_and_upstream(self):
        for checkpoint, upstream, expected in (
            ("1214", "fireworks-ai", 0.0756),
            ("1214", "coreweave", 0.1512),
            ("1017", "fireworks-ai", 0.1512),
            ("1214", None, None),
        ):
            with self.subTest(checkpoint=checkpoint, upstream=upstream):
                turn = _turn(
                    f"deepseek-ai/DeepSeek-V4.1-Flash-{checkpoint}",
                    provider="hf",
                    upstream_provider=upstream,
                    prompt=1_000_000,
                    cached=400_000,
                    output=100_000,
                )
                price = self.plugin.calculate_price((turn,))
                if expected is None:
                    self.assertEqual(1, price.unpriced_calls)
                else:
                    self.assertEqual(0, price.unpriced_calls)
                    self.assertAlmostEqual(expected, price.usd)

    def test_hf_novita_deepseek_1017_uses_openrouter_routed_rates(self):
        for model in (
            "deepseek-ai/DeepSeek-V4.1-Flash-1017",
            "deepseek-ai/DeepSeek-V4.1-Flash-1017:novita",
        ):
            for cached, expected in ((0, 0.825), (200_000, 0.79266), (1_000_000, 0.6633)):
                with self.subTest(model=model, cached=cached):
                    price = self.plugin.calculate_price(
                        (
                            _turn(
                                model,
                                prompt=1_000_000,
                                output=1_000_000,
                                cached=cached,
                                provider="hf",
                                upstream_provider="novita",
                            ),
                        )
                    )
                    self.assertEqual(0, price.unpriced_calls)
                    self.assertAlmostEqual(expected, price.usd)
        for upstream in ("together", "scaleway", "baseten", None):
            with self.subTest(upstream=upstream):
                price = self.plugin.calculate_price(
                    (
                        _turn(
                            "deepseek-ai/DeepSeek-V4.1-Flash-1017",
                            prompt=1_000_000,
                            output=1_000_000,
                            provider="hf",
                            upstream_provider=upstream,
                        ),
                    )
                )
                self.assertEqual(1, price.unpriced_calls)

    def test_hf_novita_deepseek_does_not_cross_route_boundaries(self):
        for model, provider, upstream in (
            ("deepseek-ai/DeepSeek-V4.1-Flash:novita", "hf", None),
            ("deepseek-ai/DeepSeek-V4.1-Flash", "hf", "together"),
            ("deepseek-ai/DeepSeek-V4.1-Flash", "hf", "coreweave"),
            ("deepseek-ai/DeepSeek-V4.1-Flash", "deepseek", "novita"),
            ("deepseek-ai/DeepSeek-V4.1-Flash", "openai", "novita"),
            ("deepseek-ai/DeepSeek-V4.1-Flash", "novita", "novita"),
            ("other/DeepSeek-V4.1-Flash", "hf", "novita"),
            ("deepseek-ai/DeepSeek-V4.1-Flash-Other", "hf", "novita"),
            ("deepseek-flash", "hf", "novita"),
        ):
            with self.subTest(model=model, provider=provider, upstream=upstream):
                price = self.plugin.calculate_price(
                    (
                        _turn(
                            model,
                            prompt=1_000_000,
                            output=1_000_000,
                            cached=200_000,
                            provider=provider,
                            upstream_provider=upstream,
                        ),
                    )
                )
                self.assertEqual(1, price.unpriced_calls)
                self.assertEqual(0, price.usd)

    def test_pricing_catalog_prefers_hf_upstream_specific_rates(self):
        def rule(rule_id, input_rate, *, providers=None, upstream_providers=None):
            match = {"model": {"values": ["shared/model"]}}
            if providers is not None:
                match["providers"] = providers
            if upstream_providers is not None:
                match["upstream_providers"] = upstream_providers
            return {
                "id": rule_id,
                "match": match,
                "rates": {
                    "input": str(input_rate),
                    "cache_read": "0",
                    "output": "0",
                },
            }

        catalog = self.plugin._parse_catalog(
            {
                "schema": "fast-agent.pricing/v1",
                "catalog_version": "test",
                "currency": "USD",
                "unit": "usd_per_million_tokens",
                "rules": [
                    rule("generic", 1),
                    rule("hf", 2, providers=["hf"]),
                    rule(
                        "hf-fireworks",
                        3,
                        providers=["hf"],
                        upstream_providers=["fireworks-ai"],
                    ),
                ],
            }
        )

        fireworks = _turn(
            "shared/model",
            prompt=1,
            output=1,
            provider="hf",
            upstream_provider="fireworks-ai",
        )
        together = _turn(
            "shared/model",
            prompt=1,
            output=1,
            provider="hf",
            upstream_provider="together",
        )
        direct = _turn("shared/model", prompt=1, output=1, provider="openai")

        self.assertEqual(3, catalog.resolve(fireworks).input)
        self.assertEqual(2, catalog.resolve(together).input)
        self.assertEqual(1, catalog.resolve(direct).input)

    def test_pricing_catalog_resolves_effective_dates_and_service_tiers(self):
        def rule(rule_id, input_rate, tier, effective):
            return {
                "id": rule_id,
                "match": {
                    "model": {"values": ["dated-model"]},
                    "service_tiers": [tier],
                },
                "effective": effective,
                "rates": {
                    "input": str(input_rate),
                    "cache_read": "0",
                    "output": "0",
                },
            }

        catalog = self.plugin._parse_catalog(
            {
                "schema": "fast-agent.pricing/v1",
                "catalog_version": "test",
                "currency": "USD",
                "unit": "usd_per_million_tokens",
                "rules": [
                    {
                        "id": "baseline",
                        "match": {"model": {"values": ["dated-model"]}},
                        "rates": {
                            "input": "8",
                            "cache_read": "0",
                            "output": "0",
                        },
                    },
                    rule(
                        "old-standard",
                        4,
                        "standard",
                        {"until": "2026-01-01T00:00:00Z"},
                    ),
                    rule(
                        "new-standard",
                        2,
                        "standard",
                        {"from": "2026-01-01T00:00:00Z"},
                    ),
                    rule(
                        "new-flex",
                        1,
                        "flex",
                        {"from": "2026-01-01T00:00:00Z"},
                    ),
                    {
                        **rule(
                            "new-long-standard",
                            3,
                            "standard",
                            {"from": "2026-01-01T00:00:00Z"},
                        ),
                        "prompt_tokens": {"minimum": 100},
                    },
                ],
            }
        )

        old = _turn("dated-model", prompt=1, output=1, timestamp=0)
        standard = _turn("dated-model", prompt=1, output=1, timestamp=2_000_000_000)
        flex = _turn(
            "dated-model",
            prompt=1,
            output=1,
            tier="flex",
            timestamp=2_000_000_000,
        )
        long_standard = _turn(
            "dated-model",
            prompt=100,
            output=1,
            timestamp=2_000_000_000,
        )

        self.assertEqual(4, catalog.resolve(old).input)
        self.assertEqual(2, catalog.resolve(standard).input)
        self.assertEqual(1, catalog.resolve(flex).input)
        self.assertEqual(3, catalog.resolve(long_standard).input)

    def test_pricing_catalog_resolves_recurring_utc_time_ranges(self):
        catalog = self.plugin._parse_catalog(
            {
                "schema": "fast-agent.pricing/v1",
                "catalog_version": "test",
                "currency": "USD",
                "unit": "usd_per_million_tokens",
                "rules": [
                    {
                        "id": "baseline",
                        "match": {"model": {"values": ["timed-model"]}},
                        "rates": {"input": "1", "cache_read": "0", "output": "0"},
                    },
                    {
                        "id": "peak",
                        "match": {
                            "model": {"values": ["timed-model"]},
                            "utc_time_ranges": [
                                {"from": "01:00", "until": "04:00"},
                                {"from": "23:00", "until": "00:30"},
                            ],
                        },
                        "rates": {"input": "2", "cache_read": "0", "output": "0"},
                    },
                ],
            }
        )

        def turn(hour, minute=0):
            return _turn(
                "timed-model",
                prompt=1,
                output=1,
                timestamp=datetime(2026, 8, 19, hour, minute, tzinfo=UTC).timestamp(),
            )

        self.assertEqual(1, catalog.resolve(turn(0, 30)).input)
        self.assertEqual(2, catalog.resolve(turn(2)).input)
        self.assertEqual(1, catalog.resolve(turn(4)).input)
        self.assertEqual(2, catalog.resolve(turn(23, 30)).input)
        self.assertEqual(2, catalog.resolve(turn(0, 15)).input)

    def test_pricing_catalog_weekday_validation_and_overlap(self):
        def rule(name, days, rate):
            return {
                "id": name,
                "match": {
                    "model": {"values": ["weekly-model"]},
                    "utc_weekdays": days,
                },
                "rates": {"input": rate, "cache_read": "0", "output": "0"},
            }

        def catalog(*rules):
            return self.plugin._parse_catalog(
                {
                    "schema": "fast-agent.pricing/v1",
                    "catalog_version": "test",
                    "currency": "USD",
                    "unit": "usd_per_million_tokens",
                    "rules": list(rules),
                }
            )

        monday = rule("monday", ["mon"], "1")
        sunday = rule("sunday", ["sun"], "2")
        weekly = catalog(monday, sunday)
        for day, expected in ((7, 1), (13, 2)):
            turn = _turn(
                "weekly-model",
                prompt=1,
                output=0,
                timestamp=datetime(2026, 9, day, tzinfo=UTC).timestamp(),
            )
            self.assertEqual(expected, weekly.resolve(turn).input)
        with self.assertRaises(ValueError):
            catalog(monday, rule("overlap", ["mon", "tue"], "2"))
        for invalid in ([], ["monday"], [0], "mon"):
            with self.subTest(days=invalid), self.assertRaises(ValueError):
                catalog(rule("invalid", invalid, "1"))

    def test_pricing_catalog_rejects_unknown_fields(self):
        with self.assertRaisesRegex(ValueError, "unknown fields"):
            self.plugin._parse_catalog(
                {
                    "schema": "fast-agent.pricing/v1",
                    "catalog_version": "test",
                    "currency": "USD",
                    "unit": "usd_per_million_tokens",
                    "rules": [],
                    "unexpected": True,
                }
            )

    def test_pricing_catalog_rejects_ambiguous_and_unscoped_rules(self):
        root = {
            "schema": "fast-agent.pricing/v1",
            "catalog_version": "test",
            "currency": "USD",
            "unit": "usd_per_million_tokens",
        }
        rule = {
            "match": {"model": {"values": ["model"]}},
            "rates": {"input": "1", "cache_read": "0", "output": "1"},
        }

        with self.assertRaisesRegex(ValueError, "Ambiguous pricing rules"):
            self.plugin._parse_catalog(
                {
                    **root,
                    "rules": [
                        {"id": "one", **rule},
                        {"id": "two", **rule},
                    ],
                }
            )

        with self.assertRaisesRegex(ValueError, "requires match.providers"):
            self.plugin._parse_catalog(
                {
                    **root,
                    "rules": [
                        {
                            "id": "unscoped",
                            **rule,
                            "match": {
                                "model": {"values": ["model"]},
                                "upstream_providers": ["fireworks-ai"],
                            },
                        }
                    ],
                }
            )

    def test_cache_write_12h_schema_is_optional_and_validated(self):
        base = {"input": "2", "cache_read": "0.1", "output": "10"}
        self.assertIsNone(self.plugin._parse_rates(base, "rates").cache_write_12h)
        for value in ("5", 0, 5.0):
            rates = self.plugin._parse_rates(
                {**base, "cache_write": "2.5", "cache_write_12h": value}, "rates"
            )
            self.assertEqual(float(value), rates.cache_write_12h)
            self.assertIsNone(rates.cache_write_1h)
        with self.assertRaisesRegex(ValueError, "requires cache_write"):
            self.plugin._parse_rates({**base, "cache_write_12h": "5"}, "rates")
        for value in (-1, True, "NaN", "Infinity", [], {}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.plugin._parse_rates(
                    {**base, "cache_write": "2.5", "cache_write_12h": value}, "rates"
                )

    def test_openai_12h_mixed_writes_reads_boundary_and_tiers(self):
        # 6k of the aggregate 10k writes have 12h coverage, not an extra 6k writes.
        for model, expected_costs in (
            ("gpt-6.2-astra", (2.504, 4.808016)),
            ("gpt-6.2-sol", (0.626, 1.202004)),
        ):
            for provider in ("openai", "responses", "codexresponses", "copilot"):
                for prompt, expected in zip((272_000, 272_001), expected_costs):
                    tiers = (("standard", 1),)
                    if provider != "copilot":
                        tiers += (("batch", 0.5), ("fast", 2), ("priority", 2))
                    for tier, multiplier in tiers:
                        with self.subTest(model=model, provider=provider, prompt=prompt, tier=tier):
                            turn = _turn(
                                model,
                                provider=provider,
                                prompt=prompt,
                                cached=20_000,
                                cache_write=10_000,
                                output=10_000,
                                service_tier=tier,
                                raw_usage={
                                    "input_tokens_details": {
                                        "cache_write_tokens_details": {
                                            "ttl_30m_tokens": 4_000,
                                            "ttl_12h_tokens": 6_000,
                                        }
                                    }
                                },
                            )
                            price = self.plugin.calculate_price((turn,))
                            self.assertEqual(0, price.unpriced_calls)
                            self.assertAlmostEqual(expected * multiplier, price.usd)

    def test_existing_gpt_6_models_use_published_12h_rates(self):
        # November 17 OpenAI Standard short-context 12h tariffs, USD/million.
        for model, rate in (
            ("gpt-6-astra", 25),
            ("gpt-6-sol", 5),
            ("gpt-6-luna", 0.25),
            ("gpt-6.1-sol", 5),
            ("gpt-6.1-terra", 2.5),
        ):
            for prompt, context_multiplier in ((272_000, 1), (272_001, 2)):
                for tier, tier_multiplier in (
                    ("standard", 1),
                    ("batch", 0.5),
                    ("flex", 0.5),
                    ("fast", 2),
                ):
                    with self.subTest(model=model, prompt=prompt, tier=tier):
                        turn = _turn(
                            model,
                            prompt=prompt,
                            output=100,
                            cached=200,
                            cache_write=1_000,
                            service_tier=tier,
                        )
                        legacy = self.plugin.calculate_price((turn,))
                        turn.raw_usage = {
                            "input_tokens_details": {
                                "cache_write_tokens_details": {
                                    "ttl_30m_tokens": 0,
                                    "ttl_12h_tokens": 1_000,
                                }
                            }
                        }
                        extended = self.plugin.calculate_price((turn,))
                        self.assertEqual(0, legacy.unpriced_calls)
                        self.assertEqual(0, extended.unpriced_calls)
                        self.assertAlmostEqual(
                            1_000 * rate / 2 * context_multiplier * tier_multiplier / 1e6,
                            extended.usd - legacy.usd,
                        )

    def test_openai_12h_real_usage_round_trip(self):
        try:
            from openai.types.responses.response_usage import ResponseUsage

            from fast_agent.llm.provider_types import Provider
            from fast_agent.llm.usage_tracking import TurnUsage, usage_from_openai_responses
        except ImportError:
            self.skipTest("requires fast-agent and the OpenAI SDK")

        usage = ResponseUsage.model_validate(
            {
                "input_tokens": 12_000,
                "input_tokens_details": {
                    "cached_tokens": 4_000,
                    "cache_write_tokens": 7_000,
                    "cache_write_tokens_details": {
                        "ttl_30m_tokens": 3_000,
                        "ttl_12h_tokens": 4_000,
                    },
                },
                "output_tokens": 100,
                "output_tokens_details": {"reasoning_tokens": 0},
                "total_tokens": 12_100,
            }
        )
        turn = usage_from_openai_responses(usage, provider=Provider.RESPONSES, model="gpt-6.2-sol")
        for attempt in (turn, TurnUsage.model_validate_json(turn.model_dump_json())):
            price = self.plugin.calculate_price((attempt,))
            self.assertEqual(0, price.unpriced_calls)
            # Ordinary input 1k + reads 4k + writes 3k/4k + output 100.
            self.assertAlmostEqual(0.002 + 0.0004 + 0.0075 + 0.02 + 0.001, price.usd)

    def test_openai_sdk_missing_or_null_lifetime_details_preserves_legacy_cost(self):
        try:
            from openai.types.responses.response_usage import ResponseUsage

            from fast_agent.llm.provider_types import Provider
            from fast_agent.llm.usage_tracking import usage_from_openai_responses
        except ImportError:
            self.skipTest("requires fast-agent and the OpenAI SDK")

        for writes in (0, 1_000):
            for optional in ({}, {"cache_write_tokens_details": None}):
                with self.subTest(writes=writes, optional=optional):
                    usage = ResponseUsage.model_validate(
                        {
                            "input_tokens": 2_000,
                            "input_tokens_details": {
                                "cached_tokens": 500,
                                "cache_write_tokens": writes,
                                **optional,
                            },
                            "output_tokens": 100,
                            "output_tokens_details": {"reasoning_tokens": 0},
                            "total_tokens": 2_100,
                        }
                    )
                    turn = usage_from_openai_responses(
                        usage, provider=Provider.RESPONSES, model="gpt-6.2-sol"
                    )
                    expected = (1_500 - writes) * 2 + 500 * 0.1 + writes * 2.5 + 100 * 10
                    price = self.plugin.calculate_price((turn,))
                    self.assertEqual(0, price.unpriced_calls)
                    self.assertAlmostEqual(expected / 1e6, price.usd)

    def test_openai_ttl_details_missing_preserves_aggregate_fallback(self):
        for raw_usage in (
            None,
            {},
            {"input_tokens_details": {}},
            {"input_tokens_details": {"cache_write_tokens": 1_000}},
            {"input_tokens_details": {"cache_write_tokens_details": None}},
        ):
            with self.subTest(raw_usage=raw_usage):
                turn = _turn(
                    "gpt-6.2-sol",
                    prompt=1_000,
                    output=0,
                    cache_write=1_000,
                    raw_usage=raw_usage,
                )
                price = self.plugin.calculate_price((turn,))
                self.assertEqual(0, price.unpriced_calls)
                self.assertAlmostEqual(0.0025, price.usd)

    def test_openai_invalid_ttl_details_are_unpriced_not_defaulted(self):
        invalid = (
            [],
            "12h",
            {},
            {"ttl_30m_tokens": 1_000},
            {"ttl_12h_tokens": 1_000},
            {"ttl_30m_tokens": 0, "ttl_12h_tokens": 999},
            {"ttl_30m_tokens": 1, "ttl_12h_tokens": 1_000},
            {"ttl_30m_tokens": -1, "ttl_12h_tokens": 1_001},
            {"ttl_30m_tokens": 0, "ttl_12h_tokens": -1},
            {"ttl_30m_tokens": False, "ttl_12h_tokens": 1_000},
            {"ttl_30m_tokens": 999, "ttl_12h_tokens": True},
            {"ttl_30m_tokens": 0, "ttl_12h_tokens": 1_000.0},
            {"ttl_30m_tokens": 0, "ttl_12h_tokens": "1000"},
            {"ttl_30m_tokens": 0, "ttl_12h_tokens": None},
            {"ttl_30m_tokens": 0, "ttl_12h_tokens": 1_000, "ttl_24h_tokens": 1},
        )
        for field in ("input_tokens_details", "prompt_tokens_details"):
            for details in invalid:
                with self.subTest(field=field, details=details):
                    turn = _turn(
                        "gpt-6.2-sol",
                        prompt=1_000,
                        output=0,
                        cache_write=1_000,
                        raw_usage={field: {"cache_write_tokens_details": details}},
                    )
                    price = self.plugin.calculate_price((turn,))
                    self.assertEqual(1, price.unpriced_calls)
                    self.assertEqual(0, price.usd)
                    # An authoritative provider dollar cost still wins.
                    turn.cost_usd = 0.123
                    self.assertEqual(0.123, self.plugin.calculate_price((turn,)).usd)

    def test_openai_ttl_zero_aggregate_and_competing_details(self):
        details = {
            "cache_write_tokens_details": {
                "ttl_30m_tokens": 0,
                "ttl_12h_tokens": 0,
            }
        }
        turn = _turn(
            "gpt-6.2-sol",
            prompt=100,
            output=0,
            raw_usage={"input_tokens_details": details},
        )
        self.assertEqual(0, self.plugin.calculate_price((turn,)).unpriced_calls)
        details["cache_write_tokens_details"]["ttl_12h_tokens"] = 1
        self.assertEqual(1, self.plugin.calculate_price((turn,)).unpriced_calls)
        details["cache_write_tokens_details"]["ttl_12h_tokens"] = 0
        for extra in (
            {"prompt_tokens_details": details},
            {"cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 0}},
        ):
            turn.raw_usage = {"input_tokens_details": details, **extra}
            self.assertEqual(1, self.plugin.calculate_price((turn,)).unpriced_calls)

    def test_known_12h_without_tariff_never_uses_generic_or_one_hour_rate(self):
        for model, provider in (
            ("gpt-5.6-sol", "responses"),
            ("kimi-k3", "moonshot"),
            ("claude-opus-5-5", "anthropic"),
        ):
            for field in ("input_tokens_details", "prompt_tokens_details"):
                with self.subTest(model=model, field=field):
                    turn = _turn(
                        model, provider=provider, prompt=1_000, output=0, cache_write=1_000
                    )
                    legacy = self.plugin.calculate_price((turn,))
                    self.assertEqual(0, legacy.unpriced_calls)
                    # A recognized 30m-only split preserves the default write rate.
                    turn.raw_usage = {
                        field: {
                            "cache_write_tokens_details": {
                                "ttl_30m_tokens": 1_000,
                                "ttl_12h_tokens": 0,
                            }
                        }
                    }
                    self.assertEqual(legacy, self.plugin.calculate_price((turn,)))
                    turn.raw_usage[field]["cache_write_tokens_details"] = {
                        "ttl_30m_tokens": 0,
                        "ttl_12h_tokens": 1_000,
                    }
                    self.assertEqual(1, self.plugin.calculate_price((turn,)).unpriced_calls)

    def test_gpt_63_astra_costs_match_62_on_shared_tiers(self):
        for provider, tiers in (
            ("copilot", ("standard",)),
            ("responses", ("standard", "fast", "batch")),
            ("openai", ("standard", "priority", "batch")),
            ("codexresponses", ("standard", "fast")),
        ):
            for tier in tiers:
                for prompt in (272_000, 272_001):
                    with self.subTest(provider=provider, tier=tier, prompt=prompt):
                        usage = dict(provider=provider, service_tier=tier, prompt=prompt,
                                     cached=20_000, cache_write=10_000, output=10_000)
                        old = self.plugin.calculate_price((_turn("gpt-6.2-astra", **usage),))
                        new = self.plugin.calculate_price((_turn("gpt-6.3-astra", **usage),))
                        self.assertEqual(0, new.unpriced_calls)
                        self.assertGreater(old.usd, 0)
                        self.assertAlmostEqual(old.usd, new.usd)
        for provider, tier in (("responses", "ultrafast"), ("responses", "flex"), ("copilot", "fast")):
            turn = _turn("gpt-6.3-astra", provider=provider, service_tier=tier,
                         prompt=1_000, output=100)
            self.assertEqual(1, self.plugin.calculate_price((turn,)).unpriced_calls)

    def test_gpt_62_standard_prices_cover_cache_partitions_and_boundary(self):
        # Published full-request tariffs: 272,000 is short; the next token is long.
        for model, expected_costs in (
            ("gpt-6.2-astra", (2.444, 4.688016)),
            ("gpt-6.2-sol", (0.611, 1.172004)),
        ):
            for provider in ("openai", "responses", "codexresponses", "copilot"):
                for prompt, expected in zip((272_000, 272_001), expected_costs):
                    with self.subTest(model=model, provider=provider, prompt=prompt):
                        turn = _turn(
                            model,
                            provider=provider,
                            prompt=prompt,
                            cached=20_000,
                            cache_write=10_000,
                            output=10_000,
                        )
                        price = self.plugin.calculate_price((turn,))
                        self.assertEqual(0, price.unpriced_calls)
                        self.assertAlmostEqual(expected, price.usd)
                        context = "short" if prompt == 272_000 else "long"
                        self.assertIn(
                            f"_{context}_",
                            self.plugin.format_cost_breakdown(((1, turn),)),
                        )

    def test_gpt_62_supported_tiers_scale_all_token_partitions(self):
        for model in ("gpt-6.2-astra", "gpt-6.2-sol"):
            for provider in ("openai", "responses", "codexresponses"):
                for prompt in (272_000, 272_001):
                    turn = _turn(
                        model,
                        provider=provider,
                        prompt=prompt,
                        cached=20_000,
                        cache_write=10_000,
                        output=10_000,
                    )
                    standard = self.plugin.calculate_price((turn,))
                    self.assertEqual(0, standard.unpriced_calls)
                    for tier, multiplier in (
                        ("default", 1),
                        ("standard", 1),
                        ("batch", 0.5),
                        ("fast", 2),
                        ("priority", 2),
                    ):
                        with self.subTest(
                            model=model, provider=provider, prompt=prompt, tier=tier
                        ):
                            turn.service_tier = tier
                            price = self.plugin.calculate_price((turn,))
                            self.assertEqual(0, price.unpriced_calls)
                            self.assertAlmostEqual(
                                standard.usd * multiplier, price.usd
                            )
                    turn.requested_service_tier = "fast"
                    turn.service_tier = "default"
                    expected_fallback = standard.usd * (2 if provider == "codexresponses" else 1)
                    self.assertAlmostEqual(
                        expected_fallback, self.plugin.calculate_price((turn,)).usd
                    )

    def test_gpt_62_unsupported_tiers_remain_unpriced(self):
        for model in ("gpt-6.2-astra", "gpt-6.2-sol"):
            for provider in ("openai", "responses", "codexresponses", "copilot"):
                tiers: tuple[str, ...] = ("flex",)
                if provider == "copilot":
                    tiers += ("batch", "fast", "ultrafast")
                for prompt in (272_000, 272_001):
                    for tier in tiers:
                        with self.subTest(
                            model=model, provider=provider, prompt=prompt, tier=tier
                        ):
                            turn = _turn(
                                model,
                                provider=provider,
                                prompt=prompt,
                                output=10_000,
                                service_tier=tier,
                            )
                            self.assertIsNone(self.plugin._call_cost(turn))
                            price = self.plugin.calculate_price((turn,))
                            self.assertEqual(1, price.unpriced_calls)

    def test_gpt_6_ultrafast_pricing_and_gpt_62_promo_transition(self):
        for model in ("gpt-6.2-astra", "gpt-6.2-sol"):
            for prompt in (272_000, 272_001):
                standard = self.plugin.calculate_price(
                    (_turn(model, provider="responses", prompt=prompt, output=10_000),)
                )
                promo = self.plugin.calculate_price(
                    (
                        _turn(
                            model,
                            provider="responses",
                            prompt=prompt,
                            output=10_000,
                            service_tier="ultrafast",
                            timestamp=datetime(
                                2027, 2, 28, 23, 59, 59, tzinfo=UTC
                            ).timestamp(),
                        ),
                    )
                )
                post_promo = self.plugin.calculate_price(
                    (
                        _turn(
                            model,
                            provider="responses",
                            prompt=prompt,
                            output=10_000,
                            service_tier="ultrafast",
                            timestamp=datetime(
                                2027, 3, 1, 8, 0, 0, tzinfo=UTC
                            ).timestamp(),
                        ),
                    )
                )
                self.assertEqual(0, promo.unpriced_calls)
                self.assertEqual(0, post_promo.unpriced_calls)
                self.assertAlmostEqual(standard.usd * 3, promo.usd)
                self.assertAlmostEqual(standard.usd * 6, post_promo.usd)

        for model in ("gpt-6-astra", "gpt-6.1-sol"):
            for prompt in (272_000, 272_001):
                standard = self.plugin.calculate_price(
                    (_turn(model, provider="responses", prompt=prompt, output=10_000),)
                )
                ultrafast = self.plugin.calculate_price(
                    (
                        _turn(
                            model,
                            provider="responses",
                            prompt=prompt,
                            output=10_000,
                            service_tier="ultrafast",
                        ),
                    )
                )
                self.assertEqual(0, ultrafast.unpriced_calls)
                self.assertAlmostEqual(standard.usd * 6, ultrafast.usd)

    def test_gpt_62_sol_preserves_gpt_61_sol_supported_tariffs(self):
        for provider in ("openai", "responses", "codexresponses", "copilot"):
            tiers = ("default",) if provider == "copilot" else ("default", "batch", "fast")
            for tier in tiers:
                for prompt in (272_000, 272_001):
                    with self.subTest(provider=provider, tier=tier, prompt=prompt):
                        prices = [
                            self.plugin.calculate_price(
                                (
                                    _turn(
                                        model,
                                        provider=provider,
                                        prompt=prompt,
                                        cached=20_000,
                                        cache_write=10_000,
                                        output=10_000,
                                        service_tier=tier,
                                    ),
                                )
                            )
                            for model in ("gpt-6.1-sol", "gpt-6.2-sol")
                        ]
                        self.assertEqual(0, prices[0].unpriced_calls)
                        self.assertEqual(prices[0], prices[1])

    def test_gpt_6_rates_include_cache_partitions_and_context_boundary(self):
        # Sol and Luna list rates are Astra's divided by 5 and 100 respectively.
        for model, divisor in (("gpt-6-astra", 1), ("gpt-6-sol", 5), ("gpt-6-luna", 100)):
            for provider in ("codexresponses", "responses", "openai"):
                for prompt, astra_cost in ((272_000, 3.065), (272_001, 5.88002)):
                    for tier, multiplier in (
                        ("default", 1),
                        ("flex", 0.5),
                        ("batch", 0.5),
                        ("priority", 2),
                    ):
                        with self.subTest(
                            model=model, provider=provider, prompt=prompt, tier=tier
                        ):
                            price = self.plugin.calculate_price(
                                (
                                    _turn(
                                        model,
                                        provider=provider,
                                        prompt=prompt,
                                        cached=20_000,
                                        cache_write=10_000,
                                        output=10_000,
                                        service_tier=tier,
                                    ),
                                )
                            )
                            self.assertEqual(0, price.unpriced_calls)
                            self.assertAlmostEqual(
                                astra_cost * multiplier / divisor, price.usd
                            )

    def test_gpt_56_and_later_cache_writes_cost_125_percent_on_every_route(self):
        # OpenAI prompt-caching guide: for GPT-5.6 and later, cache writes cost 1.25x the
        # uncached input rate (implicit caching is on by default); Copilot's /models
        # billing.token_prices lists the same 125%. Do not drop these write rates.
        for model in ("gpt-6-astra", "gpt-6.1-sol", "gpt-6-sol", "gpt-6-luna", "gpt-5.6-sol",
                      "gpt-5.6-terra", "gpt-5.6-luna"):
            for provider in ("openai", "responses", "codexresponses", "copilot"):
                with self.subTest(model=model, provider=provider):
                    def cost(writes):
                        return self.plugin.calculate_price((_turn(
                            model, provider=provider, prompt=100_000, cached=0,
                            cache_write=writes, output=0),)).usd
                    self.assertAlmostEqual(cost(100_000), cost(0) * 1.25)

    def test_gpt_61_sol_matches_gpt_6_sol_except_half_price_cache_reads(self):
        # Published list rates: cache reads are 5% of input (GPT-6 Sol: 10%).
        for provider in ("codexresponses", "responses", "openai", "copilot"):
            for prompt in (272_000, 272_001):
                # Copilot exposes no service tiers, so only Standard applies.
                tiers = ["default"] if provider == "copilot" else ["default", "flex", "batch", "priority"]
                for tier in tiers:
                    with self.subTest(provider=provider, prompt=prompt, tier=tier):
                        prices = {
                            model: self.plugin.calculate_price(
                                (
                                    _turn(
                                        model,
                                        provider=provider,
                                        prompt=prompt,
                                        cached=20_000,
                                        cache_write=10_000,
                                        output=10_000,
                                        service_tier=tier,
                                    ),
                                )
                            )
                            for model in ("gpt-6.1-sol", "gpt-6-sol")
                        }
                        self.assertEqual(0, prices["gpt-6.1-sol"].unpriced_calls)
                        long_context = 2 if prompt > 272_000 else 1
                        tier_multiplier = {"default": 1, "flex": 0.5, "batch": 0.5, "priority": 2}[
                            tier
                        ]
                        saved = 20_000 * 0.10 * long_context * tier_multiplier / 1_000_000
                        self.assertAlmostEqual(
                            prices["gpt-6-sol"].usd - saved, prices["gpt-6.1-sol"].usd
                        )

    def test_gpt_61_terra_standard_boundary_and_route_parity(self):
        # Cached input counts toward the boundary; the surcharge covers the
        # full request, not just tokens beyond 272k. Codex has no 500k exception.
        for prompt in (271_999, 272_000, 272_001, 500_000, 500_001):
            input_multiplier = 2 if prompt > 272_000 else 1
            output_multiplier = 1.5 if prompt > 272_000 else 1
            expected = (
                ((prompt - 30_000) * 1 + 20_000 * 0.05 + 10_000 * 1.25) * input_multiplier
                + 10_000 * 5 * output_multiplier
            ) / 1_000_000
            route_costs = []
            for provider in ("responses", "openai", "codexresponses", "copilot"):
                with self.subTest(prompt=prompt, provider=provider):
                    turn = _turn(
                        "gpt-6.1-terra",
                        provider=provider,
                        prompt=prompt,
                        cached=20_000,
                        cache_write=10_000,
                        output=10_000,
                    )
                    price = self.plugin.calculate_price((turn,))
                    self.assertEqual(0, price.unpriced_calls)
                    self.assertAlmostEqual(expected, price.usd)
                    context = "long" if prompt > 272_000 else "short"
                    self.assertIn(f"_{context}_", self.plugin.format_cost_breakdown(((1, turn),)))
                    route_costs.append(price.usd)
            self.assertEqual([route_costs[0]] * len(route_costs), route_costs)

    def test_gpt_61_terra_tiers_scale_all_token_partitions(self):
        # Copilot exposes only Standard. Other routes share all supported tiers,
        # including the legacy Priority spelling of Fast.
        for prompt in (272_000, 272_001, 500_000, 500_001):
            for provider in ("responses", "openai", "codexresponses"):
                turn = _turn(
                    "gpt-6.1-terra",
                    provider=provider,
                    prompt=prompt,
                    cached=20_000,
                    cache_write=10_000,
                    output=10_000,
                )
                standard = self.plugin.calculate_price((turn,))
                self.assertEqual(0, standard.unpriced_calls)
                for tier, multiplier in (
                    ("default", 1),
                    ("standard", 1),
                    ("flex", 0.5),
                    ("batch", 0.5),
                    ("fast", 2),
                    ("priority", 2),
                ):
                    with self.subTest(prompt=prompt, provider=provider, tier=tier):
                        turn.service_tier = tier
                        price = self.plugin.calculate_price((turn,))
                        self.assertEqual(0, price.unpriced_calls)
                        self.assertAlmostEqual(standard.usd * multiplier, price.usd)

    def test_gpt_61_terra_effective_standard_overrides_requested_fast(self):
        for provider in ("responses", "openai", "codexresponses"):
            for prompt in (272_000, 272_001):
                with self.subTest(provider=provider, prompt=prompt):
                    turn = _turn(
                        "gpt-6.1-terra",
                        provider=provider,
                        prompt=prompt,
                        output=10_000,
                        tier="fast",
                    )
                    fast = self.plugin.calculate_price((turn,))
                    turn.service_tier = "default"
                    effective = self.plugin.calculate_price((turn,))
                    self.assertEqual(0, fast.unpriced_calls)
                    self.assertEqual(0, effective.unpriced_calls)
                    expected = fast.usd if provider == "codexresponses" else fast.usd / 2
                    self.assertAlmostEqual(expected, effective.usd)

    def test_astra_cost_display_uses_effective_standard_tier(self):
        turn = _turn(
            "gpt-6-astra",
            provider="responses",
            prompt=100_000,
            cached=20_000,
            cache_write=10_000,
            output=10_000,
            tier="fast",
            service_tier="default",
        )
        ctx = SimpleNamespace(
            arguments="detail",
            usage=None,
            agent_name="dev",
            message_history=(),
            user_turn_usage=(
                SimpleNamespace(agent_name="dev", attempts=(turn,), ledgers=()),
            ),
        )
        result = asyncio.run(self.plugin.cost_breakdown(ctx))
        self.assertIn("gpt-6-astra", result.markdown)
        self.assertIn("standard", result.markdown)
        self.assertIn("$1.34", result.markdown)
        self.assertNotIn("unpriced", result.markdown)

    def test_gpt_56_long_context_starts_above_272k(self):
        short = self.plugin.calculate_price(
            (_turn("gpt-5.6-sol", prompt=272_000, output=10_000),)
        )
        long = self.plugin.calculate_price(
            (_turn("gpt-5.6-sol", prompt=272_001, output=10_000),)
        )

        self.assertAlmostEqual(272_000 * 5 / 1_000_000 + 0.3, short.usd)
        self.assertAlmostEqual(272_001 * 10 / 1_000_000 + 0.45, long.usd)

    def test_gpt_56_fast_rates_and_effective_tier(self):
        fast = _turn(
            "gpt-5.6-sol",
            prompt=100_000,
            output=10_000,
            cached=20_000,
            cache_write=10_000,
            tier="fast",
            service_tier="priority",
        )
        downgraded = _turn(
            "gpt-5.6-sol",
            provider="responses",
            prompt=100_000,
            output=10_000,
            cached=20_000,
            cache_write=10_000,
            tier="fast",
            service_tier="default",
        )

        fast_price = self.plugin.calculate_price((fast,))
        downgraded_price = self.plugin.calculate_price((downgraded,))

        self.assertEqual(0, fast_price.unpriced_calls)
        self.assertAlmostEqual(0.7 + 0.02 + 0.125 + 0.6, fast_price.usd)
        self.assertAlmostEqual(0.35 + 0.01 + 0.0625 + 0.3, downgraded_price.usd)
        self.assertEqual("fast", self.plugin._tier_label(fast))
        self.assertEqual("standard", self.plugin._tier_label(downgraded))

    def test_fable_51_pricing_preserves_cache_ttls(self):
        for model in ("claude-fable-5-1", "anthropic.claude-fable-5-1", "claude-mythos-5-1"):
            with self.subTest(model=model):
                turn = _turn(
                    model,
                    provider="anthropic",
                    prompt=1_000_000,
                    output=100_000,
                    cached=200_000,
                    cache_write=300_000,
                    uncached=500_000,
                    raw_usage={
                        "cache_creation": {
                            "ephemeral_5m_input_tokens": 100_000,
                            "ephemeral_1h_input_tokens": 200_000,
                        }
                    },
                )
                price = self.plugin.calculate_price((turn,))
                self.assertEqual(0, price.unpriced_calls)
                self.assertAlmostEqual(5 + 0.05 + 1.25 + 4 + 5, price.usd)

    def test_opus_pricing_preserves_cache_ttls_and_batch_discount(self):
        for model, provider, tier, expected in (
            ("claude-opus-5-6", "anthropic", "standard", 6.14),
            ("anthropic.claude-opus-5-6", "anthropic", "priority", 6.14),
            ("claude-opus-5-6", "anthropic", "batch", 3.07),
            ("claude-opus-5-5", "anthropic", "standard", 6.14),
            ("anthropic.claude-opus-5-5", "anthropic", "priority", 6.14),
            ("claude-opus-5.5", "copilot", "standard", 6.14),
            ("claude-opus-5-5", "anthropic", "batch", 4.14),
            ("anthropic.claude-opus-5-5", "anthropic", "batch", 4.14),
        ):
            with self.subTest(model=model, provider=provider, tier=tier):
                turn = _turn(
                    model,
                    provider=provider,
                    service_tier=tier,
                    prompt=1_000_000,
                    output=100_000,
                    cached=200_000,
                    cache_write=300_000,
                    uncached=500_000,
                    raw_usage={
                        "cache_creation": {
                            "ephemeral_5m_input_tokens": 100_000,
                            "ephemeral_1h_input_tokens": 200_000,
                        }
                    },
                )
                price = self.plugin.calculate_price((turn,))
                self.assertEqual(0, price.unpriced_calls)
                self.assertAlmostEqual(expected, price.usd)

    def test_fable_52_pricing_tiers_and_cache_ttls(self):
        for model, provider, tier, raw_usage, expected in (
            ("claude-fable-5-2", "anthropic", "standard", {}, 12.24),
            ("anthropic.claude-fable-5-2", "anthropic", "standard", {}, 12.24),
            ("claude-mythos-5-2", "anthropic", "standard", {}, 12.24),
            ("claude-fable-5.2", "copilot", "standard", {}, 12.24),
            ("claude-fable-5-2", "anthropic", "batch", {}, 8.24),
            ("claude-mythos-5-2", "anthropic", "standard", {"speed": "fast"}, 24.48),
        ):
            with self.subTest(model=model, provider=provider, tier=tier, raw_usage=raw_usage):
                turn = _turn(
                    model,
                    provider=provider,
                    service_tier=tier,
                    prompt=1_000_000,
                    output=100_000,
                    cached=200_000,
                    cache_write=300_000,
                    uncached=500_000,
                    raw_usage={
                        **raw_usage,
                        "cache_creation": {
                            "ephemeral_5m_input_tokens": 100_000,
                            "ephemeral_1h_input_tokens": 200_000,
                        },
                    },
                )
                price = self.plugin.calculate_price((turn,))
                self.assertEqual(0, price.unpriced_calls)
                self.assertAlmostEqual(expected, price.usd)

    def test_fable_52_has_no_priority_tier(self):
        turn = _turn(
            "claude-fable-5-2",
            prompt=100_000,
            output=10_000,
            provider="anthropic",
            service_tier="priority",
        )
        self.assertEqual(1, self.plugin.calculate_price((turn,)).unpriced_calls)

    def test_haiku_55_long_context_rates_start_above_100k(self):
        for model, tier, prompt, expected in (
            ("claude-haiku-5-5", "standard", 100_000, 100_000 * 0.10 / 1e6 + 0.005),
            ("claude-haiku-5-5", "standard", 100_001, 100_001 * 0.50 / 1e6 + 0.025),
            ("anthropic.claude-haiku-5-5", "batch", 100_000, 100_000 * 0.05 / 1e6 + 0.0025),
            ("claude-haiku-5-5", "batch", 100_001, 100_001 * 0.25 / 1e6 + 0.0125),
        ):
            with self.subTest(model=model, tier=tier, prompt=prompt):
                price = self.plugin.calculate_price(
                    (
                        _turn(
                            model,
                            provider="anthropic",
                            service_tier=tier,
                            prompt=prompt,
                            output=10_000,
                        ),
                    )
                )
                self.assertEqual(0, price.unpriced_calls)
                self.assertAlmostEqual(expected, price.usd)

        priority = self.plugin.calculate_price(
            (
                _turn(
                    "claude-haiku-5-5",
                    provider="anthropic",
                    service_tier="priority",
                    prompt=1_000,
                    output=100,
                ),
            )
        )
        self.assertEqual(1, priority.unpriced_calls)

    def test_sonnet_pricing_preserves_cache_ttls_and_batch_discount(self):
        for model, provider, tier, expected in (
            ("claude-sonnet-5-6", "anthropic", "standard", 3.07),
            ("anthropic.claude-sonnet-5-6", "anthropic", "priority", 3.07),
            ("claude-sonnet-5-6", "anthropic", "batch", 1.535),
            ("claude-sonnet-5-5", "anthropic", "standard", 3.07),
            ("anthropic.claude-sonnet-5-5", "anthropic", "priority", 3.07),
            ("claude-sonnet-5.5", "copilot", "standard", 3.07),
            ("claude-sonnet-5-5", "anthropic", "batch", 2.09),
            ("anthropic.claude-sonnet-5-5", "anthropic", "batch", 2.09),
        ):
            with self.subTest(model=model, provider=provider, tier=tier):
                turn = _turn(
                    model,
                    provider=provider,
                    service_tier=tier,
                    prompt=1_000_000,
                    output=100_000,
                    cached=200_000,
                    cache_write=300_000,
                    uncached=500_000,
                    raw_usage={
                        "cache_creation": {
                            "ephemeral_5m_input_tokens": 100_000,
                            "ephemeral_1h_input_tokens": 200_000,
                        }
                    },
                )
                price = self.plugin.calculate_price((turn,))
                self.assertEqual(0, price.unpriced_calls)
                self.assertAlmostEqual(expected, price.usd)

    def test_anthropic_current_models_cache_ttls_and_fast_mode(self):
        fable = _turn(
            "claude-fable-5",
            prompt=1_000_000,
            output=100_000,
            cached=200_000,
            cache_write=300_000,
            uncached=500_000,
            provider="anthropic",
            raw_usage={
                "cache_creation": {
                    "ephemeral_5m_input_tokens": 100_000,
                    "ephemeral_1h_input_tokens": 200_000,
                }
            },
        )
        sonnet = _turn(
            "claude-sonnet-5",
            prompt=1_000_000,
            output=100_000,
            cached=200_000,
            cache_write=300_000,
            uncached=500_000,
            provider="anthropic",
        )
        opus_fast = _turn(
            "claude-opus-4-8",
            prompt=100_000,
            output=10_000,
            provider="anthropic",
            service_tier="standard",
            raw_usage={"speed": "fast"},
        )
        opus_priority = _turn(
            "claude-opus-4-8",
            prompt=100_000,
            output=10_000,
            provider="anthropic",
            service_tier="priority",
        )

        self.assertAlmostEqual(15.45, self.plugin.calculate_price((fable,)).usd)
        self.assertAlmostEqual(2.79, self.plugin.calculate_price((sonnet,)).usd)
        self.assertAlmostEqual(1.5, self.plugin.calculate_price((opus_fast,)).usd)
        self.assertAlmostEqual(0.75, self.plugin.calculate_price((opus_priority,)).usd)
        self.assertEqual("fast", self.plugin._tier_label(opus_fast))
        self.assertEqual("priority", self.plugin._tier_label(opus_priority))

    def test_anthropic_model_aliases_and_provider_boundary(self):
        models = (
            "claude-mythos-5",
            "anthropic.claude-opus-5",
            "claude-opus-4-5-20251101",
            "claude-sonnet-4-5-20250929",
            "claude-haiku-4-5-20251001",
        )
        for model in models:
            with self.subTest(model=model):
                price = self.plugin.calculate_price(
                    (
                        _turn(
                            model,
                            prompt=100_000,
                            output=10_000,
                            provider="anthropic",
                        ),
                    )
                )
                self.assertEqual(0, price.unpriced_calls)

        wrong_provider = self.plugin.calculate_price(
            (
                _turn(
                    "claude-sonnet-5",
                    prompt=100_000,
                    output=10_000,
                    provider="anthropic-vertex",
                ),
            )
        )
        self.assertEqual(1, wrong_provider.unpriced_calls)

    def test_kimi_k31_pro_routes_and_cache_partitions(self):
        routes = (
            ("kimi-k3.1-pro", "moonshot", None),
            ("moonshotai/Kimi-K3.1-Pro", "moonshot", None),
            ("moonshotai/Kimi-K3.1-Pro", "hf", "together"),
            ("moonshotai/Kimi-K3.1-Pro:together", "hf", "together"),
            ("MOONSHOTAI/KIMI-K3.1-PRO", "hf", "together"),
        )
        for model, provider, upstream in routes:
            for writes in (0, 100_000, 800_000):
                with self.subTest(model=model, provider=provider, writes=writes):
                    price = self.plugin.calculate_price(
                        (
                            _turn(
                                model,
                                prompt=1_000_000,
                                output=1_000_000,
                                cached=200_000,
                                cache_write=writes,
                                provider=provider,
                                upstream_provider=upstream,
                            ),
                        )
                    )
                    self.assertEqual(0, price.unpriced_calls)
                    # Default cache population replaces, not adds to, input billing.
                    self.assertAlmostEqual(11.64, price.usd)

    def test_kimi_k31_pro_cache_ttl_is_provider_specific(self):
        for provider, upstream, expected in (
            ("moonshot", None, 11.76),
            ("hf", "together", 11.64),
        ):
            with self.subTest(provider=provider):
                price = self.plugin.calculate_price(
                    (
                        _turn(
                            "moonshotai/Kimi-K3.1-Pro",
                            prompt=1_000_000,
                            output=1_000_000,
                            cached=200_000,
                            cache_write=100_000,
                            provider=provider,
                            upstream_provider=upstream,
                            raw_usage={
                                "cache_creation": {
                                    "ephemeral_5m_input_tokens": 40_000,
                                    "ephemeral_1h_input_tokens": 60_000,
                                }
                            },
                        ),
                    )
                )
                self.assertEqual(0, price.unpriced_calls)
                self.assertAlmostEqual(expected, price.usd)

    def test_kimi_k31_pro_unverified_routes_remain_unpriced(self):
        routes = (
            ("kimi-k3.1-pro", "openai", None),
            ("kimi-k3.1-pro-highspeed", "moonshot", None),
            ("kimi-k3.1-pro", "hf", "together"),
            ("moonshotai/Kimi-K3.1-Pro:together", "hf", None),
            *(
                ("moonshotai/Kimi-K3.1-Pro", "hf", upstream)
                for upstream in (
                    None,
                    "auto",
                    "fastest",
                    "togetherai",
                    "baseten",
                    "deepinfra",
                )
            ),
        )
        for model, provider, upstream in routes:
            with self.subTest(model=model, provider=provider, upstream=upstream):
                price = self.plugin.calculate_price(
                    (
                        _turn(
                            model,
                            prompt=100_000,
                            output=20_000,
                            provider=provider,
                            upstream_provider=upstream,
                        ),
                    )
                )
                self.assertEqual(1, price.unpriced_calls)
                self.assertEqual(0, price.usd)

    def test_kimi_provider_routes_and_deepseek(self):
        for model in ("kimi-k3", "moonshotai/kimi-k3"):
            with self.subTest(model=model):
                price = self.plugin.calculate_price(
                    (
                        _turn(
                            model,
                            prompt=100_000,
                            output=20_000,
                            provider="moonshot",
                        ),
                    )
                )
                self.assertAlmostEqual(0.6, price.usd)

        for upstream_provider in ("auto", "featherless-ai"):
            with self.subTest(upstream_provider=upstream_provider):
                price = self.plugin.calculate_price(
                    (
                        _turn(
                            "moonshotai/Kimi-K3",
                            prompt=100_000,
                            output=20_000,
                            provider="hf",
                            upstream_provider=upstream_provider,
                        ),
                    )
                )
                self.assertEqual(1, price.unpriced_calls)

        deepseek = self.plugin.calculate_price(
            (
                _turn(
                    "deepseek-v4-flash",
                    prompt=100_000,
                    output=20_000,
                    provider="deepseek",
                ),
            )
        )
        self.assertAlmostEqual(0.027, deepseek.usd)

        deepseek_pro = self.plugin.calculate_price(
            (
                _turn(
                    "deepseek/deepseek-v4-pro",
                    prompt=100_000,
                    output=20_000,
                    provider="deepseek",
                ),
            )
        )
        self.assertEqual(0, deepseek_pro.unpriced_calls)
        self.assertAlmostEqual(0.1056, deepseek_pro.usd)

    def test_deepseek_peak_and_off_peak_rates(self):
        off_peak = datetime(2026, 8, 19, 0, tzinfo=UTC).timestamp()
        peak = datetime(2026, 8, 19, 2, tzinfo=UTC).timestamp()
        boundary = datetime(2026, 8, 19, 4, tzinfo=UTC).timestamp()

        def price(model, timestamp):
            return self.plugin.calculate_price(
                (
                    _turn(
                        model,
                        prompt=1_000_000,
                        output=1_000_000,
                        cached=200_000,
                        provider="deepseek",
                        timestamp=timestamp,
                    ),
                )
            ).usd

        self.assertAlmostEqual(0.7206, price("deepseek-v4-flash", off_peak))
        self.assertAlmostEqual(1.4412, price("deepseek-v4-flash", peak))
        self.assertAlmostEqual(0.7206, price("deepseek-v4-flash", boundary))
        self.assertAlmostEqual(2.5124, price("deepseek-v4-pro", off_peak))
        self.assertAlmostEqual(5.0248, price("deepseek-v4-pro", peak))

    def test_deepseek_flash_aliases_and_weekday_boundaries(self):
        for model in (
            "deepseek-flash",
            "deepseek-v4-flash",
            "deepseek-v4-flash-vision-exp",
            "deepseek/deepseek-flash",
        ):
            # September 7–13 is a full Monday–Sunday UTC week.
            for day in range(7, 14):
                for hour, minute, peak_window in (
                    (0, 59, False),
                    (1, 0, True),
                    (3, 59, True),
                    (4, 0, False),
                    (5, 59, False),
                    (6, 0, True),
                    (9, 59, True),
                    (10, 0, False),
                ):
                    with self.subTest(model=model, day=day, hour=hour, minute=minute):
                        price = self.plugin.calculate_price(
                            (
                                _turn(
                                    model,
                                    prompt=1_000_000,
                                    cached=200_000,
                                    output=1_000_000,
                                    provider="deepseek",
                                    timestamp=datetime(
                                        2026, 9, day, hour, minute, tzinfo=UTC
                                    ).timestamp(),
                                ),
                            )
                        )
                        self.assertEqual(0, price.unpriced_calls)
                        expected = 1.4412 if day <= 11 and peak_window else 0.7206
                        self.assertAlmostEqual(expected, price.usd)

    def test_muse_spark_tier_rates(self):
        for model, expected in (
            ("muse-spark-1.1", 5.28),
            ("metaai.muse-spark-1.2", 5.28),
            ("metaai.muse-spark-1.3", 5.28),
            ("muse-spark-1.2-contributor", 0.2804),
            ("muse-spark-1.3-contributor", 0.2804),
        ):
            with self.subTest(model=model):
                price = self.plugin.calculate_price(
                    (
                        _turn(
                            model,
                            prompt=1_000_000,
                            output=1_000_000,
                            cached=200_000,
                            provider="metaai",
                        ),
                    )
                )
                self.assertEqual(0, price.unpriced_calls)
                self.assertAlmostEqual(expected, price.usd)

    def test_muse_glimmer_together_rates(self):
        glimmer = self.plugin.calculate_price(
            (
                _turn(
                    "meta-models/Muse-Glimmer-30B:together",
                    prompt=1_000_000,
                    output=1_000_000,
                    cached=200_000,
                    provider="hf",
                    upstream_provider="together",
                ),
            )
        )
        wrong_upstream = self.plugin.calculate_price(
            (
                _turn(
                    "meta-models/Muse-Glimmer-30B:fireworks-ai",
                    prompt=1_000_000,
                    output=1_000_000,
                    cached=200_000,
                    provider="hf",
                    upstream_provider="fireworks-ai",
                ),
            )
        )

        self.assertEqual(0, glimmer.unpriced_calls)
        self.assertAlmostEqual(1.788, glimmer.usd)
        self.assertEqual(1, wrong_upstream.unpriced_calls)

    def test_beam_hf_upstream_rates(self):
        def price(upstream: str):
            return self.plugin.calculate_price(
                (
                    _turn(
                        f"reflection/Beam-1.0-501B-A23B:{upstream}",
                        prompt=1_000_000,
                        output=1_000_000,
                        cached=200_000,
                        provider="hf",
                        upstream_provider=upstream,
                    ),
                )
            )

        for upstream, expected in (("nebius", 1.21), ("together", 1.528), ("reflection", 0.503)):
            with self.subTest(upstream=upstream):
                result = price(upstream)
                self.assertEqual(0, result.unpriced_calls)
                self.assertAlmostEqual(expected, result.usd)
        self.assertEqual(1, price("baseten").unpriced_calls)

    def test_inkling_2_small_together_rates(self):
        def price(model: str, upstream: str):
            return self.plugin.calculate_price(
                (
                    _turn(
                        model,
                        prompt=1_000_000,
                        output=1_000_000,
                        cached=200_000,
                        provider="hf",
                        upstream_provider=upstream,
                    ),
                )
            )

        inkling = price("thinkingmachines/Inkling-2-Small:together", "together")
        self.assertEqual(0, inkling.unpriced_calls)
        self.assertAlmostEqual(1.246, inkling.usd)
        deepinfra = price("thinkingmachines/Inkling-2-Small:deepinfra", "deepinfra")
        self.assertEqual(0, deepinfra.unpriced_calls)
        self.assertAlmostEqual(1.246, deepinfra.usd)
        self.assertEqual(
            1, price("thinkingmachines/Inkling-2-Small:fireworks-ai", "fireworks-ai").unpriced_calls
        )

    def test_grok_long_context_rates_start_at_200k(self):
        for model, expected_short, expected_long in (
            ("grok-4.3", 0.22249875, 0.445),
            ("xai.grok-4.20-beta-latest", 0.22249875, 0.445),
            ("xai.grok-4.5", 0.374998, 0.75),
            ("xai.grok-4.6", 0.384998, 0.77),
            ("xai.grok-code-fast", 0.179999, 0.36),
        ):
            with self.subTest(model=model):
                short = _turn(
                    model,
                    prompt=199_999,
                    output=10_000,
                    cached=50_000,
                    provider="xai",
                )
                long = _turn(
                    model,
                    prompt=200_000,
                    output=10_000,
                    cached=50_000,
                    provider="xai",
                )

                short_price = self.plugin.calculate_price((short,))
                long_price = self.plugin.calculate_price((long,))

                self.assertEqual(0, short_price.unpriced_calls)
                self.assertAlmostEqual(expected_short, short_price.usd)
                self.assertEqual("short", self.plugin._context_label(short))
                self.assertEqual(0, long_price.unpriced_calls)
                self.assertAlmostEqual(expected_long, long_price.usd)
                self.assertEqual("long", self.plugin._context_label(long))

    def test_grok_47_published_prices_and_strict_long_context_boundary(self):
        for model, short, boundary, long in (
            ("grok-4.7", 0.384998, 0.385, 0.770004),
            ("grok-4.7-build-fast", 0.769996, 0.77, 1.155006),
        ):
            for prefix in ("", "xai."):
                for prompt, expected in ((199_999, short), (200_000, boundary), (200_001, long)):
                    with self.subTest(model=prefix + model, prompt=prompt):
                        turn = _turn(
                            prefix + model,
                            prompt=prompt,
                            output=10_000,
                            cached=50_000,
                            provider="xai",
                        )
                        price = self.plugin.calculate_price((turn,))
                        self.assertEqual(0, price.unpriced_calls)
                        self.assertAlmostEqual(expected, price.usd)
                        self.assertEqual(
                            "long" if prompt > 200_000 else "short",
                            self.plugin._context_label(turn),
                        )

    def test_cached_input_and_cache_write_fallback_rates(self):
        deepseek = self.plugin.calculate_price(
            (
                _turn(
                    "deepseek-v4-flash",
                    prompt=100_000,
                    output=20_000,
                    cached=20_000,
                    provider="deepseek",
                ),
            )
        )
        deepseek_pro = self.plugin.calculate_price(
            (
                _turn(
                    "deepseek-v4-pro",
                    prompt=100_000,
                    output=20_000,
                    cached=20_000,
                    provider="deepseek",
                ),
            )
        )
        kimi_cached = self.plugin.calculate_price(
            (
                _turn(
                    "kimi-k3",
                    prompt=100_000,
                    output=20_000,
                    cached=20_000,
                    provider="moonshot",
                ),
            )
        )
        kimi_write = self.plugin.calculate_price(
            (
                _turn(
                    "kimi-k3",
                    prompt=100_000,
                    output=20_000,
                    cache_write=20_000,
                    provider="moonshot",
                ),
            )
        )

        self.assertAlmostEqual(0.02406, deepseek.usd)
        self.assertAlmostEqual(0.09284, deepseek_pro.usd)
        self.assertAlmostEqual(0.546, kimi_cached.usd)
        self.assertAlmostEqual(0.6, kimi_write.usd)

    def test_unknown_and_incomplete_partitions_are_unpriced(self):
        turns = (
            _turn("unknown", prompt=1, output=1),
            _turn(
                "gpt-5.6-sol",
                prompt=100_000,
                output=10_000,
                cached=20_000,
                uncached=50_000,
            ),
        )

        price = self.plugin.calculate_price(turns)

        self.assertEqual(0, price.usd)
        self.assertEqual(2, price.unpriced_calls)

    def test_display_reports_last_and_session(self):
        first = _turn(
            "deepseek-v4-flash",
            prompt=100_000,
            output=20_000,
            provider="deepseek",
        )
        second = _turn("gpt-5.6-luna", prompt=100_000, output=10_000)
        ctx = SimpleNamespace(
            turn_usage=(second,),
            session_usage=(first, second),
        )

        with mock.patch.dict(self.plugin.os.environ, {}, clear=True):
            result = asyncio.run(self.plugin.display_cost(ctx))
            line = result.display if result is not None else None

        self.assertIn("last", line)
        self.assertIn("session", line)
        self.assertNotIn("unpriced", line)
        self.assertIsInstance(result, self.plugin._PostUserTurnOutput)
        self.assertEqual("$0.0320 ($0.0590)", result.session_usage)

    def test_display_reports_session_cost_to_herdr(self):
        first = _turn(
            "deepseek-v4-flash",
            prompt=100_000,
            output=20_000,
            provider="deepseek",
        )
        second = _turn("gpt-5.6-luna", prompt=100_000, output=10_000)
        ctx = SimpleNamespace(
            turn_usage=(second,),
            session_usage=(first, second),
        )

        with (
            mock.patch.dict(
                self.plugin.os.environ,
                {
                    "HERDR_ENV": "1",
                    "HERDR_PANE_ID": "w1:p2",
                    "HERDR_BIN_PATH": "/opt/herdr",
                },
                clear=True,
            ),
            mock.patch.object(self.plugin.subprocess, "run") as run,
        ):
            result = asyncio.run(self.plugin.display_cost(ctx))

        self.assertEqual("$0.0320 ($0.0590)", result.session_usage)
        command = run.call_args.args[0]
        argument_pairs = [
            command[index : index + 2] for index in range(len(command) - 1)
        ]
        self.assertEqual(
            ["/opt/herdr", "pane", "report-metadata", "w1:p2"],
            command[:4],
        )
        self.assertIn(
            ["--source", "herdr:fast-agent:price-calculator"],
            argument_pairs,
        )
        self.assertIn(
            ["--applies-to-source", "herdr:fast-agent"],
            argument_pairs,
        )
        self.assertIn(
            ["--token", "cost=$0.0320 ($0.0590)"],
            argument_pairs,
        )

    def test_display_falls_back_to_tokens_for_unavailable_herdr_cost(self):
        unknown = _turn("unknown", prompt=12_100_000, output=56_028)
        ctx = SimpleNamespace(
            turn_usage=(unknown,),
            session_usage=(unknown,),
        )

        with (
            mock.patch.dict(
                self.plugin.os.environ,
                {
                    "HERDR_ENV": "1",
                    "HERDR_PANE_ID": "w1:p2",
                    "HERDR_BIN_PATH": "/opt/herdr",
                },
                clear=True,
            ),
            mock.patch.object(self.plugin.subprocess, "run") as run,
        ):
            result = asyncio.run(self.plugin.display_cost(ctx))
            line = result.display if result is not None else None

        command = run.call_args.args[0]
        self.assertIn(
            ["--token", "cost=12.1M in · 56,028 out"],
            [command[index : index + 2] for index in range(len(command) - 1)],
        )
        self.assertIn("n/a", line)
        self.assertEqual("12.1M in · 56,028 out", result.session_usage)

    def test_display_clears_herdr_usage_without_turn_usage(self):
        ctx = SimpleNamespace(turn_usage=(), session_usage=())

        with (
            mock.patch.dict(
                self.plugin.os.environ,
                {
                    "HERDR_ENV": "1",
                    "HERDR_PANE_ID": "w1:p2",
                    "HERDR_BIN_PATH": "/opt/herdr",
                },
                clear=True,
            ),
            mock.patch.object(self.plugin.subprocess, "run") as run,
        ):
            result = asyncio.run(self.plugin.display_cost(ctx))

        command = run.call_args.args[0]
        self.assertIn(
            ["--clear-token", "cost"],
            [command[index : index + 2] for index in range(len(command) - 1)],
        )
        self.assertIsNone(result)

    def test_display_does_not_invoke_herdr_outside_herdr(self):
        turn = _turn("gpt-5.6-luna", prompt=100_000, output=10_000)
        ctx = SimpleNamespace(turn_usage=(turn,), session_usage=(turn,))

        with (
            mock.patch.dict(self.plugin.os.environ, {}, clear=True),
            mock.patch.object(self.plugin.subprocess, "run") as run,
        ):
            result = asyncio.run(self.plugin.display_cost(ctx))
            line = result.display if result is not None else None

        run.assert_not_called()
        self.assertIn("Cost:", line)
        self.assertEqual("$0.0320 ($0.0320)", result.session_usage)

    def test_herdr_failure_does_not_suppress_cost_display(self):
        turn = _turn("gpt-5.6-luna", prompt=100_000, output=10_000)
        ctx = SimpleNamespace(turn_usage=(turn,), session_usage=(turn,))

        with (
            mock.patch.dict(
                self.plugin.os.environ,
                {
                    "HERDR_ENV": "1",
                    "HERDR_PANE_ID": "w1:p2",
                    "HERDR_BIN_PATH": "/missing/herdr",
                },
                clear=True,
            ),
            mock.patch.object(
                self.plugin.subprocess,
                "run",
                side_effect=OSError("not found"),
            ),
        ):
            result = asyncio.run(self.plugin.display_cost(ctx))
            line = result.display if result is not None else None

        self.assertIn("Cost:", line)
        self.assertEqual("$0.0320 ($0.0320)", result.session_usage)
        self.assertIn("session", line)

    def test_display_retains_string_result_on_older_fast_agent(self):
        turn = _turn("gpt-5.6-luna", prompt=100_000, output=10_000)
        ctx = SimpleNamespace(turn_usage=(turn,), session_usage=(turn,))
        with (
            mock.patch.object(self.plugin, "_PostUserTurnOutput", None),
            mock.patch.object(self.plugin, "_report_session_cost_to_herdr") as report,
        ):
            result = asyncio.run(self.plugin.display_cost(ctx))

        self.assertIsInstance(result, str)
        self.assertIn("Cost:", result)
        self.assertIn("session", result)
        report.assert_awaited_once_with("$0.0320 ($0.0320)")

    def test_status_falls_back_when_only_prior_session_calls_are_unpriced(self):
        unknown = _turn("unknown", prompt=100, output=20)
        priced = _turn("gpt-5.6-luna", prompt=100_000, output=10_000)
        ctx = SimpleNamespace(turn_usage=(priced,), session_usage=(unknown, priced))
        with mock.patch.dict(self.plugin.os.environ, {}, clear=True):
            result = asyncio.run(self.plugin.display_cost(ctx))

        self.assertEqual("100,100 in · 10,020 out", result.session_usage)
        self.assertIn("1 unpriced model call", result.display)

    def test_host_forwards_plugin_cost_to_program_status(self):
        try:
            from fast_agent.plugins.post_user_turn import (
                LoadedPluginPostUserTurn,
                run_plugin_post_user_turn,
            )
        except ImportError:
            self.skipTest("requires the real fast-agent plugin host")
        turn = _turn("gpt-5.6-luna", prompt=100_000, output=10_000)
        display = mock.Mock()
        report = mock.Mock()
        with mock.patch.dict(self.plugin.os.environ, {}, clear=True):
            asyncio.run(run_plugin_post_user_turn(
                [LoadedPluginPostUserTurn("price-calculator", self.plugin.display_cost)],
                agent_name="agent",
                turn_usage=(turn,),
                session_usage=(turn,),
                config={},
                display=display,
                report_session_usage=report,
            ))

        report.assert_called_once_with("$0.0320 ($0.0320)")
        display.assert_called_once()
        self.assertIn("Cost:", display.call_args.args[0])

    def test_cost_command_returns_detailed_session_ledger(self):
        first = _turn(
            "gpt-5.6-terra",
            prompt=130_000,
            output=10_000,
            cached=20_000,
            cache_write=10_000,
            tier="flex",
        )
        second = _turn("unknown", prompt=10, output=2)
        ctx = SimpleNamespace(
            arguments="detail",
            usage=None,
            agent_name="dev",
            message_history=(),
            user_turn_usage=(
                SimpleNamespace(agent_name="dev", attempts=(first, second), ledgers=()),
            ),
        )

        result = asyncio.run(self.plugin.cost_breakdown(ctx))

        self.assertIn("### Model cost detail", result.markdown)
        self.assertIn("gpt-5.6-terra", result.markdown)
        self.assertIn("flex", result.markdown)
        self.assertIn("130,000", result.markdown)
        self.assertIn("unpriced", result.markdown)
        self.assertIn(
            "|  | **2** | **Cumulative** |  |  | **130,010** | **20,000 (15%)** | "
            "**10,000** | **10,002** | **$0.1745 + 1 unpriced** |",
            result.markdown,
        )
        self.assertNotIn("Cumulative tokens", result.markdown)
        self.assertNotIn("Known subtotal", result.markdown)
        self.assertNotIn("💰", result.markdown)
        self.assertNotIn("🟡", result.markdown)

    def test_cost_command_rolls_up_user_turns_with_subagent_ledgers(self):
        parent = _turn("gpt-5.6-terra", prompt=100_000, output=10_000)
        child = _turn(
            "deepseek-v4-flash",
            prompt=20_000,
            output=2_000,
            provider="deepseek",
        )
        ctx = SimpleNamespace(
            arguments="",
            usage=None,
            agent_name="dev",
            message_history=(),
            user_turn_usage=(
                SimpleNamespace(
                    agent_name="dev",
                    attempts=(child, parent),
                    ledgers=(SimpleNamespace(label="subagents", attempts=(child,)),),
                ),
            ),
        )

        result = asyncio.run(self.plugin.cost_breakdown(ctx))

        self.assertIn("### Model cost by user turn", result.markdown)
        self.assertIn("`dev` total", result.markdown)
        self.assertIn("subagents (included)", result.markdown)
        self.assertIn("### Model cost by model", result.markdown)
        self.assertIn(
            "| `deepseek-v4-flash` | 1 | 20,000 | 0 (0%) | 2,000 | **$0.004200** |",
            result.markdown,
        )
        self.assertIn(
            "| `gpt-5.6-terra` | 1 | 100,000 | 0 (0%) | 10,000 | **$0.320000** |",
            result.markdown,
        )
        self.assertNotIn("Cache write", result.markdown)
        self.assertEqual(
            [("0%", "red")], [(s.text, s.style) for s in result.markdown_styles]
        )
        self.assertNotIn("🔴", result.markdown)
        self.assertNotIn(" low", result.markdown)
        self.assertIn(
            "|  | **Cumulative** | **2** | **120,000** | **0 (0%)** | "
            "**12,000** | **$0.324200** |",
            result.markdown,
        )
        self.assertNotIn("Cumulative tokens", result.markdown)
        self.assertNotIn("Known subtotal", result.markdown)
        self.assertIn("Ledger rows are already included", result.markdown)
        self.assertNotIn("💰", result.markdown)

    def test_cost_summary_aligns_contextual_currency_precision(self):
        cases = (
            ((6.80, 1.72), ("$6.80", "$1.72", "$8.52")),
            ((6.80, 0.6271), ("$6.8000", "$0.6271", "$7.4271")),
            ((0.02, 0.00336), ("$0.020000", "$0.003360", "$0.023360")),
            ((0.0, 0.0), ("$0.00", "$0.00", "$0.00")),
        )
        for costs, expected in cases:
            with self.subTest(costs=costs):
                turns = tuple(
                    SimpleNamespace(
                        agent_name="dev",
                        attempts=(
                            _turn(
                                "gpt-5.6-terra",
                                prompt=1,
                                output=1,
                                cost_usd=cost,
                            ),
                        ),
                        ledgers=(),
                    )
                    for cost in costs
                )

                markdown = self.plugin.format_turn_rollup(turns)

                row_costs = [
                    line.rsplit(" | ", 1)[-1].removesuffix(" |").strip("*")
                    for line in markdown.splitlines()
                    if line.startswith("| ")
                    and ("`dev` total" in line or "**Cumulative**" in line)
                ]
                self.assertEqual(list(expected), row_costs)

    def test_cost_detail_aligns_to_smallest_displayed_cost(self):
        turns = (
            (1, _turn("gpt-5.6-terra", prompt=1, output=1, cost_usd=6.8)),
            (1, _turn("deepseek-v4-flash", prompt=1, output=1, cost_usd=0.00336)),
        )

        markdown = self.plugin.format_cost_breakdown(turns)

        self.assertIn("**$6.800000**", markdown)
        self.assertIn("**$0.003360**", markdown)
        self.assertIn(
            "|  | **2** | **Cumulative** |  |  | **2** | **0 (0%)** | "
            "**2** | **$6.803360** |",
            markdown,
        )

    def test_cache_percentage_and_optional_write_column(self):
        at_threshold = _turn(
            "gpt-5.6-terra",
            prompt=100,
            output=1,
            cached=50,
            cost_usd=1.0,
        )
        below_threshold = _turn(
            "gpt-5.6-terra",
            prompt=100,
            output=1,
            cached=40,
            cache_write=10,
            cost_usd=1.0,
        )
        without_writes = self.plugin.format_turn_rollup(
            (
                SimpleNamespace(
                    agent_name="dev",
                    attempts=(at_threshold,),
                    ledgers=(),
                ),
            )
        )
        with_writes = self.plugin.format_turn_rollup(
            (
                SimpleNamespace(
                    agent_name="dev",
                    attempts=(at_threshold,),
                    ledgers=(),
                ),
                SimpleNamespace(
                    agent_name="dev",
                    attempts=(below_threshold,),
                    ledgers=(),
                ),
            )
        )
        detail = self.plugin.format_cost_breakdown(
            ((1, at_threshold), (2, below_threshold))
        )

        self.assertNotIn("Cache write", without_writes)
        self.assertIn("50 (50%)", without_writes)
        self.assertNotIn("🔴", without_writes)
        self.assertIn("| Cache read | Cache write | Output |", with_writes)
        self.assertIn("40 (40%) | 10 |", with_writes)
        self.assertIn("| Cache read | Cache write | Output |", detail)
        self.assertIn("40 (40%) | 10 |", detail)
        self.assertIn(
            "|  | **Cumulative** | **2** | **200** | **90 (45%)** | "
            "**10** | **2** | **$2.00** |",
            with_writes,
        )
        self.assertNotIn("🔴", with_writes)
        self.assertNotIn("\x1b", with_writes)
        self.assertNotIn("[red]", with_writes)
        self.assertEqual(
            [("40%", "red"), ("45%", "red")],
            [
                (style.text, style.style)
                for style in self.plugin._low_cache_styles(
                    self.plugin._detail_groups((at_threshold, below_threshold))
                )
            ],
        )

    def test_cache_percentage_uses_aggregate_tokens(self):
        attempts = (
            _turn(
                "gpt-5.6-terra",
                prompt=100,
                output=1,
                cached=100,
                cost_usd=1.0,
            ),
            _turn(
                "gpt-5.6-terra",
                prompt=900,
                output=1,
                cached=0,
                cost_usd=1.0,
            ),
        )

        markdown = self.plugin.format_turn_rollup(
            (SimpleNamespace(agent_name="dev", attempts=attempts, ledgers=()),)
        )

        self.assertIn("100 (10%)", markdown)

    def test_unpriced_cache_write_does_not_claim_fallback_tariff(self):
        overlapping = _turn(
            "kimi-k3",
            prompt=100,
            output=10,
            cached=80,
            cache_write=70,
        )

        markdown = self.plugin.format_cost_breakdown(((1, overlapping),))

        self.assertIn("unpriced", markdown)
        self.assertNotIn("Cache writes use the normal input rate", markdown)

    def test_cost_summary_omits_model_rollup_for_one_model(self):
        attempts = (
            _turn("gpt-5.6-terra", prompt=100_000, output=10_000),
            _turn("gpt-5.6-terra", prompt=50_000, output=5_000),
        )
        turns = (SimpleNamespace(agent_name="dev", attempts=attempts, ledgers=()),)

        markdown = self.plugin.format_turn_rollup(turns)

        self.assertNotIn("### Model cost by model", markdown)

    def test_cost_reconstructs_resumed_tool_loop_from_history(self):
        first = _turn(
            "gpt-5.6-terra",
            prompt=100,
            output=10,
            cost_usd=1.0,
            tool_calls=1,
            timestamp=1.0,
        )
        second = _turn(
            "gpt-5.6-terra",
            prompt=200,
            output=20,
            cost_usd=2.0,
            timestamp=2.0,
        )
        third = _turn(
            "gpt-5.6-luna",
            prompt=300,
            output=30,
            cost_usd=3.0,
            timestamp=3.0,
        )
        ctx = SimpleNamespace(
            arguments="summary",
            usage=None,
            agent_name="dev",
            message_history=(
                _message("user"),
                _message("assistant", attempts=(first,), stop_reason="toolUse"),
                _message("user", tool_results={"call-1": object()}),
                _message("assistant", attempts=(second,), stop_reason="endTurn"),
                _message("user"),
                _message("assistant", attempts=(third,), stop_reason="endTurn"),
            ),
            user_turn_usage=(),
        )

        summary = asyncio.run(self.plugin.cost_breakdown(ctx))
        ctx.arguments = "detail"
        detail = asyncio.run(self.plugin.cost_breakdown(ctx))

        self.assertIn("| 1 | `dev` total | 2 |", summary.markdown)
        self.assertIn("| 2 | `dev` total | 1 |", summary.markdown)
        self.assertIn(
            "|  | **Cumulative** | **3** | **600** | **0 (0%)** | **60** | **$6.00** |",
            summary.markdown,
        )
        self.assertIn("| 1 | 1 | `gpt-5.6-terra`", detail.markdown)
        self.assertIn("| 1 | 2 | `gpt-5.6-terra`", detail.markdown)
        self.assertIn("| 2 | 3 | `gpt-5.6-luna`", detail.markdown)

    def test_cost_reconstruction_keeps_empty_tool_results_in_the_turn(self):
        first = _turn(
            "gpt-5.6-terra",
            prompt=100,
            output=10,
            cost_usd=1.0,
            timestamp=1.0,
        )
        second = _turn(
            "gpt-5.6-terra",
            prompt=200,
            output=20,
            cost_usd=2.0,
            timestamp=2.0,
        )
        turns = self.plugin._reconstruct_history_turns(
            (
                _message("user"),
                _message("assistant", attempts=(first,), stop_reason="toolUse"),
                _message("user", tool_results={}),
                _message("assistant", attempts=(second,), stop_reason="endTurn"),
            ),
            agent_name="dev",
        )

        self.assertEqual(1, len(turns))
        self.assertEqual(2, len(turns[0].attempts))

    def test_cost_reconstruction_ignores_invalid_and_synthetic_usage(self):
        attempt = _turn(
            "gpt-5.6-terra",
            prompt=100,
            output=10,
            cost_usd=1.0,
            timestamp=1.0,
        )
        provider_attempts = [attempt.model_dump(mode="json")]
        tool_use = _message("assistant", attempts=(attempt,), stop_reason="toolUse")
        tool_use.channels["fast-agent-usage"] = [
            _text_block("{"),
            _text_block("[]"),
            _text_block('{"schema": "legacy"}'),
            _text_block('{"schema": "fast-agent.usage/v2", "provider_attempts": []}'),
            _text_block(
                json.dumps(
                    {
                        "schema": "fast-agent.usage/v2",
                        "provider_attempts": provider_attempts,
                    }
                )
            ),
        ]
        turns = self.plugin._reconstruct_history_turns(
            (
                _message("user"),
                tool_use,
                _message("user", tool_results={"call-1": object()}),
                _message(
                    "assistant",
                    attempts=(attempt,),
                    stop_reason="endTurn",
                    synthetic=True,
                ),
            ),
            agent_name="dev",
        )

        self.assertEqual(1, len(turns))
        self.assertEqual(1, len(turns[0].attempts))

    def test_cost_replaces_reconstructed_suffix_with_rich_live_turn(self):
        old = _turn(
            "gpt-5.6-terra",
            prompt=100,
            output=10,
            cost_usd=1.0,
            timestamp=1.0,
        )
        parent_before = _turn(
            "gpt-5.6-terra",
            prompt=200,
            output=20,
            cost_usd=2.0,
            timestamp=2.0,
        )
        child = _turn(
            "gpt-5.6-luna",
            prompt=50,
            output=5,
            cost_usd=0.5,
            timestamp=2.5,
        )
        parent_after = _turn(
            "gpt-5.6-terra",
            prompt=300,
            output=30,
            cost_usd=3.0,
            timestamp=3.0,
        )
        ctx = SimpleNamespace(
            arguments="summary",
            usage=None,
            agent_name="dev",
            message_history=(
                _message("user"),
                _message("assistant", attempts=(old,), stop_reason="endTurn"),
                _message("user"),
                _message("assistant", attempts=(parent_before,), stop_reason="toolUse"),
                _message("user", tool_results={"call-1": object()}),
                _message("assistant", attempts=(parent_after,), stop_reason="endTurn"),
            ),
            user_turn_usage=(
                SimpleNamespace(
                    agent_name="dev",
                    attempts=(parent_before, child, parent_after),
                    ledgers=(SimpleNamespace(label="subagents", attempts=(child,)),),
                ),
            ),
        )

        result = asyncio.run(self.plugin.cost_breakdown(ctx))

        self.assertIn("| 1 | `dev` total | 1 |", result.markdown)
        self.assertIn("| 2 | `dev` total | 3 |", result.markdown)
        self.assertIn("subagents (included)", result.markdown)
        self.assertIn(
            "|  | **Cumulative** | **4** | **650** | **0 (0%)** | "
            "**65** | **$6.5000** |",
            result.markdown,
        )

    def test_cost_merges_interleaved_live_agent_turns_without_duplicates(self):
        first = _turn(
            "gpt-5.6-terra",
            prompt=100,
            output=10,
            cost_usd=1.0,
            timestamp=1.0,
        )
        second = _turn(
            "gpt-5.6-terra",
            prompt=200,
            output=20,
            cost_usd=2.0,
            timestamp=2.0,
        )
        other_agent = _turn(
            "gpt-5.6-luna",
            prompt=400,
            output=40,
            cost_usd=4.0,
            timestamp=1.5,
        )
        ctx = SimpleNamespace(
            arguments="summary",
            usage=None,
            agent_name="alpha",
            message_history=(
                _message("user"),
                _message("assistant", attempts=(first,), stop_reason="endTurn"),
                _message("user"),
                _message("assistant", attempts=(second,), stop_reason="endTurn"),
            ),
            user_turn_usage=(
                SimpleNamespace(agent_name="alpha", attempts=(first,), ledgers=()),
                SimpleNamespace(agent_name="beta", attempts=(other_agent,), ledgers=()),
                SimpleNamespace(agent_name="alpha", attempts=(second,), ledgers=()),
            ),
        )

        result = asyncio.run(self.plugin.cost_breakdown(ctx))

        self.assertIn("| 1 | `alpha` total | 1 |", result.markdown)
        self.assertIn("| 2 | `beta` total | 1 |", result.markdown)
        self.assertIn("| 3 | `alpha` total | 1 |", result.markdown)
        self.assertIn(
            "|  | **Cumulative** | **3** | **700** | **0 (0%)** | **70** | **$7.00** |",
            result.markdown,
        )

    def test_cost_summary_is_explicit_and_default_mode(self):
        turn = _turn("gpt-5.6-terra", prompt=100_000, output=10_000)
        ctx = SimpleNamespace(
            arguments="summary",
            usage=None,
            agent_name="dev",
            message_history=(),
            user_turn_usage=(
                SimpleNamespace(agent_name="dev", attempts=(turn,), ledgers=()),
            ),
        )

        explicit = asyncio.run(self.plugin.cost_breakdown(ctx))
        ctx.arguments = ""
        default = asyncio.run(self.plugin.cost_breakdown(ctx))
        ctx.arguments = "invalid"
        invalid = asyncio.run(self.plugin.cost_breakdown(ctx))

        self.assertEqual(default.markdown, explicit.markdown)
        self.assertEqual("Usage: /cost [summary|detail]", invalid.message)

    def test_cost_mode_completion_marks_summary_as_default(self):
        completions = asyncio.run(
            self.plugin.complete_cost(SimpleNamespace(completed_tokens=()))
        )

        self.assertEqual(
            [
                ("summary", "Cost by user turn (default)"),
                ("detail", "Full provider-call ledger"),
            ],
            [(completion.value, completion.detail) for completion in completions],
        )
        self.assertEqual(
            [],
            asyncio.run(
                self.plugin.complete_cost(
                    SimpleNamespace(completed_tokens=("summary",))
                )
            ),
        )

    def test_tencent_hy4_flash_pricing(self):
        # 1M uncached input ($0.035) + 1M cached input ($0.0015) + 1M output ($0.1405) = $0.177
        expected = 0.035 + 0.0015 + 0.1405
        cases = [
            ("tencent-eval", "hy4-flash-dev", None, expected),
            ("tencent-eval", "tencent-eval.hy4-flash-dev", None, expected),
            ("openrouter", "tencent/hy4-flash", None, expected),
            ("openrouter", "tencent/hy4-flash-20261116", None, expected),
            ("hf", "tencent/Hy4-flash", "tencent", expected),
            ("hf", "tencent/Hy4-flash", "fireworks-ai", expected),
            ("hf", "tencent/Hy4-flash", "deepinfra", 0.354),
            ("hf", "tencent/Hy4-flash:tencent", "tencent", expected),
            ("hf", "tencent/Hy4-flash", None, None),
            ("hf", "tencent/Hy4-flash:together", "together", None),
            ("openai", "hy4-flash-dev", None, None),
        ]
        for provider, model, upstream, expected_cost in cases:
            with self.subTest(provider=provider, model=model, upstream=upstream):
                turn = _turn(
                    model,
                    prompt=2_000_000,
                    cached=1_000_000,
                    output=1_000_000,
                    provider=provider,
                    upstream_provider=upstream,
                )
                price = self.plugin.calculate_price((turn,))
                if expected_cost is None:
                    self.assertEqual(1, price.unpriced_calls)
                else:
                    self.assertEqual(0, price.unpriced_calls)
                    self.assertAlmostEqual(expected_cost, price.usd)

    def test_tencent_hy4_pricing(self):
        # 1M uncached input + 1M cached input + 1M output
        tencent_expected = 0.417 + 0.021 + 1.2505
        together_expected = 0.834 + 0.042 + 2.501
        cases = [
            ("hf", "tencent/Hy4", "tencent", tencent_expected),
            ("hf", "tencent/Hy4:tencent", "tencent", tencent_expected),
            ("hf", "tencent/Hy4", "together", together_expected),
            ("hf", "tencent/Hy4:together", "together", together_expected),
            ("hf", "tencent/Hy4", None, None),
            ("hf", "tencent/Hy4:deepinfra", "deepinfra", 3.377),
            ("openrouter", "tencent/hy4", None, tencent_expected),
            ("openrouter", "tencent/hy4-20261104", None, tencent_expected),
            ("openai", "tencent/Hy4", None, None),
        ]
        for provider, model, upstream, expected_cost in cases:
            with self.subTest(provider=provider, model=model, upstream=upstream):
                turn = _turn(
                    model,
                    prompt=2_000_000,
                    cached=1_000_000,
                    output=1_000_000,
                    provider=provider,
                    upstream_provider=upstream,
                )
                price = self.plugin.calculate_price((turn,))
                if expected_cost is None:
                    self.assertEqual(1, price.unpriced_calls)
                else:
                    self.assertEqual(0, price.unpriced_calls)
                    self.assertAlmostEqual(expected_cost, price.usd)

    def test_marketplace_registers_plugin(self):
        root = Path(__file__).resolve().parents[1]
        marketplace = json.loads(
            (root / "marketplace.json").read_text(encoding="utf-8")
        )

        entry = next(
            item
            for item in marketplace["command_plugins"]
            if item["name"] == "price-calculator"
        )

        self.assertEqual("plugins/price-calculator", entry["repo_path"])
        self.assertTrue((root / entry["repo_path"] / "plugin.yaml").is_file())


if __name__ == "__main__":
    unittest.main()
