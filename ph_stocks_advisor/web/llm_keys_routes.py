"""Customer BYOK API key management blueprint (OpenAI & Anthropic).

Single Responsibility: handles HTTP routes for viewing masked key state,
verifying and saving encrypted customer API keys, selecting the active AI
provider (App Default / OpenAI / Anthropic), and removing stored keys.

Never imports ``ph_stocks_advisor.web.app`` — receives runtime dependencies
through :class:`~ph_stocks_advisor.web.runtime.WebDeps`.
"""

from __future__ import annotations

import hashlib
import logging
from typing import Any

from flask import Blueprint, jsonify, request

from ph_stocks_advisor.infra.repository import UserLlmKeyRecord, UserLlmPreferenceRecord
from ph_stocks_advisor.infra.user_keys import (
    PROVIDER_LABELS,
    SUPPORTED_KEY_PROVIDERS,
    ApiKeyEncryptionConfigError,
    ApiKeyValidationError,
    ApiKeyVerificationUnavailableError,
    encrypt_api_key,
    ensure_encryption_configured,
    mask_api_key,
    user_key_owner,
    validate_api_key_format,
    verify_provider_api_key,
)
from ph_stocks_advisor.web.auth import get_current_user, login_required
from ph_stocks_advisor.web.runtime import WebDeps

logger = logging.getLogger(__name__)

_VERIFY_RATE_LIMIT_PREFIX = "ratelimit:llm_key_verify:"
_VERIFY_RATE_LIMIT_MAX = 10
_VERIFY_RATE_LIMIT_TTL = 600  # 10 minutes

# Atomic fixed-window counter: refuses without incrementing past limit and
# self-heals keys missing a TTL (e.g. from a prior crash between INCR/EXPIRE).
_VERIFY_RATE_LIMIT_LUA = """
local key   = KEYS[1]
local limit = tonumber(ARGV[1])
local ttl   = tonumber(ARGV[2])

local current = tonumber(redis.call('GET', key) or '0')
if current >= limit then
    if redis.call('TTL', key) == -1 then
        redis.call('EXPIRE', key, ttl)
    end
    return {0, current}
end

local new = redis.call('INCR', key)
if new == 1 or redis.call('TTL', key) == -1 then
    redis.call('EXPIRE', key, ttl)
end
return {1, new}
"""


def _serialize_state(repo: Any, settings: Any, owner_id: str) -> dict[str, Any]:
    """Build the display-safe JSON payload for *owner_id*'s BYOK settings."""
    records_by_provider: dict[str, UserLlmKeyRecord] = {}
    for rec in repo.list_user_llm_keys(owner_id) or []:
        if (
            isinstance(rec, UserLlmKeyRecord)
            and rec.provider in SUPPORTED_KEY_PROVIDERS
            and (rec.encrypted_key or "").strip()
        ):
            records_by_provider[rec.provider] = rec

    pref = repo.get_user_llm_preference(owner_id)
    active: str | None = None
    if isinstance(pref, UserLlmPreferenceRecord) and pref.active_provider in records_by_provider:
        active = pref.active_provider

    keys: dict[str, dict[str, Any]] = {}
    for provider in SUPPORTED_KEY_PROVIDERS:
        rec = records_by_provider.get(provider)
        keys[provider] = {
            "configured": rec is not None,
            "hint": rec.key_hint if rec is not None else None,
            "updated_at": rec.updated_at.isoformat() if rec is not None and rec.updated_at else None,
        }

    return {
        "active_provider": active,
        "default_provider": settings.llm_provider,
        "keys": keys,
        "models": {
            "openai": {
                "large": settings.openai_model_large,
                "medium": settings.openai_model_medium,
                "small": settings.openai_model_small,
            },
            "anthropic": {
                "large": settings.anthropic_model_large,
                "medium": settings.anthropic_model_medium,
                "small": settings.anthropic_model_small,
            },
        },
    }


def _rate_limit_redis_key(owner_id: str) -> str:
    digest = hashlib.sha256(owner_id.encode("utf-8")).hexdigest()
    return f"{_VERIFY_RATE_LIMIT_PREFIX}{digest}"


def _check_verify_rate_limit(r: Any, owner_id: str) -> bool:
    """Return ``True`` if *owner_id* may verify a key now, ``False`` if throttled.

    Uses an atomic Lua script with SHA-256-hashed owner keys so no raw emails
    are persisted in Redis keys and TTL cannot be dropped on worker failure.
    Fails open with a warning log when Redis is unreachable.
    """
    if r is None:
        return True
    key = _rate_limit_redis_key(owner_id)
    try:
        allowed_int, _count = r.eval(_VERIFY_RATE_LIMIT_LUA, 1, key, _VERIFY_RATE_LIMIT_MAX, _VERIFY_RATE_LIMIT_TTL)
        return bool(int(allowed_int))
    except Exception:
        logger.warning("Redis unavailable for LLM key verification rate limit; allowing request.", exc_info=True)
        return True


