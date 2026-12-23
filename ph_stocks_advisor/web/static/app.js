/**
 * PH Stocks Advisor — client-side analysis submission & polling.
 *
 * Supports multiple concurrent analyses.  Each submission creates a
 * task card in the tracker panel.  Task state is persisted in
 * localStorage so in-progress analyses survive page navigation
 * (e.g. viewing a report and pressing Back).
 */

document.addEventListener("DOMContentLoaded", () => {
  const STORAGE_KEY = "ph_advisor_tasks";
  const STALE_NOTICE_KEY = "ph_advisor_stale_notice";
  const POLL_MS = 3000;
  const STALE_MS = 10 * 60 * 1000; // auto-expire tasks older than 10 min
  const NOTICE_AUTO_FADE_MS = 10000;

  const form = document.getElementById("analyse-form");
  const input = document.getElementById("symbol-input");
  const clearBtn = document.getElementById("symbol-clear");
  const trackerList = document.getElementById("tracker-list");
  const trackerPanel = document.getElementById("tracker-panel");
  const trackerCount = document.getElementById("tracker-count");
  const noticeArea = document.getElementById("notice-area");
  const noticeText = document.getElementById("notice-text");
  const errorArea = document.getElementById("error-area");
  const errorText = document.getElementById("error-text");

  if (!form) return;

  const syncClearBtn = () => {
    if (clearBtn) clearBtn.hidden = !input.value;
  };
  input.addEventListener("input", syncClearBtn);
  clearBtn?.addEventListener("click", () => {
    input.value = "";
    syncClearBtn();
    input.focus();
  });

  /* ================================================================== */
  /*  localStorage helpers                                              */
  /* ================================================================== */

  function loadTasks() {
    try {
      return JSON.parse(localStorage.getItem(STORAGE_KEY)) || {};
    } catch { return {}; }
  }

  function saveTasks(tasks) {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(tasks));
  }

  function addTask(symbol, taskId) {
    const tasks = loadTasks();
    tasks[symbol] = { taskId, status: "pending", ts: Date.now() };
    saveTasks(tasks);
  }

  function updateTask(symbol, status, extra) {
    const tasks = loadTasks();
    if (tasks[symbol]) {
      tasks[symbol].status = status;
      if (extra) Object.assign(tasks[symbol], extra);
    }
    saveTasks(tasks);
    if (status === "error") {
      scheduleErrorAutoFade(symbol);
    }
  }

  // Tracker error rows should not stick around forever — fade them out
  // and remove them from the persisted task list after a short read window.
  // Tracked per-symbol so duplicate updates don't stack timers.
  const ERROR_AUTO_FADE_MS = 8000;   // visible time before fade starts
  const ERROR_FADE_DURATION = 600;   // must match CSS transition duration
  const errorFadeTimers = {};

  function scheduleErrorAutoFade(symbol) {
    if (errorFadeTimers[symbol]) {
      clearTimeout(errorFadeTimers[symbol]);
    }
    errorFadeTimers[symbol] = setTimeout(() => {
      const row = cardRefs[symbol];
      const finish = () => {
        delete errorFadeTimers[symbol];
        // Only remove if it's still in error state (user may have retried).
        const tasks = loadTasks();
        if (tasks[symbol] && tasks[symbol].status === "error") {
          removeTask(symbol);
          renderTracker();
        }
      };
      if (row && row.classList.contains("tracker-row-error")) {
        row.classList.add("is-fading");
        setTimeout(finish, ERROR_FADE_DURATION);
      } else {
        finish();
      }
    }, ERROR_AUTO_FADE_MS);
  }

  function removeTask(symbol) {
    const tasks = loadTasks();
    const task = tasks[symbol];
    // If the task completed successfully, surface it in the recent chips
    // and the left "Recent" sidebar so the user doesn't have to refresh
    // the page to see their newly-completed analysis.
    if (task && task.status === "done" && task.verdict) {
      addChipToRecent(symbol, task.verdict, task.score);
      addToSidebar(symbol, task.verdict, task.score);
    }
    delete tasks[symbol];
    saveTasks(tasks);
  }

  /* ================================================================== */
  /*  Carousel: build row tracks for seamless marquee                   */
  /* ================================================================== */

  const pauseBtn = document.getElementById("marquee-pause-btn");
  const chipsWrapper = document.querySelector(".stock-chips-wrapper");
  if (pauseBtn && chipsWrapper) {
    pauseBtn.addEventListener("click", () => {
      const paused = chipsWrapper.toggleAttribute("data-paused");
      pauseBtn.textContent = paused ? "Play" : "Pause";
    });
  }

  function calibrateCarousel() {
    const el = document.getElementById("stock-chips");
    const wrapper = document.querySelector(".stock-chips-wrapper");
    if (!el || !wrapper) return;

    // 1. Flatten — move chips out of any existing row tracks
    el.querySelectorAll(".stock-chips-row").forEach(row => {
      while (row.firstChild) el.appendChild(row.firstChild);
      row.remove();
    });

    // 2. Remove all duplicates (we'll re-create them per-row)
    el.querySelectorAll('[aria-hidden="true"]').forEach(d => d.remove());

    // 3. Gather originals
    const originals = Array.from(el.querySelectorAll(".stock-chip"));
    const count = originals.length;
    if (count === 0) {
      if (pauseBtn) pauseBtn.hidden = true;
      return;
    }

    // ≤5 chips → static centered row, no animation
    if (count <= 5) {
      wrapper.setAttribute("data-static", "");
      wrapper.removeAttribute("data-paused");
      if (pauseBtn) {
        pauseBtn.hidden = true;
        pauseBtn.textContent = "Pause";
      }
      el.classList.add("calibrated");
      return;
    }

    // >5 chips → marquee mode with independent row tracks
    wrapper.removeAttribute("data-static");
    if (pauseBtn) pauseBtn.hidden = false;
    const numRows = count <= 10 ? 2 : 3;

    // 4. Create row track elements
    const rowEls = [];
    for (let i = 0; i < numRows; i++) {
      const row = document.createElement("div");
      row.className = "stock-chips-row";
      rowEls.push(row);
      el.appendChild(row);
    }

    // 5. Distribute chips round-robin across rows
    originals.forEach((chip, i) => {
      rowEls[i % numRows].appendChild(chip);
    });

    // 6. Duplicate each row's chips for seamless infinite scroll
    rowEls.forEach(row => {
      Array.from(row.children).forEach(chip => {
        const dupe = chip.cloneNode(true);
        dupe.setAttribute("aria-hidden", "true");
        dupe.removeAttribute("data-symbol");
        dupe.tabIndex = -1;
        row.appendChild(dupe);
      });
    });

    // 7. Set animation speed per row (~50 px/s)
    const PX_PER_SEC = 50;
    rowEls.forEach((row, i) => {
      const halfWidth = row.scrollWidth / 2;
      if (halfWidth <= 0) return;
      const base = Math.max(6, halfWidth / PX_PER_SEC);
      // Slight speed offset between rows for visual depth
      const duration = base * (1 + i * 0.12);
      row.style.setProperty("--row-duration", `${duration.toFixed(1)}s`);
      // Stagger start so rows aren't synchronised
      row.style.animationDelay = `${(-i * 1.5).toFixed(1)}s`;
    });

    // Reveal once layout is ready
    el.classList.add("calibrated");
  }

  /* ================================================================== */
  /*  Dynamically add a chip to "Previously Analysed Stocks"            */
  /* ================================================================== */

  function addChipToRecent(symbol, verdict, score) {
    const chipsContainer = document.getElementById("stock-chips");
    const recentSection = document.getElementById("recent-stocks");
    if (!chipsContainer || !recentSection) return;

    // Replace any existing chip for this symbol so refreshed reports show
    // the updated verdict band and today's date at the front.
    const existing = chipsContainer.querySelector(`[data-symbol="${symbol}"]`);
    if (existing) existing.remove();

    // Show the section if it was hidden (no previous stocks)
    recentSection.style.display = "";

    const chipInfo = bandChip(verdict, score);
    const now = new Date();
    const monthNames = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"];
    const dateStr = `${monthNames[now.getMonth()]} ${String(now.getDate()).padStart(2, "0")}`;

    const chip = document.createElement("a");
    chip.href = `/report/${symbol}`;
    chip.className = "stock-chip stock-chip-new";
    chip.dataset.symbol = symbol;
    chip.innerHTML = `
      <span class="chip-symbol">${symbol}</span>
      <span class="chip-verdict badge-sm ${chipInfo.cls}">${chipInfo.label}</span>
      <span class="chip-date">${dateStr}</span>`;

    // Prepend chip then let calibrateCarousel redistribute
    chipsContainer.prepend(chip);
    calibrateCarousel();
  }

  /* ================================================================== */
  /*  Dynamically prepend a ticker to the left "Recent" sidebar         */
  /* ================================================================== */

  function addToSidebar(symbol, verdict, score) {
    const layout = document.querySelector(".layout");
    if (!layout) return;

    // Build today's label so it matches the server-side format
    // produced by ``group.date.strftime('%b %d, %Y')`` in base.html.
    const now = new Date();
    const monthNames = [
      "Jan", "Feb", "Mar", "Apr", "May", "Jun",
      "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"
    ];
    const todayLabel =
      `${monthNames[now.getMonth()]} ${String(now.getDate()).padStart(2, "0")}, ${now.getFullYear()}`;

    // Locate (or build) the sidebar — it is omitted server-side when the
    // user has zero history yet, in which case we create it on the fly.
    let sidebar = layout.querySelector(".sidebar");
    let history;
    if (!sidebar) {
      sidebar = document.createElement("aside");
      sidebar.id = "recent-sidebar";
      sidebar.className = "sidebar";
      sidebar.setAttribute("aria-label", "Recently analysed tickers");
      sidebar.innerHTML = `
        <div class="sidebar-head">
          <h2 class="sidebar-title">
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="4" width="18" height="18" rx="2" ry="2"/><line x1="16" y1="2" x2="16" y2="6"/><line x1="8" y1="2" x2="8" y2="6"/><line x1="3" y1="10" x2="21" y2="10"/></svg>
            Recent
          </h2>
          <button type="button" class="sidebar-close" data-close-drawer aria-label="Close recent drawer">&times;</button>
        </div>
        <ul class="sidebar-history" role="list"></ul>`;
      layout.prepend(sidebar);
      history = sidebar.querySelector(".sidebar-history");
    } else {
      history = sidebar.querySelector(".sidebar-history");
      if (!history) {
        history = document.createElement("ul");
        history.className = "sidebar-history";
        history.setAttribute("role", "list");
        sidebar.appendChild(history);
      }
    }

    // Find or create today's day group at the top of the list.
    let todayGroup = history.querySelector(".sidebar-day");
    let tickers;
    const firstLabel = todayGroup
      ? todayGroup.querySelector(".sidebar-day-label")?.textContent.trim()
      : null;
    if (!todayGroup || firstLabel !== todayLabel) {
      todayGroup = document.createElement("li");
      todayGroup.className = "sidebar-day";
      todayGroup.innerHTML = `
        <div class="sidebar-day-label">${todayLabel}</div>
        <ul class="sidebar-tickers" role="list"></ul>`;
      history.prepend(todayGroup);
    }
    tickers = todayGroup.querySelector(".sidebar-tickers");

    // Dedup: a re-analysis of the same symbol should move to the top,
    // not stack a duplicate row underneath the previous result.
    history.querySelectorAll(".sidebar-ticker").forEach(a => {
      const sym = a.querySelector(".sidebar-ticker-symbol")?.textContent.trim();
      if (sym === symbol) {
        const li = a.closest("li");
        if (li) li.remove();
      }
    });

    // Drop now-empty day groups created above by the dedup pass.
    history.querySelectorAll(".sidebar-day").forEach(group => {
      const list = group.querySelector(".sidebar-tickers");
      if (list && list.children.length === 0 && group !== todayGroup) {
        group.remove();
      }
    });

    const chipInfo = bandChip(verdict, score);
    const li = document.createElement("li");
    li.innerHTML = `
      <a href="/report/${encodeURIComponent(symbol)}" class="sidebar-ticker" data-symbol="${symbol}">
        <span class="sidebar-ticker-symbol">${symbol}</span>
        <span class="sidebar-ticker-verdict badge-sm ${chipInfo.cls}">${chipInfo.label}</span>
      </a>`;
    tickers.prepend(li);
  }

  /* ================================================================== */
  /*  Render the full tracker from stored state                         */
  /* ================================================================== */

  const cardRefs = {}; // symbol → DOM element

  /**
   * Chip label + class for a verdict, preferring the score band so chips
   * agree with the report's scale (mirrors the server's score_band).
   */
  function bandChip(verdict, score) {
    const s = Number(score);
    if (score === null || score === undefined || Number.isNaN(s)) {
      const isBuy = (verdict || "").toUpperCase() === "BUY";
      return { label: isBuy ? "BUY" : "DON'T BUY", cls: isBuy ? "buy" : "not-buy" };
    }
    if (s >= 80) return { label: "STRONG BUY", cls: "buy" };
    if (s >= 60) return { label: "BUY", cls: "buy" };
    if (s >= 40) return { label: "WAIT", cls: "wait" };
    if (s >= 20) return { label: "DON'T BUY", cls: "avoid" };
    return { label: "AVOID", cls: "avoid" };
  }

  function renderTracker() {
    const tasks = loadTasks();
    const symbols = Object.keys(tasks);

    // Purge stale tasks (>10 min old and still pending)
    const now = Date.now();
    for (const sym of symbols) {
      if (tasks[sym].status === "pending" && now - tasks[sym].ts > STALE_MS) {
        delete tasks[sym];
      }
    }
    saveTasks(tasks);

    const remaining = Object.keys(tasks);
    if (remaining.length === 0) {
      trackerPanel.style.display = "none";
      return;
    }

    trackerPanel.style.display = "block";

    const pendingCount = remaining.filter(s => tasks[s].status === "pending").length;
    const doneCount = remaining.filter(s => tasks[s].status === "done").length;
    if (pendingCount > 0) {
      trackerCount.textContent = `${pendingCount} running`;
      trackerCount.className = "tracker-count tracker-count-active";
    } else if (doneCount > 0) {
      trackerCount.textContent = `${doneCount} ready`;
      trackerCount.className = "tracker-count tracker-count-done";
    } else {
      trackerCount.textContent = "";
      trackerCount.className = "tracker-count";
    }

    trackerList.replaceChildren();

    // Show newest first
    remaining.sort((a, b) => (tasks[b].ts || 0) - (tasks[a].ts || 0));

    for (const sym of remaining) {
      const t = tasks[sym];
      const row = document.createElement("tr");

      if (t.status === "pending") {
        const step = t.step || 0;
        const stepLabels = ["Queued", "Validating symbol", "Fetching data", "Running agents", "Consolidating", "Saving report"];
        const stepLabel = t.stepLabel || stepLabels[Math.min(step, stepLabels.length - 1)];
        row.className = "tracker-row tracker-row-pending";
        row.innerHTML = `
          <td><span class="chip-symbol">${sym}</span></td>
          <td>
            <span class="tracker-status-pill pending-pill"><span class="tracker-dot" aria-hidden="true"></span><span class="tracker-step-text"></span></span>
          </td>
          <td><span class="tracker-elapsed" data-ts="${t.ts}"></span></td>
          <td class="tracker-actions">
            <button type="button" class="tracker-cancel" data-symbol="${sym}" data-task="${t.taskId}" aria-label="Cancel ${sym} analysis" title="Cancel">✕</button>
          </td>`;
        row.querySelector(".tracker-step-text").textContent = `${stepLabel}…`;
      } else if (t.status === "done") {
        row.className = "tracker-row tracker-row-done";
        row.innerHTML = `
          <td><span class="chip-symbol">${sym}</span></td>
          <td><span class="tracker-status-pill done-pill">✓ Complete</span></td>
          <td></td>
          <td class="tracker-actions">
            <a href="/report/${encodeURIComponent(sym)}" class="btn-small" aria-label="View ${sym} report">View</a>
            <button type="button" class="tracker-dismiss" data-symbol="${sym}" aria-label="Dismiss ${sym}">✕</button>
          </td>`;
      } else if (t.status === "error") {
        const fullMsg = t.msg || "Unknown error";
        row.className = "tracker-row tracker-row-error";
        row.innerHTML = `
          <td><span class="chip-symbol">${sym}</span></td>
          <td><span class="tracker-status-pill error-pill"></span></td>
          <td></td>
          <td class="tracker-actions">
            <button type="button" class="tracker-retry" data-symbol="${sym}" aria-label="Retry ${sym} analysis">↻ Retry</button>
            <button type="button" class="tracker-dismiss" data-symbol="${sym}" aria-label="Dismiss ${sym}">✕</button>
          </td>`;
        const errPill = row.querySelector(".error-pill");
        // Leave full text in the DOM so screen readers and copy keep it; CSS ellipsis truncates visually.
        errPill.textContent = `✕ ${fullMsg}`;
        errPill.setAttribute("title", fullMsg);
      }

      trackerList.appendChild(row);
      cardRefs[sym] = row;
    }

    // Attach dismiss & retry handlers
    trackerList.querySelectorAll(".tracker-dismiss").forEach(btn => {
      btn.addEventListener("click", () => {
        removeTask(btn.dataset.symbol);
        renderTracker();
      });
    });

    trackerList.querySelectorAll(".tracker-retry").forEach(btn => {
      btn.addEventListener("click", () => {
        removeTask(btn.dataset.symbol);
        renderTracker();
        input.value = btn.dataset.symbol;
        form.dispatchEvent(new Event("submit", { cancelable: true }));
      });
    });

    trackerList.querySelectorAll(".tracker-cancel").forEach(btn => {
      btn.addEventListener("click", async () => {
        const sym = btn.dataset.symbol;
        const taskId = btn.dataset.task;
        btn.disabled = true;
        btn.textContent = "…";
        // Close any open SSE connection for this symbol.
        if (activeSources[sym]) {
          activeSources[sym].close();
          delete activeSources[sym];
        }
        try {
          const cancelResp = await fetch(`/cancel/${taskId}`, {
            method: "POST",
            headers: { "X-CSRFToken": document.querySelector('meta[name="csrf-token"]')?.content || "" },
          });
          if (cancelResp.status === 401 || (cancelResp.redirected && cancelResp.url.includes("/auth/login"))) {
            const cancelData = await cancelResp.json().catch(() => ({}));
            _redirectOnUnauthorized(cancelResp, cancelData);
            return;
          }
        } catch { /* best-effort */ }
        removeTask(sym);
        renderTracker();
      });
    });
  }

  /* ================================================================== */
  /*  Unauthorized / session-revoked redirect helper                    */
  /* ================================================================== */

  function _safeLoginUrl(url) {
    if (typeof url === "string" && url.startsWith("/") && !url.startsWith("//")) {
      return url;
    }
    return "/auth/login";
  }

  function _clearUserStorageOnEviction() {
    try {
      localStorage.removeItem(STORAGE_KEY);
    } catch { /* ignore */ }
    try {
      sessionStorage.removeItem(STALE_NOTICE_KEY);
    } catch { /* ignore */ }
  }

  function _closeAllSources() {
    Object.keys(activeSources).forEach((k) => {
      try {
        activeSources[k].close();
      } catch { /* ignore */ }
      delete activeSources[k];
    });
  }

  function _redirectOnUnauthorized(resp, data) {
    if (data && data.session_revoked) {
      _clearUserStorageOnEviction();
    }
    _closeAllSources();
    let dest = _safeLoginUrl(data && data.login_url);
    if (resp && resp.redirected && resp.url && resp.url.includes("/auth/login")) {
      try {
        const parsed = new URL(resp.url, window.location.href);
        if (parsed.origin === window.location.origin) {
          dest = parsed.pathname + parsed.search;
        }
      } catch { /* keep fallback */ }
    } else if (data && data.session_revoked && !data.login_url) {
      dest = "/auth/login?revoked=1";
    }
    window.location.href = dest;
  }

  /* ================================================================== */
  /*  Elapsed-time ticker for pending cards                             */
  /* ================================================================== */

  setInterval(() => {
    document.querySelectorAll(".tracker-elapsed[data-ts]").forEach(el => {
      const secs = Math.floor((Date.now() - parseInt(el.dataset.ts)) / 1000);
      if (secs < 60) {
        el.textContent = `${secs}s`;
      } else {
        const m = Math.floor(secs / 60);
        const s = secs % 60;
        el.textContent = `${m}m ${s < 10 ? "0" : ""}${s}s`;
      }
    });
  }, 1000);

  /* ================================================================== */
  /*  Form submission                                                   */
  /* ================================================================== */

  form.addEventListener("submit", async (e) => {
    e.preventDefault();

    const symbol = input.value.trim().toUpperCase();
    if (!symbol) return;

    const tasks = loadTasks();
    if (tasks[symbol] && tasks[symbol].status === "pending") {
      flashError(`${symbol} is already being analysed.`);
      return;
    }

    input.value = "";
    syncClearBtn();
    input.focus();
    hideError();

    try {
      const resp = await fetch("/analyse", {
        method: "POST",
        headers: {
          "Content-Type": "application/x-www-form-urlencoded",
          "X-CSRFToken": document.querySelector('meta[name="csrf-token"]')?.content || "",
        },
        body: `symbol=${encodeURIComponent(symbol)}`,
      });

      if (resp.redirected && resp.url.includes("/auth/login")) {
        if (window.OptimisticNav) {
          await window.OptimisticNav.navigate(resp.url);
        } else {
          window.location.href = resp.url;
        }
        return;
      }

      const data = await resp.json();

      if (resp.status === 401 || data.status === "login_required" || data.login_url) {
        if (data.session_revoked) {
          _clearUserStorageOnEviction();
          _closeAllSources();
        }
        const loginUrl = _safeLoginUrl(data.login_url);
        if (window.OptimisticNav) {
          await window.OptimisticNav.navigate(loginUrl);
        } else {
          window.location.href = loginUrl;
        }
        return;
      }

      if (!resp.ok) {
        let msg = data.error || "Something went wrong.";
        if (data.reset_at) {
          const resetDate = new Date(data.reset_at);
          const localTime = resetDate.toLocaleTimeString([], {
            hour: "2-digit",
            minute: "2-digit",
            hour12: true,
            timeZoneName: "short",
          });
          // Localize any "3:00 PM PHT" reset tail.
          // The server may say "after 3:00 PM PHT" or
          // "tomorrow after 3:00 PM PHT".
          msg = msg
            .replace(
              /Your quota resets .+$/,
              `Your quota resets at ${localTime}.`
            )
            .replace(
              /(tomorrow )?after 3:00\u202fPM PHT\.?$/,
              (_, tom) => `${tom || ""}after ${localTime}.`
            );
        }
        flashError(msg, data.symbol);
        return;
      }

      if (data.status === "cached") {
        // Fresh report exists — transition to its skeleton & navigate
        const reportUrl = `/report/${encodeURIComponent(data.symbol || symbol)}`;
        if (window.OptimisticNav) {
          await window.OptimisticNav.navigate(reportUrl);
        } else {
          window.location.href = reportUrl;
        }
        return;
      }

      if (data.task_id) {
        // Analysis dispatched — open SSE stream for real-time updates
        addTask(symbol, data.task_id);
        renderTracker();
        streamStatus(data.task_id, symbol);
      } else {
        flashError(data.error || "Something went wrong.");
      }
    } catch {
      flashError("Failed to connect to the server.");
    }
  });

  /* ================================================================== */
  /*  SSE streaming (primary) + polling fallback                        */
  /* ================================================================== */

  /** Active EventSource handles keyed by symbol so we can close them. */
  const activeSources = {};

  /**
   * Open an SSE connection to /stream/<taskId> for real-time progress.
   * Falls back to polling if EventSource is unsupported or the
   * connection fails.
   */
  function streamStatus(taskId, symbol) {
    if (typeof EventSource === "undefined") {
      // Browser doesn't support SSE — fall back to polling
      pollStatus(taskId, symbol);
      return;
    }

    const source = new EventSource(`/stream/${taskId}`);
    activeSources[symbol] = source;

    source.onmessage = (event) => {
      try {
        const data = JSON.parse(event.data);

        if (data.session_revoked) {
          _redirectOnUnauthorized(null, data);
          return;
        }

        // Update the step indicator with the real server label.
        if (!data.done) {
          updateTask(symbol, "pending", {
            step: data.step || 0,
            stepLabel: data.label || undefined,
          });
          renderTracker();
        }

        if (data.done) {
          source.close();
          delete activeSources[symbol];

          if (data.error) {
            const failLabel = data.label || "Analysis";
            updateTask(symbol, "error", { msg: `Failed ${failLabel.toLowerCase()}: ${data.error}` });
          } else {
            updateTask(symbol, "done", {
              verdict: data.verdict || "",
              score: data.score,
              report_id: data.report_id,
            });
            setTimeout(() => { removeTask(symbol); renderTracker(); }, 8000);
          }
          renderTracker();
        }
      } catch { /* malformed event — ignore */ }
    };

    source.onerror = () => {
      // SSE connection failed — close and fall back to polling.
      source.close();
      delete activeSources[symbol];
      pollStatus(taskId, symbol);
    };
  }

  /**
   * Polling fallback — used when SSE is unavailable or drops.
   */
  function pollStatus(taskId, symbol) {
    const interval = setInterval(async () => {
      try {
        const resp = await fetch(`/status/${taskId}`, { priority: "low" });
        const data = await resp.json().catch(() => ({}));

        if (resp.status === 401 || (resp.redirected && resp.url.includes("/auth/login"))) {
          clearInterval(interval);
          _redirectOnUnauthorized(resp, data);
          return;
        }

        if (data.done) {
          clearInterval(interval);
          if (data.error) {
            updateTask(symbol, "error", { msg: `Failed: ${data.error}` });
          } else {
            updateTask(symbol, "done", { verdict: data.verdict || "", score: data.score });
            // Auto-dismiss completed tasks after 8 seconds
            setTimeout(() => { removeTask(symbol); renderTracker(); }, 8000);
          }
          renderTracker();
        }
      } catch {
        // Network blip — keep polling
      }
    }, POLL_MS);
  }

  /* ================================================================== */
  /*  Notice & error banners                                            */
  /* ================================================================== */

  function staleRefreshMessage(symbol, status) {
    if (status === "joined") {
      return `The saved report for ${symbol} is outdated — a new report is already being generated.`;
    }
    return `The saved report for ${symbol} is outdated — generating a new report now.`;
  }

  function flashNotice(msg) {
    if (!noticeArea || !noticeText) return;
    hideError();
    noticeArea.classList.remove("is-fading");
    noticeArea.style.display = "flex";
    noticeText.textContent = msg;
    if (flashNotice._fadeTimer) clearTimeout(flashNotice._fadeTimer);
    if (flashNotice._hideTimer) clearTimeout(flashNotice._hideTimer);
    flashNotice._fadeTimer = setTimeout(() => {
      noticeArea.classList.add("is-fading");
      flashNotice._hideTimer = setTimeout(hideNotice, 600);
    }, NOTICE_AUTO_FADE_MS);
  }

  function hideNotice() {
    if (!noticeArea) return;
    noticeArea.style.display = "none";
    noticeArea.classList.remove("is-fading");
  }

  function flashError(msg, symbol) {
    hideNotice();
    errorArea.classList.remove("is-fading");
    errorArea.style.display = "block";
    if (symbol) {
      const link = document.createElement("a");
      link.href = `/report/${encodeURIComponent(symbol)}`;
      link.className = "error-report-link";
      link.textContent = "View last report →";
      errorText.replaceChildren(document.createTextNode(`${msg} `), link);
    } else {
      errorText.textContent = msg;
    }
    if (flashError._fadeTimer) clearTimeout(flashError._fadeTimer);
    if (flashError._hideTimer) clearTimeout(flashError._hideTimer);
    // Start the CSS fade after the read window, then hide once it ends.
    flashError._fadeTimer = setTimeout(() => {
      errorArea.classList.add("is-fading");
      flashError._hideTimer = setTimeout(hideError, 600);
    }, 8000);
  }

  function hideError() {
    errorArea.style.display = "none";
    errorArea.classList.remove("is-fading");
  }

  /* ================================================================== */
  /*  Boot: restore persisted tasks & resume polling                    */
  /* ================================================================== */

  // Boot: purge done/error tasks from previous sessions, restore pending ones
  const boot = loadTasks();
  for (const sym of Object.keys(boot)) {
    if (boot[sym].status === "done" || boot[sym].status === "error") {
      delete boot[sym];
    }
  }
  saveTasks(boot);
  renderTracker();

  // Resume SSE streams for any tasks still pending
  for (const sym of Object.keys(boot)) {
    if (boot[sym].status === "pending" && boot[sym].taskId) {
      streamStatus(boot[sym].taskId, sym);
    }
  }

  // Surface any stale-report refresh notice queued from another page's sidebar
  try {
    const rawNotice = sessionStorage.getItem(STALE_NOTICE_KEY);
    if (rawNotice) {
      sessionStorage.removeItem(STALE_NOTICE_KEY);
      const parsed = JSON.parse(rawNotice);
      if (parsed && parsed.symbol) {
        flashNotice(staleRefreshMessage(parsed.symbol, parsed.status));
      }
    }
  } catch { /* ignore */ }

  // Calibrate carousel speed on initial load
  calibrateCarousel();

  /* ================================================================== */
  /*  Quick-pick ticker chips → fill the input and submit               */
  /* ================================================================== */

  document.querySelectorAll(".quick-pick").forEach((btn) => {
    btn.addEventListener("click", () => {
      input.value = btn.dataset.symbol;
      form.dispatchEvent(new Event("submit", { cancelable: true }));
    });
  });

  /* ================================================================== */
  /*  Report links (chips & sidebar): auto-refresh stale reports        */
  /* ================================================================== */

  function extractReportSymbol(link) {
    if (link.dataset.symbol) return link.dataset.symbol.trim().toUpperCase();
    const href = link.getAttribute("href") || "";
    const match = href.match(/^\/report\/([^/?#]+)/);
    return match ? decodeURIComponent(match[1]).trim().toUpperCase() : "";
  }

  const inflightReportClicks = new Set();

  document.addEventListener("click", async (e) => {
    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) {
      return;
    }
    const link = e.target.closest(".stock-chip, .sidebar-ticker");
    if (!link) return;
    if (document.body.dataset.authenticated !== "true") return;

    const symbol = extractReportSymbol(link);
    if (!symbol) return;

    e.preventDefault();

    const tasks = loadTasks();
    if (tasks[symbol] && tasks[symbol].status === "pending") {
      renderTracker();
      flashNotice(staleRefreshMessage(symbol, "joined"));
      (noticeArea || trackerPanel)?.scrollIntoView({ behavior: "smooth", block: "nearest" });
      return;
    }

    if (inflightReportClicks.has(symbol)) return;
    inflightReportClicks.add(symbol);
    link.classList.add("is-checking");

    // Optimistic UI: transition to the report skeleton immediately on click;
    // commit if the report is cached, or roll back if a fresh run starts or
    // the request fails.
    const transition = window.OptimisticNav ? window.OptimisticNav.begin(link.href) : null;

    try {
      const resp = await fetch("/analyse", {
        method: "POST",
        headers: {
          "Content-Type": "application/x-www-form-urlencoded",
          "X-CSRFToken": document.querySelector('meta[name="csrf-token"]')?.content || "",
        },
        body: `symbol=${encodeURIComponent(symbol)}&refresh_stale=1`,
        signal: transition ? transition.controller.signal : undefined,
      });

      if (transition && transition.state !== "pending") return;

      if (resp.redirected && resp.url.includes("/auth/login")) {
        if (transition) {
          await transition.commit(resp.url);
        } else {
          window.location.href = resp.url;
        }
        return;
      }

      const data = await resp.json();
      if (transition && transition.state !== "pending") return;

      if (resp.status === 401 || data.status === "login_required" || data.login_url) {
        const loginUrl = data.login_url || "/auth/login";
        if (transition) {
          await transition.commit(loginUrl);
        } else {
          window.location.href = loginUrl;
        }
        return;
      }

      if (data.status === "cached") {
        const targetUrl = `/report/${encodeURIComponent(data.symbol || symbol)}`;
        if (transition) {
          await transition.commit(targetUrl);
        } else {
          window.location.href = targetUrl;
        }
        return;
      }

      if (data.task_id) {
        if (transition) transition.rollback();
        addTask(symbol, data.task_id);
        renderTracker();
        streamStatus(data.task_id, symbol);
        flashNotice(staleRefreshMessage(symbol, data.status));
        (noticeArea || trackerPanel)?.scrollIntoView({ behavior: "smooth", block: "nearest" });
        return;
      }

      if (!resp.ok && data.error) {
        if (transition) transition.rollback(data.error);
        flashError(data.error, data.symbol);
        return;
      }

      if (transition) {
        await transition.commit(link.href);
      } else {
        window.location.href = link.href;
      }
    } catch {
      if (transition && transition.state !== "pending") return;
      if (transition) {
        transition.rollback("Failed to connect to the server.", link.href);
      } else {
        window.location.href = link.href;
      }
    } finally {
      inflightReportClicks.delete(symbol);
      link.classList.remove("is-checking");
    }
  });
});
