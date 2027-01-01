"""
Customer Bring-Your-Own-Key (BYOK) encryption, validation, verification, and
runtime resolution for OpenAI and Anthropic API keys.

Single Responsibility: owns all cryptographic storage (Fernet with HKDF-SHA256
derived key), format and live provider verification (``/v1/models``), masking,
owner normalization, secret redaction, and safe runtime resolution into a
cloned ``Settings`` object so the global singleton and server-hosted keys are
never leaked or mutated.
"""

from __future__ import annotations

import base64
import logging
import re
from typing import Any

import requests
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from ph_stocks_advisor.infra.config import PLACEHOLDER_FLASK_SECRET_KEYS, UNSET_PLACEHOLDER, Settings, get_settings
from ph_stocks_advisor.infra.repository import (
    UserLlmKeyRecord,
    UserLlmPreferenceRecord,
    normalize_key_owner,
)

logger = logging.getLogger(__name__)

SUPPORTED_KEY_PROVIDERS = ("openai", "anthropic")
PROVIDER_LABELS: dict[str, str] = {
    "openai": "OpenAI",
    "anthropic": "Anthropic",
}

_CIPHERTEXT_PREFIX = "v1:"
_HKDF_SALT = b"ph-stocks-advisor:user-api-keys:v1"
_HKDF_INFO = b"fernet-key"

_OPENAI_MODELS_URL = "https://api.openai.com/v1/models"
_ANTHROPIC_MODELS_URL = "https://api.anthropic.com/v1/models"
_ANTHROPIC_VERSION = "2023-06-01"

_MIN_KEY_LEN = 16
_MAX_KEY_LEN = 256
_MAX_VERIFY_ERROR_BYTES = 4096

# The left boundary keeps ordinary words ("risk-adjusted", "task-management") intact.
_KEY_REDACT_RE = re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_\-]{8,}")

__all__ = [
    "PROVIDER_LABELS",
    "SUPPORTED_KEY_PROVIDERS",
    "ApiKeyDecryptionError",
    "ApiKeyEncryptionConfigError",
    "ApiKeyValidationError",
    "ApiKeyVerificationUnavailableError",
    "UserApiKeyMissingError",
    "decrypt_api_key",
    "encrypt_api_key",
    "adopt_keys_of_previous_owner",
    "carry_over_saved_keys",
    "ensure_encryption_configured",
    "exception_contains_api_key",
    "get_active_user_llm_provider",
    "mask_api_key",
    "normalize_key_owner",
    "redact_api_keys",
    "resolve_user_llm_settings",
    "user_key_owner",
    "validate_api_key_format",
    "verify_provider_api_key",
]


class ApiKeyValidationError(ValueError):
    """Raised when a customer API key fails format or provider rejection checks."""


class ApiKeyVerificationUnavailableError(RuntimeError):
    """Raised when the provider API cannot be reached to verify a key."""


class ApiKeyDecryptionError(RuntimeError):
    """Raised when a persisted ciphertext cannot be decrypted."""


class ApiKeyEncryptionConfigError(ApiKeyDecryptionError):
    """Raised when server encryption secret configuration is missing or unsafe."""


class UserApiKeyMissingError(RuntimeError):
    """Raised when a queued BYOK task expects a key that is no longer active."""


def redact_api_keys(text: str) -> str:
    """Scrub OpenAI / Anthropic ``sk-...`` key-shaped tokens from *text*."""
    if not text:
        return text
    return _KEY_REDACT_RE.sub("[redacted-api-key]", text)


def exception_contains_api_key(exc: BaseException) -> bool:
    """Return ``True`` if *exc* or any chained ``__cause__``/``__context__`` contains an ``sk-`` key."""
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        cur = stack.pop()
        obj_id = id(cur)
        if obj_id in seen:
            continue
        seen.add(obj_id)
        if _KEY_REDACT_RE.search(str(cur)):
            return True
        if any(_KEY_REDACT_RE.search(str(n)) for n in (getattr(cur, "__notes__", None) or ())):
            return True
        if isinstance(cur, BaseExceptionGroup):
            stack.extend(cur.exceptions)
        if cur.__cause__ is not None:
            stack.append(cur.__cause__)
        if cur.__context__ is not None:
            stack.append(cur.__context__)
    return False


