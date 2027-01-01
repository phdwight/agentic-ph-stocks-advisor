"""
Configuration and dependency wiring.

Single Responsibility: only manages settings and shared resources.
All user-tunable values live here as environment-variable-backed
class attributes so they can be changed via ``.env`` without touching code.
"""

from __future__ import annotations

import contextlib
import copy
import datetime as dt
import os
import re as _re
from functools import lru_cache
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from langchain_core.language_models import BaseChatModel
from langchain_core.runnables import Runnable
from langchain_openai import ChatOpenAI

from ph_stocks_advisor.infra.repository import AbstractReportRepository

load_dotenv()


UNSET_PLACEHOLDER = "NOTSET"


def _env(name: str, *fallbacks: str) -> str:
    """Read an env var, treating unset, empty/whitespace or ``NOTSET`` as absent.

    Docker Compose forwards allow-listed vars as empty strings when the host
    hasn't set them (``${VAR:-}``), and ``os.getenv`` returns that ``""``
    instead of the default. This walks ``name`` then each fallback and returns
    the first non-empty value (the last fallback is the literal default).
    ``NOTSET`` is the placeholder the Azure template stores for optional
    secrets, because a Container App secret cannot be empty.
    """
    for key in (name, *fallbacks[:-1]):
        val = os.getenv(key, "").strip()
        if val and val != UNSET_PLACEHOLDER:
            return val
    return fallbacks[-1] if fallbacks else ""


DEFAULT_FLASK_SECRET_KEY = "ph-stocks-advisor-change-me-in-production"
# Publicly known values (the code default and the one older ``.env.example``
# files shipped). Anyone can forge sessions signed with them.
PLACEHOLDER_FLASK_SECRET_KEYS = frozenset({"", DEFAULT_FLASK_SECRET_KEY, "change-me-to-a-random-secret"})