def create_llm_keys_blueprint(deps: WebDeps) -> Blueprint:
    """Create the ``llm_keys`` blueprint bound to explicit runtime *deps*."""
    bp = Blueprint("llm_keys", __name__)

    @bp.after_request
    def _no_store(response):
        response.headers["Cache-Control"] = "no-store"
        return response

    def _current_owner() -> str | None:
        return user_key_owner(get_current_user())

    @bp.route("/api/llm-keys", methods=["GET"])
    @login_required
    def get_llm_keys():
        owner_id = _current_owner()
        if not owner_id:
            return jsonify({"error": "Could not identify account."}), 401
        return jsonify(_serialize_state(deps.get_repository(), deps.get_settings(), owner_id))

    @bp.route("/api/llm-keys", methods=["POST"])
    @login_required
    def save_llm_key():
        owner_id = _current_owner()
        if not owner_id:
            return jsonify({"error": "Could not identify account."}), 401

        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "Invalid JSON body."}), 400

        provider = data.get("provider", "")
        raw_key = data.get("api_key", "")
        raw_activate = data.get("activate", True)
        if not isinstance(raw_activate, bool):
            return jsonify({"error": "Invalid value for activate; expected a boolean."}), 400
        activate: bool = raw_activate

        try:
            norm_provider, cleaned_key = validate_api_key_format(provider, raw_key)
        except ApiKeyValidationError as exc:
            return jsonify({"error": str(exc)}), 400

        settings = deps.get_settings()
        try:
            ensure_encryption_configured(settings)
        except ApiKeyEncryptionConfigError as exc:
            logger.error("BYOK encryption misconfigured: %s", exc)
            return jsonify({"error": str(exc)}), 503

        try:
            redis_client = deps.get_redis()
        except Exception:
            logger.warning(
                "Redis unavailable when loading client for LLM key verification rate limit; allowing request.",
                exc_info=True,
            )
            redis_client = None
        if not _check_verify_rate_limit(redis_client, owner_id):
            return jsonify({"error": "Too many API key verification attempts. Please wait a few minutes."}), 429

        try:
            verify_provider_api_key(norm_provider, cleaned_key)
        except ApiKeyValidationError as exc:
            return jsonify({"error": str(exc)}), 400
        except ApiKeyVerificationUnavailableError as exc:
            return jsonify({"error": str(exc)}), 503

        try:
            encrypted = encrypt_api_key(cleaned_key, settings)
        except ApiKeyEncryptionConfigError as exc:
            logger.error("BYOK encryption misconfigured: %s", exc)
            return jsonify({"error": str(exc)}), 503

        repo = deps.get_repository()
        record = UserLlmKeyRecord(
            user_id=owner_id,
            provider=norm_provider,
            encrypted_key=encrypted,
            key_hint=mask_api_key(cleaned_key),
        )
        repo.save_user_llm_key(record, activate=activate)

        state = _serialize_state(repo, settings, owner_id)
        return jsonify({**state, "status": "saved", "provider": norm_provider})

    @bp.route("/api/llm-keys/preference", methods=["PUT"])
    @login_required
    def update_llm_preference():
        owner_id = _current_owner()
        if not owner_id:
            return jsonify({"error": "Could not identify account."}), 401

        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "Invalid JSON body."}), 400
        if "active_provider" not in data:
            return jsonify({"error": "active_provider is required."}), 400

        raw_provider = data["active_provider"]
        if raw_provider is None:
            chosen: str | None = None
        elif isinstance(raw_provider, str):
            norm = raw_provider.strip().lower()
            if norm in ("", "default"):
                chosen = None
            elif norm in SUPPORTED_KEY_PROVIDERS:
                chosen = norm
            else:
                return jsonify({"error": "Select a supported AI provider (App Default, OpenAI, or Anthropic)."}), 400
        else:
            return jsonify({"error": "Select a supported AI provider (App Default, OpenAI, or Anthropic)."}), 400

        repo = deps.get_repository()
        updated = repo.save_user_llm_preference(
            UserLlmPreferenceRecord(user_id=owner_id, active_provider=chosen),
            require_key=(chosen is not None),
        )
        if not updated and chosen is not None:
            label = PROVIDER_LABELS[chosen]
            return jsonify({"error": f"Save your {label} API key first before activating it."}), 400

        state = _serialize_state(repo, deps.get_settings(), owner_id)
        return jsonify({**state, "status": "updated"})

    @bp.route("/api/llm-keys/<provider>", methods=["DELETE"])
    @login_required
    def delete_llm_key(provider: str):
        owner_id = _current_owner()
        if not owner_id:
            return jsonify({"error": "Could not identify account."}), 401

        norm_provider = (provider or "").strip().lower()
        if norm_provider not in SUPPORTED_KEY_PROVIDERS:
            return jsonify({"error": "Select a supported AI provider (OpenAI or Anthropic)."}), 400

        repo = deps.get_repository()
        repo.delete_user_llm_key(owner_id, norm_provider)

        state = _serialize_state(repo, deps.get_settings(), owner_id)
        return jsonify({**state, "status": "deleted", "provider": norm_provider})

    return bp