def adopt_keys_of_previous_owner(repo: Any, previous_owner: str, owner: str) -> None:
    """Move an account's saved keys from the owner id it used to have to *owner*.

    A Google account signed in to by passkey used to be filed under
    ``oid:<sub>``; it is now filed under its verified email on every path.
    Without this its saved keys would stay under the old id, where the user
    could neither use nor delete them. A provider key the new owner already
    has wins; the old copy is removed either way.
    """
    previous_owner = normalize_key_owner(previous_owner)
    owner = normalize_key_owner(owner)
    if not previous_owner or not owner or previous_owner == owner:
        return
    old_keys = repo.list_user_llm_keys(previous_owner)
    if not old_keys:
        return
    have = {record.provider for record in repo.list_user_llm_keys(owner)}
    old_active = repo.get_active_user_llm_provider(previous_owner)
    for record in old_keys:
        if record.provider not in have:
            full = repo.get_user_llm_key(previous_owner, record.provider)
            if full is not None:
                full.user_id = owner
                repo.save_user_llm_key(full, activate=not have and record.provider == old_active)
        repo.delete_user_llm_key(previous_owner, record.provider)
    logger.info("Moved saved API keys of %s to their account's current owner id.", previous_owner)


def carry_over_saved_keys(repo: Any, user: dict[str, Any]) -> None:
    """Bring *user*'s saved keys along when their account is now filed under its email.

    Never raises: a sign-in must not fail over this.
    """
    try:
        owner = user_key_owner(user)
        oid = user.get("oid")
        if owner and not owner.startswith("oid:") and isinstance(oid, str) and oid.strip():
            adopt_keys_of_previous_owner(repo, f"oid:{oid.strip()}", owner)
    except Exception:
        logger.warning("Could not carry saved API keys over for %s", user.get("email"), exc_info=True)


def user_key_owner(user: dict[str, Any] | None) -> str | None:
    """Return the canonical storage key owner for *user*.

    * Microsoft Entra ID (``provider == "microsoft"``): unconditionally scoped
      to ``oid:ms:<tid>:<oid>`` (or ``oid:ms::<oid>`` when ``tid`` is absent)
      so mutable ``preferred_username`` claims can never collide across tenants.
    * Google OAuth2 (``provider == "google"``) and unknown providers: require
      ``email_verified is True`` before keying by email; otherwise fall back to
      ``oid:<oid>``.
    * Passkey / Email OTP / local dev (``"passkey"``, ``"email"``, ``"local"``,
      or omitted provider): use normalized email unless ``email_verified is False``,
      else ``oid:<oid>``.
    """
    if not isinstance(user, dict):
        return None
    raw_oid = user.get("oid")
    oid = raw_oid.strip() if isinstance(raw_oid, str) else ""
    provider = user.get("provider")
    norm_provider = provider.strip().lower() if isinstance(provider, str) else ""

    if norm_provider == "microsoft":
        if not oid:
            return None
        raw_tid = user.get("tid")
        tid = raw_tid.strip() if isinstance(raw_tid, str) else ""
        return f"oid:ms:{tid}:{oid}" if tid else f"oid:ms::{oid}"

    raw_email = user.get("email")
    email = raw_email.strip().lower() if isinstance(raw_email, str) else ""
    if norm_provider in ("passkey", "email", "local", ""):
        if email and user.get("email_verified") is not False:
            return email
    elif email and user.get("email_verified") is True:
        return email
    if oid:
        return f"oid:{oid}"
    return None


def _clean_secret(value: str | None) -> str:
    cleaned = (value or "").strip()
    return "" if cleaned == UNSET_PLACEHOLDER else cleaned


