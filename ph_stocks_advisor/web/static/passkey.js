/**
 * Passkey (WebAuthn) sign-in — email-first.
 *
 * "Continue" sends the typed email to the server, which picks the method:
 * an account with a passkey runs the authentication ceremony — and if the
 * passkey is not found on this device, falls back to emailing a 1-minute
 * single-use 6-digit code; an account without a passkey (or an email with
 * no account yet) is immediately emailed a 1-minute single-use 6-digit code,
 * and the form switches to a code field (plus name + consent for a brand-new
 * account). "Create an account" reveals a name field and runs passkey
 * registration.
 * All POSTs carry the CSRF token.
 */
(function () {
  "use strict";

  const form = document.getElementById("passkey-form");
  if (!form) return; // No passkey UI — leave OAuth as the path.

  // Without WebAuthn the emailed-code path still works; only passkey
  // registration requires WebAuthn (login automatically falls back to an
  // emailed code when no passkey is available on this device).
  const webauthnOK = !!window.PublicKeyCredential;
  const NO_WEBAUTHN_MSG = "This browser doesn't support passkeys. Use a recovery sign-in below.";
  const LOGIN_CODE_TTL_SECONDS = 60;

  const emailInput = document.getElementById("pk-email");
  const nameInput = document.getElementById("pk-name");
  const signinBtn = document.getElementById("pk-signin");
  const registerToggle = document.getElementById("pk-register");
  const errorEl = document.getElementById("pk-error");
  const consentBlock = document.getElementById("pk-consent");
  const acceptBox = document.getElementById("pk-accept");
  const codeBlock = document.getElementById("pk-code-block");
  const codeInput = document.getElementById("pk-code");
  const codeEmailEl = document.getElementById("pk-code-email");
  const codeLeadEl = document.getElementById("pk-code-lead");
  const codeTailEl = document.getElementById("pk-code-tail");
  const codeTimerEl = document.getElementById("pk-code-timer");
  const codeStatusEl = document.getElementById("pk-code-status");
  const resendBtn = document.getElementById("pk-resend");

  let mode = "login"; // "login" | "register"
  // Registration is two steps: "form" (email + consent → server emails a
  // code) then "code" (type the code → WebAuthn ceremony).
  let regStage = "form";
  // Sign-in is "email" (server picks passkey or emailed code) then, when no
  // passkey is found, "code" (type the emailed 1-minute single-use code).
  let loginStage = "email";
  let loginNew = false; // code-stage email has no account yet → name + consent
  let loginEmail = ""; // the (normalised) address the sign-in code went to
  let loginFallback = false; // true when entered after passkey-not-found fallback
  let loginCodeExpiresAt = 0; // monotonic ms timestamp when the active login code expires
  let loginCodeExpired = false;
  let loginTimerId = null;
  let lastTimerLabel = "";
  let announced15s = false;
  let submitInFlight = false;
  let verifyInFlight = false;
  let resendInFlight = false;
  let sendSeq = 0; // cancels stale in-flight async transitions on mode switch / email edit

  const monotonicNow = () =>
    typeof performance !== "undefined" && typeof performance.now === "function" ? performance.now() : Date.now();

  function announceStatus(msg) {
    if (codeStatusEl) codeStatusEl.textContent = msg;
  }

  const csrf = () =>
    document.querySelector('meta[name="csrf-token"]')?.getAttribute("content") || "";

  // ---- base64url <-> ArrayBuffer -----------------------------------------
  function b64urlToBuf(value) {
    const s = value.replace(/-/g, "+").replace(/_/g, "/");
    const pad = s.length % 4 ? "=".repeat(4 - (s.length % 4)) : "";
    const bin = atob(s + pad);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    return bytes.buffer;
  }
  function bufToB64url(buf) {
    const bytes = new Uint8Array(buf);
    let bin = "";
    for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
    return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  }

  function showError(msg) {
    if (!errorEl) return;
    errorEl.querySelector("span").textContent = msg;
    errorEl.style.display = "block";
  }
  function clearError() {
    if (errorEl) errorEl.style.display = "none";
    [emailInput, nameInput, codeInput].forEach((el) => {
      if (el && el.getAttribute("aria-invalid") === "true" && el.validity?.valid !== false) {
        el.setAttribute("aria-invalid", "false");
      }
    });
  }

  // Sync aria-invalid with native :user-invalid post-interaction state.
  const flaggedInputs = new WeakSet();
  function syncInputAria(el) {
    if (!el || !el.matches?.("input")) return;
    let isUserInvalid = false;
    try {
      isUserInvalid = el.matches(":user-invalid");
    } catch {
      isUserInvalid = false;
    }
    if (isUserInvalid) {
      el.setAttribute("aria-invalid", "true");
      flaggedInputs.add(el);
    } else if (flaggedInputs.has(el) || el.getAttribute("aria-invalid") !== "true") {
      el.setAttribute("aria-invalid", "false");
      flaggedInputs.delete(el);
    }
  }
  form.querySelectorAll("input").forEach((el) => syncInputAria(el));
  form.addEventListener("blur", (e) => syncInputAria(e.target), true);
  form.addEventListener("input", (e) => syncInputAria(e.target));
  form.addEventListener("change", (e) => syncInputAria(e.target), true);
  form.addEventListener("invalid", (e) => syncInputAria(e.target), true);
  function idleLabel() {
    if (mode === "register") {
      return regStage === "code" ? "Verify code & create account" : "Email me a verification code";
    }
    if (loginStage === "code") return loginNew ? "Verify code & create account" : "Verify code & sign in";
    return "Continue";
  }
  const btnSpinner = signinBtn ? signinBtn.querySelector(".pk-btn-spinner") : null;

  function busy(on, label) {
    signinBtn.querySelector("span").textContent = on ? label || "Working…" : idleLabel();
    signinBtn.classList.toggle("is-busy", !!on);
    signinBtn.setAttribute("aria-busy", on ? "true" : "false");
    if (btnSpinner) btnSpinner.hidden = !on;
    if (on) {
      signinBtn.disabled = true;
      signinBtn.classList.add("is-disabled");
    } else {
      // Restore the consent gate rather than blindly re-enabling: after a
      // failed registration the button must stay locked if the box is
      // unticked, and must not revert to the sign-in label mid-registration.
      syncConsentState();
    }
  }

  /** An error carrying a message meant for the user (shown verbatim). */
  function userError(msg, status) {
    const err = new Error(msg);
    err.name = "BeginError";
    err.serverMessage = msg;
    err.status = status;
    return err;
  }

  /** Raise an error that carries the server's own message, so a real cause
   *  ("you already have an account", "accept the terms") reaches the user
   *  instead of a generic "couldn't create a passkey". */
  async function beginError(resp) {
    let msg = "";
    try {
      msg = (await resp.json()).error || "";
    } catch {
      /* non-JSON body (proxy error page, 500) — fall through */
    }
    const err = userError(msg || `Request failed (${resp.status})`, resp.status);
    err.serverMessage = msg;
    return err;
  }

  function _isSafeRelativeUrl(url) {
    return typeof url === "string" && url.startsWith("/") && !url.startsWith("//");
  }

  async function _checkSessionRevoked(resp) {
    if (resp.status !== 401) return resp;
    let data = {};
    try {
      data = (await resp.clone().json()) || {};
    } catch {
      return resp;
    }
    if (data.session_revoked) {
      window.location.href = _isSafeRelativeUrl(data.login_url) ? data.login_url : "/auth/login?revoked=1";
      const err = new Error(data.error || "Session signed out on another device.");
      err.name = "SessionRevokedError";
      throw err;
    }
    return resp;
  }

  async function postJSON(url, body) {
    const resp = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRFToken": csrf() },
      body: JSON.stringify(body || {}),
    });
    return _checkSessionRevoked(resp);
  }
  async function postCredential(url, credentialJSON) {
    const resp = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRFToken": csrf() },
      body: JSON.stringify(credentialJSON),
    });
    return _checkSessionRevoked(resp);
  }

  // ---- ceremonies ---------------------------------------------------------
  /** Ask the server how this email signs in: WebAuthn options, or
   *  ``{otp: true, new_account, sent}`` when a code was emailed instead. */
  async function beginLogin(email) {
    const optResp = await postJSON("/auth/passkey/login/begin", { email });
    if (!optResp.ok) throw await beginError(optResp);
    return optResp.json();
  }

  async function doLogin(rawOptions) {
    if (!webauthnOK || !navigator.credentials || typeof navigator.credentials.get !== "function") {
      const err = new Error(NO_WEBAUTHN_MSG);
      err.name = "NoWebAuthnError";
      throw err;
    }
    const rpId = rawOptions.rpId;
    const publicKey =
      typeof PublicKeyCredential.parseRequestOptionsFromJSON === "function"
        ? PublicKeyCredential.parseRequestOptionsFromJSON(rawOptions)
        : {
            ...rawOptions,
            challenge: b64urlToBuf(rawOptions.challenge),
            allowCredentials: (rawOptions.allowCredentials || []).map((c) => ({
              ...c,
              id: b64urlToBuf(c.id),
            })),
          };

    busy(true, "Waiting for passkey…");
    const cred = await navigator.credentials.get({ publicKey });
    if (!cred) {
      const err = new Error("No passkey credential returned.");
      err.name = "NotAllowedError";
      throw err;
    }
    busy(true, "Signing in…");
    const payload =
      typeof cred.toJSON === "function"
        ? cred.toJSON()
        : {
            id: cred.id,
            rawId: bufToB64url(cred.rawId),
            type: cred.type,
            response: {
              clientDataJSON: bufToB64url(cred.response.clientDataJSON),
              authenticatorData: bufToB64url(cred.response.authenticatorData),
              signature: bufToB64url(cred.response.signature),
              userHandle: cred.response.userHandle ? bufToB64url(cred.response.userHandle) : null,
            },
            clientExtensionResults: cred.getClientExtensionResults ? cred.getClientExtensionResults() : {},
          };
    const done = await postCredential("/auth/passkey/login/complete", payload);
    if (
      !done.ok &&
      done.status === 404 &&
      typeof PublicKeyCredential.signalUnknownCredential === "function" &&
      rpId &&
      payload.id
    ) {
      await PublicKeyCredential.signalUnknownCredential({
        rpId,
        credentialId: payload.id,
      }).catch(() => {});
    }
    return done;
  }

  /** Sign in with the emailed one-time code. */
  async function doCodeLogin(email, code, name) {
    return postJSON("/auth/passkey/login/verify-code", {
      email,
      code,
      name,
      // Only a brand-new account needs consent; the server re-checks.
      accept_disclaimer: loginNew && !!(acceptBox && acceptBox.checked),
    });
  }

  async function doRegister(email, name, code) {
    const optResp = await postJSON("/auth/passkey/register/begin", {
      email,
      name,
      code, // emailed verification code — the server refuses new accounts without it
      accept_disclaimer: true, // the server re-checks; the UI cannot be the only gate
    });
    if (!optResp.ok) throw await beginError(optResp);
    const rawOptions = await optResp.json();
    const rpId = rawOptions.rp && rawOptions.rp.id;
    const publicKey =
      typeof PublicKeyCredential.parseCreationOptionsFromJSON === "function"
        ? PublicKeyCredential.parseCreationOptionsFromJSON(rawOptions)
        : {
            ...rawOptions,
            challenge: b64urlToBuf(rawOptions.challenge),
            user: { ...rawOptions.user, id: b64urlToBuf(rawOptions.user.id) },
            excludeCredentials: (rawOptions.excludeCredentials || []).map((c) => ({
              ...c,
              id: b64urlToBuf(c.id),
            })),
          };

    busy(true, "Waiting for passkey…");
    const cred = await navigator.credentials.create({ publicKey });
    busy(true, "Creating account…");
    const payload =
      typeof cred.toJSON === "function"
        ? cred.toJSON()
        : {
            id: cred.id,
            rawId: bufToB64url(cred.rawId),
            type: cred.type,
            response: {
              clientDataJSON: bufToB64url(cred.response.clientDataJSON),
              attestationObject: bufToB64url(cred.response.attestationObject),
              transports: cred.response.getTransports ? cred.response.getTransports() : [],
            },
            clientExtensionResults: cred.getClientExtensionResults ? cred.getClientExtensionResults() : {},
            authenticatorAttachment: cred.authenticatorAttachment || undefined,
          };
    try {
      const done = await postCredential("/auth/passkey/register/complete", payload);
      if (
        !done.ok &&
        typeof PublicKeyCredential.signalUnknownCredential === "function" &&
        rpId &&
        payload.id
      ) {
        await PublicKeyCredential.signalUnknownCredential({
          rpId,
          credentialId: payload.id,
        }).catch(() => {});
      }
      return done;
    } catch (verifyErr) {
      if (typeof PublicKeyCredential.signalUnknownCredential === "function" && rpId && payload.id) {
        await PublicKeyCredential.signalUnknownCredential({
          rpId,
          credentialId: payload.id,
        }).catch(() => {});
      }
      throw verifyErr;
    }
  }

  /** Ask the server to (re)email a code for the current flow; returns parsed JSON on success or null on failure. */
  async function sendCode(email) {
    const resp =
      mode === "register"
        ? await postJSON("/auth/passkey/register/send-code", {
            email,
            accept_disclaimer: true, // the server re-checks; the UI cannot be the only gate
          })
        : await postJSON("/auth/passkey/login/send-code", { email });
    let data = {};
    try {
      data = (await resp.json()) || {};
    } catch {
      /* non-JSON body — fall through to the generic message */
    }
    if (resp.ok) return data;
    showError(data.error || "Couldn't send the code. Try again.");
    return null;
  }

  function isPasskeyNotFoundError(err) {
    if (!err || !err.name) return false;
    return (
      err.name === "NotAllowedError" ||
      err.name === "InvalidStateError" ||
      err.name === "NotSupportedError" ||
      err.name === "SecurityError" ||
      err.name === "UnknownError" ||
      err.name === "NoWebAuthnError"
    );
  }

  function isStaleLoginFlow(seq, email) {
    return seq !== sendSeq || mode !== "login" || (emailInput.value || "").trim().toLowerCase() !== email.toLowerCase();
  }

  /** Passkey wasn't found or couldn't be completed on this device — request a
   *  1-minute single-use emailed sign-in code and switch to the code stage. */
  async function fallbackToLoginCode(email, seq) {
    if (isStaleLoginFlow(seq, email)) return;
    busy(true, "Passkey not found — sending code…");
    const resp = await postJSON("/auth/passkey/login/send-code", { email, fallback: true });
    if (isStaleLoginFlow(seq, email)) return;
    if (!resp.ok) throw await beginError(resp);
    const info = await resp.json();
    if (isStaleLoginFlow(seq, email)) return;
    enterLoginCodeStage(email, { ...info, passkey_fallback: true });
  }

  function formatCountdown(seconds) {
    const s = Math.max(0, Math.ceil(seconds));
    const m = Math.floor(s / 60);
    const rem = s % 60;
    return `${m}:${String(rem).padStart(2, "0")}`;
  }

  function stopLoginTimer() {
    if (loginTimerId !== null) {
      clearInterval(loginTimerId);
      loginTimerId = null;
    }
  }

  function hideCodeTimer() {
    stopLoginTimer();
    loginCodeExpired = false;
    loginCodeExpiresAt = 0;
    lastTimerLabel = "";
    announced15s = false;
    if (codeTimerEl) {
      codeTimerEl.style.display = "none";
      codeTimerEl.textContent = "";
      codeTimerEl.classList.remove("is-expired");
    }
    announceStatus("");
  }

  function markLoginCodeExpired() {
    stopLoginTimer();
    loginCodeExpired = true;
    loginCodeExpiresAt = 0;
    lastTimerLabel = "";
    if (codeTimerEl) {
      codeTimerEl.textContent = "Code expired. Request a new code to sign in.";
      codeTimerEl.classList.add("is-expired");
      codeTimerEl.style.display = "";
    }
    announceStatus("Sign-in code expired. Request a new code to sign in.");
    if (resendBtn && mode === "login" && loginStage === "code") {
      resendBtn.disabled = false;
      resendBtn.textContent = "Code expired? Send a new code";
    }
    syncConsentState();
  }

  function startLoginTimer(expiresInSeconds) {
    stopLoginTimer();
    const ttl =
      typeof expiresInSeconds === "number" && expiresInSeconds > 0 ? expiresInSeconds : LOGIN_CODE_TTL_SECONDS;
    loginCodeExpired = false;
    loginCodeExpiresAt = monotonicNow() + ttl * 1000;
    lastTimerLabel = "";
    announced15s = ttl <= 15;
    announceStatus(`Single-use sign-in code expires in ${Math.ceil(ttl)} seconds.`);
    const render = () => {
      if (mode !== "login" || loginStage !== "code") {
        stopLoginTimer();
        return;
      }
      const remaining = (loginCodeExpiresAt - monotonicNow()) / 1000;
      if (remaining <= 0) {
        // If a verification request is already in flight, wait until it
        // settles (keep the interval running so a non-expired error or network
        // failure still transitions cleanly to expired once verifyInFlight ends).
        if (verifyInFlight) return;
        markLoginCodeExpired();
        return;
      }
      if (!announced15s && remaining <= 15) {
        announced15s = true;
        announceStatus("15 seconds remaining to enter your sign-in code.");
      }
      const label = formatCountdown(remaining);
      if (label === lastTimerLabel) return;
      lastTimerLabel = label;
      if (codeTimerEl) {
        codeTimerEl.textContent = `Code expires in ${label} (single-use)`;
        codeTimerEl.classList.remove("is-expired");
        codeTimerEl.style.display = "";
      }
      if (resendBtn && !resendBtn.classList.contains("is-busy")) {
        resendBtn.disabled = true;
        resendBtn.textContent = `Request a new code in ${label}`;
      }
    };
    render();
    loginTimerId = setInterval(render, 250);
  }

  function setCodeHint(lead, email, tail) {
    if (codeLeadEl) codeLeadEl.textContent = lead;
    if (codeEmailEl) codeEmailEl.textContent = email;
    if (codeTailEl) codeTailEl.textContent = tail;
  }

  function enterCodeStage(email, opts) {
    regStage = "code";
    hideCodeTimer();
    const pending = !!(opts && opts.pending);
    if (pending) {
      setCodeHint(
        "Sending a 6-digit code to",
        email,
        "We're emailing your code now — enter it below as soon as it arrives."
      );
    } else {
      setCodeHint("We emailed a 6-digit code to", email, "Enter it below to confirm your email.");
    }
    if (codeBlock) codeBlock.style.display = "";
    // The form step is done — hide it so the code has the user's focus.
    // Email stays visible (and typable: editing it just means the code
    // won't match, and the server rejects a mismatched email anyway).
    nameInput.style.display = "none";
    if (resendBtn) {
      resendBtn.textContent = "Didn't get it? Resend the code";
      resendBtn.disabled = pending;
    }
    syncConsentState();
    if (codeInput) codeInput.focus();
  }

  function confirmCodeStage(email) {
    setCodeHint("We emailed a 6-digit code to", email, "Enter it below to confirm your email.");
    if (resendBtn) resendBtn.disabled = false;
  }

  function leaveCodeStage() {
    regStage = "form";
    if (codeBlock) codeBlock.style.display = "none";
    if (codeInput) codeInput.value = "";
    if (resendBtn) {
      resendBtn.textContent = "Didn't get it? Resend the code";
      resendBtn.disabled = false;
    }
    syncConsentState();
  }

  /** No passkey found (none registered for this email, or none found on this
   *  device) — a 1-minute single-use sign-in code was emailed (or, if
   *  ``info.sent`` is false, one sent moments ago is still valid). */
  function enterLoginCodeStage(email, info) {
    loginStage = "code";
    loginNew = !!info.new_account;
    loginFallback = !!info.passkey_fallback;
    loginEmail = (info.email || email).toLowerCase();
    const lead = loginFallback
      ? info.sent === false
        ? "Passkey not found — we already emailed a 6-digit sign-in code to"
        : "Passkey not found — we emailed a 6-digit sign-in code to"
      : info.sent === false
        ? "We already emailed a 6-digit sign-in code to"
        : "We emailed a 6-digit sign-in code to";
    const tail = loginNew
      ? "There's no account for this email yet — enter the code within 1 minute, add your name, and accept the terms below to create one."
      : "Enter it within 1 minute to sign in. This code can only be used once.";
    setCodeHint(lead, loginEmail, tail);
    if (codeBlock) codeBlock.style.display = "";
    if (codeInput) codeInput.value = "";
    // A new account gets a display name, like passkey sign-up.
    nameInput.style.display = loginNew ? "" : "none";
    startLoginTimer(info.expires_in);
    syncConsentState();
    if (codeInput) codeInput.focus();
  }

  function leaveLoginCodeStage() {
    loginStage = "email";
    loginNew = false;
    loginFallback = false;
    loginEmail = "";
    hideCodeTimer();
    if (codeBlock) codeBlock.style.display = "none";
    if (codeInput) codeInput.value = "";
    if (resendBtn) {
      resendBtn.textContent = "Didn't get it? Resend the code";
      resendBtn.disabled = false;
    }
    if (mode === "login") nameInput.style.display = "none";
    syncConsentState();
  }

  // Mirrors the server's acceptable-form check (not deliverability).
  const EMAIL_RE = /^[^@\s]+@[^@\s]+\.[^@\s]+$/;

  async function handleSubmit() {
    // A resend replaces the code being typed, so let it settle first.
    if (submitInFlight || resendInFlight) return;
    clearError();
    const email = (emailInput.value || "").trim();
    if (!EMAIL_RE.test(email) || email.length > 254) {
      emailInput.setAttribute("aria-invalid", "true");
      showError("Enter a valid email address.");
      emailInput.focus();
      return;
    }
    emailInput.setAttribute("aria-invalid", "false");
    const name = (nameInput.value || "").trim();

    // Registration step 1: optimistically advance to the 6-digit code stage
    // while the code emails, rolling back to the form on failure.
    if (mode === "register" && regStage === "form") {
      if (!webauthnOK) {
        showError(NO_WEBAUTHN_MSG);
        return;
      }
      submitInFlight = true;
      const seq = ++sendSeq;
      enterCodeStage(email, { pending: true });
      busy(true, "Sending code…");
      let ok = false;
      try {
        ok = !!(await sendCode(email));
      } catch (err) {
        if (err && err.name === "SessionRevokedError") return;
        if (seq === sendSeq && mode === "register") {
          showError("Couldn't send the code. Check your connection and try again.");
        }
      } finally {
        submitInFlight = false;
        if (seq === sendSeq && mode === "register") {
          if (ok) {
            confirmCodeStage(email);
          } else {
            leaveCodeStage();
            nameInput.style.display = "";
            syncConsentState();
            emailInput.focus();
          }
          busy(false);
        }
      }
      return;
    }

    const loginByCode = mode === "login" && loginStage === "code";
    if (loginByCode && loginCodeExpired) {
      showError("That sign-in code has expired. Request a new one.");
      return;
    }
    let code = "";
    if (mode === "register" || loginByCode) {
      code = (codeInput && codeInput.value ? codeInput.value : "").replace(/\s+/g, "");
      if (!/^\d{6}$/.test(code)) {
        if (codeInput) {
          codeInput.setAttribute("aria-invalid", "true");
          codeInput.focus();
        }
        showError("Enter the 6-digit code from the email.");
        return;
      }
      codeInput?.setAttribute("aria-invalid", "false");
    }

    const activeMode = mode;
    const seq = ++sendSeq;
    let redirecting = false;
    submitInFlight = true;
    verifyInFlight = loginByCode;
    busy(true, mode === "register" || loginByCode ? "Verifying code…" : "Working…");
    try {
      let resp;
      if (activeMode === "register") {
        resp = await doRegister(email, name, code);
      } else if (loginByCode) {
        resp = await doCodeLogin(email, code, name);
      } else {
        const begin = await beginLogin(email);
        if (isStaleLoginFlow(seq, email)) return;
        if (begin.otp) {
          // No passkey registered for this email — a 1-minute code was emailed.
          enterLoginCodeStage(email, begin);
          return;
        }
        // Account has a passkey in the DB — try WebAuthn first; if no matching
        // passkey is found on this device, fall back to a 1-minute email code.
        try {
          resp = await doLogin(begin);
        } catch (passkeyErr) {
          if (isStaleLoginFlow(seq, email)) return;
          console.error("[passkey] login ceremony failed, checking email-code fallback:", passkeyErr);
          if (isPasskeyNotFoundError(passkeyErr)) {
            await fallbackToLoginCode(email, seq);
            return;
          }
          throw passkeyErr;
        }
        if (isStaleLoginFlow(seq, email)) return;
        if (!resp.ok && resp.status === 401) {
          await fallbackToLoginCode(email, seq);
          return;
        }
      }
      if (seq !== sendSeq || mode !== activeMode) return;
      const data = await resp.json().catch(() => ({}));
      if (resp.ok && data.ok) {
        stopLoginTimer();
        const dest = data.redirect || "/";
        redirecting = true;
        busy(true, "Redirecting…");
        if (window.OptimisticNav) {
          const transition = window.OptimisticNav.begin(dest);
          if (transition) {
            const ok = await transition.commit();
            if (!ok) redirecting = false;
          } else {
            window.location.href = dest;
          }
        } else {
          window.location.href = dest;
        }
        return;
      }
      if (loginByCode && data.expired) {
        markLoginCodeExpired();
      }
      showError(data.error || "Something went wrong. Try again.");
    } catch (err) {
      if (err && err.name === "SessionRevokedError") {
        redirecting = true;
        return;
      }
      if (seq !== sendSeq || mode !== activeMode) return;
      // Log the real cause for support/diagnosis; the visible text stays
      // user-appropriate but is no longer a single catch-all.
      console.error("[passkey]", activeMode, err && err.name, err && err.message, err);

      if (err && err.name === "BeginError" && err.serverMessage) {
        // The server explained itself (already registered, terms not
        // accepted, invalid email, cooldown) — show that, don't bury it.
        showError(err.serverMessage);
      } else if (loginByCode) {
        showError("Couldn't sign you in right now. Check your connection and try again.");
      } else if (activeMode === "register" && err && err.name === "InvalidStateError") {
        showError(
          "This device already has a passkey for that email. Sign in instead — or remove the old passkey in your device's password settings and try again."
        );
      } else if (activeMode === "register" && err && err.name === "NotAllowedError") {
        showError(
          "The passkey prompt was dismissed, timed out, or your device refused to create a second passkey for this email. If you previously had an account here, remove the old passkey in your device's password settings and try again."
        );
      } else if (activeMode === "register" && err && (err.name === "SecurityError" || err.name === "NotSupportedError")) {
        showError("Passkeys aren't available on this connection or device. Use a recovery sign-in.");
      } else {
        showError(
          activeMode === "register"
            ? "Couldn't create a passkey. Try again, or use a recovery sign-in."
            : "Couldn't sign you in right now. Check your connection and try again."
        );
      }
    } finally {
      submitInFlight = false;
      verifyInFlight = false;
      if (!redirecting && seq === sendSeq) busy(false);
    }
  }

  form.addEventListener("submit", (e) => {
    e.preventDefault();
    handleSubmit();
  });

  // Creating an account requires accepting the disclaimer — both passkey
  // registration and a new account via an emailed sign-in code. The button
  // stays disabled until the box is ticked (or while a login code is expired);
  // the server independently enforces both gates.
  function syncConsentState() {
    const registering = mode === "register";
    const inLoginCode = mode === "login" && loginStage === "code";
    const newViaCode = inLoginCode && loginNew;
    const expiredLoginCode = inLoginCode && loginCodeExpired;
    if (consentBlock && acceptBox) {
      // Consent was already given when the registration code was requested
      // — in that code stage the big terms block makes way for the code
      // input. A new account via sign-in code shows it alongside the code.
      consentBlock.style.display = (registering && regStage === "form") || newViaCode ? "" : "none";
    }
    if (signinBtn.classList.contains("is-busy")) return;
    if (consentBlock && acceptBox) {
      signinBtn.disabled = expiredLoginCode || ((registering || newViaCode) && !acceptBox.checked);
    } else {
      signinBtn.disabled = expiredLoginCode;
    }
    signinBtn.classList.toggle("is-disabled", signinBtn.disabled);
    signinBtn.querySelector("span").textContent = idleLabel();
  }

  if (acceptBox) {
    acceptBox.addEventListener("change", () => {
      syncConsentState();
      clearError();
    });
  }

  // Editing the email invalidates any in-flight login attempt and, after a
  // sign-in code went out, drops back to the email step so "Continue" starts afresh.
  emailInput.addEventListener("input", () => {
    if (mode === "login") {
      const normalized = emailInput.value.trim().toLowerCase();
      if (loginStage === "code" && normalized === loginEmail) return;
      sendSeq += 1;
      if (submitInFlight) {
        submitInFlight = false;
        verifyInFlight = false;
        busy(false);
      }
      if (loginStage === "code") {
        leaveLoginCodeStage();
        clearError();
      }
    }
  });

  registerToggle.addEventListener("click", () => {
    // Switching modes always restarts either flow at step 1 and cancels in-flight work.
    sendSeq += 1;
    submitInFlight = false;
    resendInFlight = false;
    verifyInFlight = false;
    leaveCodeStage();
    leaveLoginCodeStage();
    if (mode === "login") {
      mode = "register";
      nameInput.style.display = "";
      registerToggle.textContent = "Already have an account? Sign in";
    } else {
      mode = "login";
      nameInput.style.display = "none";
      registerToggle.textContent = "New here? Create an account with a passkey";
    }
    busy(false);
    clearError();
  });

  if (resendBtn) {
    resendBtn.addEventListener("click", async () => {
      // A new code would invalidate the one being verified right now.
      if (submitInFlight) return;
      clearError();
      const email = (emailInput.value || "").trim();
      const activeMode = mode;
      const seq = ++sendSeq;
      resendInFlight = true;
      resendBtn.disabled = true;
      resendBtn.classList.add("is-busy");
      resendBtn.textContent = "Sending code…";
      try {
        const data = await sendCode(email);
        if (seq !== sendSeq || mode !== activeMode) return;
        if (data) {
          resendBtn.classList.remove("is-busy");
          if (mode === "login" && loginStage === "code") {
            if (codeInput) {
              codeInput.value = "";
              codeInput.focus();
            }
            setCodeHint(
              "We emailed a new 6-digit sign-in code to",
              loginEmail || email.toLowerCase(),
              loginNew
                ? "Enter the new code within 1 minute, add your name, and accept the terms below to create your account."
                : "Enter the new code within 1 minute to sign in. This code can only be used once."
            );
            startLoginTimer(data.expires_in);
            syncConsentState();
            return;
          }
          if (mode === "register" && regStage === "code") {
            resendBtn.textContent = "Code sent — check your inbox.";
            setTimeout(() => {
              // Not tied to ``seq``: a code submitted meanwhile bumps it, and
              // the button would then stay disabled for good.
              if (mode === "register" && regStage === "code" && !resendInFlight) {
                resendBtn.textContent = "Didn't get it? Resend the code";
                resendBtn.disabled = false;
              }
            }, 5000);
          }
          return;
        }
      } catch (err) {
        if (err && err.name === "SessionRevokedError") return;
        if (seq === sendSeq && mode === activeMode) {
          showError("Couldn't send the code. Check your connection and try again.");
        }
      } finally {
        resendInFlight = false;
        resendBtn.classList.remove("is-busy");
        if (seq === sendSeq && mode === activeMode) {
          if (mode === "login" && loginStage === "code") {
            if (loginTimerId === null) {
              resendBtn.textContent = loginCodeExpired ? "Code expired? Send a new code" : "Didn't get it? Resend the code";
              resendBtn.disabled = false;
            }
          } else if (resendBtn.disabled && resendBtn.textContent.indexOf("sent") === -1) {
            resendBtn.textContent = "Didn't get it? Resend the code";
            resendBtn.disabled = false;
          }
        }
      }
    });
  }
})();
