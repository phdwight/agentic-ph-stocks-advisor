"""
Tests for the Entra ID authentication module.

Verifies the OAuth2/OIDC flow (login → callback → session) and the
``login_required`` decorator behaviour.  MSAL and external HTTP calls
are mocked; logic under test stays real.
"""

from __future__ import annotations

from collections.abc import Generator
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask

from ph_stocks_advisor.infra.repository import UserRecord
from ph_stocks_advisor.web.app import create_app

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def _entra_env(monkeypatch):
    """Set Entra ID environment variables for testing."""
    monkeypatch.setenv("ENTRA_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("ENTRA_CLIENT_SECRET", "test-secret")
    monkeypatch.setenv("ENTRA_TENANT_ID", "test-tenant")
    monkeypatch.setenv("FLASK_SECRET_KEY", "test-secret-key")
    monkeypatch.delenv("GOOGLE_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_CLIENT_SECRET", raising=False)
    # Avoid real DB / Redis during auth tests
    monkeypatch.setenv("DB_BACKEND", "sqlite")
    monkeypatch.setenv("SQLITE_PATH", ":memory:")


@pytest.fixture
def _no_entra_env(monkeypatch):
    """Ensure no identity provider is configured (anonymous access)."""
    monkeypatch.delenv("ENTRA_CLIENT_ID", raising=False)
    monkeypatch.delenv("ENTRA_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("ENTRA_TENANT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_CLIENT_SECRET", raising=False)


@pytest.fixture
def _google_env(monkeypatch):
    """Set Google OAuth2 environment variables for testing."""
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-google-client-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-google-secret")
    monkeypatch.setenv("FLASK_SECRET_KEY", "test-secret-key")
    monkeypatch.delenv("ENTRA_CLIENT_ID", raising=False)
    monkeypatch.delenv("ENTRA_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("ENTRA_TENANT_ID", raising=False)
    monkeypatch.setenv("DB_BACKEND", "sqlite")
    monkeypatch.setenv("SQLITE_PATH", ":memory:")


@pytest.fixture
def app(_entra_env) -> Generator[Flask]:
    """Create a Flask test app with Entra ID configured."""
    # Clear the lru_cache so env vars take effect.
    from ph_stocks_advisor.infra.config import get_settings

    get_settings.cache_clear()
    # Settings class attributes are evaluated at import time, so we must
    # set instance attributes on the cached Settings object to override.
    s = get_settings()
    s.entra_client_id = "test-client-id"
    s.entra_client_secret = "test-secret"
    s.entra_tenant_id = "test-tenant"
    s.flask_secret_key = "test-secret-key"

    application = create_app()
    application.config["TESTING"] = True
    yield application
    get_settings.cache_clear()


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def anon_app(_no_entra_env) -> Generator[Flask]:
    """Create a Flask test app *without* any auth provider (anonymous mode)."""
    from ph_stocks_advisor.infra.config import get_settings

    get_settings.cache_clear()
    s = get_settings()
    s.entra_client_id = ""
    s.entra_client_secret = ""
    s.entra_tenant_id = "common"
    s.google_client_id = ""
    s.google_client_secret = ""

    application = create_app()
    application.config["TESTING"] = True
    yield application
    get_settings.cache_clear()


@pytest.fixture
def anon_client(anon_app):
    return anon_app.test_client()


@pytest.fixture
def google_app(_google_env) -> Generator[Flask]:
    """Create a Flask test app with Google OAuth2 configured."""
    from ph_stocks_advisor.infra.config import get_settings

    get_settings.cache_clear()
    s = get_settings()
    s.entra_client_id = ""
    s.entra_client_secret = ""
    s.entra_tenant_id = "common"
    s.google_client_id = "test-google-client-id"
    s.google_client_secret = "test-google-secret"
    s.flask_secret_key = "test-secret-key"

    application = create_app()
    application.config["TESTING"] = True
    yield application
    get_settings.cache_clear()


@pytest.fixture
def google_client(google_app):
    return google_app.test_client()


# ---------------------------------------------------------------------------
# Tests — unauthenticated access redirects to login
# ---------------------------------------------------------------------------


class TestLoginRequired:
    """Protected routes and conditional login gates for unauthenticated users."""

    @patch("ph_stocks_advisor.web.app.get_repository")
    @pytest.mark.parametrize("path", ["/report/TEL", "/history/TEL"])
    def test_route_redirects_when_not_logged_in(self, mock_repo, client, path):
        repo_instance = MagicMock()
        repo_instance.get_latest_by_symbol.return_value = None
        repo_instance.list_by_symbol.return_value = []
        mock_repo.return_value = repo_instance

        resp = client.get(path)
        assert resp.status_code == 302
        assert "/auth/login" in resp.headers["Location"]

    @patch("ph_stocks_advisor.web.app.get_repository")
    def test_unauthenticated_index_shows_top_5_recent_tickers(self, mock_repo, client):
        from datetime import UTC, datetime

        from ph_stocks_advisor.infra.repository import ReportRecord

        tickers = ["BDO", "SM", "ALI", "JFC", "TEL"]
        records = [
            ReportRecord(
                id=i + 1,
                symbol=sym,
                verdict="BUY",
                summary="ok",
                price_section="",
                dividend_section="",
                movement_section="",
                valuation_section="",
                controversy_section="",
                created_at=datetime.now(tz=UTC),
            )
            for i, sym in enumerate(tickers)
        ]
        repo_instance = MagicMock()
        repo_instance.list_recent_symbols.return_value = records
        mock_repo.return_value = repo_instance

        resp = client.get("/")
        assert resp.status_code == 200
        repo_instance.list_recent_symbols.assert_called_once_with(limit=5)
        body = resp.get_data(as_text=True)
        for sym in tickers:
            assert f'data-symbol="{sym}"' in body

    @patch("ph_stocks_advisor.data.services.price.fetch_stock_price", return_value=None)
    @patch("ph_stocks_advisor.web.app.get_repository")
    def test_unauthenticated_can_view_recent_5_report(self, mock_repo, _mock_price, client):
        from datetime import UTC, datetime

        from ph_stocks_advisor.infra.repository import ReportRecord

        record = ReportRecord(
            id=10,
            symbol="BDO",
            verdict="BUY",
            summary="**Executive Summary:**\nBDO report available.",
            price_section="Good",
            dividend_section="Good",
            movement_section="Up",
            valuation_section="Fair",
            controversy_section="None",
            created_at=datetime.now(tz=UTC),
        )
        repo_instance = MagicMock()
        repo_instance.get_latest_by_symbol.return_value = record
        repo_instance.list_recent_symbols.return_value = [record]
        mock_repo.return_value = repo_instance

        resp = client.get("/report/BDO")
        assert resp.status_code == 200
        assert b"BDO report available." in resp.data
        repo_instance.list_recent_symbols.assert_called_once_with(limit=5)

    @patch("ph_stocks_advisor.web.app.get_repository")
    def test_unauthenticated_analyse_recent_5_ticker_returns_cached(self, mock_repo, client):
        from datetime import UTC, datetime

        from ph_stocks_advisor.infra.repository import ReportRecord

        record = ReportRecord(
            id=10,
            symbol="BDO",
            verdict="BUY",
            summary="ok",
            price_section="",
            dividend_section="",
            movement_section="",
            valuation_section="",
            controversy_section="",
            created_at=datetime.now(tz=UTC),
        )
        repo_instance = MagicMock()
        repo_instance.get_latest_by_symbol.return_value = record
        repo_instance.list_recent_symbols.return_value = [record]
        mock_repo.return_value = repo_instance

        with client.session_transaction() as sess:
            sess["_csrf_token"] = "csrf-tok"

        resp = client.post(
            "/analyse",
            data={"symbol": "BDO"},
            headers={"X-CSRFToken": "csrf-tok"},
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["status"] == "cached"
        assert data["symbol"] == "BDO"
        assert data["report_id"] == 10
        repo_instance.list_recent_symbols.assert_called_once_with(limit=5)

    @patch("ph_stocks_advisor.web.app.get_repository")
    def test_unauthenticated_analyse_older_existing_ticker_requires_login(self, mock_repo, client):
        """An already-searched ticker outside the recent 5 must prompt login."""
        from datetime import UTC, datetime

        from ph_stocks_advisor.infra.repository import ReportRecord

        recent_5 = [
            ReportRecord(
                id=i + 1,
                symbol=sym,
                verdict="BUY",
                summary="ok",
                price_section="",
                dividend_section="",
                movement_section="",
                valuation_section="",
                controversy_section="",
                created_at=datetime.now(tz=UTC),
            )
            for i, sym in enumerate(["BDO", "SM", "ALI", "JFC", "TEL"])
        ]
        older_record = ReportRecord(
            id=99,
            symbol="GLO",
            verdict="BUY",
            summary="older report",
            price_section="",
            dividend_section="",
            movement_section="",
            valuation_section="",
            controversy_section="",
            created_at=datetime.now(tz=UTC),
        )
        repo_instance = MagicMock()
        repo_instance.get_latest_by_symbol.return_value = older_record
        repo_instance.list_recent_symbols.return_value = recent_5
        mock_repo.return_value = repo_instance

        with client.session_transaction() as sess:
            sess["_csrf_token"] = "csrf-tok"

        resp = client.post(
            "/analyse",
            data={"symbol": "GLO"},
            headers={"X-CSRFToken": "csrf-tok"},
        )
        assert resp.status_code == 401
        data = resp.get_json()
        assert data["status"] == "login_required"
        assert "/auth/login" in data["login_url"]
        assert data["symbol"] == "GLO"
        assert "5 most recently analysed" in data["error"]

        with client.session_transaction() as sess:
            assert sess["next_url"] == "/report/GLO"

        # Visiting /auth/login renders the contextual sign-in prompt and consumes it.
        login_resp = client.get("/auth/login")
        assert login_resp.status_code == 200
        assert b"Please sign in to view GLO" in login_resp.data

    @patch("ph_stocks_advisor.web.app.get_repository")
    @pytest.mark.parametrize("path", ["/report/GLO", "/history/GLO", "/report-by-id/99"])
    def test_unauthenticated_direct_routes_for_older_existing_ticker_redirect_to_login(self, mock_repo, client, path):
        """Direct GET routes for an existing ticker outside the recent 5 redirect to login."""
        from datetime import UTC, datetime

        from ph_stocks_advisor.infra.repository import ReportRecord

        recent_5 = [
            ReportRecord(
                id=i + 1,
                symbol=sym,
                verdict="BUY",
                summary="ok",
                price_section="",
                dividend_section="",
                movement_section="",
                valuation_section="",
                controversy_section="",
                created_at=datetime.now(tz=UTC),
            )
            for i, sym in enumerate(["BDO", "SM", "ALI", "JFC", "TEL"])
        ]
        older_record = ReportRecord(
            id=99,
            symbol="GLO",
            verdict="BUY",
            summary="older report",
            price_section="",
            dividend_section="",
            movement_section="",
            valuation_section="",
            controversy_section="",
            created_at=datetime.now(tz=UTC),
        )
        repo_instance = MagicMock()
        repo_instance.get_latest_by_symbol.return_value = older_record
        repo_instance.list_by_symbol.return_value = [older_record]
        repo_instance.get_by_id.return_value = older_record
        repo_instance.list_recent_symbols.return_value = recent_5
        mock_repo.return_value = repo_instance

        resp = client.get(path)
        assert resp.status_code == 302
        assert "/auth/login" in resp.headers["Location"]

    @patch("ph_stocks_advisor.web.app.get_repository")
    def test_unauthenticated_analyse_missing_ticker_requires_login(self, mock_repo, client):
        repo_instance = MagicMock()
        repo_instance.get_latest_by_symbol.return_value = None
        mock_repo.return_value = repo_instance

        with client.session_transaction() as sess:
            sess["_csrf_token"] = "csrf-tok"

        resp = client.post(
            "/analyse",
            data={"symbol": "NEWSTOCK"},
            headers={"X-CSRFToken": "csrf-tok"},
        )
        assert resp.status_code == 401
        data = resp.get_json()
        assert data["status"] == "login_required"
        assert "/auth/login" in data["login_url"]
        assert data["symbol"] == "NEWSTOCK"


# ---------------------------------------------------------------------------
# Tests — anonymous access when Entra ID is not configured
# ---------------------------------------------------------------------------


class TestAnonymousAccess:
    """When ENTRA_CLIENT_ID is empty, routes are accessible without login."""

    @patch("ph_stocks_advisor.web.app.get_repository")
    def test_index_accessible_without_login(self, mock_repo, anon_client):
        repo_instance = MagicMock()
        repo_instance.list_recent_symbols.return_value = []
        mock_repo.return_value = repo_instance
        resp = anon_client.get("/")
        assert resp.status_code == 200


class TestReportPageCurrentPrice:
    """Report page should display the live current price beside the stock name."""

    @patch("ph_stocks_advisor.data.services.price.fetch_stock_price")
    @patch("ph_stocks_advisor.web.app.get_repository")
    def test_report_page_shows_current_price(self, mock_repo, mock_price, anon_client):
        from datetime import UTC, datetime

        from ph_stocks_advisor.data.models import StockPrice
        from ph_stocks_advisor.infra.repository import ReportRecord

        record = ReportRecord(
            id=1,
            symbol="TEL",
            verdict="BUY",
            summary="**Executive Summary:**\nTEL looks great.",
            price_section="Good",
            dividend_section="Good",
            movement_section="Up",
            valuation_section="Fair",
            controversy_section="None",
            created_at=datetime.now(tz=UTC),
        )
        repo_instance = MagicMock()
        repo_instance.get_latest_by_symbol.return_value = record
        mock_repo.return_value = repo_instance

        mock_price.return_value = StockPrice(
            symbol="TEL",
            current_price=1250.00,
            currency="PHP",
        )

        resp = anon_client.get("/report/TEL")
        assert resp.status_code == 200
        assert b"1250.00" in resp.data
        assert b"current-price-value" in resp.data

    @patch("ph_stocks_advisor.data.services.price.fetch_stock_price")
    @patch("ph_stocks_advisor.web.app.get_repository")
    def test_report_page_works_without_price(self, mock_repo, mock_price, anon_client):
        from datetime import UTC, datetime

        from ph_stocks_advisor.infra.repository import ReportRecord

        record = ReportRecord(
            id=1,
            symbol="TEL",
            verdict="BUY",
            summary="**Executive Summary:**\nTEL looks great.",
            price_section="Good",
            dividend_section="Good",
            movement_section="Up",
            valuation_section="Fair",
            controversy_section="None",
            created_at=datetime.now(tz=UTC),
        )
        repo_instance = MagicMock()
        repo_instance.get_latest_by_symbol.return_value = record
        mock_repo.return_value = repo_instance

        mock_price.side_effect = Exception("API unavailable")

        resp = anon_client.get("/report/TEL")
        assert resp.status_code == 200
        assert b"current-price-value" not in resp.data


# ---------------------------------------------------------------------------
# Tests — login page
# ---------------------------------------------------------------------------


class TestLoginPage:
    """The /auth/login route renders the login template."""

    def test_login_page_renders(self, client):
        resp = client.get("/auth/login")
        assert resp.status_code == 200
        assert b"Sign in with Microsoft" in resp.data

    def test_login_redirects_when_entra_not_configured(self, anon_client):
        resp = anon_client.get("/auth/login")
        assert resp.status_code == 302  # redirect to index


# ---------------------------------------------------------------------------
# Tests — sign-in redirect
# ---------------------------------------------------------------------------


class TestSignin:
    """The /auth/signin route redirects to Microsoft's auth endpoint."""

    @patch("ph_stocks_advisor.web.auth._build_msal_app")
    def test_signin_redirects_to_microsoft(self, mock_msal, client):
        mock_app = MagicMock()
        mock_app.get_authorization_request_url.return_value = (
            "https://login.microsoftonline.com/test-tenant/oauth2/v2.0/authorize?..."
        )
        mock_msal.return_value = mock_app

        resp = client.get("/auth/signin")
        assert resp.status_code == 302
        assert "login.microsoftonline.com" in resp.headers["Location"]


# ---------------------------------------------------------------------------
# Tests — callback
# ---------------------------------------------------------------------------


class TestCallback:
    """The /auth/callback route exchanges the code for tokens."""

    @patch("ph_stocks_advisor.web.auth.get_repository")
    @patch("ph_stocks_advisor.web.auth._build_msal_app")
    def test_callback_sets_session_and_persists_user(self, mock_msal, mock_repo, client):
        """MS callback sets session user and persists to DB."""
        mock_app = MagicMock()
        mock_app.acquire_token_by_authorization_code.return_value = {
            "id_token_claims": {
                "name": "Juan Dela Cruz",
                "preferred_username": "juan@example.com",
                "oid": "user-oid-123",
            }
        }
        mock_msal.return_value = mock_app

        repo_instance = MagicMock()
        repo_instance.get_user.return_value = UserRecord(
            oid="user-oid-123",
            name="Juan Dela Cruz",
            email="juan@example.com",
            provider="microsoft",
        )
        mock_repo.return_value = repo_instance

        with client.session_transaction() as sess:
            sess["auth_state"] = "test-state"

        resp = client.get("/auth/callback?code=test-code&state=test-state")
        assert resp.status_code == 302  # redirect to index

        with client.session_transaction() as sess:
            assert sess["user"]["name"] == "Juan Dela Cruz"
            assert sess["user"]["email"] == "juan@example.com"
            assert sess["user"]["provider"] == "microsoft"

        repo_instance.save_user.assert_called_once()
        saved_user = repo_instance.save_user.call_args[0][0]
        assert saved_user.oid == "user-oid-123"
        assert saved_user.email == "juan@example.com"
        assert saved_user.provider == "microsoft"

    def test_callback_state_mismatch_redirects_to_login(self, client):
        with client.session_transaction() as sess:
            sess["auth_state"] = "good-state"

        resp = client.get("/auth/callback?code=test-code&state=bad-state")
        assert resp.status_code == 302
        assert "/auth/login" in resp.headers["Location"]

    @patch("ph_stocks_advisor.web.auth._build_msal_app")
    def test_callback_token_error_shows_login(self, mock_msal, client):
        mock_app = MagicMock()
        mock_app.acquire_token_by_authorization_code.return_value = {
            "error": "invalid_grant",
            "error_description": "Code expired.",
        }
        mock_msal.return_value = mock_app

        with client.session_transaction() as sess:
            sess["auth_state"] = "test-state"

        resp = client.get("/auth/callback?code=bad-code&state=test-state")
        assert resp.status_code == 200
        assert b"Code expired" in resp.data


# ---------------------------------------------------------------------------
# Tests — logout
# ---------------------------------------------------------------------------


class TestLogout:
    """The /auth/logout route clears the session and redirects."""

    def test_logout_clears_session(self, client):
        # Simulate a logged-in Microsoft user.
        with client.session_transaction() as sess:
            sess["user"] = {
                "name": "Test",
                "email": "t@e.com",
                "oid": "123",
                "provider": "microsoft",
            }

        resp = client.get("/auth/logout")
        assert resp.status_code == 302
        assert "login.microsoftonline.com" in resp.headers["Location"]
        clear_data = resp.headers.get("Clear-Site-Data", "")
        assert '"cookies"' in clear_data
        assert '"storage"' in clear_data
        assert '"cache"' in clear_data

        with client.session_transaction() as sess:
            assert "user" not in sess


# ---------------------------------------------------------------------------
# Tests — authenticated access
# ---------------------------------------------------------------------------


class TestAuthenticatedAccess:
    """Logged-in users can access protected routes."""

    @patch("ph_stocks_advisor.web.app.get_repository")
    def test_index_accessible_when_logged_in(self, mock_repo, client):
        repo_instance = MagicMock()
        repo_instance.list_recent_symbols.return_value = []
        mock_repo.return_value = repo_instance

        with client.session_transaction() as sess:
            sess["user"] = {"name": "Test", "email": "t@e.com", "oid": "123"}

        resp = client.get("/")
        assert resp.status_code == 200

    @patch("ph_stocks_advisor.data.services.price.fetch_stock_price", return_value=None)
    @patch("ph_stocks_advisor.web.app.get_repository")
    def test_logged_in_user_can_view_ticker_outside_recent_5(self, mock_repo, _mock_price, client):
        from datetime import UTC, datetime

        from ph_stocks_advisor.infra.repository import ReportRecord

        older_record = ReportRecord(
            id=99,
            symbol="GLO",
            verdict="BUY",
            summary="**Executive Summary:**\nGLO full report.",
            price_section="",
            dividend_section="",
            movement_section="",
            valuation_section="",
            controversy_section="",
            created_at=datetime.now(tz=UTC),
        )
        repo_instance = MagicMock()
        repo_instance.get_latest_by_symbol.return_value = older_record
        repo_instance.list_recent_symbols.return_value = []
        repo_instance.list_user_symbols.return_value = []
        mock_repo.return_value = repo_instance

        with client.session_transaction() as sess:
            sess["user"] = {"name": "Test", "email": "t@e.com", "oid": "123"}

        resp = client.get("/report/GLO")
        assert resp.status_code == 200
        assert b"GLO full report." in resp.data


# ---------------------------------------------------------------------------
# Tests — Google OAuth2 sign-in
# ---------------------------------------------------------------------------


class TestGoogleSignin:
    """The /auth/google/signin route redirects to Google's auth endpoint."""

    def test_google_signin_redirects_to_google(self, google_client):
        resp = google_client.get("/auth/google/signin")
        assert resp.status_code == 302
        assert "accounts.google.com" in resp.headers["Location"]
        assert "test-google-client-id" in resp.headers["Location"]

    def test_login_page_shows_google_button(self, google_client):
        resp = google_client.get("/auth/login")
        assert resp.status_code == 200
        assert b"Sign in with Google" in resp.data


class TestGoogleCallback:
    """The /auth/google/callback route exchanges the code for user info."""

    @patch("ph_stocks_advisor.web.auth.get_repository")
    @patch("ph_stocks_advisor.web.auth.http_requests.get")
    @patch("ph_stocks_advisor.web.auth.http_requests.post")
    def test_google_callback_sets_session_and_persists_user(self, mock_post, mock_get, mock_repo, google_client):
        """Google callback sets session user and persists to DB."""
        mock_post.return_value = MagicMock(
            status_code=200,
            json=lambda: {"access_token": "fake-access-token"},
        )
        mock_get.return_value = MagicMock(
            status_code=200,
            json=lambda: {
                "name": "Maria Santos",
                "email": "maria@gmail.com",
                "sub": "google-sub-456",
            },
        )

        repo_instance = MagicMock()
        repo_instance.get_user.return_value = UserRecord(
            oid="google-sub-456",
            name="Maria Santos",
            email="maria@gmail.com",
            provider="google",
        )
        mock_repo.return_value = repo_instance

        with google_client.session_transaction() as sess:
            sess["google_state"] = "test-google-state"

        resp = google_client.get("/auth/google/callback?code=test-code&state=test-google-state")
        assert resp.status_code == 302

        with google_client.session_transaction() as sess:
            assert sess["user"]["name"] == "Maria Santos"
            assert sess["user"]["email"] == "maria@gmail.com"
            assert sess["user"]["provider"] == "google"

        repo_instance.save_user.assert_called_once()
        saved_user = repo_instance.save_user.call_args[0][0]
        assert saved_user.oid == "google-sub-456"
        assert saved_user.email == "maria@gmail.com"
        assert saved_user.provider == "google"

    def test_google_callback_state_mismatch(self, google_client):
        with google_client.session_transaction() as sess:
            sess["google_state"] = "good-state"

        resp = google_client.get("/auth/google/callback?code=test-code&state=bad-state")
        assert resp.status_code == 302
        assert "/auth/login" in resp.headers["Location"]

    @patch("ph_stocks_advisor.web.auth.http_requests.post")
    def test_google_callback_token_error(self, mock_post, google_client):
        mock_post.return_value = MagicMock(status_code=400, text="invalid_grant")

        with google_client.session_transaction() as sess:
            sess["google_state"] = "test-state"

        resp = google_client.get("/auth/google/callback?code=bad-code&state=test-state")
        assert resp.status_code == 200
        assert b"Could not exchange" in resp.data


class TestGoogleLogout:
    """Google users get redirected to the login page on logout."""

    def test_google_user_logout_redirects_to_login(self, google_client):
        with google_client.session_transaction() as sess:
            sess["user"] = {
                "name": "Maria",
                "email": "m@gmail.com",
                "oid": "456",
                "provider": "google",
            }

        resp = google_client.get("/auth/logout")
        assert resp.status_code == 302
        assert "/auth/login" in resp.headers["Location"]
        clear_data = resp.headers.get("Clear-Site-Data", "")
        assert '"cookies"' in clear_data
        assert '"storage"' in clear_data
        assert '"cache"' in clear_data

        with google_client.session_transaction() as sess:
            assert "user" not in sess


# ---------------------------------------------------------------------------
# Tests — Local dev user-type toggle
# ---------------------------------------------------------------------------


class TestSwitchType:
    """When auth is disabled, users can toggle between NORMAL and ELEVATED."""

    @patch("ph_stocks_advisor.web.app.get_repository")
    def test_switch_toggles_to_elevated(self, mock_repo, anon_client):
        mock_repo.return_value = MagicMock()
        mock_repo.return_value.list_user_symbols.return_value = []

        # Default is NORMAL (0); first switch should set ELEVATED (1).
        resp = anon_client.post("/auth/switch-type")
        assert resp.status_code == 302
        with anon_client.session_transaction() as sess:
            assert sess["dev_user_type"] == 1

    @patch("ph_stocks_advisor.web.app.get_repository")
    def test_switch_toggles_back_to_normal(self, mock_repo, anon_client):
        mock_repo.return_value = MagicMock()
        mock_repo.return_value.list_user_symbols.return_value = []

        # Set to elevated first, then toggle back.
        with anon_client.session_transaction() as sess:
            sess["dev_user_type"] = 1
        resp = anon_client.post("/auth/switch-type")
        assert resp.status_code == 302
        with anon_client.session_transaction() as sess:
            assert sess["dev_user_type"] == 0

    @patch("ph_stocks_advisor.web.app.get_repository")
    def test_current_user_reflects_toggled_type(self, mock_repo, anon_client):
        mock_repo.return_value = MagicMock()
        mock_repo.return_value.list_user_symbols.return_value = []

        # Toggle to elevated.
        anon_client.post("/auth/switch-type")
        # The index page should be accessible and the user type updated.
        resp = anon_client.get("/")
        assert resp.status_code == 200

    def test_switch_type_ignored_when_auth_enabled(self, client):
        """When OAuth is configured, the switch-type endpoint is a no-op redirect."""
        resp = client.post("/auth/switch-type")
        assert resp.status_code == 302
        # Should redirect to index, not toggle anything.
        assert "/" in resp.headers["Location"]


class TestOptimisticLoginPreflight:
    """Optimistic nav preflights must not consume one-shot login_prompt."""

    def test_optimistic_preflight_preserves_login_prompt_until_real_navigation(self, client):
        prompt = "Sign in to analyse GLO — saved reports are only free for the 5 most recent tickers."
        with client.session_transaction() as sess:
            sess["login_prompt"] = prompt

        preflight = client.get("/auth/login", headers={"X-Optimistic-Nav": "1"})
        assert preflight.status_code == 200
        assert prompt in preflight.get_data(as_text=True)

        real_nav = client.get("/auth/login")
        assert real_nav.status_code == 200
        assert prompt in real_nav.get_data(as_text=True)

        third_nav = client.get("/auth/login")
        assert third_nav.status_code == 200
        assert prompt not in third_nav.get_data(as_text=True)


class TestElevatedAuthorizationAndEndpoints:
    """Verify elevated_required, is_elevated_user, and preserved endpoint names."""

    def test_is_elevated_user_helper(self):
        from ph_stocks_advisor.infra.repository import UserType
        from ph_stocks_advisor.web.auth import is_elevated_user

        assert is_elevated_user(None) is False
        assert is_elevated_user({"user_type": UserType.NORMAL}) is False
        assert is_elevated_user({"user_type": UserType.ELEVATED}) is True

    def test_extracted_endpoints_preserve_url_for_names(self, app):
        with app.test_request_context():
            from flask import url_for

            assert url_for("index") == "/"
            assert url_for("disclaimer") == "/disclaimer"
            assert url_for("report", symbol="BDO") == "/report/BDO"
            assert url_for("history", symbol="BDO") == "/history/BDO"
            assert url_for("portfolio.get_holding", symbol="BDO") == "/api/holdings/BDO"
            assert url_for("portfolio.get_portfolio_report", symbol="BDO") == "/api/portfolio-report/BDO"

    def test_elevated_required_blocks_normal_user_across_holdings_routes(self, anon_client):
        resp = anon_client.get("/api/holdings/BDO")
        assert resp.status_code == 403
        assert resp.get_json()["error"] == "Elevated access required"

        with anon_client.session_transaction() as sess:
            sess["dev_user_type"] = 1
        with patch("ph_stocks_advisor.web.app.get_repository") as mock_repo:
            mock_repo.return_value.get_holding.return_value = None
            ok_resp = anon_client.get("/api/holdings/bdo.ps")
        assert ok_resp.status_code == 200
        mock_repo.return_value.get_holding.assert_called_once_with("dev@localhost", "BDO")

    def test_route_modules_do_not_import_web_app(self):
        from pathlib import Path

        web_dir = Path(__file__).resolve().parent.parent / "ph_stocks_advisor" / "web"
        for filename in ("meta_routes.py", "analysis_routes.py", "portfolio_routes.py"):
            source = (web_dir / filename).read_text(encoding="utf-8")
            assert "from ph_stocks_advisor.web import app" not in source
            assert "web_app." not in source

    def test_route_modules_work_with_standalone_web_deps(self):
        from datetime import datetime
        from unittest.mock import MagicMock

        from flask import Flask

        from ph_stocks_advisor.web.meta_routes import register_meta_routes
        from ph_stocks_advisor.web.portfolio_routes import create_portfolio_blueprint
        from ph_stocks_advisor.web.runtime import PHT, WebDeps

        fake_repo = MagicMock()
        fake_repo.get_holding.return_value = None
        fake_redis = MagicMock()
        fake_settings = MagicMock(auth_enabled=False, web_app_url="http://localhost:5180")
        now = datetime(2026, 4, 15, 16, 0, tzinfo=PHT)
        deps = WebDeps(
            get_settings=lambda: fake_settings,
            get_repository=lambda: fake_repo,
            get_redis=lambda: fake_redis,
            is_market_open=lambda: False,
            next_close_label=lambda: "",
            next_trading_close=lambda _now=None: now,
            is_past_cutoff=lambda _now=None: True,
            last_cutoff=lambda _now=None: now,
            next_cutoff=lambda _now=None: now,
            cutoff_label=lambda: "",
            is_report_fresh=lambda _created_at: True,
            app_version=lambda: "0.0.0-test",
            asset_rev=lambda: "testrev",
            render_markdown_html=lambda text: text,
            reserve_quota=lambda *_a, **_kw: (True, 10),
            release_quota=lambda *_a, **_kw: None,
            get_remaining_quota=lambda *_a, **_kw: 10,
        )

        bare_app = Flask(__name__)
        bare_app.secret_key = "test-secret"
        register_meta_routes(bare_app, deps)
        bare_app.register_blueprint(create_portfolio_blueprint(deps))

        with bare_app.test_client() as test_client:
            health = test_client.get("/healthz")
            assert health.status_code == 200
            assert health.get_json() == {"status": "healthy", "checks": {"redis": "ok", "database": "ok"}}

            with test_client.session_transaction() as sess:
                sess["dev_user_type"] = 1
            holding = test_client.get("/api/holdings/bdo.ps")
            assert holding.status_code == 200
            fake_repo.get_holding.assert_called_once_with("dev@localhost", "BDO")


class TestCallbackHardening:
    """Forged, replayed and failing OAuth callbacks."""

    @patch("ph_stocks_advisor.web.auth.http_requests.post")
    def test_google_callback_without_any_state_is_rejected(self, mock_post, google_client):
        """Login CSRF: a session that never started sign-in has no state to match."""
        resp = google_client.get("/auth/google/callback?code=ATTACKER")
        assert resp.status_code == 302
        assert "/auth/login" in resp.location
        mock_post.assert_not_called()

    @patch("ph_stocks_advisor.web.auth._build_msal_app")
    def test_microsoft_callback_without_any_state_is_rejected(self, mock_msal, client):
        resp = client.get("/auth/callback?code=ATTACKER")
        assert "/auth/login" in resp.location
        mock_msal.assert_not_called()

    @patch("ph_stocks_advisor.web.auth.http_requests.post")
    def test_state_is_single_use(self, mock_post, google_client):
        mock_post.return_value = MagicMock(status_code=400, text="bad")
        with google_client.session_transaction() as sess:
            sess["google_state"] = "s1"
        google_client.get("/auth/google/callback?code=A&state=s1")
        assert google_client.get("/auth/google/callback?code=A&state=s1").status_code == 302
        mock_post.assert_called_once()

    @patch("ph_stocks_advisor.web.auth.http_requests.post")
    def test_unreachable_google_shows_the_login_page_with_its_options(self, mock_post, google_client):
        import requests

        mock_post.side_effect = requests.ConnectionError("down")
        with google_client.session_transaction() as sess:
            sess["google_state"] = "s1"
        resp = google_client.get("/auth/google/callback?code=A&state=s1")
        assert resp.status_code == 200
        assert "Could not reach Google" in resp.text
        assert "/auth/google/signin" in resp.text

    def test_cancelled_microsoft_sign_in_still_offers_sign_in(self, client):
        with client.session_transaction() as sess:
            sess["auth_state"] = "s1"
        resp = client.get("/auth/callback?state=s1&error=access_denied&error_description=Cancelled")
        assert "Cancelled" in resp.text
        assert "/auth/signin" in resp.text

    @pytest.mark.parametrize("url", ["//evil.com", "///evil.com", "/\\\\evil.com", "https://evil.com", "/a\nb", "evil"])
    def test_redirect_target_never_leaves_the_site(self, app, url):
        from ph_stocks_advisor.web.auth import _safe_redirect_url

        with app.test_request_context():
            assert _safe_redirect_url(url) == "/"
            assert _safe_redirect_url("/report/TEL?x=1") == "/report/TEL?x=1"

    @patch("ph_stocks_advisor.web.app.get_repository")
    def test_guest_returns_to_the_requested_report_after_signing_in(self, mock_repo, client):
        from ph_stocks_advisor.web.auth import _safe_redirect_url

        mock_repo.return_value.get_latest_by_symbol.return_value = None
        mock_repo.return_value.list_recent_symbols.return_value = []
        client.get("/report/OLDX?from=mail")
        with client.session_transaction() as sess:
            next_url = sess["next_url"]
        with client.application.test_request_context():
            assert _safe_redirect_url(next_url) == "/report/OLDX?from=mail"

    @pytest.mark.parametrize(
        "secret", ["change-me-to-a-random-secret", "ph-stocks-advisor-change-me-in-production", ""]
    )
    def test_published_secret_keys_are_refused_when_auth_is_on(self, _google_env, monkeypatch, secret):
        from ph_stocks_advisor.infra.config import get_settings

        monkeypatch.setenv("FLASK_SECRET_KEY", secret)
        get_settings.cache_clear()
        try:
            settings = get_settings()
            settings.google_client_id = "configured"
            settings.flask_secret_key = secret
            with pytest.raises(RuntimeError, match="FLASK_SECRET_KEY"):
                create_app()
        finally:
            get_settings.cache_clear()