def _derive_fernet(settings: Settings | None = None) -> Fernet:
    s = settings or get_settings()
    explicit = _clean_secret(s.api_key_encryption_key)
    fallback = _clean_secret(s.flask_secret_key)
    secret_str = explicit or fallback
    if not secret_str:
        raise ApiKeyEncryptionConfigError(
            "API key encryption is not configured on this server. Set API_KEY_ENCRYPTION_KEY or FLASK_SECRET_KEY."
        )
    if not explicit and s.auth_enabled and secret_str in PLACEHOLDER_FLASK_SECRET_KEYS:
        raise ApiKeyEncryptionConfigError(
            "Cannot encrypt customer API keys with the default FLASK_SECRET_KEY placeholder. "
            "Set API_KEY_ENCRYPTION_KEY or a strong FLASK_SECRET_KEY."
        )
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=_HKDF_SALT,
        info=_HKDF_INFO,
    )
    derived = hkdf.derive(secret_str.encode("utf-8"))
    return Fernet(base64.urlsafe_b64encode(derived))


def ensure_encryption_configured(settings: Settings | None = None) -> None:
    """Fail fast if server-side API key encryption is missing or unsafe."""
    _derive_fernet(settings)


def encrypt_api_key(plaintext: str, settings: Settings | None = None) -> str:
    """Encrypt *plaintext* into a versioned Fernet ciphertext string."""
    token = _derive_fernet(settings).encrypt(plaintext.encode("utf-8"))
    return f"{_CIPHERTEXT_PREFIX}{token.decode('ascii')}"


def decrypt_api_key(ciphertext: str, settings: Settings | None = None) -> str:
    """Decrypt a versioned Fernet ciphertext produced by :func:`encrypt_api_key`."""
    if not isinstance(ciphertext, str) or not ciphertext.startswith(_CIPHERTEXT_PREFIX):
        raise ApiKeyDecryptionError(
            "Your saved API key could not be decrypted. "
            "Please re-enter it in API Keys settings or switch back to App Default."
        )
    try:
        token = ciphertext[len(_CIPHERTEXT_PREFIX) :].encode("ascii")
        return _derive_fernet(settings).decrypt(token).decode("utf-8")
    except ApiKeyEncryptionConfigError:
        raise
    except (InvalidToken, ValueError, UnicodeEncodeError, UnicodeDecodeError) as exc:
        raise ApiKeyDecryptionError(
            "Your saved API key could not be decrypted. "
            "Please re-enter it in API Keys settings or switch back to App Default."
        ) from exc


def mask_api_key(raw_key: str) -> str:
    """Return a display-safe masked hint that never exposes the full secret."""
    key = (raw_key or "").strip()
    if not key:
        return ""
    for prefix in ("sk-ant-", "sk-proj-", "sk-"):
        if key.startswith(prefix):
            if len(key) < len(prefix) + 6:
                return f"{prefix}••••{key[-2:]}"
            return f"{prefix}••••{key[-4:]}"
    prefix = key[:3]
    if len(key) < len(prefix) + 6:
        return f"{prefix}••••{key[-2:]}"
    return f"{prefix}••••{key[-4:]}"


def validate_api_key_format(provider: str, raw_key: str) -> tuple[str, str]:
    """Validate provider name and basic API key syntax without echoing secrets."""
    norm_provider = (provider or "").strip().lower() if isinstance(provider, str) else ""
    if norm_provider not in SUPPORTED_KEY_PROVIDERS:
        raise ApiKeyValidationError("Select a supported AI provider (OpenAI or Anthropic).")

    if not isinstance(raw_key, str):
        raise ApiKeyValidationError("Enter a valid API key.")
    key = raw_key.strip()
    if not key:
        raise ApiKeyValidationError("API key is required.")
    if not re.fullmatch(r"[A-Za-z0-9_\-]+", key):
        raise ApiKeyValidationError("API key must contain only letters, numbers, hyphens, and underscores.")
    if len(key) < _MIN_KEY_LEN or len(key) > _MAX_KEY_LEN:
        raise ApiKeyValidationError("API key length looks invalid. Check that you pasted the full key.")

    if norm_provider == "openai":
        if key.startswith("sk-ant-"):
            raise ApiKeyValidationError(
                "That looks like an Anthropic key. Select Anthropic or paste an OpenAI key starting with sk-."
            )
        if not key.startswith("sk-"):
            raise ApiKeyValidationError("OpenAI API keys must start with sk-.")
    elif not key.startswith("sk-ant-"):
        raise ApiKeyValidationError("Anthropic API keys must start with sk-ant-.")

    return norm_provider, key


