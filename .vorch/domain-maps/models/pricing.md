# Token Pricing

Read this reference when you change token pricing, repricing, Context tiers or cost computation. The `pricing_for` contract consumers rely on stays in `models.md` -> Interfaces; historical aggregation and coverage belong to `statistics.md`.

## Price sources

`Model.pricing` is optional immutable `TokenPricing` owned by `core/models/pricing.py`. The refresh projection retains USD-per-million input/output/cache-read/cache-write/Reasoning rates with an exact `models.dev:<provider>/<wire-id>` source. Provider rates override the canonical lab price through existing layer assembly; there is no fuzzy name matching. The public-catalog refresh also reprices existing Provider entries without requiring their discovery credentials. If the exact Provider entry is absent, its previous exact price remains; if that entry is present but no longer reports cost, the old price is cleared. A Provider Adapter may instead project a price from its own catalog with a `<provider>:<wire-id>` source - OpenRouter does this for embedding and Decision Models. OpenCode Go and Zen also read native text token and cache rates for Chat, including explicit zeroes. Such a price wins: discovery does not replace it with the models.dev price, and the public-catalog repricing skips it. Overrides remain the final hand layer. `ModelRegistry.pricing_for(bare_or_qualified_reference)` returns the effective exact price or None.

A canonical refresh's repricing of a catalog Load takes from the system root is not kept (`models/refresh.md` -> Staging and publication).

Google bills Lyria 3 Clip, Lyria 3 Pro and Lyria 3.5 per song. Their `google.overrides.json` entries supply empty token rates, replacing the whole inherited price with an unknown token price. [Google Gemini API pricing](https://aistudio.google.com/docs/pricing#lyria-3-5).

## Cost computation

Live call totals without an input/output split (`usage/recording.md`) can
be priced only at a flat rate shared by input, output and Reasoning.
A call with incomplete token coverage has no catalog valuation.

OpenCode's input and output thresholds are independent. The catalog importer carries forward each active override when building complete tiers. In the shared format an omitted tier rate inherits the base rate. An explicit null overrides it with an unknown rate, including in saved price snapshots.

Pricing selects Context tiers from the complete input of each request (including cache); explicit `tiers` take precedence over legacy `context_over_200k`. Cache reads/writes are removed from ordinary input before applying their rates. Reasoning is already in output. A missing breakdown prevents estimation only for positive output with distinct Reasoning and output prices in the selected tier. Zero is a valid price, absent used bucket rates are unknown, and unsupported tier shapes are not silently treated as flat pricing. A finite Provider-reported amount wins over estimation. A catalog rate whose computed charge exceeds the numeric range yields an unknown price while Usage retains the counters. Prices value API usage; they do not establish actual subscription charges. Chat and Compaction snapshot this result in canonical Usage; historical aggregation and coverage belong to `statistics.md`.

OpenCode Console reports balance charges (zero for included Go usage) and BYOK costs in the Provider amount. A Provider estimate carries `cost.estimated`. `cost.billing_source`, `cost.list_cost_usd`, and `cost.allowance_usd` describe the payer, list price, and Go allowance independently. An explicitly unknown charge stays unknown even if a list price is present. [Console cost contract](https://opencode.ai/docs/console/api/inference/#cost).


## Source and tests

- `core/models/pricing.py`; `tests/core/models/test_pricing.py`