class Settings:
    """Application settings read from environment variables.

    Every attribute has a sensible default so the app runs out of the box
    with just ``OPENAI_API_KEY`` set.
    """

    # -- LLM (provider-agnostic) ------------------------------------------------
    # Two providers (openai, anthropic) × three tiers (large, medium, small).
    # ``llm_provider`` is the default provider; each agent is assigned a spec
    # ``[provider:]tier`` (see AGENT_LLM_SPECS below) so individual agents can
    # run on different providers and tiers. ``build_chat_model`` resolves a
    # spec to a concrete LangChain model.
    # NB: use ``_env`` (not ``os.getenv``) for every LLM var — Compose forwards
    # unset allow-listed vars as empty strings, which ``os.getenv`` would treat
    # as a real value and blank out the model name / provider.
    llm_provider: str = _env("LLM_PROVIDER", "openai").lower()
    llm_temperature: float = float(_env("LLM_TEMPERATURE", "OPENAI_TEMPERATURE", "0.2"))
    # Newer OpenAI models (the gpt-6 generation and the o-series reasoning
    # models) only accept the default temperature (1) and reject any
    # caller-set value with a 400. Temperature is therefore OFF for OpenAI by
    # default; set ``OPENAI_SEND_TEMPERATURE=true`` to forward
    # ``llm_temperature`` to a model that still supports it (e.g. gpt-4o).
    openai_send_temperature: bool = _env("OPENAI_SEND_TEMPERATURE", "false").lower() in ("1", "true", "yes", "on")
    # Anthropic models reject a caller-set max_tokens default of 1024 for long
    # structured output — give the consolidator ample room for full 8-section
    # REIT reports inside JSON without mid-response truncation. OpenAI ignores this.
    llm_max_tokens: int = int(_env("LLM_MAX_TOKENS", "8192"))

    openai_api_key: str = _env("OPENAI_API_KEY", "")
    anthropic_api_key: str = _env("ANTHROPIC_API_KEY", "")
    api_key_encryption_key: str = _env("API_KEY_ENCRYPTION_KEY", "")
    # When True (via Settings.with_user_llm), _resolve_spec forces every agent
    # onto llm_provider regardless of server-level provider prefixes in AGENT_LLM_SPECS.
    force_llm_provider: bool = False

    # Six model IDs. The OpenAI tiers fall back to the legacy OPENAI_MODEL /
    # OPENAI_MINI_MODEL vars so existing deployments keep their pinned models.
    openai_model_large: str = _env("OPENAI_MODEL_LARGE", "OPENAI_MODEL", "gpt-4o")
    openai_model_medium: str = _env("OPENAI_MODEL_MEDIUM", "gpt-4o-mini")
    openai_model_small: str = _env("OPENAI_MODEL_SMALL", "OPENAI_MINI_MODEL", "gpt-4o-mini")
    anthropic_model_large: str = _env("ANTHROPIC_MODEL_LARGE", "claude-opus-4-8")
    anthropic_model_medium: str = _env("ANTHROPIC_MODEL_MEDIUM", "claude-sonnet-5")
    anthropic_model_small: str = _env("ANTHROPIC_MODEL_SMALL", "claude-haiku-4-5")

    # Legacy aliases kept so any external reference still resolves.
    openai_model: str = _env("OPENAI_MODEL", "gpt-4o-mini")
    openai_mini_model: str = _env("OPENAI_MINI_MODEL", "gpt-4o-mini")
    temperature: float = float(_env("OPENAI_TEMPERATURE", "0.2"))

    # -- Tavily web search -----------------------------------------------------
    tavily_api_key: str = _env("TAVILY_API_KEY", "")
    tavily_max_results: int = int(_env("TAVILY_MAX_RESULTS", "5"))
    tavily_search_depth: str = _env("TAVILY_SEARCH_DEPTH", "basic")

    # -- Verdict score (0–100 avoid→buy scale) -----------------------------------
    # The consolidator LLM emits six per-dimension sub-scores; the final
    # score is their weighted average using these env-tunable weights
    # (normalised by their sum, so they need not add to exactly 1).
    score_weight_price: float = float(_env("SCORE_WEIGHT_PRICE", "0.15"))
    score_weight_valuation: float = float(_env("SCORE_WEIGHT_VALUATION", "0.25"))
    score_weight_dividend: float = float(_env("SCORE_WEIGHT_DIVIDEND", "0.15"))
    score_weight_movement: float = float(_env("SCORE_WEIGHT_MOVEMENT", "0.15"))
    score_weight_controversy: float = float(_env("SCORE_WEIGHT_CONTROVERSY", "0.15"))
    score_weight_sentiment: float = float(_env("SCORE_WEIGHT_SENTIMENT", "0.15"))
    # Scores at or above this threshold map to the legacy binary BUY verdict.
    buy_score_threshold: int = int(_env("BUY_SCORE_THRESHOLD", "60"))

    # -- Database --------------------------------------------------------------
    db_backend: str = _env("DB_BACKEND", "sqlite")
    sqlite_path: str = _env("SQLITE_PATH", "reports.db")
    postgres_dsn: str = _env(
        "POSTGRES_DSN",
        "postgresql://localhost:5432/ph_advisor",
    )

    # -- Redis / Celery --------------------------------------------------------
    redis_url: str = _env("REDIS_URL", "redis://localhost:6379/0")

    # -- MCP server (required) -------------------------------------------------
    # All data-fetching tools dispatch through the PH Stocks Advisor MCP
    # server. There is no in-process fallback — a missing value is a
    # hard configuration error raised by ``mcp_client.get_client()``.
    mcp_server_url: str = _env("MCP_SERVER_URL", "")

    # -- API base URLs ---------------------------------------------------------
    dragonfi_base_url: str = _env("DRAGONFI_BASE_URL", "https://api.dragonfi.ph/api/v2")
    pse_edge_base_url: str = _env("PSE_EDGE_BASE_URL", "https://edge.pse.com.ph")
    tradingview_scanner_url: str = _env(
        "TRADINGVIEW_SCANNER_URL",
        "https://scanner.tradingview.com/philippines/scan",
    )
    bsp_base_url: str = _env("BSP_BASE_URL", "https://www.bsp.gov.ph")

    # -- Timezone ---------------------------------------------------------------
    timezone: str = _env("TIMEZONE", "Asia/Manila")

    # -- Output directory (used as default base for exported files) -------------
    output_dir: str = _env("OUTPUT_DIR", "")

    # -- Microsoft Entra ID (Azure AD) -----------------------------------------
    entra_client_id: str = _env("ENTRA_CLIENT_ID", "")
    entra_client_secret: str = _env("ENTRA_CLIENT_SECRET", "")
    entra_tenant_id: str = _env("ENTRA_TENANT_ID", "common")
    entra_redirect_path: str = _env("ENTRA_REDIRECT_PATH", "/auth/callback")
    flask_secret_key: str = _env("FLASK_SECRET_KEY", DEFAULT_FLASK_SECRET_KEY)

    @property
    def entra_authority(self) -> str:
        return f"https://login.microsoftonline.com/{self.entra_tenant_id}"

    # -- Google OAuth2 ---------------------------------------------------------
    google_client_id: str = _env("GOOGLE_CLIENT_ID", "")
    google_client_secret: str = _env("GOOGLE_CLIENT_SECRET", "")
    google_redirect_path: str = _env("GOOGLE_REDIRECT_PATH", "/auth/google/callback")

    # -- Passkeys / WebAuthn ---------------------------------------------------
    # RP ID is the domain passkeys are bound to (host only, no scheme/port).
    # ORIGIN is the exact https origin used to verify ceremonies server-side
    # (never inferred from the request, for safety behind the cloudflared tunnel).
    # Dev defaults target localhost so passkeys work in a local secure context.
    # Off by default (empty RP ID). Enable locally with WEBAUTHN_RP_ID=localhost;
    # in prod set WEBAUTHN_RP_ID=phstockadvisor.sakayandgo.com and the matching origin.
    webauthn_rp_id: str = _env("WEBAUTHN_RP_ID", "")
    webauthn_rp_name: str = _env("WEBAUTHN_RP_NAME", "PH Stock Advisor AI")
    webauthn_origin: str = os.getenv("WEBAUTHN_ORIGIN", "http://localhost:5180")

    @property
    def passkey_enabled(self) -> bool:
        """True when passkey sign-in is turned on (RP ID + origin configured)."""
        return bool(self.webauthn_rp_id and self.webauthn_origin)

    @property
    def auth_enabled(self) -> bool:
        """True when at least one sign-in method is configured."""
        ms_ok = self.entra_client_id
        g_ok = self.google_client_id
        return bool(ms_ok or g_ok or self.passkey_enabled)

    @property
    def google_enabled(self) -> bool:
        return bool(self.google_client_id)

    @property
    def entra_enabled(self) -> bool:
        return bool(self.entra_client_id)

    # -- HTTP timeouts (seconds) -----------------------------------------------
    http_timeout: int = int(_env("HTTP_TIMEOUT", "15"))

    # -- Analysis thresholds ---------------------------------------------------
    # Trend classification (movement_service)
    trend_up_threshold: float = float(_env("TREND_UP_THRESHOLD", "5"))
    trend_down_threshold: float = float(_env("TREND_DOWN_THRESHOLD", "-5"))

    # Spike detection (controversy_service)
    spike_std_multiplier: float = float(_env("SPIKE_STD_MULTIPLIER", "3"))
    spike_min_abs_return: float = float(_env("SPIKE_MIN_ABS_RETURN", "0.05"))
    high_volatility_threshold: float = float(_env("HIGH_VOLATILITY_THRESHOLD", "0.03"))
    overvaluation_multiplier: float = float(_env("OVERVALUATION_MULTIPLIER", "1.3"))
    distress_multiplier: float = float(_env("DISTRESS_MULTIPLIER", "0.7"))

    # Price catalyst detection (price_service)
    catalyst_yield_threshold: float = float(_env("CATALYST_YIELD_THRESHOLD", "3.0"))
    catalyst_range_pct: float = float(_env("CATALYST_RANGE_PCT", "65"))
    catalyst_day_change_pct: float = float(_env("CATALYST_DAY_CHANGE_PCT", "0.5"))
    catalyst_near_high_pct: float = float(_env("CATALYST_NEAR_HIGH_PCT", "5"))

    # -- Rate limiting ---------------------------------------------------------
    daily_analysis_limit: int = int(_env("DAILY_ANALYSIS_LIMIT", "5"))

    # -- Transactional email (ZeptoMail) ----------------------------------------
    # No key → console sender (logs instead of sending), so dev and tests never
    # need mail credentials. ZeptoMail verifies exact domains — the from address
    # must belong to a domain verified in the ZeptoMail console.
    zeptomail_api_key: str = _env("ZEPTOMAIL_API_KEY", "")
    email_from_address: str = _env("EMAIL_FROM_ADDRESS", "customer.success@sakayandgo.com")
    # Base URL used to build absolute links in emails (report pages). Falls back
    # to the WebAuthn origin, which already names the public https origin in prod.
    app_base_url: str = _env("APP_BASE_URL", "WEBAUTHN_ORIGIN", "http://localhost:5180")

    def with_user_llm(self, provider: str, api_key: str) -> Settings:
        """Return a shallow clone of these settings pinned to a customer's key.

        Never mutates the global ``get_settings()`` singleton. Forces all
        agents onto *provider* regardless of server-level provider prefixes in
        ``AGENT_LLM_SPECS``, and blanks out the other provider's key so the
        app's own key is never used by accident.
        """
        norm_provider = (provider or "").strip().lower()
        if norm_provider not in _LLM_PROVIDERS:
            raise ValueError(f"Unknown LLM provider {norm_provider!r} (expected one of {_LLM_PROVIDERS})")
        cleaned_key = (api_key or "").strip()
        if not cleaned_key:
            raise ValueError("Customer API key must not be empty.")
        clone = copy.copy(self)
        clone.llm_provider = norm_provider
        clone.openai_api_key = cleaned_key if norm_provider == "openai" else ""
        clone.anthropic_api_key = cleaned_key if norm_provider == "anthropic" else ""
        clone.force_llm_provider = True
        return clone


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


