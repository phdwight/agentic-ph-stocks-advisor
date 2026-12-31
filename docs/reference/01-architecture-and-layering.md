# 01 · Architecture & layering

Five processes, one direction of dependency. The web app never analyses; the worker never renders; every byte of market data the agents use crosses the **MCP server** — there is no in-process fallback. (Only the live price on the report page and in the portfolio task is fetched in-process.) ★ marks the freshness invariant the caching design exists to protect.

```mermaid
flowchart LR
    B[Browser<br/><small>analyse · SSE</small>] -->|claims & queues| W[web/<br/><small>flask · gunicorn</small>]
    W -->|redis · celery| K[worker<br/><small>analyse_stock</small>]
    K -->|run_analysis| G[LangGraph<br/><small>6 + 1 agents</small>]
    G -->|every tool call| M[MCP server<br/><small>ph_stocks_mcp</small>]
    M -->|fetch · fallback| S[Sources<br/><small>dragonfi · edge · tv · bsp</small>]
```

*Fig. 1 — the path every analysis follows.*

> **★ Trading-hours freshness.** Prices settle at the 15:00 Asia/Manila close, so a report generated after the close is *the* report until the next trading day's close — weekends (and, when configured, holidays) roll forward. During the 09:00–15:00 session the app shows the last report with a "market open" note instead of analysing a moving target. Concurrency is part of the same contract: the first requester wins an atomic `SET NX` claim with a pre-generated task id; everyone else attaches to that run's progress stream via an SSE snapshot. One ticker, one boundary window, at most one LLM spend.

## The layers

### `web/` — delivery boundary

Routes, passkey-first auth (emailed 6-digit code at sign-up, OAuth recovery), guest preview limited to the 5 most recently analysed tickers, per-user rate limit (5/day, atomic reserve/release), the same-ticker dedup claim, SSE progress, Celery dispatch, and PWA shell (`/manifest.webmanifest`, `/sw.js`, `/offline`).

> **Never:** analysis logic or LLM calls; the only data it fetches is the report page's live price.

### `graph/` · `agents/` — the analysis

`build_graph()`: a validation gate, then a registry-driven fan-out to six specialists, fan-in to the consolidator. Each agent resolves its own LLM from `AGENT_LLM_SPECS` (`[provider:]tier`) — the fan-out is built from `AGENT_REGISTRY`, so a new agent needs no graph rewiring, but its state key, fallback, sub-score and report section must be added too.

Graph nodes: `validate` → `price_agent` · `dividend_agent` · `movement_agent` · `valuation_agent` · `controversy_agent` · `sentiment_agent` → `consolidator` (large tier).

### `data/` — models & data plane

Pydantic models, the MCP client, and agent tools. **All fetching dispatches through the MCP server** (`MCP_SERVER_URL` is a hard requirement). `services/` holds the shared analysis logic the MCP server itself serves — one implementation, two callers.

> **Never:** DragonFi outage ≠ not-listed — symbol validation is tri-state with PSE Edge fallbacks.

### `infra/` — wiring & policy

`config.py` (env-backed `Settings`, LLM factory, singletons) · `repository*.py` (reports, users, credentials) · `email.py` (Tala-styled report & verification mail) · `trading_calendar.py` (the ★ rule) · Langfuse tracing · logging.

> Application settings are read here and only here. A few process-level knobs (Gunicorn, pool sizes, log level, MCP host/port/timeouts) are read where they are used.
