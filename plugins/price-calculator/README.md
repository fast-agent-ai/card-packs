# Price Calculator

Displays estimated model cost after each successful top-level interactive turn:

```text
Cost: $0.002400 last · $0.0137 session
```

When running inside the legacy Herdr TUI, the plugin also reports a compact custom `$cost`
pane token. Fully priced usage shows the last turn followed by the session
total, for example `$0.002400 ($0.0137)`. If either cost is incomplete because
of unpriced model calls, the token falls back to cumulative input/output usage,
for example `12.1M in · 56,028 out`. An empty session clears the token. Add
`$cost` to a Herdr sidebar row to display it.

On fast-agent versions that support `PluginPostUserTurnOutput`, the plugin also
returns the same plain-text usage through `session_usage`. Fast-agent forwards
it in its OSC 7501 program-status message, so Herdr app panels that display
`terminals()[…].report.msg` can show calculated cost alongside model/context.
The compact cost is `last turn (session total)` and updates after each successful
top-level turn. Unknown/incompletely priced models still fall back to tokens;
Rich formatting is reserved for the terminal cost line. No legacy Herdr
environment variables or CLI are needed for this status-reporting path.
Older fast-agent versions retain the terminal cost line and legacy `$cost` token.

Requires fast-agent 0.10.2 or later for post-user-turn plugin hooks, command
usage access, and Rich presentation styles.

Install it from the card-packs registry:

```bash
fast-agent plugins add price-calculator
```

Use `/cost` or `/cost summary` for one rollup per top-level user turn, with
included subagent or parallel-child ledgers. When a session uses multiple
models, the summary also groups calls, tokens, and cost by model. Use
`/cost detail` for the full provider-attempt table, including model, service
tier, context band, token/cache partitions, and cost.

Cost columns use one report-wide precision so decimal places align. Reports use
two decimals for dollar-scale costs, four when sub-dollar precision matters,
and six when displaying sub-cent costs. Summary and detail tables end with a
bold `Cumulative` row calculated from canonical provider attempts.

Cache-read input is shown with its share of total input, for example
`12,461,824 (91%)`. Cache-hit rates below 50% render red in the Rich terminal
UI while remaining ordinary percentage text in portable clients. The
cache-write column is omitted unless the report contains a positive
provider-reported cache-write count.

After a session resume, `/cost` reconstructs user-turn usage from canonical
`fast-agent-usage/v2` records in message history. Tool calls and their follow-up
model calls remain in the enclosing user turn. New live turns replace their
reconstructed counterparts, preserving richer subagent and parallel ledgers
without double counting. Historical child-agent ledger labels are available
only when their usage is represented in the active agent history.

The plugin includes every provider attempt attributed to the user turn,
including tool-loop calls, retries, parallel fan-out/fan-in calls, and subagent
calls merged into the parent agent's canonical usage. It displays once for the
top-level turn rather than once per subagent.

The bundled, versioned `pricing_catalog.json` contains USD-per-million-token
rates. Catalog rules can vary by fast-agent provider, upstream provider,
service tier, effective date, recurring UTC weekday/time range, and prompt-token band.
This is important for Hugging Face routes, where the same model may have a
different tariff through different upstream inference providers, and for
DeepSeek's peak/off-peak schedule. Provider-specific rules take precedence over
provider-neutral fallbacks.

### Hugging Face router rates — December 24, 2026