# ---------------------------------------------------------------------------
# Redis connection pool (shared across threads / Gunicorn workers)
# ---------------------------------------------------------------------------

if TYPE_CHECKING:
    import redis as redis_lib

_redis_pool: redis_lib.ConnectionPool | None = None  # type: ignore[name-defined]
_redis_pool_raw: redis_lib.ConnectionPool | None = None  # type: ignore[name-defined]


def get_redis() -> redis_lib.Redis:  # type: ignore[name-defined]
    """Return a Redis client backed by a shared ``ConnectionPool``.

    The pool is created lazily on first call and reused thereafter,
    keeping the total number of Redis connections bounded regardless
    of how many Gunicorn threads or Flask requests are active.

    Pool size is configurable via ``REDIS_MAX_CONNECTIONS`` (default: 10).
    """
    import redis as redis_lib  # local import to avoid cost at module level

    global _redis_pool
    if _redis_pool is None:
        max_conn = int(_env("REDIS_MAX_CONNECTIONS", "10"))
        _redis_pool = redis_lib.ConnectionPool.from_url(
            get_settings().redis_url,
            max_connections=max_conn,
            decode_responses=True,
        )
    return redis_lib.Redis(connection_pool=_redis_pool)


def get_redis_raw() -> redis_lib.Redis:  # type: ignore[name-defined]
    """Return a Redis client that does **not** decode responses.

    Flask-Session (and any other consumer that stores binary / pickled
    data) must use this client.  The pool is separate from the
    ``decode_responses=True`` pool returned by :func:`get_redis`.
    """
    import redis as redis_lib

    global _redis_pool_raw
    if _redis_pool_raw is None:
        max_conn = int(_env("REDIS_MAX_CONNECTIONS", "10"))
        _redis_pool_raw = redis_lib.ConnectionPool.from_url(
            get_settings().redis_url,
            max_connections=max_conn,
            decode_responses=False,
        )
    return redis_lib.Redis(connection_pool=_redis_pool_raw)