def _read_capped_body(resp: Any, max_bytes: int = _MAX_VERIFY_ERROR_BYTES) -> str:
    """Read at most *max_bytes* from a streamed HTTP response body."""
    iter_content = getattr(resp, "iter_content", None)
    if callable(iter_content):
        chunks = bytearray()
        try:
            for chunk in iter_content(chunk_size=1024):  # type: ignore[union-attr]
                if not isinstance(chunk, (bytes, bytearray)):
                    break
                remaining = max_bytes - len(chunks)
                if remaining <= 0:
                    break
                chunks.extend(chunk[:remaining])
                if len(chunks) >= max_bytes:
                    break
        except requests.RequestException:
            raise
        except TypeError:
            chunks.clear()
        else:
            # Never fall through to resp.text after iter_content consumed the stream
            # (an empty 400/429 body would raise RuntimeError on real requests.Response).
            return chunks.decode("utf-8", errors="replace").lower()
    try:
        raw_text = getattr(resp, "text", None)
    except RuntimeError:
        return ""
    if isinstance(raw_text, str):
        return raw_text[:max_bytes].lower()
    return ""


def _read_verify_error_body(resp: Any, label: str) -> str:
    """Read a verification error body, mapping mid-stream failures to 503 unavailability."""
    try:
        return _read_capped_body(resp)
    except requests.RequestException as exc:
        logger.warning("Failed reading %s verification error response: %s", label, type(exc).__name__)
        raise ApiKeyVerificationUnavailableError(
            f"Could not reach {label} to verify your API key right now. Please try again shortly."
        ) from exc


def verify_provider_api_key(provider: str, raw_key: str, *, timeout: int = 10) -> None:
    """Verify *raw_key* with a lightweight ``GET /v1/models`` request.

    Uses fixed provider URLs, ``allow_redirects=False``, and ``stream=True``
    (closing the response cleanly and capping error-body reads) so credentials
    are never forwarded to untrusted hosts or buffers exhausted.
    """
    norm_provider, key = validate_api_key_format(provider, raw_key)
    label = PROVIDER_LABELS[norm_provider]

    if norm_provider == "openai":
        url = _OPENAI_MODELS_URL
        headers = {"Authorization": f"Bearer {key}"}
    else:
        url = _ANTHROPIC_MODELS_URL
        headers = {
            "x-api-key": key,
            "anthropic-version": _ANTHROPIC_VERSION,
        }

    try:
        resp = requests.get(url, headers=headers, timeout=timeout, allow_redirects=False, stream=True)
    except requests.RequestException as exc:
        logger.warning("Failed to reach %s to verify customer API key: %s", label, type(exc).__name__)
        raise ApiKeyVerificationUnavailableError(
            f"Could not reach {label} to verify your API key right now. Please try again shortly."
        ) from exc

    try:
        status = resp.status_code
        if status == 200:
            return
        if status in (401, 403):
            raise ApiKeyValidationError(f"{label} rejected this API key. Check that the key is valid and active.")
        if status == 429:
            body = _read_verify_error_body(resp, label)
            if any(term in body for term in ("insufficient_quota", "billing", "credit")):
                raise ApiKeyValidationError(f"{label} reports insufficient quota or a billing issue for this API key.")
            raise ApiKeyVerificationUnavailableError(
                f"{label} is temporarily rate-limiting verification requests. Please try again shortly."
            )
        if status == 400:
            body = _read_verify_error_body(resp, label)
            if any(term in body for term in ("credit", "billing", "insufficient_quota", "balance is too low")):
                raise ApiKeyValidationError(
                    f"{label} reports insufficient credits or a billing issue for this API key."
                )
            raise ApiKeyValidationError(f"{label} rejected this API key (HTTP 400).")
        if 400 < status < 500 and status != 408:
            raise ApiKeyValidationError(f"{label} rejected this API key (HTTP {status}).")

        raise ApiKeyVerificationUnavailableError(
            f"Could not reach {label} to verify your API key right now. Please try again shortly."
        )
    finally:
        close = getattr(resp, "close", None)
        if callable(close):
            close()


