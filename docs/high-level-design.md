# PH Stocks Advisor — High-Level Design (HLD)

| | |
|---|---|
| **System** | PH Stocks Advisor — agentic AI advisor for PSE-listed stocks |
| **Document** | High-Level Design |
| **Status** | Tracks the current code; see the git history for when it last changed |
| **Repository** | `agentic-ph-stocks-advisor` |
| **Production** | https://phstockadvisor.sakayandgo.com (Docker Compose behind a Cloudflare tunnel) |

---

## 1. Purpose and scope

### 1.1 Purpose
Provide retail investors with a plain-English, multi-dimensional analysis of Philippine
Stock Exchange (PSE) stocks, concluding in a **0–100 verdict score** on a buy-decision scale
(**AVOID · DON'T BUY · WAIT · BUY · STRONG BUY**), with live progress streaming, per-trading-day
caching, user accounts, and a private portfolio advisory for elevated users.

### 1.2 In scope
Web application, background analysis pipeline, market-data acquisition layer (MCP), LLM
agent framework, persistence, authentication, admin back-office, deployment and CI/CD.

### 1.3 Out of scope
Order execution/brokerage integration, real-time tick data, mobile native apps, financial
advice compliance workflows (the product displays an informational disclaimer).

---

## 2. System overview

A user submits a ticker. The system validates it, fans out **six specialist LLM agents in
parallel** — price, dividends, price movement, valuation, controversy/risk, macro sentiment —
each grounded in deterministic data payloads fetched from market-data sources through an
**MCP (Model Context Protocol) server**. A **consolidator agent** synthesises the analyses
into a single report; a **deterministic weighted average** of six LLM-judged sub-scores
produces the verdict score. Results stream to the browser over SSE and are cached per
trading day.

**Core design principles**

| Principle | Consequence |
|---|---|
| LLMs judge, code computes | All load-bearing arithmetic (ratios, weighted score, verdict derivation) is deterministic Python |
| Agent data contract | Prompts reference only fields present in the serialised payload; facts (e.g. REIT status) are data, never inference |
| Honest degradation | Missing data → disclosed gaps excluded from the score; upstream outages → transient, retryable errors, never false negatives |
| Single choke points | Rendering invariants live in `parse_sections`; model selection in `build_chat_model`; freshness in `trading_calendar` |

---

## 3. Architecture

### 3.1 Context / container view

```
   Users (browser, mobile web)                Admins
          │  HTTPS                              │ HTTP (LAN only)
          ▼                                     ▼
   Cloudflare tunnel ──► web (Flask + gunicorn/gevent)   adminer ──► db
                              │        ▲    │
             enqueue (Celery) │        │SSE │ SQL
                              ▼        │    ▼
                          redis ◄──── worker (Celery) ──► db (PostgreSQL)
                        (broker,        │
                         locks,         │ MCP over streamable HTTP
                         pub/sub)       ▼
                                   mcp (MCPServer)
                                        │
              ┌─────────────┬───────────┼──────────────┬─────────────┐
              ▼             ▼           ▼              ▼             ▼
          DragonFi      PSE EDGE    TradingView       BSP         Tavily
          (primary     (registry,   (multi-period   (key rates,  (web
           market       OHLCV,       performance)    USD/PHP)     search)
           data)        financials,
                        fallbacks)
```

The worker also calls the LLM APIs (OpenAI, Anthropic) directly.

Seven Compose services in development: `db`, `redis`, `mcp`, `web`, `worker`, `adminer`,
`advisor` (one-shot CLI, behind the `cli` profile so a plain `up` does not start it). Production (`docker-compose.prod.yml`) runs pre-built GHCR images,
drops `advisor`, and adds an optional `cloudflared` connector (the `tunnel` profile). The
tunnel is the only *public* ingress; the host also publishes ports 5180 (web), 5181
(Adminer) and 5184 (MCP, which has no authentication), so keep those on a trusted network.

### 3.2 Component view

| Component | Technology | Responsibilities |
|---|---|---|
| Web app | Flask 3, gunicorn + gevent workers | Routing, auth (passkeys + OAuth), trading-session gating, rate limiting, same-ticker dedup, SSE relay, report rendering, holdings/portfolio API |
| Analysis worker | Celery 5 (Redis broker) | Executes `analyse_stock` / `portfolio_analyse_stock`; owns the LangGraph run; publishes progress; persists results |
| Agent framework | LangGraph + LangChain | `validate → 6-way parallel fan-out → consolidate` graph; typed state with reducer channels; graceful-degradation fallbacks |
| LLM layer | `langchain-openai` + `langchain-anthropic` | Provider-agnostic factory `build_chat_model([provider:]tier)`; three tiers per provider; per-agent assignment (`AGENT_LLM_SPECS`) allowing mixed providers in one run |
| MCP server | `MCPServer` from the `mcp` SDK (streamable HTTP) | Sole data path for the agents; exposes `validate_symbol`, six per-dimension `get_*` tools and `get_bsp_rates`; typed error marker protocol for not-found |
| Data layer | requests + scrapers | Services (one per dimension) orchestrating clients: DragonFi (primary), PSE EDGE ×3 (registry/OHLCV/dividends/financials — also outage fallback), TradingView, BSP, Tavily |
| Persistence | PostgreSQL (prod) / SQLite (dev, CLI) | Repository ABC + two implementations; idempotent migrations at startup |
| Admin | Adminer (stock `adminer:latest` container, LAN-only) | Direct SQL access with the Postgres credentials: user-type promotion, passkey credential revocation, report inspection |
| Frontend | Jinja2 + vanilla JS | Tala design system (token-driven CSS); SSE client with polling fallback; WebAuthn ceremonies; report visual decoration |
| Observability | Langfuse (optional), structured logging, `/healthz` | LLM tracing; Docker/uptime probes |

### 3.3 Key architectural decisions (ADR summary)

| Decision | Rationale |
|---|---|
| MCP as the agents' only data path | One network boundary to mock/trace; services reusable by CLI, web, and any future MCP consumer |
| Verdict = deterministic weighted score, binary derived | Meter/labels/chips can never contradict; tuning via env weights + prompt rubrics, no retraining |
| Same-ticker dedup via Redis `SET NX` + pre-generated task id | Identical concurrent requests cost one LLM run; joiners stream the winner's progress |
| Trading-calendar freshness (3 PM PHT close, weekend roll-back) | Nothing changes between close and next open; Friday's report serves the whole weekend |
| Graceful degradation with `data_gaps` channel | A dividend-less stock or one broken source yields an honest partial report, not a failure |
| PSE EDGE fallbacks (validation, price, financials, REIT registry) | Survives total outage of the primary vendor, proven live during the 2026-07-23 DragonFi HTTP-515 incident |
| Passkeys primary, OAuth as recovery | Passwordless with no account prerequisite; lost device ≠ lockout |
| Content-hash static asset versioning | Cache-busting independent of release cadence (the app version bumps when a merge to `main` rebuilds the image) |

---

## 4. Data design

### 4.1 Storage schema (both backends, idempotent migrations)

| Table | Purpose | Notable columns |
|---|---|---|
| `reports` | One row per completed analysis (shared across users) | `symbol`, `verdict` (binary, legacy-compatible), `score` (0–100, nullable for pre-scoring rows), `summary`, six `*_section` texts, `movement_monthly_prices` and `warnings` (JSON), `created_at` |
| `users` | Account registry (passkey + OAuth) | `oid` (PK; `passkey:<uuid>`, `email:<uuid>` or provider subject), `email`, `provider`, `user_type` (0 normal / 1 elevated), `disclaimer_version`, `disclaimer_accepted_at`, `tid`, `email_verified` (what the identity provider last said), login timestamps |
| `webauthn_credentials` | Passkey public keys | `credential_id`, `user_oid`, `public_key` (public material only), `sign_count`, `transports`, `aaguid` |
| `user_symbols` | Per-user analysed-ticker history (drives sidebar) | `user_id` (email), `symbol`, timestamps |
| `holdings` | Elevated users' positions | `user_id`, `symbol`, `shares`, `avg_cost` |
| `portfolio_reports` | Private portfolio advisories | `user_id`, `symbol`, `shares`, `avg_cost`, `analysis`, `base_report_id` |
| `user_llm_keys` | Customers' own LLM keys (BYOK) | `user_id`, `provider`, `encrypted_key`, `key_hint` |
| `user_llm_preferences` | Which saved key a user runs on | `user_id`, `active_provider` |

### 4.2 Redis keyspace

| Key pattern | Purpose | Lifetime |
|---|---|---|
| `analysis:inflight:<SYMBOL>` (BYOK runs: a scope that adds user and provider) | Same-ticker dedup lock (value = task id) | 10 min TTL + eager clear |
| `analysis:task:<task_id>` | Reverse mapping for cancellation | 10 min TTL |
| `analysis:state:<task_id>` | Latest progress event, replayed to late joiners | 15 min TTL |
| `analysis:progress:<task_id>` | Pub/Sub channel for live progress events | — |
| `ratelimit:analyse:<user>:<day>` | Daily analysis counter (atomic Lua reserve/release) | Until the next 3 PM PHT, every calendar day |
| `portfolio:inflight:<user>:<symbol>` | Portfolio-run lock, also used to resume after a page refresh | 10 min TTL + eager clear |
| `portfolio:chain:<base-task-id>` | Portfolio run waiting on a base run, so cancelling one releases the other | 10 min TTL |
| `auth:active_session:*`, `auth:revoked_sid:*` | Single active session per user | Session lifetime / 24 h |
| `auth:login_code:{used,attempts,cooldown}:*`, `auth:signup_code:cooldown:*` | Emailed-code replay, brute-force and resend guards | Minutes |
| `ratelimit:llm_key_verify:*` | Throttle on verifying customer API keys | 10 min TTL |

### 4.3 Domain model (Pydantic)

Payload models per dimension (`StockPrice`, `DividendInfo` — incl. NI-based `payout_ratio`
and cash-based `fcf_payout_ratio` —, `PriceMovement`, `FairValueEstimate` (+`is_reit`),
`ControversyInfo`, `SentimentInfo` (+`bsp_rate`, `is_reit`)); agent wrappers
(`*Analysis = data + prose`); `AdvisorState` (consolidator input incl. `data_gaps`);
`ConsolidationResponse` (structured LLM output: verdict claim, summary, six optional
sub-scores); `FinalReport`; and `SCORE_BANDS`/`score_band()` mapping scores to display bands.

---

## 5. Interface design

### 5.1 Public HTTP interface (selected)

| Endpoint | Method | Purpose |
|---|---|---|
| `/` | GET | Landing page — shows user's analysed stocks when signed in, or the 5 most recently analysed tickers for guests |
| `/analyse` | POST | Start/join/cache-hit an analysis (guests limited to cached hits in the recent 5; `401 login_required` otherwise) |
| `/stream/<task_id>` | GET (SSE) | Live progress: snapshot replay + step events + terminal event (authenticated) |
| `/status/<task_id>` | GET | Polling fallback; terminal payload includes `verdict`, `score`, `report_id` (authenticated) |
| `/report/<symbol>`, `/report-by-id/<id>` | GET | Rendered report (guests allowed only for the 5 most recently analysed tickers; redirects to `/auth/login` otherwise) |
| `/cancel/<task_id>` | POST | Cancel a running analysis (authenticated) |
| `/history/<symbol>` | GET | Prior reports with band chips (same recent-5 guest gate) |
| `/auth/passkey/*` | POST/GET | WebAuthn register/login (begin/complete), OTP verification, list/delete |
| `/auth/*` | GET/POST | Login page (`login_prompt` banner), OAuth recovery (Entra ID, Google), logout |
| `/api/holdings/<symbol>` | GET/POST/DELETE | Elevated: position CRUD |
| `/api/portfolio-analyse/<symbol>`, `/api/portfolio-report/<symbol>` | POST/GET | Elevated: advisory run + fetch |
| `/api/llm-keys`, `/api/llm-keys/preference`, `/api/llm-keys/<provider>` | GET/POST, PUT, DELETE | Customer LLM keys (BYOK) |
| `/manifest.webmanifest`, `/sw.js`, `/offline` | GET | Public PWA manifest, root-scoped service worker, and offline fallback page |
| `/healthz`, `/version`, `/disclaimer` | GET | Public liveness (DB + Redis checks), build version, and terms-of-use |

### 5.2 MCP tool interface

`validate_symbol`, `get_stock_price`, `get_dividend_info`, `get_price_movement`,
`get_fair_value`, `get_controversy_info`, `get_sentiment_info` — all keyed by
`symbol` — and `get_bsp_rates`, which takes no argument; typed payloads returned as structured content; not-found signalled by a
`SymbolNotFoundError:` message marker that the client re-raises as a typed exception
(marker matched anywhere in the message — the MCP framework wraps tool errors).

### 5.3 External interfaces

| Provider | Interface | Role |
|---|---|---|
| DragonFi | REST (`api.dragonfi.ph/api/v2`) | Primary: profiles, listing universe, valuation multiples, financial trends |
| PSE EDGE | AJAX endpoints + HTML scraping | Authoritative registry (autocomplete), OHLCV, dividend declarations, stockData snapshot, audited annual financials, REIT identification — validation/price/financials fallback |
| TradingView | Scanner API | Multi-period performance/volatility |
| BSP | HTTPS (`www.bsp.gov.ph`) | Official key interest rates and the USD/PHP reference rate |
| Tavily | Search API | News enrichment, global events, supplementary policy-rate news |
| OpenAI / Anthropic | LangChain chat APIs | Per-agent LLMs (three tiers per provider) |

---

## 6. Technology stack

Python ≥ 3.14 · Flask 3 · Celery 5 + Redis 8 · PostgreSQL /
SQLite · LangGraph 1.x + LangChain 1.x · `langchain-openai` / `langchain-anthropic` ·
`mcp` SDK 2.x (`MCPServer`) · webauthn 3 + MSAL + Google OAuth · gunicorn + gevent ·
Jinja2 + vanilla JS (no frontend framework) · fpdf2 (PDF export) · Langfuse (optional
tracing) · pytest / ruff / pyright · uv (dependency compilation) · Docker Compose ·
GitHub Actions + GHCR · Cloudflare tunnel.

---

## 7. Security design

- **Authentication:** WebAuthn passkeys primary (open self-signup, email-first, address
  ownership proven by an emailed 6-digit code — the newest two codes stay valid so a
  resend never strands the email being read); existing accounts without a usable passkey
  get a single-use sign-in code valid for 1 minute. One active session per user, whichever sign-in method is used: a new
  sign-in revokes the previous one;
  server verifies against the **configured** RP ID/origin, never request headers (safe
  behind the tunnel). OAuth (Entra ID, Google) retained as recovery. Session cookies via
  Flask-Session (Redis-backed in prod).
- **Enumeration trade-off:** the email-first login flow deliberately tells a visitor whether
  an address has an account (so that new users are guided to sign up). Sending codes is
  limited to one per address per minute; other registration/login failures share generic
  messages.
- **Account-takeover guard:** anonymous callers can never attach a passkey to an existing
  email; adding devices requires an authenticated session.
- **Authorisation:** unauthenticated visitors (when auth is enabled) may browse `/` and view
  reports/history only for the **5 most recently analysed stocks** (`_ANON_RECENT_LIMIT = 5`);
  searching or requesting any ticker outside the recent 5 (even if previously analysed) or
  dispatching a new analysis requires sign-in and redirects back (`session["next_url"]`) upon
  completion. Once signed in, `user_type` gates elevated features (unlimited runs,
  portfolio advisory); admins promote via the back-office; login upserts never
  overwrite `user_type`.
- **CSRF:** token in session + `X-CSRFToken` header on state-changing JS calls.
- **Secrets:** environment-injected at runtime; never baked into images; compose forwards an
  explicit allowlist; an analysis fails with a clear
  message when the *selected* LLM provider's key is absent, and the app refuses to start
  with sign-in enabled and a missing or published placeholder `FLASK_SECRET_KEY`.
- **Customer API keys (BYOK):** encrypted at rest (Fernet, HKDF-derived key), shown only as
  masked hints, and used only for that customer's runs.
- **Data stored:** passkey **public** keys only; no passwords anywhere; reports are shared,
  authenticated home/sidebar history is scoped by `user_symbols` (with guest access capped to
  the global recent 5), and portfolio data is private per user.

---

## 8. Performance and scalability

- **Caching:** per-trading-day report cache (freshness = last 3 PM PHT close, weekend
  roll-back); no analyses during market hours; process-lifetime caches for stable lookups
  (listing universe — non-empty only, EDGE cmpy-ids, REIT registry answers).
- **Cost control:** same-ticker dedup collapses concurrent demand to one LLM run; per-user
  daily rate limits (atomic Lua reserve); per-agent LLM tiers put cheap models on
  specialists and strong models on consolidation.
- **Concurrency:** gevent web workers stream many SSE connections cheaply; Celery
  parallelism scales analysis throughput horizontally (`docker compose up -d --scale
  worker=N`); the six specialists execute as a parallel LangGraph fan-out within a run.
- **Frontend:** content-hashed static assets (immutable-cache friendly, CDN-safe).

## 9. Reliability and resilience

- **Vendor outage:** validated live — with DragonFi fully down, ticker validation, price,
  valuation (audited EPS/BVPS Graham estimate), income trends, declared dividends, and REIT
  status all continue via PSE EDGE; remaining gaps are disclosed, scores renormalise.
- **Failure semantics:** transient vs definitive errors are distinct types end-to-end;
  empty upstream caches are never pinned; the systemic-failure guard aborts rather than
  fabricates when *all* dimensions fail or no current price can be fetched for a stock that is
  not suspended; all dedup/rate-limit claims are released on every
  failure path; inflight locks carry TTLs.
- **Idempotent operations:** schema migrations, lock cleanup, and SSE snapshot replay all
  tolerate retries and restarts.

## 10. Observability

`/healthz` (DB + Redis) drives container healthchecks and uptime probes; structured logs
per service; optional Langfuse tracing wraps every LLM call with per-run metadata; Celery
task-level logging records verdict/score/report id per analysis; an optional OpenTelemetry
overlay (collector + Jaeger + Prometheus + Grafana) exists for deep dives.

## 11. Deployment and CI/CD

- **Environments:** local dev (Compose, hot SQLite optional), production (Compose from GHCR
  images, optionally with cloudflared; only the tunnel is public).
- **Pipeline:** `develop` → CI (ruff, pyright, unit + integration tests) → merge-commit-only
  promotion to `main` → path-gated multi-arch image builds (app image rebuilds only when its
  build inputs change) → GHCR push → optional Azure/SSH deploys.
- **Versioning:** fully automatic and **tag-driven** — every merge to `main` that rebuilds the
  app image mints an annotated `vX.Y.Z` tag (patch+1, floored by the committed
  `pyproject.toml` version), bakes it into the build, tags the image `latest` + `X.Y.Z`, and
  verifies the published artifact reports that version. App version, git tag, and GHCR image tag
  cannot drift (images the Azure job builds itself report the `pyproject.toml` version); `GET /version` reports the running build. Static-asset cache keys remain
  content hashes, independent of version.
- **Dependency locking:** `uv pip compile --extra=postgres` produces `requirements.txt`
  (the `postgres` extra carries psycopg2 and is mandatory).

## 12. Constraints, assumptions, risks

| Item | Type | Notes |
|---|---|---|
| PSE EDGE scraping | Risk | HTML/label changes break fallback parsers; mitigated by fixture-pinned tests and honest-gap degradation |
| EDGE autocomplete omits preferred shares | Constraint | An EDGE no-match is never treated as definitive; definitive rejection requires the DragonFi universe |
| DragonFi single primary vendor | Risk (mitigated) | EDGE fallbacks cover validation/price/financials/REIT; dividend yield/payout still DragonFi-only |
| LLM output variability | Risk | Structured output + deterministic scoring + render-time section filtering bound the blast radius |
| PSE holiday calendar | Assumption | Freshness handles weekends; exchange holidays are a manual `NON_TRADING_DATES` list (currently empty) |
| Single-region deployment | Constraint | One production host behind a tunnel; DB backups/DR are operational concerns outside this design |

## 13. Future considerations (recorded backlog)

True FFO via depreciation data (real 17-Q parsing), a DDM discount rate built on the
official BSP rates that the sentiment service already fetches, property-level REIT
fundamentals (occupancy/WALE/tenant mix), account linking across auth providers
(email-collision edge), and PSE holiday calendar population.