def _parse_tz(name: str) -> dt.tzinfo:
    """Parse a timezone string into a :class:`datetime.tzinfo`.

    Supports:
    * IANA names  – ``Asia/Manila``, ``US/Eastern``, ``UTC``
    * Offset form – ``UTC+8``, ``GMT+8``, ``UTC-5``, ``GMT-05:30``
    """
    m = _re.match(r"^(?:UTC|GMT)([+-])(\d{1,2})(?::(\d{2}))?$", name, _re.IGNORECASE)
    if m:
        sign = 1 if m.group(1) == "+" else -1
        hours = int(m.group(2))
        minutes = int(m.group(3) or 0)
        return dt.timezone(dt.timedelta(hours=sign * hours, minutes=sign * minutes))
    return ZoneInfo(name)


def get_today() -> dt.date:
    """Return today's date in the user-configured timezone."""
    tz = _parse_tz(get_settings().timezone)
    return dt.datetime.now(tz=tz).date()


# Valid provider / tier tokens for an agent spec.
_LLM_PROVIDERS = ("openai", "anthropic")
_LLM_TIERS = ("large", "medium", "small")

# Default agent → spec assignment. Each value is a ``[provider:]tier`` string;
# the provider defaults to ``settings.llm_provider`` when omitted. Consolidation
# and portfolio advice want the strongest tier; the six specialists run small.
# Override any of these with the matching ``LLM_<AGENT>`` env var.
AGENT_LLM_SPECS: dict[str, str] = {
    "consolidator": _env("LLM_CONSOLIDATOR", "large"),
    "portfolio": _env("LLM_PORTFOLIO", "large"),
    "price_agent": _env("LLM_PRICE_AGENT", "small"),
    "dividend_agent": _env("LLM_DIVIDEND_AGENT", "small"),
    "movement_agent": _env("LLM_MOVEMENT_AGENT", "small"),
    "valuation_agent": _env("LLM_VALUATION_AGENT", "small"),
    "controversy_agent": _env("LLM_CONTROVERSY_AGENT", "small"),
    "sentiment_agent": _env("LLM_SENTIMENT_AGENT", "small"),
}


