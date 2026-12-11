"""Public metadata, PWA manifest/service-worker, and health check routes."""

from __future__ import annotations

import json
from pathlib import Path

from flask import Flask, Response, jsonify, render_template, request

from ph_stocks_advisor.infra.repository import ReportStore
from ph_stocks_advisor.web.runtime import WebDeps


def register_meta_routes(app: Flask, deps: WebDeps) -> None:
    """Register version, disclaimer, PWA, and health routes directly on *app*."""

    def _version_payload() -> dict[str, str]:
        return {"version": deps.app_version(), "asset_rev": deps.asset_rev()}

    @app.route("/version.json")
    def version_json():
        """Machine-readable version (monitoring, CI, deploy smoke-checks)."""
        return jsonify(_version_payload())

    @app.route("/version")
    def version():
        """Version page — HTML for browsers, JSON for API clients."""
        accept = request.accept_mimetypes
        if accept.quality("text/html") <= accept.quality("application/json"):
            return jsonify(_version_payload())
        return render_template(
            "version.html",
            asset_rev=deps.asset_rev(),
            image_ref=f"ghcr.io/phdwight/agentic-ph-stocks-advisor:{deps.app_version()}",
        )

    @app.route("/disclaimer")
    def disclaimer():
        """Public disclaimer / terms-of-use page."""
        return render_template("disclaimer.html")

    @app.route("/offline")
    def offline():
        """Public offline fallback shell pre-cached by the PWA service worker."""
        return render_template("offline.html")

    @app.route("/manifest.webmanifest")
    def manifest():
        """Web App Manifest enabling standalone PWA installation."""
        rev = deps.asset_rev()
        shortcut_icon = {"src": f"/static/icons/icon-192.png?v={rev}", "sizes": "192x192", "type": "image/png"}
        payload = {
            "id": "/",
            "name": "PH Stocks Advisor",
            "short_name": "PH Stocks",
            "description": (
                "Multi-agent AI equity research, valuation, dividend, and risk verdicts "
                "for Philippine Stock Exchange (PSE) stocks."
            ),
            "start_url": "/?source=pwa",
            "scope": "/",
            "display": "standalone",
            "display_override": ["standalone", "minimal-ui"],
            "orientation": "portrait-primary",
            "background_color": "#f8fafc",
            "theme_color": "#0d9488",
            "categories": ["finance", "business", "productivity"],
            "icons": [
                {
                    "src": f"/static/icons/icon-192.png?v={rev}",
                    "sizes": "192x192",
                    "type": "image/png",
                    "purpose": "any",
                },
                {
                    "src": f"/static/icons/icon-512.png?v={rev}",
                    "sizes": "512x512",
                    "type": "image/png",
                    "purpose": "any",
                },
                {
                    "src": f"/static/icons/icon-maskable-512.png?v={rev}",
                    "sizes": "512x512",
                    "type": "image/png",
                    "purpose": "maskable",
                },
                {
                    "src": f"/static/icons/icon.svg?v={rev}",
                    "sizes": "any",
                    "type": "image/svg+xml",
                    "purpose": "any",
                },
            ],
            "shortcuts": [
                {
                    "name": "Search PSE Stock",
                    "short_name": "Search",
                    "description": "Jump straight to ticker analysis",
                    "url": "/?focus=search",
                    "icons": [shortcut_icon],
                },
                {
                    "name": "Disclaimer & Terms",
                    "short_name": "Disclaimer",
                    "description": "Read methodology and disclaimer",
                    "url": "/disclaimer",
                    "icons": [shortcut_icon],
                },
            ],
        }
        resp = Response(json.dumps(payload), mimetype="application/manifest+json")
        resp.headers["Cache-Control"] = "public, max-age=3600"
        return resp

    @app.route("/sw.js")
    def service_worker():
        """Root-scoped PWA Service Worker stamped with the static asset hash."""
        rev = deps.asset_rev()
        sw_path = Path(__file__).resolve().parent / "static" / "sw.js"
        body = sw_path.read_text(encoding="utf-8")
        script = f'const ASSET_REV = "{rev}";\n{body}'
        resp = Response(script, mimetype="application/javascript")
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        resp.headers["Service-Worker-Allowed"] = "/"
        return resp

    @app.route("/healthz")
    def healthz():
        """Heartbeat endpoint for liveness / readiness probes."""
        checks: dict[str, str] = {}
        healthy = True

        try:
            r = deps.get_redis()
            r.ping()
            checks["redis"] = "ok"
        except Exception:
            checks["redis"] = "error"
            healthy = False

        try:
            repo: ReportStore = deps.get_repository()
            repo.list_recent_symbols(limit=1)
            checks["database"] = "ok"
        except Exception:
            checks["database"] = "error"
            healthy = False

        status_code = 200 if healthy else 503
        return jsonify({"status": "healthy" if healthy else "unhealthy", "checks": checks}), status_code
