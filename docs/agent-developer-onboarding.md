# PH Stocks Advisor — Agent Developer Onboarding

**Audience:** a developer or architect joining the project who needs to understand how the
multi-agent analysis framework is built, how its parts talk to each other, and exactly what
happens — class by class, function by function — when a user asks for a stock analysis.

**Scope:** architecture and execution flow. This is not an API reference (see the README's
endpoint and environment tables) and it deliberately avoids line-by-line code narration.

---

## 1. What this system is

PH Stocks Advisor analyses Philippine Stock Exchange (PSE) tickers with a **LangGraph
multi-agent pipeline**: six specialist LLM agents analyse one dimension each (price,
dividends, movement, valuation, controversy, sentiment) in parallel, and a **consolidator
agent** synthesises them into a single report with a **0–100 verdict score** rendered on an
AVOID → WAIT → BUY scale. Reports are cached per trading day, streamed live to the browser,
and persisted for history.

Three design commitments shape almost every module:

1. **LLMs judge, code computes.** Every number that matters (payout ratios, weighted verdict
   score, fair-value inputs) is computed deterministically in Python and handed to the LLM.
   The LLM writes prose and per-dimension sub-scores against explicit rubrics; it never does
   arithmetic the app depends on.
2. **Agents only see what the payload carries.** Prompts may only reference fields that exist
   on the Pydantic model serialised into them (the *agent data contract*). Facts like REIT
   status are always data, never LLM inference.
3. **Degrade honestly.** A missing data source becomes a disclosed "DATA UNAVAILABLE" gap
   that is excluded from the score — never a fabricated number, a false rejection, or a
   crashed task.

---

## 2. General architecture

### 2.1 Runtime topology (Docker Compose services)

```
                                 ┌──────────────────────────────────────────────┐
                                 │                   Browser                    │
                                 │  Jinja templates + vanilla JS (app.js,      │
                                 │  pwa.js, portfolio.js, passkey.js, …)       │
                                 └───────▲──────────────────────▲──────────────┘
                                         │ HTTP                 │ SSE (/stream/<task_id>)
┌───────────────┐                ┌───────┴──────────────────────┴──────────────┐
│   adminer     │                │                 web (Flask)                  │
│  (Adminer,    │                │  ph_stocks_advisor.web.app — routes, auth,  │
│   stock       │                │  dedup claim, rate limit, SSE relay         │
│   container)  │                └──┬───────────────┬──────────────┬───────────┘
└──────┬────────┘                   │ apply_async   │ pub/sub +    │ SQL
       │ SQL                        ▼               │ locks        ▼
       │                     ┌────────────┐         ▼        ┌────────────┐
       │                     │   worker   │   ┌──────────┐   │  db        │
       └────────────────────►│  (Celery)  │◄──┤  redis   │   │ (Postgres, │
                             │ tasks.py   │   │ broker + │   │  SQLite in │
                             └──────┬─────┘   │ locks +  │   │  dev/CLI)  │
                                    │         │ pub/sub  │   └─────▲──────┘
                     LangGraph      │         └──────────┘         │
                     run_analysis   │                              │ repo.save()
                                    ▼                              │
                             ┌─────────────────────────────────────┴───┐
                             │           MCP server (mcp)              │
                             │  ph_stocks_mcp.server — MCPServer over  │
                             │  streamable HTTP; the agents' data path │
                             └──────┬──────────┬──────────┬────────────┘
                                    ▼          ▼          ▼
                              DragonFi     PSE EDGE   TradingView / BSP / Tavily
                              (primary)   (fallback,   (movement extras / key
                                           OHLCV,       rates / web search)
                                           registry)
```

The seventh compose service, `advisor`, is a one-shot CLI container (behind the `cli`
profile, so a plain `docker compose up` does not start it) that runs
`ph-advisor <SYMBOL>` against the same stack — useful for smoke-testing the pipeline
without the web UI.

### 2.2 Package layout and responsibilities