def _resolve_spec(spec: str, settings: Settings) -> tuple[str, str]:
    """Parse a ``[provider:]tier`` spec into ``(provider, tier)``.

    A bare tier inherits ``settings.llm_provider``. When
    ``settings.force_llm_provider`` is ``True`` (customer BYOK), any
    server-level provider prefix in *spec* is ignored and
    ``settings.llm_provider`` is used instead. Raises ``ValueError`` on an
    unknown provider or tier so a typo fails fast instead of silently picking a
    wrong model.
    """
    raw = (spec or "").strip().lower()
    if ":" in raw:
        spec_provider, tier = raw.split(":", 1)
        provider = settings.llm_provider if getattr(settings, "force_llm_provider", False) else spec_provider
    else:
        provider, tier = settings.llm_provider, raw
    if provider not in _LLM_PROVIDERS:
        raise ValueError(f"Unknown LLM provider {provider!r} (expected one of {_LLM_PROVIDERS})")
    if tier not in _LLM_TIERS:
        raise ValueError(f"Unknown LLM tier {tier!r} (expected one of {_LLM_TIERS})")
    return provider, tier


def build_chat_model(spec: str, settings: Settings | None = None) -> BaseChatModel:
    """Build a LangChain chat model from a ``[provider:]tier`` spec.

    Returns the abstract ``BaseChatModel`` so callers never depend on a
    concrete provider (Liskov Substitution Principle). Fails fast with a
    clear error when the chosen provider's API key is unset.
    """
    s = settings or get_settings()
    provider, tier = _resolve_spec(spec, s)

    force_official = bool(getattr(s, "force_llm_provider", False))
    if provider == "openai":
        if not s.openai_api_key:
            raise ValueError("OPENAI_API_KEY is required for an OpenAI LLM spec but is not set.")
        model = {"large": s.openai_model_large, "medium": s.openai_model_medium, "small": s.openai_model_small}[tier]
        # Send ``temperature`` only when explicitly enabled — the gpt-6
        # generation / o-series models reject a caller-set value with a 400
        # ("temperature does not support X; only the default (1)").
        openai_kwargs: dict[str, Any] = {"model": model, "api_key": s.openai_api_key}
        if s.openai_send_temperature:
            openai_kwargs["temperature"] = s.llm_temperature
        if force_official:
            openai_kwargs["base_url"] = "https://api.openai.com/v1"
            openai_kwargs["openai_proxy"] = None
        chat = ChatOpenAI(**openai_kwargs)
        if force_official:
            chat.openai_organization = None
            for sdk_client in (chat.root_client, chat.root_async_client):
                if sdk_client is not None:
                    sdk_client.organization = None
                    sdk_client.project = None
                    # Clear env-injected OPENAI_CUSTOM_HEADERS (which can override
                    # Authorization/Organization/Project), ambient auth markers,
                    # and server admin/webhook credentials on BYOK clients.
                    if hasattr(sdk_client, "_custom_headers"):
                        sdk_client._custom_headers = {}
                    if hasattr(sdk_client, "_ambient_authorizations"):
                        sdk_client._ambient_authorizations = frozenset()
                    if hasattr(sdk_client, "admin_api_key"):
                        sdk_client.admin_api_key = None
                    if hasattr(sdk_client, "webhook_secret"):
                        sdk_client.webhook_secret = None
        return chat

    # anthropic
    if not s.anthropic_api_key:
        raise ValueError("ANTHROPIC_API_KEY is required for an Anthropic LLM spec but is not set.")
    from langchain_anthropic import ChatAnthropic

    model = {"large": s.anthropic_model_large, "medium": s.anthropic_model_medium, "small": s.anthropic_model_small}[
        tier
    ]
    # Deliberately omit ``temperature``: current Claude models (Opus 4.8,
    # Sonnet 5, …) reject a caller-set temperature with a 400.
    anthropic_kwargs: dict[str, Any] = {
        "model": model,
        "max_tokens": s.llm_max_tokens,
        "api_key": s.anthropic_api_key,
    }
    if force_official:
        anthropic_kwargs["base_url"] = "https://api.anthropic.com"
        anthropic_kwargs["anthropic_proxy"] = None
    chat = ChatAnthropic(**anthropic_kwargs)
    if force_official:
        # Replace SDK _custom_headers wholesale so no env-injected
        # ANTHROPIC_CUSTOM_HEADERS (including malformed separators or
        # differently-cased names) can leak onto BYOK customer requests.
        default_headers = dict(chat._client_params.get("default_headers") or {})
        for sdk_client in (chat._client, chat._async_client):
            sdk_client._custom_headers = dict(default_headers)
            if hasattr(sdk_client, "webhook_key"):
                sdk_client.webhook_key = None
    return chat