def get_active_user_llm_provider(repo: Any, owner_id: str | None) -> str | None:
    """Return the active BYOK provider for *owner_id* if configured and backed
    by a stored key record, else ``None``.

    Prefers the repository's single-JOIN metadata-only
    ``get_active_user_llm_provider`` method when available so ``encrypted_key``
    is never loaded for read-only badge/quota checks. Guards return types so
    bare ``MagicMock`` repositories in unrelated unit tests resolve to ``None``.
    """
    if not owner_id or owner_id == "anonymous":
        return None
    owner = normalize_key_owner(owner_id)
    if not owner:
        return None

    fast_lookup = getattr(repo, "get_active_user_llm_provider", None)
    if callable(fast_lookup):
        result = fast_lookup(owner)
        if result is None:
            return None
        if isinstance(result, str):
            norm = result.strip().lower()
            return norm if norm in SUPPORTED_KEY_PROVIDERS else None
        # Bare MagicMock returns a Mock object (neither None nor str).
        return None

    get_pref = getattr(repo, "get_user_llm_preference", None)
    get_key = getattr(repo, "get_user_llm_key", None)
    if not callable(get_pref) or not callable(get_key):
        return None

    pref = get_pref(owner)
    if not isinstance(pref, UserLlmPreferenceRecord):
        return None
    provider = pref.active_provider
    if provider not in SUPPORTED_KEY_PROVIDERS:
        return None
    key_rec = get_key(owner, provider)
    if not isinstance(key_rec, UserLlmKeyRecord) or not (key_rec.encrypted_key or "").strip():
        return None
    return provider


def resolve_user_llm_settings(
    repo: Any,
    owner_id: str | None,
    base_settings: Settings | None = None,
    *,
    expected_provider: str,
) -> tuple[Settings, str]:
    """Resolve effective ``Settings`` and active BYOK provider for an analysis.

    Always fails closed with :class:`UserApiKeyMissingError` if
    *expected_provider* is unsupported or its key is missing/no longer active —
    never falling back to the server's own API key.
    """
    base = base_settings or get_settings()
    norm_expected = expected_provider.strip().lower()
    label = PROVIDER_LABELS.get(norm_expected) or (norm_expected if norm_expected else "selected")
    if norm_expected not in SUPPORTED_KEY_PROVIDERS or not owner_id or owner_id == "anonymous":
        raise UserApiKeyMissingError(
            f"Your {label} API key is no longer active. Update API Keys settings and try again."
        )
    owner = normalize_key_owner(owner_id)
    if not owner:
        raise UserApiKeyMissingError(
            f"Your {label} API key is no longer active. Update API Keys settings and try again."
        )
    pref = repo.get_user_llm_preference(owner)
    key_rec = repo.get_user_llm_key(owner, norm_expected)
    if (
        not isinstance(pref, UserLlmPreferenceRecord)
        or pref.active_provider != norm_expected
        or not isinstance(key_rec, UserLlmKeyRecord)
        or not (key_rec.encrypted_key or "").strip()
    ):
        raise UserApiKeyMissingError(
            f"Your {label} API key is no longer active. Update API Keys settings and try again."
        )
    raw_key = decrypt_api_key(key_rec.encrypted_key, base)
    return base.with_user_llm(norm_expected, raw_key), norm_expected