| Package | Responsibility | Key modules |
|---|---|---|
| `ph_stocks_advisor/graph/` | LangGraph orchestration | `workflow.py` — state schema, node factories, `run_analysis()` |
| `ph_stocks_advisor/agents/` | LLM agents + prompts | `specialists.py` (6 agents), `consolidator.py`, `portfolio.py`, `messages.py`, `prompts.py` |
| `ph_stocks_advisor/data/` | Data acquisition | `tools.py` (façade), `mcp_client.py`, `models.py` (Pydantic), `services/*`, `clients/*` |
| `ph_stocks_mcp/` | MCP server | `server.py` — `MCPServer` tool definitions wrapping the services |
| `ph_stocks_advisor/infra/` | Cross-cutting infra | `config.py` (Settings + LLM factory), `repository*.py` (persistence), `trading_calendar.py`, `user_keys.py` (BYOK), `llm_errors.py`, `email.py`, `tracing.py` (Langfuse) |
| `ph_stocks_advisor/web/` | Web app + async plumbing | `app.py` (factory, CLI), `analysis_routes.py`, `portfolio_routes.py`, `llm_keys_routes.py`, `meta_routes.py`, `runtime.py` (locks, route dependencies), `tasks.py` (Celery), `progress.py` (SSE), `rate_limit.py`, `auth.py`, `passkey.py`, `session_guard.py`, templates + static JS |
| `ph_stocks_advisor/export/` | Report rendering/export | `formatter.py` (`parse_sections`, `inspect_report_sections`), `html.py`, `pdf.py` |
| _(none — back-office)_ | Back-office | Adminer (stock image in docker-compose, no source in this repo) for direct DB access (users, passkeys, reports) |

### 2.3 How the components communicate

- **Browser ↔ web:** ordinary HTTP for pages and JSON APIs; **Server-Sent Events** on
  `/stream/<task_id>` for live progress (with `/status/<task_id>` polling as fallback).
- **web ↔ worker:** never direct. The web process enqueues a Celery task
  (`analyse_stock.apply_async(..., task_id=...)`) on the Redis broker; results and progress
  come back through Redis, not through return values.
- **worker ↔ web (progress):** the worker's graph nodes call
  `web.progress.publish_progress(task_id, step, ...)`, which writes a JSON event to a Redis
  **pub/sub channel** *and* stores a **state snapshot** key. The web SSE endpoint
  (`subscribe_progress`) replays the snapshot to late joiners, then streams live events —
  this is what lets a second browser "join" an in-flight analysis mid-run.
- **Agents ↔ market data:** all of an analysis's data fetching goes through the **MCP server**. The
  façade `data/tools.py` exposes `validate_symbol`, `fetch_stock_price`, `fetch_dividend_info`,
  `fetch_price_movement`, `fetch_fair_value`, `fetch_controversy_info`, `fetch_sentiment_info`,
  `fetch_bsp_rates`; each dispatches through `data/mcp_client.py` (a synchronous wrapper that owns a background
  asyncio session, rebuilds it on transport failure, and translates the server's
  `SymbolNotFoundError:` marker back into a typed exception). There is **no in-process
  fallback** — an unset `MCP_SERVER_URL` is a hard configuration error. (The one
  exception is the live price on the report page and in the portfolio task, which call
  `services/price.py` directly.)
- **web/worker ↔ database:** through `infra.repository.AbstractReportRepository`, with
  `repository_sqlite.py` and `repository_postgres.py` implementations selected by
  `Settings.db_backend`. Both run **idempotent schema migrations** at `initialize()`.
- **Coordination state (Redis keys):** `analysis:inflight:<SYMBOL>` (same-ticker dedup lock,
  `SET NX`), `analysis:task:<task_id>` (reverse mapping for cancel),
  `ratelimit:analyse:<user>:<day>` counters (atomic Lua reserve/release in
  `web/rate_limit.py`), `analysis:state:<task_id>` (SSE snapshot) with the
  `analysis:progress:<task_id>` channel, `portfolio:inflight:<user>:<symbol>` and
  `portfolio:chain:<task_id>`. The high-level design lists the auth keys too.

### 2.4 The LLM layer (provider-agnostic, per-agent)

`infra/config.py` owns model selection:

- `build_chat_model(spec)` turns a **`[provider:]tier`** string (provider ∈
  `openai | anthropic`, tier ∈ `large | medium | small`) into a LangChain `BaseChatModel` —
  `ChatOpenAI` (temperature only when `OPENAI_SEND_TEMPERATURE=true`) or `ChatAnthropic` (with `max_tokens`, deliberately **no**
  temperature: current Claude models reject one). Six env vars
  (`{OPENAI,ANTHROPIC}_MODEL_{LARGE,MEDIUM,SMALL}`) define what each tier means.
- `AGENT_LLM_SPECS` maps every agent (`price_agent` … `sentiment_agent`, `consolidator`,
  `portfolio`) to a spec, overridable per agent via `LLM_<AGENT>` env vars. Different agents
  can use different providers **in the same run** (e.g. consolidator on `anthropic:large`,
  specialists on `openai:small`).
- `get_agent_llm(name)` resolves an agent's model; `get_llm()`/`get_mini_llm()` survive as
  back-compat shims.

Because everything downstream depends only on `BaseChatModel`, agents never know or care
which provider is active (Liskov substitution in practice).

---

## 3. Execution walkthrough: one analysis, end to end

The scenario: an authenticated user types **AREIT** and clicks *Analyse*.

### Step 0 — Gatekeeping in the web tier

`POST /analyse` lands in the `analyse` route of `ph_stocks_advisor/web/analysis_routes.py`:

1. **Identity & guest recent-5 gate:** `auth.get_current_user()` supplies `{oid, email, user_type}`
   (populated at login by `web/passkey.py` or `web/auth.py`), or `None` for unauthenticated
   visitors when `auth_enabled` is true. Unauthenticated callers can only open cached reports for
   tickers in the **5 most recently analysed stocks** (`_is_recent_public_symbol` via
   `list_recent_symbols(limit=5)`); searching an older already-analysed ticker (`#6+`) or an
   unanalysed symbol stores `session["next_url"]` + `session["login_prompt"]` and returns `401`
   (`status="login_required"`, redirecting the browser to `/auth/login`). Direct GET routes
   (`/report/<symbol>`, `/history/<symbol>`, `/report-by-id/<id>`) enforce the same recent-5 check.
2. **Trading-session gate:** helpers delegating to `infra.trading_calendar` decide freshness.
   A report is *fresh* if created after `last_trading_close()` (the most recent trading-day
   3:00 PM PHT close; weekends roll back to Friday). During market hours
   (`is_market_open()`), no new run starts — the newest report is served with a
   "refreshes after close" note.
3. **Cache check:** `repository.get_latest_by_symbol(symbol)` — a fresh report short-circuits
   to `{"status": "cached", "report_id": ...}`.
4. **Join if one is running:** `analysis:inflight:AREIT` already holds a task id → respond
   `{"status": "joined", "task_id": <that id>}` so this browser streams that run's progress;
   joining costs no quota. Runs on a customer's own API key use a lock scoped to that user
   and provider instead.
5. **Rate limit:** otherwise `rate_limit.reserve(redis, user_id, limit)` atomically takes a
   slot in the per-user daily counter (Lua script; elevated and BYOK users bypass it). A
   refused request never touches the lock, so nobody can join a task that is not dispatched.
6. **Claim and dispatch:** the route pre-generates a task id and attempts
   `redis.set("analysis:inflight:AREIT", task_id, nx=True, ex=600)`, then calls
   `analyse_stock.apply_async(args=[symbol], kwargs={"user_id": ...}, task_id=task_id)` —
   dispatching under the *same* pre-generated id is what makes joining race-free. Losing
   the claim to a simultaneous request gives the quota slot back and joins the winner.

### Step 1 — The browser attaches to the stream

`static/app.js` receives `started`/`joined` and opens `EventSource("/stream/<task_id>")`.
The web SSE generator `progress.subscribe_progress(task_id)` first emits the stored snapshot
(so late joiners see the current step immediately), then relays pub/sub events. A polling
fallback hits `/status/<task_id>`, which reads the Celery `AsyncResult` and, on success,
returns `verdict`, `score`, and `report_id`.

### Step 2 — The worker starts the graph

`web/tasks.py :: analyse_stock` (Celery task, `bind=True`) wraps everything in
try/except/finally:

- calls `graph.workflow.run_analysis(symbol, task_id=..., user_id=...)`;
- on success saves and publishes (step 5 below);
- a failed run gives its quota slot back;
- `finally:` calls `_clear_inflight_lock(...)`, which deletes the dedup lock only while this
  task still owns it, so an expired run cannot release its successor's lock.

`run_analysis` builds the graph via `_build_graph_impl`:

- resolves the consolidator LLM (`get_llm()`) and, per specialist node, its own model via
  `get_agent_llm(node_name)` — unless a test injected `mini_llm`, which overrides all six;
- assembles a `StateGraph(GraphState)` with the topology
  `validate → [6 specialists in parallel] → consolidator`;
- attaches Langfuse tracing config (`infra.tracing.build_langfuse_config`) when keys are set.

`GraphState` (a `TypedDict`) is worth understanding — it encodes the concurrency rules:

- `error: Annotated[str | None, _keep_first_error]` — a **reducer** channel, because six
  parallel nodes may fail in the same superstep; the first error wins deterministically.
- `data_gaps: Annotated[list[str], operator.add]` — parallel-safe accumulation of dimensions
  that produced no real data.
- one typed slot per analysis (`price_analysis: PriceAnalysis | None`, …) so fan-out nodes
  write disjoint keys.

### Step 3 — Validation

`_make_validate_node` publishes `STEP_VALIDATING`, then calls the façade's
`validate_symbol`. Behind MCP, `clients/dragonfi.py :: validate_pse_symbol` runs a three-source check:

1. DragonFi's full listing universe (`_fetch_all_stock_codes`, cached only when non-empty —
   an empty result is never pinned);
2. the DragonFi profile probe (covers preferred shares and fresh IPOs);
3. **PSE EDGE's own registry** (`pse_edge.symbol_exists`, tri-state) as independent fallback.

The error semantics are strict: a definitive `SymbolNotFoundError` requires the DragonFi
universe to be loaded; if no source can answer, `SymbolValidationUnavailableError` produces
a *"temporarily unavailable, try again"* — an upstream outage is never reported as "not
listed". The validate node catches `SymbolNotFoundError` into the state's `error` channel
and any other exception into a clean retryable error; nothing crashes the Celery task.

### Step 4 — Parallel specialists

For each `AGENT_REGISTRY` entry `(node_name, state_key, agent_class)`,
`_make_specialist_node` produces a node that:

1. short-circuits if `state["error"]` is set (validation failed);
2. calls `agent.fetch(symbol)`, then `agent.analyze(symbol, data)` — e.g. for `DividendAgent`:
   - `fetch` gets `DividendInfo` via `fetch_dividend_info` (MCP → `services/dividend.py`), which
     computes the NI-based `payout_ratio` **and** the cash-based `fcf_payout_ratio`
     (dividends ÷ latest FCF) deterministically, plus PSE EDGE declared-dividend
     announcements;
   - `fetch` raises `EmptyAgentDataError` if the payload is genuinely empty
     (`_is_empty_dividend_info`);
   - `analyze` formats `DIVIDEND_ANALYSIS_PROMPT` with `data.model_dump_json()` and invokes
     the LLM for a prose analysis;
3. on `EmptyAgentDataError` or a failed fetch, **does not abort**: it substitutes
   `_fallback_analysis(state_key, symbol, transient=...)` — a placeholder whose text starts
   with `DATA UNAVAILABLE` — and appends the dimension to `data_gaps`. If only the LLM
   narration fails, the fetched data is kept. An LLM key or quota error is different: it
   would hit every agent, so it ends the run with a readable message;
4. publishes `STEP_AGENTS` with the agent name so the UI shows "Running agents".

The other five specialists follow the same shape with their own service payloads:
`StockPrice` (with EDGE stockData snapshot fallback), `PriceMovement` (EDGE OHLCV +
TradingView + candlestick heuristics), `FairValueEstimate` (Graham-number inputs, EDGE
audited-financials fallback, explicit `is_reit`), `ControversyInfo` (spike detection + news),
`SentimentInfo` (Tavily global events, official BSP key rates and USD/PHP, BSP news search, sector).