def build_structured_llm(llm: BaseChatModel, schema: type) -> Runnable:
    """Wrap *llm* so it emits *schema*, using a method the provider supports.

    ``with_structured_output`` defaults to the ``function_calling`` method,
    which forces ``tool_choice`` to ``"tool"``/``"any"``. Newer Anthropic
    models reject that with a 400 (``tool_choice ... not supported for this
    model``), so Anthropic models use native ``json_schema`` structured
    outputs instead. Other providers keep their default method.

    Centralised here (where provider knowledge lives) so agents stay
    provider-agnostic — they depend on this abstraction, not on concrete
    chat-model classes (Dependency Inversion Principle).
    """
    if type(llm).__module__.split(".")[0] == "langchain_anthropic":
        return llm.with_structured_output(schema, method="json_schema")
    return llm.with_structured_output(schema)


def get_agent_llm(agent: str, settings: Settings | None = None) -> BaseChatModel:
    """Build the chat model assigned to *agent* via ``AGENT_LLM_SPECS``."""
    spec = AGENT_LLM_SPECS.get(agent, "medium")
    return build_chat_model(spec, settings)


def get_llm(settings: Settings | None = None) -> BaseChatModel:
    """Return the primary (heavy) LLM — the consolidator's assigned model.

    Back-compat shim over :func:`get_agent_llm`; used for consolidation and
    portfolio advice.
    """
    return get_agent_llm("consolidator", settings)


def get_mini_llm(settings: Settings | None = None) -> BaseChatModel:
    """Return a lighter LLM (the active provider's ``small`` tier).

    Back-compat shim; specialist nodes now resolve their own per-agent model
    via :func:`get_agent_llm`.
    """
    return build_chat_model("small", settings)


def get_email_sender(settings: Settings | None = None):
    """Return the configured :class:`~ph_stocks_advisor.infra.email.EmailSender`.

    ZeptoMail when ``ZEPTOMAIL_API_KEY`` is set, console (log-only) otherwise.
    Not cached: the sender is cheap to build and Celery prefork workers each
    get their own requests session lazily.
    """
    from ph_stocks_advisor.infra.email import build_email_sender

    s = settings or get_settings()
    return build_email_sender(s.zeptomail_api_key or None, s.email_from_address)


_repository: AbstractReportRepository | None = None


def get_repository(settings: Settings | None = None) -> AbstractReportRepository:
    """Return a **shared** repository instance (singleton).

    The repository is created and initialised once, then reused for
    every subsequent call.  This is critical for performance: the
    PostgreSQL backend maintains a ``ThreadedConnectionPool`` that
    borrows / returns connections automatically — creating a new
    repository per request would spin up a new pool each time and
    exhaust database connections under load.

    Follows the Dependency Inversion Principle: callers receive an
    abstract interface, never a concrete class.
    """
    global _repository
    if _repository is not None:
        return _repository

    s = settings or get_settings()
    backend = s.db_backend.strip().lower()
    if backend not in ("sqlite", "postgres"):
        # A typo ("postgresql") would otherwise write to a local SQLite file.
        raise ValueError(f"DB_BACKEND must be 'sqlite' or 'postgres', not {s.db_backend!r}.")
    if backend == "postgres":
        from ph_stocks_advisor.infra.repository_postgres import PostgresReportRepository

        repo = PostgresReportRepository(dsn=s.postgres_dsn)
    else:
        from ph_stocks_advisor.infra.repository_sqlite import SQLiteReportRepository

        repo = SQLiteReportRepository(db_path=s.sqlite_path)
    repo.initialize()
    _repository = repo
    return repo


def _reset_repository() -> None:
    """Close and discard the cached repository (for testing only)."""
    global _repository
    if _repository is not None:
        with contextlib.suppress(Exception):
            _repository.close()
        _repository = None
