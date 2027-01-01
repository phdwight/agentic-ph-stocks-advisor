/**
 * PH Stocks Advisor — Portfolio holdings modal & analysis.
 *
 * Provides the interactive modal for elevated users to enter their
 * stock position (shares + average cost), saves it via the API,
 * triggers a personalised portfolio analysis, and displays the
 * result inline in the report page.
 */

document.addEventListener("DOMContentLoaded", () => {
  const POLL_MS = 3000;
  const _csrfToken = () => document.querySelector('meta[name="csrf-token"]')?.content || "";

  const portfolioBtn = document.getElementById("portfolio-btn");
  const modal = document.getElementById("holdings-modal");
  const modalClose = document.getElementById("modal-close");
  const form = document.getElementById("holdings-form");
  const deleteBtn = document.getElementById("holding-delete-btn");
  const modalError = document.getElementById("modal-error");
  const modalProgress = document.getElementById("modal-progress");
  const portfolioSection = document.getElementById("portfolio-section");
  const portfolioBody = document.getElementById("portfolio-analysis-body");

  if (!portfolioBtn || !modal) return;

  // Symbol comes from an explicit data attribute on the button (stable
  // contract — never scrape heading text, which broke when the report
  // layout was redesigned), with the rail header and URL as fallbacks.
  const symbol = (portfolioBtn.dataset.symbol || "").trim()
    || (document.querySelector(".rail-sym")?.textContent || "").trim()
    || decodeURIComponent((window.location.pathname.match(/\/report\/([^/]+)/) || [])[1] || "").toUpperCase();
  if (!symbol) return; // no symbol, no portfolio actions

  /* ================================================================ */
  /*  Resume polling for an in-flight portfolio analysis              */
  /* ================================================================ */

  const inflightTaskId =
    portfolioSection?.dataset.portfolioInflightTaskId || window.__portfolioInflightTaskId || null;
  if (inflightTaskId) {
    // The server detected a portfolio analysis still running — poll it
    // so the spinner is replaced with the result once it finishes.
    pollTask(inflightTaskId, 0, 0, null);
  }

  /* ================================================================ */
  /*  Modal open / close                                              */
  /* ================================================================ */

  const sharesInput = document.getElementById("holding-shares");
  const avgCostInput = document.getElementById("holding-avg-cost");
  const flaggedInputs = new WeakSet();
  const dirtyState = new WeakMap();
  const supportsUserInvalid = Boolean(window.CSS?.supports?.("selector(:user-invalid)"));

  function syncFieldAria(el) {
    if (!el || !el.matches?.("input")) return;
    let isUserInvalid = false;
    if (supportsUserInvalid) {
      try {
        isUserInvalid = el.matches(":user-invalid");
      } catch {
        isUserInvalid = false;
      }
    } else {
      const st = dirtyState.get(el);
      if (st && st.hasInteracted && st.hasBlurred) {
        isUserInvalid = !el.validity.valid;
        el.classList.toggle("user-invalid-fallback", isUserInvalid);
        el.classList.toggle("user-valid-fallback", !isUserInvalid);
      }
    }
    if (isUserInvalid) {
      el.setAttribute("aria-invalid", "true");
      flaggedInputs.add(el);
    } else if (flaggedInputs.has(el) || el.getAttribute("aria-invalid") !== "true") {
      el.setAttribute("aria-invalid", "false");
      flaggedInputs.delete(el);
    }
  }

  form.querySelectorAll("input").forEach((el) => syncFieldAria(el));
  form.addEventListener("blur", (e) => {
    const st = dirtyState.get(e.target) || { hasInteracted: false, hasBlurred: false };
    st.hasBlurred = true;
    dirtyState.set(e.target, st);
    syncFieldAria(e.target);
  }, true);
  form.addEventListener("input", (e) => {
    const st = dirtyState.get(e.target) || { hasInteracted: false, hasBlurred: false };
    st.hasInteracted = true;
    dirtyState.set(e.target, st);
    syncFieldAria(e.target);
  });
  form.addEventListener("change", (e) => {
    const st = dirtyState.get(e.target) || { hasInteracted: false, hasBlurred: false };
    st.hasInteracted = true;
    dirtyState.set(e.target, st);
    syncFieldAria(e.target);
  }, true);
  form.addEventListener("invalid", (e) => {
    dirtyState.set(e.target, { hasInteracted: true, hasBlurred: true });
    syncFieldAria(e.target);
  }, true);

  const closeModal = () => {
    if (!modal.open) return;
    if (window.ModernDialog) {
      window.ModernDialog.closeTopLayer(modal);
    } else {
      modal.close();
    }
  };
  if (window.ModernDialog) window.ModernDialog.wireLightDismiss(modal);

  portfolioBtn.addEventListener("click", () => {
    modalError.style.display = "none";
    form.style.display = "";
    modalProgress.style.display = "none";
    [sharesInput, avgCostInput].forEach((el) => {
      if (!el) return;
      dirtyState.delete(el);
      flaggedInputs.delete(el);
      el.classList.remove("user-invalid-fallback", "user-valid-fallback");
      el.setAttribute("aria-invalid", "false");
    });
    if (!modal.open) modal.showModal();
  });

  modalClose.addEventListener("click", closeModal);

  /* ================================================================ */
  /*  Delete holding                                                  */
  /* ================================================================ */

  function _redirectIfUnauthorized(resp, data) {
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
      const target =
        data && typeof data.login_url === "string" && data.login_url.startsWith("/") && !data.login_url.startsWith("//")
          ? data.login_url
          : "/auth/login";
      window.location.href = target;
      return true;
    }
    return false;
  }

  if (deleteBtn) {
    deleteBtn.addEventListener("click", async () => {
      deleteBtn.disabled = true;
      try {
        const resp = await fetch(`/api/holdings/${encodeURIComponent(symbol)}`, {
          method: "DELETE",
          headers: { Accept: "application/json", "X-CSRFToken": _csrfToken() },
        });
        if (!resp.ok) {
          const data = await resp.json().catch(() => ({}));
          if (_redirectIfUnauthorized(resp, data)) return;
          showError(data.error || "Failed to delete holding.");
          return;
        }
        // Close modal and hide portfolio section.
        closeModal();
        if (portfolioSection) portfolioSection.style.display = "none";
        // No holding left to remove.
        deleteBtn.hidden = true;
        // Clear form fields.
        document.getElementById("holding-shares").value = "";
        document.getElementById("holding-avg-cost").value = "";
      } catch {
        showError("Network error. Please try again.");
      } finally {
        deleteBtn.disabled = false;
      }
    });
  }

  /* ================================================================ */
  /*  Save holding + trigger analysis                                 */
  /* ================================================================ */

  // Track which submit button was clicked.
  let submitAction = "analyse"; // default
  const saveBtn = document.getElementById("holding-save-btn");
  const analyseBtn = document.getElementById("holding-analyse-btn");
  // The server renders it disabled during the cooldown and before the cutoff.
  const analyseUnavailable = Boolean(analyseBtn?.disabled);

  if (saveBtn) {
    saveBtn.addEventListener("click", () => { submitAction = "save"; });
  }
  if (analyseBtn) {
    analyseBtn.addEventListener("click", () => { submitAction = "analyse"; });
  }

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    modalError.style.display = "none";

    const shares = parseFloat(sharesInput.value);
    const avgCost = parseFloat(avgCostInput.value);
    const sharesBad = !shares || shares <= 0;
    const costBad = !avgCost || avgCost <= 0;

    sharesInput?.setAttribute("aria-invalid", sharesBad ? "true" : "false");
    avgCostInput?.setAttribute("aria-invalid", costBad ? "true" : "false");

    if (sharesBad || costBad) {
      showError("Please enter valid positive numbers for shares and average cost.");
      (sharesBad ? sharesInput : avgCostInput)?.focus();
      return;
    }

    if (saveBtn) saveBtn.disabled = true;
    if (analyseBtn) analyseBtn.disabled = true;

    try {
      // 1. Save the holding.
      const saveResp = await fetch(`/api/holdings/${encodeURIComponent(symbol)}`, {
        method: "POST",
        headers: {
          Accept: "application/json",
          "Content-Type": "application/json",
          "X-CSRFToken": _csrfToken(),
        },
        body: JSON.stringify({ shares, avg_cost: avgCost }),
      });
      if (!saveResp.ok) {
        const data = await saveResp.json().catch(() => ({}));
        if (_redirectIfUnauthorized(saveResp, data)) return;
        showError(data.error || "Failed to save holding.");
        return;
      }

      // A holding now exists, so it can be removed.
      if (deleteBtn) deleteBtn.hidden = false;

      // If user only clicked "Save", close modal and stop here.
      if (submitAction === "save") {
        closeModal();
        return;
      }

      // 2. Trigger portfolio analysis.
      const analyseResp = await fetch(
        `/api/portfolio-analyse/${encodeURIComponent(symbol)}`,
        {
          method: "POST",
          headers: { Accept: "application/json", "X-CSRFToken": _csrfToken() },
        }
      );
      if (!analyseResp.ok) {
        const data = await analyseResp.json().catch(() => ({}));
        if (_redirectIfUnauthorized(analyseResp, data)) return;
        showError(`Position saved. ${data.error || "Failed to start portfolio analysis."}`);
        return;
      }

      const analyseData = await analyseResp.json();
      const taskId = analyseData.task_id;
      const portfolioTaskId = analyseData.portfolio_task_id || null;

      // 3. Close the modal and show inline progress on the page.
      closeModal();
      showInlineProgress();

      // 4. Poll for completion.
      pollTask(taskId, shares, avgCost, portfolioTaskId);
    } catch (err) {
      showError("Network error. Please try again.");
    } finally {
      if (saveBtn) saveBtn.disabled = false;
      if (analyseBtn) analyseBtn.disabled = analyseUnavailable;
      submitAction = "analyse"; // reset default
    }
  });

  /* ================================================================ */
  /*  Poll the Celery task until done                                 */
  /* ================================================================ */

  function pollTask(taskId, shares, avgCost, portfolioTaskId) {
    const iv = setInterval(async () => {
      try {
        const resp = await fetch(`/status/${taskId}`, { priority: "low" });
        const data = await resp.json().catch(() => ({}));
        if (_redirectIfUnauthorized(resp, data)) {
          clearInterval(iv);
          return;
        }

        if (data.done || data.state === "SUCCESS" || data.state === "FAILURE") {
          clearInterval(iv);

          if (data.state === "FAILURE" || data.error) {
            hideInlineProgress();
            showInlineError(data.error || "Analysis failed. Please try again.");
            return;
          }

          // When chained, the base task finishes before the portfolio
          // callback.  Switch to polling the portfolio task so we only
          // fetch the report once the new analysis is actually saved.
          if (portfolioTaskId) {
            pollTask(portfolioTaskId, shares, avgCost, null);
            return;
          }

          // Fetch the portfolio report.
          const reportResp = await fetch(
            `/api/portfolio-report/${encodeURIComponent(symbol)}`
          ).catch(() => null);
          if (!reportResp) {
            // Polling has ended, so nothing else would clear the spinner.
            hideInlineProgress();
            showInlineError("Your analysis is ready but couldn't be loaded. Refresh the page to see it.");
            return;
          }
          const reportData = await reportResp.json().catch(() => ({}));
          if (_redirectIfUnauthorized(reportResp, reportData)) return;

          hideInlineProgress();

          if (reportData.report && reportData.report.analysis) {
            displayPortfolioReport(reportData.report, shares, avgCost);
          } else {
            showInlineError("Your analysis is ready but couldn't be loaded. Refresh the page to see it.");
          }
        }
      } catch {
        // Ignore transient fetch errors; keep polling.
      }
    }, POLL_MS);
  }

  /* ================================================================ */
  /*  Display the portfolio report inline                             */
  /* ================================================================ */

  function displayPortfolioReport(report, shares, avgCost) {
    if (!portfolioSection || !portfolioBody) return;

    // Prefer the report's own position data (always present from the API)
    // over the caller-supplied values which may be zero on auto-resume.
    const displayShares = (shares > 0 ? shares : report.shares) || 0;
    const displayCost = (avgCost > 0 ? avgCost : report.avg_cost) || 0;

    // Use the server-rendered HTML (same converter as the main report).
    const html = report.analysis_html || report.analysis || "";
    const meta = `<p class="portfolio-meta">
      Position: ${Number(displayShares).toLocaleString()} shares @ ₱${Number(displayCost).toFixed(4)}
      · Generated: ${report.created_at ? new Date(report.created_at).toLocaleString() : "just now"}
    </p>`;
    portfolioBody.innerHTML = html + meta;
    portfolioSection.style.display = "";

    // Smooth scroll to the new section.
    portfolioSection.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  /* ================================================================ */
  /*  Helpers                                                         */
  /* ================================================================ */

  function showError(msg) {
    modalError.textContent = msg;
    modalError.style.display = "block";
  }

  /** Show progress indicator inline on the report page. */
  function showInlineProgress() {
    if (!portfolioSection || !portfolioBody) return;
    portfolioBody.innerHTML = `
      <div class="portfolio-inline-progress">
        <progress aria-label="Running personalised analysis" class="loading-spinner inline-spinner"></progress>
        <p>Running personalised analysis…</p>
      </div>`;
    portfolioSection.style.display = "";
    portfolioSection.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  /** Remove inline progress indicator. */
  function hideInlineProgress() {
    const el = portfolioBody ? portfolioBody.querySelector(".portfolio-inline-progress") : null;
    if (el) el.remove();
  }

  /** Show an error message inline in the portfolio section. */
  function showInlineError(msg) {
    if (!portfolioSection || !portfolioBody) return;
    const p = document.createElement("p");
    p.className = "portfolio-inline-error";
    p.textContent = msg;
    portfolioBody.replaceChildren(p);
    portfolioSection.style.display = "";
  }
});