Catalog `2026-12-24.1` uses the [HF router listing](https://router.huggingface.co/v1/models)
for the current fast-agent routes. Rates below are USD per million tokens.
The calculator prefers reported cost. Otherwise it requires an identified
upstream, even for auto-routed Kimi K2.5 and GPT-OSS 20B. Where HF lists no
separate cache-read price, the estimate uses the input rate.

| Model | Upstream | Input | Cache read | Output |
| --- | --- | ---: | ---: | ---: |
| Kimi K3.1 Pro | Fireworks | 1.00 | 0.10 | 5.00 |
| Kimi K3 | Fireworks | 1.50 | 0.15 | 7.50 |
| Kimi K2.6 | DeepInfra | 0.75 | 0.15 | 3.50 |
| Kimi K2.5 | Azure | 0.60 | 0.10 | 3.00 |
| Kimi K2.5 | Amazon Bedrock | 0.60 | 0.60 | 3.00 |
| GLM 5.4 | Prime Intellect | 1.20 | 0.22 | 4.00 |
| GLM 5.4 | Inference.net | 1.35 | 0.21 | 4.20 |
| GLM 5.4 | Inferact-vLLM | 1.39 | 0.50 | 6.50 |
| GLM 5.4 | Baseten, Mistral | 1.40 | 0.18 | 4.40 |
| GLM 5.4 | Amazon Bedrock (cache write: 1.75) | 1.40 | 0.26 | 4.40 |
| GLM 5.4 | Crusoe, Friendli, Inworld, Modal, Nebius, Parasail, PrimaLabs | 1.40 | 0.26 | 4.40 |
| GLM 5.3 | DeepInfra | 0.5625 | 0.125 | 2.50 |
| GLM 5.3 Flash | DeepInfra | 0.15 | 0.03 | 0.50 |
| GLM 5.2 | DeepInfra | 0.5625 | 0.105 | 1.80 |
| GLM 5 | Amazon Bedrock | 1.00 | 1.00 | 3.20 |
| Muse Glimmer 30B | DeepInfra | 0.30 | 0.04 | 1.20 |
| Beam 1.0 | Reflection | 0.125 | 0.015 | 0.40 |
| Inkling 2 Small | DeepInfra | 0.30 | 0.03 | 1.00 |
| Hy4 | DeepInfra | 0.834 | 0.042 | 2.501 |
| Hy4 Flash | DeepInfra | 0.07 | 0.003 | 0.281 |
| Hy4 Flash | Fireworks | 0.035 | 0.0015 | 0.1405 |
| MiniMax M2.5 | DigitalOcean | 0.30 | 0.06 | 1.20 |
| DeepSeek V4.1 Flash (original and 1017) | Fireworks | 0.15 | 0.003 | 0.60 |
| DeepSeek V4.1 Flash 1214 | Fireworks | 0.075 | 0.0015 | 0.30 |
| DeepSeek V4.1 Flash 1214 | CoreWeave | 0.15 | 0.003 | 0.60 |
| Qwen 3.8 2.4T | Fireworks | 2.00 | 0.25 | 6.00 |
| Qwen 3.8 27B | DeepInfra | 0.15 | 0.0375 | 1.875 |
| Qwen 3.5 397B | DeepInfra | 0.45 | 0.22 | 3.00 |
| Qwen 3.6 35B | DeepInfra | 0.10 | 0.10 | 0.95 |

Earlier HF routes remain in the catalog for historical usage, not as a claim
of availability. For reproducible past estimates use the original catalog
snapshot; these router rates are not time-windowed.

### Other rates and historical sources

- Tencent Hy4 (`tencent/Hy4`, `tencent/hy4`, `tencent/hy4-20261104`): through
  Hugging Face (`provider=hf`) and `openrouter` fallback pricing, checked
  November 20, 2026 against [Hugging Face's router model listing](https://router.huggingface.co/v1/models)
  and [OpenRouter's Tencent Hy4 endpoints](https://openrouter.ai/tencent/hy4).
  Tencent first-party (`upstream_provider=tencent`, `tencent/fp4` with its listed
  50% promotional discount) and `openrouter` fallback are `$0.417` input,
  `$0.021` cache reads, and `$1.2505` output per million tokens; Hugging Face
  Together (`upstream_provider=together`) is `$0.834` input, `$0.042` cache
  reads, and `$2.501` output.
- Tencent Hy4-flash (`hy4-flash-dev`, `tencent/Hy4-flash`, `tencent/hy4-flash`,
  `tencent/hy4-flash-20261116`): `$0.035` input, `$0.0015` cache reads, and
  `$0.1405` output per million tokens, checked November 19–20, 2026 against
  [OpenRouter's Tencent first-party endpoint](https://openrouter.ai/tencent/hy4-flash)
  (`tencent/fp8`, reflecting its listed 50% promotional discount) and Hugging
  Face's router model listing. Applied to `tencent-eval` (as API-equivalent
  estimates), `hf` (`upstream_provider=tencent`), and `openrouter` fallback
  pricing.
- Gemini Helium (`gemini-helium`): paid list rates per million tokens, checked
  December 19, 2026 against [Google](https://aistudio.google.com/docs/pricing#gemini-helium)
  and [GitHub Copilot](https://docs.github.com/en/copilot/reference/copilot-billing/models-and-pricing).
  Standard input / cached input / output (including thinking) is `$1.50 / $0.075 / $7.50`
  on both providers. Google Batch and Flex are `$0.75 / $0.0375 / $3.75`;
  Priority is `$2.70 / $0.135 / $13.50`.

- Gemini 4 Neon: paid list rates per million tokens, checked November 18, 2026
  against [Google](https://aistudio.google.com/docs/pricing) and
  [GitHub Copilot](https://docs.github.com/en/copilot/reference/copilot-billing/models-and-pricing).
  Standard input / cached input / output (including thinking) is `$3 / $0.15 / $15`
  on Google and Copilot. Google Batch and Flex are `$1.50 / $0.075 / $7.50`;
  Priority is `$5.40 / $0.27 / $27`. Neon has no Free or Contributor tier.

- Gemini 4 Argon, Carbon and Hydrogen: paid list rates per million tokens,
  checked November 17, 2026 against [Google](https://aistudio.google.com/docs/pricing)
  and [GitHub Copilot](https://docs.github.com/en/copilot/reference/copilot-billing/models-and-pricing).
  Standard input / cached input / output (including thinking) is `$2 / $0.10 / $10`
  for Argon and Carbon through November 30, then `$4 / $0.20 / $20` on Google and
  Copilot Carbon. GitHub gives no replacement rate for Copilot Argon, so that
  route is unpriced from December 1. Hydrogen is `$1.50 / $0.075 / $7.50`.
  Google Batch and Flex use 50% of Standard; Priority uses 180%. Contributor
  rates apply only to an explicitly reported Contributor tier (Argon and Hydrogen).
  Copilot matches Standard only. These are token estimates, not invoices;
  account free quotas, grounding queries and other non-token charges are excluded.

- [GPT-6.3 Astra](https://developers.openai.com/api/docs/models/gpt-6.3-astra):
  same published text rates as GPT-6.2 Astra on Standard, Fast (2×), and Batch
  (0.5×). Above 272,000 input tokens the higher rate applies to the **whole
  request**. Ultrafast and Flex are not priced. Codex Standard/Fast and
  Copilot Standard estimates are API list-price equivalents, not subscription
  charges. [Audio understanding](https://developers.openai.com/api/docs/guides/audio-understanding)
  is billed at 1,200 input tokens/minute (about 600 context tokens/minute).
- GPT-6.2 Astra and GPT-6.2 Sol: published OpenAI rates checked November 17,
  2026 ([pricing](https://developers.openai.com/api/docs/pricing),
  [Astra](https://developers.openai.com/api/docs/models/gpt-6.2-astra),
  [Sol](https://developers.openai.com/api/docs/models/gpt-6.2-sol)). Standard
  Astra costs `$8` input, `$0.40` cache reads, `$10` cache writes (30-minute
  retention), and `$40` output per million tokens; Sol costs `$2`, `$0.10`,
  `$2.50`, and `$10`, respectively. Above 272,000 total input tokens, including
  cached tokens, input/cache rates double and output costs 1.5× for the full
  request. Batch costs 50% and Fast costs 2× the applicable rates. Flex is not
  listed for these models in the official pricing table and remains unpriced
  (no matching rate, not a zero-dollar cost). Ultrafast is also left unpriced
  rather than applying its temporary promotion
  without date-specific rules. Standard rates apply to OpenAI, Responses,
  Codex, and Copilot routes; Batch/Fast exclude Copilot. Codex/Copilot values
  are API-equivalent estimates, not subscription charges or proof of route
  availability. Published 12-hour cache writes cost `$20` for Astra and `$5`
  for Sol before tier/context adjustments; the calculator applies these rates
  when usage reports the 12-hour partition. Background completion-window discounts
  and regional processing premiums are not represented.
- GPT-6 Astra: Standard rates of `$10` input, `$1` cache reads, `$12.50`
  cache writes, and `$50` output per million tokens. Above 272,000 input
  tokens, input/cache rates double and output is 1.5× for the full request.
  Batch/Flex cost 50% and Fast costs 2× the applicable rates. Codex OAuth
  costs are API-equivalent estimates, not subscription charges.
- GPT-6 Sol (`$2` input, `$10` output) and GPT-6 Luna (`$0.10` input, `$0.50`
  output) per million tokens, from OpenAI's published list rates as of
  September 22, 2026. Only input/output rates were published; cache reads
  (10% of input), cache writes (125% of input), the >272,000-token long-context
  band, Batch/Flex (50%) and Fast (2×) rates are derived with the same ratios
  as GPT-6 Astra. On September 22, 2026 these rates were cross-checked
  against the `billing.token_prices` the GitHub Copilot `/models` catalog
  reports for both models, including cache and long-context rates (Copilot
  rounds Luna's cache write to `$0.12`). Codex OAuth costs are
  API-equivalent estimates.
- GPT-6.1 Sol: OpenAI's published list rates as of September 29, 2026 —
  `$2` input, `$0.10` cache reads (5% of input), `$2.50` cache writes, and
  `$10` output per million tokens, with the same >272,000-token long-context
  band, Batch/Flex (50%) and Fast (2×) rules as GPT-6 Sol. Cross-checked the
  same day against the Copilot `/models` `billing.token_prices` (including
  long-context rates). Codex OAuth costs are API-equivalent estimates.
- GPT-6.1 Terra: OpenAI's published list rates, checked October 26, 2026 —
  `$1` input, `$0.05` cache reads, `$1.25` cache writes (30-minute retention),
  and `$5` output per million tokens. Prompts above 272,000 total input tokens
  (including cached tokens) double input/cache rates and multiply output by
  1.5 for the full request. The same rates and threshold apply to OpenAI API
  (`openai`/`responses`), Codex plan (`codexresponses`), and Copilot routes;
  Terra has no Codex-specific threshold. Batch/Flex cost 50% and Fast costs
  2× the applicable rates; Copilot uses Standard, as it exposes no service tiers.
  Codex and Copilot costs are API-equivalent estimates, not subscription charges.
  The published 12-hour cache-write rate is `$2.50` before tier/context
  adjustments and is applied when usage reports the 12-hour partition. Regional
  processing premiums are not represented.
- GPT-5.6 Sol, Terra, and Luna, with Standard, Flex, and Fast short/long-context
  rates.
- GPT-5.6 and later bill 30-minute prompt-cache writes at 1.25x the uncached input rate on
  every route, including Copilot (OpenAI prompt-caching guide, "GPT-5.6 and later";
  Copilot `/models` `billing.token_prices` agrees). Caching is implicit by default,
  so `input_tokens_details.cache_write_tokens` is billed without any opt-in. Models
  before GPT-5.6 have no write charge.
- First-party Anthropic Claude Fable/Mythos 5.2, 5.1 and 5, Opus 5.6, 5.5, 5 and 4.x,
  Sonnet 5.6, 5.5, 5 and 4.x, and Haiku 5.5 and 4.5. The catalog includes Standard/Priority
  token rates, 5-minute and 1-hour cache writes, cache reads, and Fast mode for
  Fable/Mythos 5.2, Opus 5 and Opus 4.8.
  [Claude 5.6 pricing](https://platform.claude.com/docs/en/about-claude/pricing)
  per million tokens (input / cache read / 5-minute write / 1-hour write / output)
  is `$4 / $0.20 / $5 / $8 / $20` for Opus and `$2 / $0.10 / $2.50 / $4 / $10`
  for Sonnet. Anthropic Batch discounts all five rates by 50% on these models.
- GitHub Copilot (`provider=copilot`) calls are priced at the list rates of the
  associated upstream model, covering Copilot's GPT-6 Astra, Sol, and Luna, GPT-6.1 Sol and Terra, GPT-5.6 Sol, Terra,
  and Luna, and Claude Opus 5.6, Opus 5.5, Opus 5, Sonnet 5.6, Sonnet 5.5, Sonnet 5, Fable 5, Fable 5.1, Fable 5.2, Haiku 5.5, and Haiku 4.5
  routes. The gateway does not expose service tiers, so Standard rates apply.
  These are API-equivalent estimates, not Copilot subscription or premium-request
  charges. The pre-5.5 Claude route rates (5.5 and 5.6 use published list rates) were verified on September 20, 2026 against the
  `copilot_usage.token_details` rates the gateway reports on its Anthropic-wire
  responses; the gateway reports no cost metadata for its GPT (Responses-wire)
  routes, which use published OpenAI list rates.
- Kimi K3 through the Moonshot provider.
- Kimi K3.1 Pro: Moonshot direct (`kimi-k3.1-pro`) and Hugging Face
  `moonshotai/Kimi-K3.1-Pro:together` each cost `$2.00` input, `$0.20` cached
  input, and `$10.00` output per million tokens. Rates were independently
  verified on November 5, 2026 against [Moonshot's inference pricing
  HTML](https://platform.kimi.ai/docs/pricing/chat) (embedded `DocTable` data;
  the Markdown export omits its rows) and [Together's pricing
  table](https://www.together.ai/pricing). The [Moonshot quickstart](https://platform.kimi.ai/docs/guide/kimi-k3-1-pro-quickstart.md)
  confirms the direct model ID. The current HF Fireworks tariff is listed above.
  Moonshot publishes `$2.00` 5-minute and `$4.00` 1-hour cache writes. The
  calculator uses the 1-hour rate only when usage contains a complete
  `cache_creation` TTL breakdown; otherwise it uses the default 5-minute rate.
  [Moonshot's caching guide](https://platform.kimi.ai/docs/guide/context-caching.md)
  documents that breakdown for Messages, but not OpenAI-compatible usage
  (Chat Completions exposes TTL splits in response headers, which this
  calculator does not consume). One-hour writes without a usage breakdown
  are therefore underestimated.
  [Together's prompt-caching documentation](https://docs.together.ai/docs/inference/chat/prompt-caching.md)
  explicitly states that cache writes have no additional charge; uncached input
  is billed at the normal input rate. HF writes therefore use the ordinary
  input-rate fallback, not Moonshot's TTL pricing. Together caching is automatic,
  typically lasts about an hour on a best-effort basis (earlier eviction is
  possible), and has no configurable expiry or TTL tiers. Highspeed and
  batch tariffs are not added here.
- Z.ai GLM-5.3, GLM-5.2, and GLM-5.3-Flash. Flash uses its 50%-discounted
  tariff until September 9, 2026 at 16:00 UTC, then switches to list pricing.
  Published cached-input storage is currently free; new input processing still
  bills at the ordinary input rate, including tokens written to the cache.
- Hugging Face GLM-5.3 and GLM-5.3-Flash through the `zai-org`, `together`, and
  `novita` upstreams: `$1.40` input, `$0.26` cached input, and `$4.40` output
  per million tokens, with Flash at `$0.15`, `$0.03`, and `$0.50`. Hugging Face
  passes provider rates through with no markup, and all three upstreams publish
  the same list tariff. Cache writes use the ordinary input rate on all three
  upstreams: [Z.ai's caching documentation](https://docs.z.ai/guides/capabilities/cache#billing-information)
  distinguishes free cache storage from new content tokens billed at standard
  input prices. Together and Novita publish no separate cache-write tariff, so
  the calculator uses its input-rate fallback. Provider list rates were
  verified on October 27, 2026 against [Z.ai's pricing
  page](https://docs.z.ai/guides/overview/pricing), [Together's GLM-5.3
  guide](https://docs.together.ai/docs/glm-5.3-quickstart), and [Novita's GLM-5.3
  model page](https://novita.ai/models/model-detail/zai-org-glm-5.3) (Flash
  equivalently). HF's router model list independently confirms Novita's input
  and output rates; it does not expose every provider or cached-input tariff.
- Hugging Face GLM-5.2 through `zai-org` and `novita` at the same `$1.40`,
  `$0.26`, and `$4.40` tariff. For DeepInfra see the current table above.
- Hugging Face Kimi K3 through `together` and `baseten` at `$3.00` input, `$0.30`
  cached input, and `$15.00` output, and through `deepinfra` at `$2.85`, `$0.285`,
  and `$14.25`. No upstream publishes a cache-write tariff, so writes use the
  input rate.
- GLM-5.2 and Kimi K3 HF rates were verified on October 28, 2026 against
  [Novita's GLM-5.2 model page](https://novita.ai/models/model-detail/zai-org-glm-5.2),
  [Together's pricing page](https://www.together.ai/pricing),
  [Baseten's Kimi K3 page](https://www.baseten.co/library/kimi-k3/), and
  DeepInfra's [OpenAI-compatible model list](https://api.deepinfra.com/v1/openai/models)
  (`metadata.pricing`); input and output agree with HF's router model list.
- Muse Glimmer 30B through Hugging Face and Together (`$0.35` input, `$0.04`
  cached input, `$1.50` output).
- Reflection Beam 1.0 (`reflection/Beam-1.0-501B-A23B`) through Hugging Face,
  which serves it via OpenRouter: Nebius upstream `$0.25` input, `$0.05` cached
  input, `$1.00` output; Together upstream `$0.40`, `$0.04`, `$1.20`. From
  OpenRouter's endpoint listing, checked November 16, 2026.
- Inkling 2 Small's previous DeepInfra rates (`$0.285` input, `$0.028`
  cached input, `$0.95` output) reflected a November discount. The HF
  router now lists the same rates as the historical Together route.
- DeepSeek V4.1 Flash (API model `deepseek-flash`), verified against
  [DeepSeek pricing](https://api-docs.deepseek.com/quick_start/pricing) on
  December 16, 2026. Legacy `deepseek-v4-flash` and `deepseek-v4-flash-vision-exp`
  route to `DeepSeek-V4.1-Flash-1214` at the same rates.
  Peak USD per million tokens: `$0.30` input, `$0.006` cached input, `$1.20`
  output; off-peak: `$0.15`, `$0.003`, `$0.60`. Peak windows are Monday–Friday
  `01:00–04:00` and `06:00–10:00` UTC (start inclusive, end exclusive);
  weekends are off-peak. The catalog does not model Chinese public holidays.
- Hugging Face `deepseek-ai/DeepSeek-V4.1-Flash-1214`, checked against the
  [HF router](https://router.huggingface.co/v1/models) on December 16, 2026:
  Fireworks (`fireworks-ai`) costs `$0.075` input, `$0.0015` cached input and
  `$0.30` output per million tokens. CoreWeave (`coreweave`) costs `$0.15`,
  `$0.003` and `$0.60` respectively. The older `-1017:fireworks-ai` route
  also costs `$0.15`, `$0.003` and `$0.60`.
- Hugging Face `deepseek-ai/DeepSeek-V4.1-Flash:novita`: `$0.30` input,
  `$0.006` cached input, and `$1.20` output per million tokens (confirmed by the
  user on October 11, 2026; matches the HF router's listed Novita input/output
  rates). The earlier `$0.03` input rate was an error.
  They apply only to `provider=hf` with `upstream_provider=novita`, without
  peak/off-peak windows. Native DeepSeek and other upstream tariffs are unchanged.
- Hugging Face `deepseek-ai/DeepSeek-V4.1-Flash-1017:novita`: the same `$0.30`
  input, `$0.006` cached input and `$1.20` output (user-confirmed on November 4, 2026:
  Novita bills -1017 at DeepSeek's peak tariff). Only `provider=hf` with
  `upstream_provider=novita`.
- Since November 15, 2026 the Hugging Face router serves these Novita routes
  through OpenRouter, which bills Novita's discounted rates, and the two rules
  above now carry them: `DeepSeek-V4.1-Flash-1017:novita` at `$0.165` input,
  `$0.0033` cached input and `$0.66` output (45% off the `$0.30`/`$0.006`/`$1.20`
  list); `DeepSeek-V4.1-Flash:novita` at `$0.195`, `$0.0039` and `$0.78` (35%
  off). Source: OpenRouter's endpoint listing and the Hugging Face router
  listing, checked November 16, 2026; the router-reported cost of 30 benchmark
  trials was exactly 55% of the list-rate estimate. The rules are not
  time-windowed (benchmark tooling pins a catalog snapshot per run and does not
  accept dated rules), so usage before November 15 is underpriced by this
  catalog: use catalog 2026-11-14.2 or earlier for it. The discounts are
  promotional and may end.
- DeepSeek V4 Pro retains its existing rates and UTC time windows. Announced
  September 14 routing changes are not applied in this catalog update.
- Muse Spark 1.1–1.3 Standard (`$1.25` input, `$0.15` cached input, `$4.25`
  output) and Muse Spark 1.2–1.3 Contributor (`$0.10` input, `$0.002` cached
  input, `$0.20` output).
- Grok 4.3 and 4.20 (`$1.25` input, `$0.20` cached input, `$2.50` output),
  Grok 4.5 (`$2.00`, `$0.30`, `$6.00`), Grok 4.6 (`$2.00`, `$0.50`, `$6.00`),
  and Grok Build (`$1.00`, `$0.20`, `$2.00`). Prompts at or above 200,000
  tokens use each model's long-context rates.

Claude Opus 5.5 (`claude-opus-5-5`, Copilot `claude-opus-5.5`) costs `$4`
input, `$20` output, `$5` for 5-minute cache writes, `$8` for 1-hour cache
writes, and `$0.20` for cache reads per million tokens. These rates come from
the user-supplied official Anthropic pricing documentation/screenshot on
September 22, 2026. Anthropic Batch input/output rates are 50% off (`$2`/`$10`);
cache tariffs are unchanged. Copilot uses Standard API-equivalent estimates,
not subscription charges. Older Opus model rates are unchanged.

Claude Sonnet 5.5 (`claude-sonnet-5-5`, Copilot `claude-sonnet-5.5`) costs `$2`
input, `$10` output, `$2.50` for 5-minute cache writes, `$4` for 1-hour cache
writes, and `$0.20` for cache reads per million tokens. These rates come from the
official Anthropic Claude Sonnet 5.5 overview published September 28, 2026.
Anthropic Batch input/output rates are 50% off (`$1`/`$5`); cache tariffs are
unchanged. Copilot uses Standard API-equivalent estimates, not subscription
charges. Sonnet 5 rates are unchanged.

Claude Haiku 5.5 (`claude-haiku-5-5`, Copilot `claude-haiku-5.5`) is priced by prompt size. For prompts up to
100,000 tokens it costs `$0.10` input, `$0.50` output, `$0.125` for 5-minute cache
writes, `$0.20` for 1-hour cache writes, and `$0.01` for cache reads per million
tokens; above 100,000 prompt tokens these are `$0.50`, `$2.50`, `$0.625`, `$1`, and
`$0.05`. These rates come from the official Anthropic Claude Haiku 5.5 overview
published October 7, 2026. Anthropic Batch input/output rates are 50% off
(`$0.05`/`$0.25` and `$0.25`/`$1.25`); cache tariffs are unchanged. Priority Tier is
not offered for Haiku 5.5. Copilot uses Standard API-equivalent estimates, not
subscription charges. Haiku 4.5 rates
are unchanged.

Claude Fable 5.2 and Mythos 5.2 (`claude-fable-5-2`, `claude-mythos-5-2`, Copilot
`claude-fable-5.2`) cost `$8` input, `$40` output, `$10` for 5-minute cache writes,
`$16` for 1-hour cache writes, and `$0.20` for cache reads per million tokens
(cache reads are 2.5% of input). Batch input/output is `$4`/`$20` with cache
tariffs unchanged. Fast mode is `$16`/`$80`, with the cache multipliers applied on
top (`$20`, `$32`, `$0.40`). Priority Tier is not offered, so no Priority rule
matches. Rates come from the official Anthropic pricing page and Fable 5.2
migration guide, checked November 10, 2026; the Copilot `/models`
`billing.token_prices` for `claude-fable-5.2` agrees. Fable/Mythos 5.1 and 5 rates
are unchanged.

Grok 4.7 pricing (USD per million tokens, global endpoint):

| Model | Prompt tokens | Input | Cached input | Output |
| --- | --- | --- | --- | --- |
| `grok-4.7` | ≤200,000 | $2.00 | $0.50 | $6.00 |
| `grok-4.7` | >200,000 | $4.00 | $1.00 | $12.00 |
| `grok-4.7-build-fast` (OAuth) | ≤200,000 | $4.00 | $1.00 | $12.00 |
| `grok-4.7-build-fast` (OAuth) | >200,000 | $6.00 | $1.50 | $18.00 |

Source: [xAI pricing](https://docs.x.ai/developers/pricing), checked September
21, 2026. The page says long-context pricing starts when the prompt **exceeds**
200k tokens; existing older-model thresholds are unchanged. Fast uses the
explicit Fast table, which differs from the page's general “twice standard”
claim for long contexts. Fast is not available with public API keys or in Grok
Build's free tier. The US regional endpoint's 10% premium is not represented
by these global-endpoint rules.

GPT-5.6 prompts over 272,000 tokens use long-context rates. Where a provider
does not publish a separate cache-write tariff, cache-write tokens use the
normal input rate. The effective service tier reported by the provider takes
precedence over the requested tier, so Fast requests processed at Standard
speed use Standard rates. Unknown models and incomplete token partitions are
labeled unpriced instead of being counted as free.

OpenAI cache-write lifetimes use the optional catalog rate `cache_write_12h`
alongside `cache_write` (30 minutes); `cache_write_1h` remains Anthropic-style
one-hour pricing, not an alias for 12 hours. Both optional extended rates require
a `cache_write` rate. The additive fields retain the `fast-agent.pricing/v1` schema.
The November 17, 2026 OpenAI Standard/Batch/Flex/Fast tables verify 12-hour rates
for the existing GPT-6 Astra/Sol/Luna, GPT-6.1 Sol/Terra, and GPT-6.2 Astra/Sol
rules (GPT-6.2 has no Flex rule). Short-context Standard 12-hour writes cost
`$25`, `$5`, `$0.25`, `$5`, `$2.50`, `$20`, and `$5` per million, respectively.
Long-context rates are doubled for the entire request above 272,000 input tokens;
Batch/Flex halve and Fast doubles the applicable rate. Existing provider matches
are unchanged: Codex/Copilot values remain API-equivalent estimates, not
subscription charges or availability claims. No 12-hour rate is inferred for
other models/providers, including GPT-5.6.

The calculator reads `input_tokens_details.cache_write_tokens_details` from
fast-agent's preserved `raw_usage` (also accepted under `prompt_tokens_details`
for Chat-compatible usage). `ttl_30m_tokens` and `ttl_12h_tokens` must both be
non-negative integers summing to the canonical aggregate cache-write count.
They are disjoint billed writes: the aggregate is **not** added again. Cache
reads and ordinary input are priced separately. Missing or null optional lifetime details retain
the legacy aggregate/default-write tariff, so old records cannot distinguish
12-hour writes. Present but partial, malformed, inconsistent, or unknown TTL
details are unpriced, as are positive 12-hour writes without an explicit
`cache_write_12h` rate. Provider-reported dollar costs still take precedence.
Generic aggregate-only writes retain their normal-input fallback when no
separate write tariff exists.

Anthropic cache-creation usage includes separate 5-minute and 1-hour token
counts. The calculator applies each tariff when that provider detail is
complete; older usage records without a complete split use the default
5-minute cache-write tariff. Anthropic Vertex and Bedrock calls remain unpriced
because their cloud-platform tariffs are provider-specific.

Hugging Face routes require a catalog rule for the specific
`provider=hf`/`upstream_provider` combination. When that upstream tariff is not
listed, the call remains unpriced rather than inheriting another provider's
rate.

Primary pricing sources:

- [OpenAI API pricing](https://developers.openai.com/api/docs/pricing)
  (GPT-6 family 30-minute/12-hour, context and tier tables checked November 17, 2026)
- [OpenAI prompt caching](https://developers.openai.com/api/docs/guides/prompt-caching)
  (lifetime accounting and non-overlapping usage partitions, checked November 17, 2026)
- [GPT-6.1 Terra model pricing](https://developers.openai.com/api/docs/models/gpt-6.1-terra)
  (Terra model and API pricing pages checked October 26, 2026)
- [Anthropic pricing](https://platform.claude.com/docs/en/about-claude/pricing)
- [Kimi K3 pricing](https://platform.kimi.ai/docs/pricing/chat-k3)
- [Z.ai model pricing](https://docs.z.ai/guides/overview/pricing)
- [DeepSeek pricing](https://api-docs.deepseek.com/quick_start/pricing/)
- [xAI models and pricing](https://docs.x.ai/developers/models)
- [Hugging Face inference provider pricing](https://huggingface.co/docs/inference-providers/pricing)
- [OpenRouter Tencent Hy4](https://openrouter.ai/tencent/hy4)
  (Tencent first-party `tencent/fp4` and Together `tencent/hy4-20261104` endpoints checked November 20, 2026)
- [OpenRouter Tencent Hy4-flash](https://openrouter.ai/tencent/hy4-flash)
  (Tencent first-party `tencent/hy4-flash-20261116` endpoint checked November 19–20, 2026)