### Step 5 — Consolidation and scoring

`_make_consolidate_node`:

1. skips entirely on upstream `error`;
2. aborts with a clean error if **every** dimension is in `data_gaps` (systemic-failure
   guard — nothing real to consolidate), or if no current price was retrieved for a stock
   that is not suspended (no verdict is given without a price);
3. builds the Pydantic `AdvisorState` (the six analyses + sorted `data_gaps`) and calls
   `ConsolidatorAgent.run`.

`ConsolidatorAgent` does the heart of the product:

- formats `CONSOLIDATION_PROMPT` (structure rules, REIT context, MISSING-DATA rules,
  precision-matches-confidence rules, per-dimension scoring rubric);
- invokes `llm.with_structured_output(ConsolidationResponse)` — the typed response carries
  the summary, a binary verdict claim, and six optional 0–100 sub-scores;
- **force-nulls** sub-scores for gap dimensions (`_GAP_SCORE_FIELDS`) so the LLM cannot score
  missing data;
- computes `_weighted_score` — a weighted average using env-tunable `SCORE_WEIGHT_*`
  settings, renormalised over present dimensions;
- **derives** the binary verdict from the score (`score >= buy_score_threshold → BUY`),
  overriding the LLM's claim so the meter, band label, and chips can never contradict;
- falls back to regex verdict extraction, with a fixed score of 75 (BUY) or 25 (NOT BUY),
  when structured output is unsupported or fails;
- caps the score at 15 and forces NOT BUY for a suspended stock.

The returned `FinalReport` carries symbol, verdict, `score`, the consolidated summary, and
the six section texts.

### Step 6 — Persistence and completion

Back in `tasks.analyse_stock`: `ReportRecord.from_final_report(report)` → `repo.save()`,
then the terminal
event `publish_progress(task_id, STEP_SAVING, done=True, verdict=..., score=...,
report_id=...)`. The
`finally` block clears the inflight lock. The SSE terminal event reaches every attached
browser; `app.js` marks the tracker row complete, with a *View* link to `/report/<symbol>`.
The requesting user also gets the result by email. (The per-user sidebar entry is written
earlier, by the web route through `repo.add_user_symbol`.)

### Step 7 — Rendering

The `report` route in `web/analysis_routes.py`:

- maps `record.score` through `models.score_band` (80/60/40/20 bounds →
  STRONG BUY / BUY / WAIT / DON'T BUY / AVOID) and positions the meter marker at `score%`;
- `export/formatter.parse_sections(summary)` splits the summary into `(title, body)` cards
  and enforces display invariants at this single choke point: standalone verdict lines are
  stripped, verdict-labelled sections are retitled "Why This Verdict", document-title
  headings and empty-bodied sections are dropped (these render-time rules also repair
  already-cached reports);
- the Jinja template renders the verdict panel (word + band-coloured score + red→green
  meter), the metric table, and agent cards; `report-viz.js` decorates inline ↑/↓
  percentages; chips elsewhere (sidebar/marquee/history) come from the shared
  `verdict_chip` Jinja global and its JS mirror `bandChip`.

### Secondary flow: portfolio advisory (elevated users)

`POST /api/portfolio-analyse/<symbol>` (in `web/portfolio_routes.py`) requires an elevated user and a
saved `HoldingRecord`, enforces its own per-day cooldown, and either chains a base analysis
(`analyse_stock.apply_async(link=[portfolio_task])` with a pre-assigned callback task id) or
dispatches `portfolio_analyse_stock` directly. Both locks are claimed before anything is
queued, so a double click joins the running advisory. `agents/portfolio.py :: PortfolioAgent`
combines the user's cost basis and P/L with the base report to produce a private
hold/accumulate/trim advisory, stored via `repo.save_portfolio_report`.

---

## 4. Resilience model (what happens when things fail)

| Failure | Behaviour | Where |
|---|---|---|
| DragonFi fully down (real incident: HTTP 515 on every endpoint) | Validation, price, valuation, financial trends, and REIT status all fall back to PSE EDGE (registry search, stockData scrape, financial-reports scrape, name/description REIT check). Dividend yield/payout become disclosed gaps. | `clients/dragonfi.py`, `clients/pse_edge.py`, `services/*` |
| One data dimension empty (e.g. a stock that pays no dividends) | `EmptyAgentDataError` → fallback analysis + `data_gaps`; the score renormalises; the report states the gap. | `graph/workflow.py`, `agents/consolidator.py`, prompts |
| Every dimension fails, or no price can be fetched (market-data outage) | Consolidate node aborts with a clean, retryable error; nothing junk is cached. | `_make_consolidate_node` |
| LLM key invalid or out of quota | The first specialist to hit it sets the run-wide error; the user sees a readable message with API keys redacted. | `infra/llm_errors.py`, `graph/workflow.py` |
| Ambiguous listing status | Tri-state semantics: transient `SymbolValidationUnavailableError` vs definitive `SymbolNotFoundError`; EDGE-no-match alone is never definitive (its autocomplete omits preferred shares). | `validate_pse_symbol` |
| Duplicate concurrent requests | `SET NX` claim; losers join the winner's SSE stream; failure paths release the claim and the rate-limit slot. | `web/analysis_routes.py`, `web/runtime.py` |
| Worker crash mid-run | Inflight lock has a 10-minute TTL; `finally` clears it eagerly. | `web/tasks.py` |

---

## 5. Extending the system

- **New specialist agent:** add a Pydantic payload to `data/models.py`, a service +
  MCP tool, an agent class in `agents/specialists.py`, a prompt, and register one tuple in
  `AGENT_REGISTRY` (this wires the graph) and one key in `AGENT_LLM_SPECS`. Then add the
  dimension by hand to:
    - `graph/workflow.py`: `GraphState`, `_DIMENSION_LABELS`, the `_fallback_analysis`
      builders and the `AdvisorState(...)` call;
    - `data/models.py`: `AdvisorState`, `ConsolidationResponse` and `FinalReport`;
    - `agents/consolidator.py`: `_GAP_SCORE_FIELDS`, `_GAP_TITLES`, `_STATE_DIM_KEYS`, `run`
      and `_weighted_score`, plus `CONSOLIDATION_PROMPT` and a `SCORE_WEIGHT_*` setting;
    - `export/formatter.py`: `SPECIALIST_DIMENSIONS` and `classify_section_dimension`;
    - the report's `*_section` database column (`infra/repository*.py`).
- **New export format:** subclass `export.formatter.OutputFormatter` and register it.
- **New data source / fallback:** add a client under `data/clients/` and wire it in the
  relevant service; keep tri-state semantics for anything that gates user-visible rejection.
- **Prompt changes:** respect the agent data contract (only reference payload fields; state
  the negative case explicitly) and never let the model emit a verdict label into prose —
  the score pipeline owns the verdict.

## 6. Development workflow expectations

- **Tests:** `pytest -m "not integration"` must stay green; template/JS contracts (e.g.
  `#portfolio-btn[data-symbol]`, `.section-body`, chip classes) are pinned by tests —
  redesigns must update them consciously.
- **Gates:** `ruff check` + `ruff format` + `pyright` (basic mode) match CI exactly.
- **Verification culture:** UI changes are verified against the **Docker image** (the
  running container serves site-packages, not the repo — rebuild to see changes) with
  Playwright screenshots; pipeline changes get a real one-ticker run.
- **Branching:** work lands on `develop`; merge-commit-only promotion to `main`; the main
  pipeline path-gates image builds and pushes to GHCR.
- **Versioning:** fully automatic and tag-driven. Each merge to `main` that rebuilds the app
  image runs the `bump` job — `next = max(latest vX.Y.Z tag patch+1, pyproject.toml floor)` —
  pushes an annotated tag only (no commit), bakes that version into `pyproject.toml` before
  the build, tags the image `latest` + `X.Y.Z`, then verifies the published image reports the
  same version. Raise the `pyproject.toml` floor for a minor/major. `GET /version` reports the
  running build.
- **Dependency locking:** `uv pip compile --extra=postgres --upgrade -o requirements.txt
  pyproject.toml` — the `postgres` extra is mandatory or psycopg2 silently disappears.
