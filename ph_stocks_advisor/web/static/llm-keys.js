/**
 * PH Stocks Advisor — Customer BYOK API Keys modal (OpenAI & Anthropic).
 *
 * Allows signed-in users (and the local dev account when auth is disabled) to
 * store encrypted OpenAI / Anthropic API keys, verify them live against the
 * provider before saving, pick the active provider (App Default / OpenAI /
 * Anthropic), and remove saved keys anytime.
 *
 * Plaintext keys are cleared from input fields immediately after save and
 * password visibility toggles reset on close so secrets never linger in DOM.
 */
(function () {
  "use strict";

  document.addEventListener("DOMContentLoaded", () => {
    const modal = document.getElementById("llm-keys-modal");
    const openButtons = document.querySelectorAll("[data-open-llm-keys]");
    if (!modal || !openButtons.length) return;

    const closeBtn = document.getElementById("llm-keys-close");
    const errorEl = document.getElementById("llm-keys-error");
    const statusEl = document.getElementById("llm-keys-status");
    const providerRadios = modal.querySelectorAll('input[name="active_llm_provider"]');
    const defaultLabelEl = modal.querySelector("[data-default-provider-label]");
    const forms = modal.querySelectorAll(".llm-key-form");

    const PROVIDER_NAMES = {
      openai: "OpenAI",
      anthropic: "Anthropic",
    };

    const configuredProviders = new Set();
    let lastActiveProvider = "";
    let busy = false;
    let loadSeq = 0;
    let loadController = null;
    let describedInput = null;

    const csrfToken = () => document.querySelector('meta[name="csrf-token"]')?.content || "";

    function safeRelativeRedirect(url) {
      if (
        typeof url !== "string" ||
        !url.startsWith("/") ||
        /^\/[/\\]/.test(url) ||
        /[\x00-\x1f\x7f]/.test(url)
      ) {
        return "/auth/login";
      }
      try {
        const parsed = new URL(url, window.location.href);
        if (parsed.origin !== window.location.origin) return "/auth/login";
        return parsed.pathname + parsed.search + parsed.hash;
      } catch {
        return "/auth/login";
      }
    }

    function redirectIfUnauthorized(resp, data) {
      if (resp.redirected && resp.url && resp.url.includes("/auth/login")) {
        try {
          const parsed = new URL(resp.url, window.location.href);
          if (parsed.origin === window.location.origin) {
            window.location.href = parsed.pathname + parsed.search;
            return true;
          }
        } catch { /* fall through */ }
        window.location.href = "/auth/login";
        return true;
      }
      if (resp.status === 401) {
        window.location.href = data ? safeRelativeRedirect(data.login_url) : "/auth/login";
        return true;
      }
      return false;
    }

    function clearErrorDescription() {
      if (describedInput) {
        describedInput.removeAttribute("aria-describedby");
        describedInput = null;
      }
    }

    function showError(msg, focusEl, deferFocus) {
      if (!modal.open) return;
      clearErrorDescription();
      if (statusEl) statusEl.style.display = "none";
      if (!errorEl) return;
      errorEl.textContent = msg;
      errorEl.style.display = "block";
      if (focusEl && typeof focusEl.setAttribute === "function") {
        focusEl.setAttribute("aria-describedby", "llm-keys-error");
        describedInput = focusEl;
        if (!deferFocus && typeof focusEl.focus === "function") focusEl.focus();
      }
    }

    function showStatus(msg) {
      if (!modal.open) return;
      clearErrorDescription();
      if (errorEl) errorEl.style.display = "none";
      if (!statusEl) return;
      statusEl.textContent = msg;
      statusEl.style.display = "block";
    }

    function clearMessages() {
      clearErrorDescription();
      if (errorEl) errorEl.style.display = "none";
      if (statusEl) statusEl.style.display = "none";
    }

    function setToggleLabel(btn, show) {
      btn.textContent = show ? "Hide" : "Show";
      const provider = btn.closest(".llm-key-form")?.dataset.provider;
      const name = PROVIDER_NAMES[provider] || "";
      // Dynamic aria-label (without aria-pressed) satisfies test_pwa_and_landing.py.
      btn.setAttribute("aria-label", name ? `${show ? "Hide" : "Show"} ${name} API key` : `${show ? "Hide" : "Show"} API key`);
    }

    function resetKeyInputs() {
      modal.querySelectorAll(".llm-key-input").forEach((inp) => {
        inp.value = "";
        inp.type = "password";
      });
      modal.querySelectorAll(".llm-key-toggle").forEach((btn) => {
        setToggleLabel(btn, false);
      });
    }

    function syncNavbarBadges(activeProvider) {
      const label = PROVIDER_NAMES[activeProvider] || "";
      document.querySelectorAll("[data-open-llm-keys]").forEach((btn) => {
        btn.classList.toggle("is-active", Boolean(label));
      });
      document.querySelectorAll("[data-keys-badge]").forEach((badge) => {
        badge.textContent = label;
        badge.hidden = !label;
      });
    }

    function syncRadioControls() {
      providerRadios.forEach((radio) => {
        const isDefault = radio.value === "";
        const isConfigured = isDefault || configuredProviders.has(radio.value);
        radio.disabled = busy || !isConfigured;
        const option = radio.closest(".llm-provider-option");
        if (option) option.classList.toggle("is-disabled", !isConfigured);
      });
    }

    function formatModelTiers(m) {
      if (!m) return "App configured tier models";
      const parts = [];
      if (m.large) parts.push(`${m.large} (summary)`);
      if (m.medium && m.medium !== m.small && m.medium !== m.large) {
        parts.push(`${m.medium} (medium)`);
      }
      if (m.small) parts.push(`${m.small} (specialists)`);
      return parts.length ? parts.join(" · ") : "App configured tier models";
    }

    function renderState(state) {
      const active = state && state.active_provider ? String(state.active_provider) : "";
      lastActiveProvider = active;

      if (defaultLabelEl && state && state.default_provider) {
        const defName = PROVIDER_NAMES[state.default_provider] || state.default_provider;
        defaultLabelEl.textContent = `App Default (${defName})`;
      }

      const keys = (state && state.keys) || {};
      const models = (state && state.models) || {};
      configuredProviders.clear();

      ["openai", "anthropic"].forEach((provider) => {
        const info = keys[provider] || { configured: false, hint: null };
        const isConfigured = Boolean(info.configured);
        const isActive = active === provider;
        if (isConfigured) configuredProviders.add(provider);

        const statusBadge = modal.querySelector(`[data-status-for="${provider}"]`);
        if (statusBadge) {
          statusBadge.classList.remove("is-active", "is-saved");
          if (isActive) {
            statusBadge.textContent = info.hint ? `Active · ${info.hint}` : "Active";
            statusBadge.classList.add("is-active");
          } else if (isConfigured) {
            statusBadge.textContent = info.hint ? `Saved · ${info.hint}` : "Saved";
            statusBadge.classList.add("is-saved");
          } else {
            statusBadge.textContent = "Not configured";
          }
        }

        const modelsEl = modal.querySelector(`[data-models-for="${provider}"]`);
        if (modelsEl && models[provider]) {
          modelsEl.textContent = formatModelTiers(models[provider]);
        }

        const removeBtn = modal.querySelector(`[data-remove-provider="${provider}"]`);
        if (removeBtn) {
          removeBtn.hidden = !isConfigured;
        }
      });

      providerRadios.forEach((radio) => {
        radio.checked = radio.value === active;
      });

      syncRadioControls();
      syncNavbarBadges(active);
    }

    function cancelPendingLoad() {
      loadSeq += 1;
      if (loadController) {
        loadController.abort();
        loadController = null;
      }
    }

    function setBusy(on) {
      busy = on;
      modal.setAttribute("aria-busy", on ? "true" : "false");
      modal.querySelectorAll("button[type='submit'], [data-remove-provider], .llm-key-input, .llm-key-toggle").forEach((el) => {
        el.disabled = on;
      });
      syncRadioControls();
    }

    async function loadState() {
      cancelPendingLoad();
      const seq = loadSeq;
      const controller = typeof AbortController === "function" ? new AbortController() : null;
      loadController = controller;
      clearMessages();
      try {
        const fetchOpts = {
          method: "GET",
          credentials: "same-origin",
          cache: "no-store",
          headers: { Accept: "application/json" },
        };
        if (controller) fetchOpts.signal = controller.signal;
        const resp = await fetch("/api/llm-keys", fetchOpts);
        const data = await resp.json().catch(() => ({}));
        if (seq !== loadSeq || busy) return;
        if (redirectIfUnauthorized(resp, data)) return;
        if (!resp.ok) {
          showError(data.error || "Could not load API key settings.");
          return;
        }
        renderState(data);
      } catch (err) {
        if ((err && err.name === "AbortError") || seq !== loadSeq) return;
        showError("Network error while loading API key settings.");
      } finally {
        if (loadController === controller) loadController = null;
      }
    }

    const closeModal = () => {
      if (!modal.open) return;
      if (window.ModernDialog) {
        window.ModernDialog.closeTopLayer(modal);
      } else {
        modal.close();
      }
    };

    if (window.ModernDialog) window.ModernDialog.wireLightDismiss(modal);
    modal.addEventListener("close", () => {
      cancelPendingLoad();
      clearErrorDescription();
      resetKeyInputs();
    });

    openButtons.forEach((btn) => {
      btn.addEventListener("click", () => {
        resetKeyInputs();
        syncRadioControls();
        if (!modal.open) modal.showModal();
        loadState();
      });
    });

    if (closeBtn) closeBtn.addEventListener("click", closeModal);

    // Password visibility toggles (reset automatically on save & close)
    modal.querySelectorAll(".llm-key-toggle").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (busy) return;
        const targetId = btn.dataset.toggleTarget;
        const input = targetId ? document.getElementById(targetId) : null;
        if (!input) return;
        const show = input.type === "password";
        input.type = show ? "text" : "password";
        setToggleLabel(btn, show);
      });
    });

    // Active provider preference radio switch
    providerRadios.forEach((radio) => {
      radio.addEventListener("change", async () => {
        if (!radio.checked || busy) return;
        cancelPendingLoad();
        clearMessages();
        const chosen = radio.value;
        setBusy(true);
        let focusTarget = radio;
        let redirecting = false;
        try {
          const resp = await fetch("/api/llm-keys/preference", {
            method: "PUT",
            credentials: "same-origin",
            headers: {
              "Content-Type": "application/json",
              Accept: "application/json",
              "X-CSRFToken": csrfToken(),
            },
            body: JSON.stringify({ active_provider: chosen || null }),
          });
          const data = await resp.json().catch(() => ({}));
          if (redirectIfUnauthorized(resp, data)) {
            redirecting = true;
            return;
          }
          if (!resp.ok) {
            let fallbackRadio = radio;
            providerRadios.forEach((r) => {
              const isMatch = r.value === lastActiveProvider;
              r.checked = isMatch;
              if (isMatch) fallbackRadio = r;
            });
            focusTarget = fallbackRadio;
            showError(data.error || "Could not update active AI provider.", fallbackRadio, true);
            return;
          }
          renderState(data);
          const label = chosen ? PROVIDER_NAMES[chosen] || chosen : "App Default";
          showStatus(`Active AI provider switched to ${label}.`);
        } catch {
          let fallbackRadio = radio;
          providerRadios.forEach((r) => {
            const isMatch = r.value === lastActiveProvider;
            r.checked = isMatch;
            if (isMatch) fallbackRadio = r;
          });
          focusTarget = fallbackRadio;
          showError("Network error while updating active AI provider.", fallbackRadio, true);
        } finally {
          setBusy(false);
          if (!redirecting && modal.open && focusTarget && typeof focusTarget.focus === "function") {
            focusTarget.focus();
          }
        }
      });
    });

    // Save & verify API key form submit
    forms.forEach((form) => {
      form.addEventListener("submit", async (evt) => {
        evt.preventDefault();
        if (busy) return;
        clearMessages();

        const provider = form.dataset.provider;
        const input = form.querySelector(".llm-key-input");
        const submitBtn = form.querySelector("button[type='submit']");
        const apiKey = (input ? input.value : "").trim();
        if (!provider || !apiKey) {
          showError("Enter an API key to verify and save.", input);
          return;
        }

        cancelPendingLoad();
        const originalLabel = submitBtn ? submitBtn.textContent : "Verify & Save";
        setBusy(true);
        if (submitBtn) submitBtn.textContent = "Verifying…";

        let focusTarget = null;
        let redirecting = false;
        try {
          const resp = await fetch("/api/llm-keys", {
            method: "POST",
            credentials: "same-origin",
            headers: {
              "Content-Type": "application/json",
              Accept: "application/json",
              "X-CSRFToken": csrfToken(),
            },
            body: JSON.stringify({ provider, api_key: apiKey, activate: true }),
          });
          const data = await resp.json().catch(() => ({}));
          if (redirectIfUnauthorized(resp, data)) {
            redirecting = true;
            return;
          }
          if (!resp.ok) {
            showError(data.error || "Could not verify and save this API key.", input, true);
            focusTarget = input;
            return;
          }
          if (input) {
            input.value = "";
            input.type = "password";
          }
          const toggle = form.querySelector(".llm-key-toggle");
          if (toggle) setToggleLabel(toggle, false);
          renderState(data);
          focusTarget = input;
          const label = PROVIDER_NAMES[provider] || provider;
          showStatus(`${label} API key verified, encrypted, and activated.`);
        } catch {
          showError("Network error while verifying API key.", input, true);
          focusTarget = input;
        } finally {
          if (submitBtn) submitBtn.textContent = originalLabel;
          setBusy(false);
          if (!redirecting && modal.open && focusTarget && typeof focusTarget.focus === "function") {
            focusTarget.focus();
          }
        }
      });
    });

    // Remove saved API key
    modal.querySelectorAll("[data-remove-provider]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        if (busy) return;
        const provider = btn.dataset.removeProvider;
        if (!provider) return;
        cancelPendingLoad();
        clearMessages();
        setBusy(true);
        let focusTarget = null;
        let redirecting = false;
        try {
          const resp = await fetch(`/api/llm-keys/${encodeURIComponent(provider)}`, {
            method: "DELETE",
            credentials: "same-origin",
            headers: {
              Accept: "application/json",
              "X-CSRFToken": csrfToken(),
            },
          });
          const data = await resp.json().catch(() => ({}));
          if (redirectIfUnauthorized(resp, data)) {
            redirecting = true;
            return;
          }
          if (!resp.ok) {
            showError(data.error || "Could not remove this API key.", btn, true);
            focusTarget = btn;
            return;
          }
          renderState(data);
          focusTarget =
            modal.querySelector(`.llm-key-form[data-provider="${provider}"] .llm-key-input`) ||
            document.getElementById("llm-keys-close");
          const label = PROVIDER_NAMES[provider] || provider;
          showStatus(`${label} API key removed.`);
        } catch {
          showError("Network error while removing API key.", btn, true);
          focusTarget = btn;
        } finally {
          setBusy(false);
          if (!redirecting && modal.open && focusTarget && typeof focusTarget.focus === "function") {
            focusTarget.focus();
          }
        }
      });
    });
  });
})();
