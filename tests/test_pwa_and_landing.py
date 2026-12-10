"""Tests for PWA endpoints, manifest/icons, service worker, and modernized landing page."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest

from ph_stocks_advisor.infra.repository import ReportRecord
from ph_stocks_advisor.web.app import _asset_rev, create_app


@pytest.fixture
def anon_client(monkeypatch):
    monkeypatch.delenv("ENTRA_CLIENT_ID", raising=False)
    monkeypatch.delenv("ENTRA_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("GOOGLE_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("WEBAUTHN_RP_ID", raising=False)
    monkeypatch.setenv("DB_BACKEND", "sqlite")
    monkeypatch.setenv("SQLITE_PATH", ":memory:")

    from ph_stocks_advisor.infra.config import get_settings

    get_settings.cache_clear()
    s = get_settings()
    s.entra_client_id = ""
    s.entra_client_secret = ""
    s.google_client_id = ""
    s.google_client_secret = ""
    s.webauthn_rp_id = ""

    app = create_app()
    app.config["TESTING"] = True
    yield app.test_client()
    get_settings.cache_clear()


class TestPwaManifestAndServiceWorker:
    def test_manifest_endpoint_is_valid_and_installable(self, anon_client):
        resp = anon_client.get("/manifest.webmanifest")
        assert resp.status_code == 200
        assert resp.mimetype == "application/manifest+json"

        data = resp.get_json()
        assert data["name"] == "PH Stocks Advisor"
        assert data["short_name"] == "PH Stocks"
        assert data["display"] == "standalone"
        assert data["start_url"] == "/?source=pwa"
        assert data["scope"] == "/"

        purposes = {(icon["sizes"], icon["purpose"]) for icon in data["icons"]}
        assert ("192x192", "any") in purposes
        assert ("512x512", "any") in purposes
        assert ("512x512", "maskable") in purposes

        # Every icon declared in the manifest must actually be served
        for icon in data["icons"]:
            path = icon["src"].split("?")[0]
            icon_resp = anon_client.get(path)
            assert icon_resp.status_code == 200, f"Missing icon at {path}"
            assert len(icon_resp.data) > 100

    def test_apple_touch_icon_is_served(self, anon_client):
        resp = anon_client.get("/static/icons/apple-touch-icon.png")
        assert resp.status_code == 200
        assert resp.data.startswith(b"\x89PNG\r\n\x1a\n")

    def test_service_worker_served_at_root_scope_with_asset_rev(self, anon_client):
        resp = anon_client.get("/sw.js")
        assert resp.status_code == 200
        assert resp.mimetype == "application/javascript"
        assert resp.headers.get("Service-Worker-Allowed") == "/"
        assert "no-store" in (resp.headers.get("Cache-Control") or "")

        body = resp.get_data(as_text=True)
        assert f'const ASSET_REV = "{_asset_rev()}";' in body
        assert 'caches.match("/offline")' in body

    def test_offline_page_is_public(self, anon_client):
        resp = anon_client.get("/offline")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert "offline" in html.lower()
        assert 'id="offline-retry-btn"' in html


class TestModernLandingPage:
    @patch("ph_stocks_advisor.web.app.trading_calendar.is_market_open", return_value=False)
    @patch("ph_stocks_advisor.web.app.get_repository")
    def test_landing_page_pwa_shell_and_csp_cleanliness(self, mock_repo, _mock_open, anon_client):
        repo = MagicMock()
        repo.list_recent_symbols.return_value = []
        repo.list_user_symbols.return_value = []
        mock_repo.return_value = repo

        resp = anon_client.get("/")
        assert resp.status_code == 200

        csp = resp.headers.get("Content-Security-Policy") or ""
        assert "worker-src 'self'" in csp
        assert "manifest-src 'self'" in csp

        html = resp.get_data(as_text=True)
        # Required PWA head metadata
        assert 'rel="manifest" href="/manifest.webmanifest"' in html
        assert "viewport-fit=cover" in html
        assert 'name="apple-mobile-web-app-capable" content="yes"' in html
        assert "apple-touch-icon.png" in html
        assert "pwa.js" in html

        # Strictly no inline <script> blocks (enforced by script-src 'self')
        inline_scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", html, flags=re.IGNORECASE)
        assert inline_scripts == []

        # Market status pill, mobile tabbar, and all 6 specialists rendered
        assert "PSE Closed" in html
        assert 'class="mobile-tabbar"' in html
        for specialist in (
            "Price Analysis",
            "Valuation &amp; Fair Value",
            "Dividend Sustainability",
            "Momentum &amp; Trend",
            "Market Sentiment",
            "Controversy &amp; Risk",
        ):
            assert specialist in html

        # Recent section hidden when there are no stocks yet
        assert 'id="recent-stocks" style="display:none;"' in html

    @patch("ph_stocks_advisor.web.app.trading_calendar.is_market_open", return_value=True)
    @patch("ph_stocks_advisor.web.app.get_repository")
    def test_landing_page_shows_live_market_pill_and_recent_stocks(self, mock_repo, _mock_open, anon_client):
        record = ReportRecord(
            id=1,
            symbol="BDO",
            verdict="BUY",
            summary="ok",
            price_section="",
            dividend_section="",
            movement_section="",
            valuation_section="",
            controversy_section="",
            created_at=datetime.now(tz=UTC),
            score=78,
        )
        repo = MagicMock()
        repo.list_recent_symbols.return_value = [record]
        repo.list_user_symbols.return_value = [record]
        mock_repo.return_value = repo

        resp = anon_client.get("/")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert "PSE Open" in html
        assert 'id="recent-stocks" style="display:none;"' not in html
        assert 'href="/report/BDO"' in html
        assert "Welcome," in html
        assert "Local Developer" in html


class TestOptimisticNavigationUI:
    @patch("ph_stocks_advisor.web.app.trading_calendar.is_market_open", return_value=False)
    @patch("ph_stocks_advisor.web.app.get_repository")
    def test_base_shell_includes_skeleton_templates_toast_and_nav_script(self, mock_repo, _mock_open, anon_client):
        repo = MagicMock()
        repo.list_recent_symbols.return_value = []
        repo.list_user_symbols.return_value = []
        mock_repo.return_value = repo

        resp = anon_client.get("/")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)

        assert "nav.js" in html
        assert 'id="nav-toast"' in html
        assert "data-nav-toast-msg" in html
        assert "data-nav-toast-retry" in html
        assert "data-nav-toast-close" in html
        assert 'id="nav-status"' in html

        for view in ("report", "history", "index", "page", "login"):
            assert f'data-skeleton-view="{view}"' in html
        assert "data-skeleton-symbol" in html

        # Strictly no inline <script> blocks (enforced by script-src 'self')
        inline_scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", html, flags=re.IGNORECASE)
        assert inline_scripts == []

    def test_nav_js_and_service_worker_handoff_are_served(self, anon_client):
        nav_resp = anon_client.get("/static/nav.js")
        assert nav_resp.status_code == 200
        nav_js = nav_resp.get_data(as_text=True)
        assert "window.OptimisticNav" in nav_js
        assert "X-Optimistic-Nav" in nav_js
        assert "captureSnapshot" in nav_js
        assert "restoreSnapshot" in nav_js
        assert "renderSkeleton" in nav_js
        assert "rollback" in nav_js
        assert "^\\/auth\\/login" in nav_js
        assert "resetOAuthButtons" in nav_js

        sw_js = anon_client.get("/sw.js").get_data(as_text=True)
        assert "ph-stocks-nav-handoff" in sw_js
        assert "X-Optimistic-Nav" in sw_js
        assert "confirmAndParkNavigation" in sw_js
        assert "takeParkedNavigation" in sw_js

        app_js = anon_client.get("/static/app.js").get_data(as_text=True)
        assert "OptimisticNav.begin(" in app_js
        assert "OptimisticNav.navigate(" in app_js
        assert "transition.commit(" in app_js
        assert "transition.rollback(" in app_js

        pwa_js = anon_client.get("/static/pwa.js").get_data(as_text=True)
        assert "OptimisticNav.begin(" in pwa_js
        assert "transition.commit(" in pwa_js
        assert "transition.rollback(" in pwa_js

        passkey_js = anon_client.get("/static/passkey.js").get_data(as_text=True)
        assert "OptimisticNav.begin(" in passkey_js
        assert "confirmCodeStage" in passkey_js

        css = anon_client.get("/static/style.css").get_data(as_text=True)
        assert ".skeleton-view" in css
        assert ".nav-toast" in css
        assert "@keyframes sk-shimmer" in css
        assert ".sk-login-title" in css
        assert ".signin-btn-spinner" in css

    def test_login_page_renders_optimistic_oauth_spinners_and_login_skeleton(self, anon_client):
        from ph_stocks_advisor.infra.config import get_settings

        s = get_settings()
        s.entra_client_id = "test-ms-id"
        s.entra_client_secret = "test-ms-secret"
        s.google_client_id = "test-google-id"
        s.google_client_secret = "test-google-secret"

        resp = anon_client.get("/auth/login")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)

        assert '<template data-skeleton-view="login"' in html
        assert '<progress aria-label="Loading" class="loading-spinner signin-btn-spinner" hidden></progress>' in html
        assert 'data-pending-label="Redirecting to Microsoft…"' in html
        assert 'data-pending-label="Redirecting to Google…"' in html


class TestModernWebGuidance:
    @patch("ph_stocks_advisor.web.app.trading_calendar.is_market_open", return_value=False)
    @patch("ph_stocks_advisor.web.app.get_repository")
    def test_base_shell_native_dialog_popover_and_meta(self, mock_repo, _mock_open, anon_client):
        repo = MagicMock()
        repo.list_recent_symbols.return_value = []
        repo.list_user_symbols.return_value = []
        mock_repo.return_value = repo

        resp = anon_client.get("/")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)

        assert '<meta name="color-scheme" content="light dark">' in html
        assert '<meta name="text-scale" content="scale">' in html
        assert '<nav class="navbar" aria-label="Primary">' in html
        assert 'aria-current="page" data-nav-search' in html
        assert 'aria-controls="recent-sidebar"' in html
        assert 'role="region" aria-label="Notifications"' in html
        assert 'id="nav-toast" class="nav-toast" popover="manual"' in html
        assert 'popovertarget="nav-toast" popovertargetaction="hide"' in html
        assert '<th scope="col">Ticker</th>' in html
        assert '<th scope="col"><span class="sr-only">Actions</span></th>' in html

        # Native top-layer <dialog> without redundant role="dialog" / aria-modal
        assert '<dialog id="ios-install-sheet" class="ios-sheet-dialog" closedby="any"' in html
        assert (
            'id="ios-install-sheet" class="ios-sheet-dialog" closedby="any" aria-labelledby="ios-sheet-title"' in html
        )

    @patch("ph_stocks_advisor.data.services.price.fetch_stock_price", return_value=None)
    @patch("ph_stocks_advisor.web.app.trading_calendar.is_market_open", return_value=False)
    @patch("ph_stocks_advisor.web.app.get_repository")
    def test_report_page_uses_native_holdings_dialog_and_progress_spinner(
        self, mock_repo, _mock_open, _mock_price, anon_client
    ):
        with anon_client.session_transaction() as sess:
            sess["user"] = {
                "name": "Test Elevated",
                "email": "elevated@test.com",
                "oid": "test-elevated-oid",
                "provider": "local",
                "user_type": 1,
            }
        record = ReportRecord(
            id=1,
            symbol="BDO",
            verdict="BUY",
            summary="Good bank.",
            price_section="Price ok.",
            dividend_section="Dividend ok.",
            movement_section="Movement ok.",
            valuation_section="Valuation ok.",
            controversy_section="No risks.",
            created_at=datetime.now(tz=UTC),
            score=75,
        )
        repo = MagicMock()
        repo.get_latest_by_symbol.return_value = record
        repo.list_user_symbols.return_value = [record]
        repo.list_recent_symbols.return_value = [record]
        repo.list_by_symbol.return_value = [record]
        repo.get_holding.return_value = None
        repo.get_portfolio_report.return_value = None
        mock_repo.return_value = repo

        resp = anon_client.get("/report/BDO")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert '<dialog id="holdings-modal" class="modal-dialog" closedby="any"' in html
        assert 'aria-labelledby="holdings-modal-title"' in html
        assert 'class="loading-spinner inline-spinner"' in html
        assert 'id="recent-sidebar" class="sidebar"' in html
        assert '<ul class="sidebar-history" role="list">' in html
        assert '<ul class="sidebar-tickers" role="list">' in html

        hist_resp = anon_client.get("/history/BDO")
        assert hist_resp.status_code == 200
        hist_html = hist_resp.get_data(as_text=True)
        assert 'tabindex="0" role="region" aria-labelledby="history-heading" class="table-wrapper"' in hist_html
        assert '<th scope="col">ID</th>' in hist_html
        assert '<th scope="col">Verdict</th>' in hist_html

        ver_resp = anon_client.get("/version", headers={"Accept": "text/html"})
        assert ver_resp.status_code == 200
        assert '<th scope="row">Application version</th>' in ver_resp.get_data(as_text=True)

    def test_modern_css_features_present_and_root_font_size_unpinned(self, anon_client):
        css = anon_client.get("/static/style.css").get_data(as_text=True)
        assert "overscroll-behavior: contain;" in css
        assert "@view-transition" in css
        assert "text-wrap: balance;" in css
        assert "text-wrap: pretty;" in css
        assert "font-size-adjust: from-font;" in css
        assert "font-size-adjust: ch-width from-font;" in css
        assert "container-type: scroll-state;" in css
        assert "@container scroll-state(scrollable: block-start)" in css
        assert "transition-behavior: allow-discrete;" in css
        assert "@starting-style" in css
        assert "@container (width < 520px)" in css
        assert not re.search(r"html\s*\{[^}]*font-size\s*:\s*16px", css, flags=re.DOTALL)

    def test_modern_js_passkey_polling_and_drawer_modality(self, anon_client):
        passkey_js = anon_client.get("/static/passkey.js").get_data(as_text=True)
        assert "parseRequestOptionsFromJSON" in passkey_js
        assert "parseCreationOptionsFromJSON" in passkey_js
        assert "cred.toJSON" in passkey_js
        assert "signalUnknownCredential" in passkey_js

        app_js = anon_client.get("/static/app.js").get_data(as_text=True)
        assert 'priority: "low"' in app_js
        assert 'role="list"' in app_js

        portfolio_js = anon_client.get("/static/portfolio.js").get_data(as_text=True)
        assert 'priority: "low"' in portfolio_js
        assert ":user-invalid" in portfolio_js

        pwa_js = anon_client.get("/static/pwa.js").get_data(as_text=True)
        assert "el.inert = true" in pwa_js
        assert 'sidebar.setAttribute("role", "dialog")' in pwa_js
        assert 'sidebar.setAttribute("aria-modal", "true")' in pwa_js

        nav_js = anon_client.get("/static/nav.js").get_data(as_text=True)
        assert 'setAttribute("aria-current", "page")' in nav_js

    @patch("ph_stocks_advisor.data.services.price.fetch_stock_price", return_value=None)
    @patch("ph_stocks_advisor.web.app.trading_calendar.is_market_open", return_value=False)
    @patch("ph_stocks_advisor.web.app.get_repository")
    def test_security_headers_script_priority_and_forms(self, mock_repo, _mock_open, _mock_price, anon_client):
        record = ReportRecord(
            id=1,
            symbol="BDO",
            verdict="BUY",
            summary="Good bank.",
            price_section="Price ok.",
            dividend_section="Dividend ok.",
            movement_section="Movement ok.",
            valuation_section="Valuation ok.",
            controversy_section="No risks.",
            created_at=datetime.now(tz=UTC),
            score=75,
        )
        repo = MagicMock()
        repo.list_recent_symbols.return_value = []
        repo.list_user_symbols.return_value = [record]
        repo.get_latest_by_symbol.return_value = record
        repo.list_by_symbol.return_value = [record]
        repo.get_holding.return_value = None
        repo.get_portfolio_report.return_value = None
        mock_repo.return_value = repo

        index_resp = anon_client.get("/")
        assert index_resp.status_code == 200
        csp = index_resp.headers.get("Content-Security-Policy", "")
        assert "object-src 'none'" in csp
        assert "base-uri 'none'" in csp
        assert "form-action 'self'" in csp
        assert index_resp.headers.get("Permissions-Policy") == "camera=(), geolocation=(), microphone=()"
        assert index_resp.headers.get("Cross-Origin-Opener-Policy") == "same-origin-allow-popups"
        assert index_resp.headers.get("Cross-Origin-Resource-Policy") == "same-origin"

        index_html = index_resp.get_data(as_text=True)
        assert '<link rel="expect" href="#main-content" blocking="render">' in index_html
        assert "<search>" in index_html
        assert 'autocorrect="off"' in index_html
        assert 'id="marquee-pause-btn"' in index_html
        assert "aria-pressed" not in index_html
        assert "app.js?v=" in index_html
        assert re.search(r'<script src="[^"]*app\.js[^"]*" defer>', index_html)

        with anon_client.session_transaction() as sess:
            sess["user"] = {
                "name": "Test Elevated",
                "email": "elevated@test.com",
                "oid": "test-elevated-oid",
                "provider": "local",
                "user_type": 1,
            }

        report_resp = anon_client.get("/report/BDO")
        assert report_resp.status_code == 200
        report_html = report_resp.get_data(as_text=True)
        assert 'data-portfolio-cooldown="' in report_html
        assert 'data-portfolio-inflight-task-id="' in report_html
        assert "window.__portfolio" not in report_html
        assert re.search(r'<script src="[^"]*report-viz\.js[^"]*" defer fetchpriority="low">', report_html)
        assert re.search(r'<script src="[^"]*portfolio\.js[^"]*" defer fetchpriority="low">', report_html)
        assert 'inputmode="numeric" enterkeyhint="next"' in report_html
        assert 'inputmode="decimal" enterkeyhint="done"' in report_html
        for svg_tag in re.findall(r"<svg\b[^>]*>", index_html + report_html):
            assert 'aria-hidden="true"' in svg_tag

        css = anon_client.get("/static/style.css").get_data(as_text=True)
        assert "@media (prefers-reduced-motion: reduce)" in css
        assert "navigation: none;" in css
        assert ".stock-chips-wrapper:is(:hover, :focus-within, [data-paused]) .stock-chips-row" in css
        assert "light-dark(#64748b, #94a3b8)" in css
        assert "@media (prefers-contrast: more)" in css
        assert "scrollbar-width: none" not in css
        assert "scroll-snap-type: x proximity;" in css
        assert "scroll-snap-align: start;" in css
        assert "@media (forced-colors: active)" in css
        assert "overflow-wrap: break-word;" in css

        app_js = anon_client.get("/static/app.js").get_data(as_text=True)
        assert "fullMsg.slice(" not in app_js
