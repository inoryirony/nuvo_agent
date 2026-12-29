# Electronic Component Search & BOM Cross-Check (`part_search`)

Use the `part_search` gateway tools when you need live distributor stock, pricing breaks, MOQ, lifecycle status, RoHS compliance, or BOM cost/risk cross-checks across **Mouser**, **DigiKey**, and **LCSC**.

## Available Tools

1. **`part_provider_status`** — Read-only diagnostics showing which distributors have API credentials configured (`jop_api`, `official_api`, `proxy_endpoint`, or `unconfigured`) and which environment variables are missing. Never exposes secret values.
2. **`part_search`** — Search a keyword or manufacturer part number (MPN) across configured distributors in parallel and return normalized hits (`provider`, `mpn`, `manufacturer`, `distributor_sku`, `description`, `category`, `package`, `stock`, `moq`, `lifecycle`, `rohs`, `datasheet_url`, `product_url`, `price_breaks`).
   - Prefer `search_type="partnumber"` when the user gives an exact MPN (e.g., `TPA3255DDVR`).
   - Use `in_stock_only=true` when filtering strictly for immediately available parts.
   - Use `providers=["mouser", "digikey", "lcsc"]` to narrow to specific distributors.
3. **`part_compare_bom`** — Cross-check up to 30 BOM lines (`ref`, `query`, `qty`, optional `target_unit_price` and `target_currency`). Automatically computes quantity-break unit/extended pricing, MOQ warnings, stock sufficiency (`stock_ok`), target-price deltas, lifecycle risks (`Obsolete` / `EOL` / `NRND` / `Discontinued` / `Last Time Buy`), MPN-relevance-first selection, per-currency winners (`best_by_currency`), and multi-currency cost totals.

## Gateway Environment Configuration

`ToolGatewayServer` runs `kind: exec` adapters with a minimal allowlisted environment and does **not** inherit arbitrary host environment variables. Pass distributor credentials explicitly under `services.part_search.env` (using `env:` / `file:` / `dpapi:` secret references so gateway scrubbing protects them):

- **Mouser**: `MOUSER_API_KEY`
- **DigiKey**: `DIGIKEY_CLIENT_ID`, `DIGIKEY_CLIENT_SECRET` (optional: `DIGIKEY_SANDBOX`, `DIGIKEY_LOCALE_CURRENCY`, `DIGIKEY_LOCALE_SITE`)
- **LCSC**:
  - Domestic JLC Open Platform (JOP, preferred for China CNY pricing & dual-warehouse stock; ~200 calls/day quota — avoid redundant repeat queries): `JLC_APP_ID`, `JLC_ACCESS_KEY`, `JLC_SECRET_KEY` (optional: `JLC_API_BASE`, default `https://open-api.jlc.com`)
  - International Open API: `LCSC_API_KEY`, `LCSC_API_SECRET` (optional: `LCSC_CURRENCY`), or an HTTPS proxy via `LCSC_PUBLIC_ENDPOINT`
- **Timeout**: `PULSAR_PART_TIMEOUT_SEC` (default `15`)

## Working Guidelines

- **Check unconfigured and failing providers cleanly**: Distinguish `unconfigured` (missing keys), `provider_error` (all configured upstream APIs failed), and `unmatched` (APIs succeeded with zero hits). Report which distributors were queried vs skipped or failed (`provider_status`) and never invent stock or price figures.
- **Highlight sourcing risks first**: When summarizing BOM cross-checks, surface `summary.risk_items` prominently (upstream errors, out-of-stock, `Obsolete` / `NRND` lifecycle, below-MOQ quantities, over-target unit prices, and unmatched MPNs), followed by `summary.totals_by_currency`.
- **Keep currencies separate**: Never sum USD and CNY prices together; report each currency bucket from `totals_by_currency` (and `best_by_currency` when multiple currencies are available) separately.
- **Batch large BOMs**: For BOMs with more than 30 lines, split into sequential batches of at most 30 items per `part_compare_bom` call and aggregate totals per currency.
