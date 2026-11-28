const state = {
  cases: [],
  selectedCaseId: "",
  auth: {
    required: false,
    hostedUiUrl: "",
    clientId: "",
  },
};

const notice = document.querySelector("#notice");
const casesList = document.querySelector("#cases-list");
const caseCount = document.querySelector("#case-count");
const caseSearch = document.querySelector("#case-search");
const caseEmpty = document.querySelector("#case-empty");
const caseDetail = document.querySelector("#case-detail");
const authStatus = document.querySelector("#auth-status");
const signInButton = document.querySelector("#sign-in");
const signOutButton = document.querySelector("#sign-out");

const OAUTH_STATE_KEY = "horizon-cognito-oauth-state";
const PKCE_VERIFIER_KEY = "horizon-cognito-pkce-verifier";
let session = null;

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

function formatDate(value) {
  if (!value) return "Time unavailable";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString();
}

function setNotice(message, tone = "info") {
  if (!notice) return;
  notice.textContent = message;
  notice.dataset.tone = tone;
}

function readSession() {
  return session;
}

function saveSession(payload, previous = readSession() || {}) {
  const expiresIn = Number(payload.expires_in || 3600);
  // Keep bearer and refresh tokens in memory only. The short-lived OAuth
  // state and PKCE verifier remain in sessionStorage so a redirect can be
  // validated without persisting reusable credentials.
  session = {
    id_token: payload.id_token || previous.id_token || "",
    access_token: payload.access_token || previous.access_token || "",
    refresh_token: payload.refresh_token || previous.refresh_token || "",
    expires_at: Date.now() + Math.max(60, expiresIn - 30) * 1000,
  };
}

function clearSession() {
  session = null;
  window.sessionStorage.removeItem(OAUTH_STATE_KEY);
  window.sessionStorage.removeItem(PKCE_VERIFIER_KEY);
}

function callbackUrl() {
  return `${window.location.origin}/`;
}

function tokenEndpoint() {
  return `${state.auth.hostedUiUrl}/oauth2/token`;
}

function base64Url(bytes) {
  return btoa(String.fromCharCode(...new Uint8Array(bytes)))
    .replaceAll("+", "-")
    .replaceAll("/", "_")
    .replaceAll("=", "");
}

function randomString() {
  const bytes = new Uint8Array(32);
  window.crypto.getRandomValues(bytes);
  return base64Url(bytes);
}

async function pkceChallenge(verifier) {
  const digest = await window.crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier));
  return base64Url(digest);
}

function cleanAuthQuery() {
  const url = new URL(window.location.href);
  ["code", "state", "error", "error_description", "error_uri"].forEach((key) => url.searchParams.delete(key));
  const query = url.searchParams.toString();
  window.history.replaceState(null, "", `${url.pathname}${query ? `?${query}` : ""}${url.hash}`);
}

async function loadAuthConfig() {
  const response = await fetch("/auth/config", { headers: { Accept: "application/json" } });
  let body = {};
  try {
    body = await response.json();
  } catch (_) {
    body = {};
  }
  if (!response.ok) throw new Error(body.detail || `Authentication configuration failed with HTTP ${response.status}`);
  state.auth = {
    required: Boolean(body.auth_required),
    hostedUiUrl: String(body.hosted_ui_url || "").replace(/\/$/, ""),
    clientId: String(body.client_id || ""),
  };
  if (state.auth.required && (!state.auth.hostedUiUrl || !state.auth.clientId)) {
    throw new Error("Cognito managed login is not configured.");
  }
}

async function exchangeAuthCode() {
  const url = new URL(window.location.href);
  const error = url.searchParams.get("error");
  if (error) {
    const description = url.searchParams.get("error_description") || error;
    cleanAuthQuery();
    throw new Error(`Cognito sign-in failed: ${description}`);
  }
  const code = url.searchParams.get("code");
  if (!code) return false;
  const expectedState = window.sessionStorage.getItem(OAUTH_STATE_KEY);
  const returnedState = url.searchParams.get("state");
  const verifier = window.sessionStorage.getItem(PKCE_VERIFIER_KEY);
  if (!expectedState || expectedState !== returnedState || !verifier) {
    cleanAuthQuery();
    throw new Error("Cognito sign-in could not be verified. Please try again.");
  }
  const response = await fetch(tokenEndpoint(), {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({
      grant_type: "authorization_code",
      client_id: state.auth.clientId,
      code,
      redirect_uri: callbackUrl(),
      code_verifier: verifier,
    }),
  });
  const body = await response.json().catch(() => ({}));
  window.sessionStorage.removeItem(OAUTH_STATE_KEY);
  window.sessionStorage.removeItem(PKCE_VERIFIER_KEY);
  cleanAuthQuery();
  if (!response.ok || !body.id_token) throw new Error(body.error_description || "Cognito token exchange failed.");
  saveSession(body);
  return true;
}

async function refreshSession() {
  const current = readSession();
  if (!current?.refresh_token || !state.auth.required) return false;
  const response = await fetch(tokenEndpoint(), {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({
      grant_type: "refresh_token",
      client_id: state.auth.clientId,
      refresh_token: current.refresh_token,
    }),
  });
  const body = await response.json().catch(() => ({}));
  if (!response.ok || !body.id_token) {
    clearSession();
    updateAuthUi();
    return false;
  }
  saveSession(body, current);
  updateAuthUi();
  return true;
}

function authHeaders() {
  const token = readSession()?.id_token || "";
  return token ? { Authorization: `Bearer ${token}` } : {};
}

async function apiJson(path, retry = true) {
  const response = await fetch(path, { headers: { Accept: "application/json", ...authHeaders() } });
  let body = {};
  try {
    body = await response.json();
  } catch (_) {
    body = {};
  }
  if (response.status === 401 && retry && state.auth.required && await refreshSession()) {
    return apiJson(path, false);
  }
  if (!response.ok) {
    const detail = body.detail || `Request failed with HTTP ${response.status}`;
    const error = new Error(detail);
    error.status = response.status;
    throw error;
  }
  return body;
}

function updateAuthUi() {
  const signedIn = Boolean(readSession()?.id_token);
  if (!state.auth.required) {
    authStatus.textContent = "Local mode — Cognito sign-in disabled";
    signInButton.hidden = true;
    signOutButton.hidden = true;
    return;
  }
  authStatus.textContent = signedIn ? "Signed in with Cognito" : "Cognito sign-in required";
  signInButton.hidden = signedIn;
  signOutButton.hidden = !signedIn;
}

async function startLogin() {
  if (!state.auth.required) return;
  const verifier = randomString();
  const stateToken = randomString();
  window.sessionStorage.setItem(PKCE_VERIFIER_KEY, verifier);
  window.sessionStorage.setItem(OAUTH_STATE_KEY, stateToken);
  const loginUrl = new URL(`${state.auth.hostedUiUrl}/oauth2/authorize`);
  loginUrl.search = new URLSearchParams({
    response_type: "code",
    client_id: state.auth.clientId,
    redirect_uri: callbackUrl(),
    scope: "openid email",
    state: stateToken,
    code_challenge: await pkceChallenge(verifier),
    code_challenge_method: "S256",
  });
  window.location.assign(loginUrl.toString());
}

function startLogout() {
  const logoutUrl = new URL(`${state.auth.hostedUiUrl}/logout`);
  logoutUrl.search = new URLSearchParams({
    client_id: state.auth.clientId,
    logout_uri: callbackUrl(),
  });
  clearSession();
  window.location.assign(logoutUrl.toString());
}

function caseTags(item) {
  return Object.entries(item?.tags || {}).map(([key, value]) => `${key}=${value}`);
}

function visibleCases() {
  const term = caseSearch?.value.trim().toLowerCase() || "";
  if (!term) return state.cases;
  return state.cases.filter((item) => {
    const haystack = [item.case_id, ...caseTags(item)].join(" ").toLowerCase();
    return haystack.includes(term);
  });
}

function renderCaseList() {
  if (!casesList) return;
  const items = visibleCases();
  caseCount.textContent = String(state.cases.length);
  if (!items.length) {
    casesList.innerHTML = '<div class="empty-list">No Cases match this filter.</div>';
    return;
  }
  casesList.innerHTML = items.map((item) => {
    const media = item.media || {};
    const active = item.case_id === state.selectedCaseId ? " active" : "";
    const tags = caseTags(item).slice(0, 2).map((tag) => `<span>${escapeHtml(tag)}</span>`).join("");
    return `<button class="case-list-item${active}" data-case-id="${escapeHtml(item.case_id)}" type="button">
      <span class="case-list-top"><strong>${escapeHtml(item.case_id)}</strong><b>${escapeHtml(String(media.contact_count || 0))} contact${media.contact_count === 1 ? "" : "s"}</b></span>
      <span class="case-list-tags">${tags || "No tags"}</span>
      <span class="case-list-media">${escapeHtml(String(media.transcript_count || 0))} transcript · ${escapeHtml(String(media.recording_count || 0))} recording</span>
    </button>`;
  }).join("");
  casesList.querySelectorAll("[data-case-id]").forEach((button) => {
    button.addEventListener("click", () => selectCase(button.dataset.caseId));
  });
}

function renderTags(tags) {
  const entries = Object.entries(tags || {});
  return entries.length
    ? entries.map(([key, value]) => `<span class="tag">${escapeHtml(key)}=${escapeHtml(value)}</span>`).join("")
    : '<span class="muted">No Case tags</span>';
}

const CASE_FIELD_LABELS = {
  title: "Title",
  summary: "Summary",
  status: "Status",
  created_datetime: "Opened",
  last_updated_datetime: "Updated",
  assigned_queue: "Queue",
  assigned_user: "Assigned user",
  reference_number: "Reference number",
};

function renderCaseFields(fields) {
  const entries = (fields || []).filter((field) => field?.id && field.value !== null && field.value !== undefined);
  if (!entries.length) return "";
  return `<div class="case-fields"><p class="eyebrow">CASE DETAILS</p><div class="field-grid">${entries.map((field) => {
    const id = String(field.id);
    const value = typeof field.value === "object" ? JSON.stringify(field.value) : String(field.value);
    const displayValue = id.endsWith("_datetime") ? formatDate(value) : value;
    const wide = id === "title" || id === "summary" ? " wide" : "";
    return `<div class="case-field${wide}"><small>${escapeHtml(CASE_FIELD_LABELS[id] || id)}</small><strong>${escapeHtml(displayValue)}</strong></div>`;
  }).join("")}</div></div>`;
}

function renderTranscript(transcript) {
  if (!transcript || transcript.status !== "available" || !transcript.items?.length) {
    const status = transcript?.status || "unavailable";
    return `<div class="media-empty"><span class="status-dot ${escapeHtml(status)}"></span><strong>Transcript ${escapeHtml(status)}</strong><small>Connect has not made transcript content available for this contact.</small></div>`;
  }
  return `<div class="transcript-list">${transcript.items.map((item) => `<div class="transcript-item">
    <div class="transcript-meta"><strong>${escapeHtml(item.speaker)}</strong><time>${escapeHtml(formatDate(item.timestamp))}</time></div>
    <p>${escapeHtml(item.text)}</p>
  </div>`).join("")}</div>`;
}

function renderRecordings(recordings) {
  if (!recordings?.length) {
    return '<div class="media-empty"><span class="status-dot unavailable"></span><strong>No recording attached</strong><small>Text contacts normally provide transcript evidence rather than audio.</small></div>';
  }
  return recordings.map((recording, index) => {
    const audio = recording.url
      ? `<audio controls preload="none" src="${escapeHtml(recording.url)}">Your browser cannot play this recording.</audio>`
      : `<div class="recording-pending">Recording ${escapeHtml(String(recording.status || "unavailable").toLowerCase())}</div>`;
    return `<div class="recording-item"><div class="recording-meta"><strong>Recording ${index + 1}</strong><span>${escapeHtml(recording.media_stream_type || "voice")}</span></div>${audio}<small>${escapeHtml(formatDate(recording.started_at))} → ${escapeHtml(formatDate(recording.stopped_at))}</small></div>`;
  }).join("");
}

function renderCase(item) {
  if (!caseDetail || !caseEmpty) return;
  if (!item) {
    caseEmpty.hidden = false;
    caseDetail.hidden = true;
    caseDetail.innerHTML = "";
    return;
  }
  caseEmpty.hidden = true;
  caseDetail.hidden = false;
  const contacts = item.contacts || [];
  const media = item.media || {};
  caseDetail.innerHTML = `<div class="detail-heading">
    <div><p class="eyebrow">CONNECT CASE</p><h2>${escapeHtml(item.case_id)}</h2><div class="tag-row">${renderTags(item.tags)}</div></div>
    <span class="source-pill">read only</span>
  </div>
  ${renderCaseFields(item.fields)}
  <div class="media-summary"><div><small>CONTACTS</small><strong>${escapeHtml(media.contact_count || 0)}</strong></div><div><small>TRANSCRIPTS</small><strong>${escapeHtml(media.transcript_count || 0)}</strong></div><div><small>RECORDINGS</small><strong>${escapeHtml(media.recording_count || 0)}</strong></div></div>
  <div class="detail-intro"><p class="eyebrow">RELATED CONVERSATIONS</p><p>Native Case relationships keep each interaction attached to this Case, including callbacks and human transfers.</p></div>
  <div class="contacts-list">${contacts.length ? contacts.map((contact) => `<article class="contact-card">
    <div class="contact-heading"><div><p class="eyebrow">${escapeHtml(contact.channel || "CONTACT")}</p><h3>${escapeHtml(contact.contact_id)}</h3></div><span class="contact-time">${escapeHtml(formatDate(contact.initiated_at))}</span></div>
    <div class="contact-grid"><section><div class="media-label"><span>TRANSCRIPT</span><b>${escapeHtml(contact.transcript?.status || "unavailable")}</b></div>${renderTranscript(contact.transcript)}</section><section><div class="media-label"><span>RECORDING</span><b>${contact.recordings?.some((recording) => recording.url) ? "available" : contact.recordings?.length ? "metadata only" : "none"}</b></div>${renderRecordings(contact.recordings)}</section></div>
  </article>`).join("") : '<div class="media-empty case-media-empty"><strong>No related contacts</strong><small>This Case has no native Contact relationship yet.</small></div>'}</div>`;
}

async function selectCase(caseId) {
  state.selectedCaseId = caseId;
  renderCaseList();
  setNotice("Loading Case media…");
  try {
    const payload = await apiJson(`/api/operations/cases/${encodeURIComponent(caseId)}`);
    renderCase(payload.case);
    setNotice("Case media loaded.", "good");
  } catch (error) {
    renderCase(null);
    setNotice(error.status === 401 ? "Your Cognito session has expired. Sign in again." : error.message, "warn");
    updateAuthUi();
  }
}

async function loadCases() {
  casesList.innerHTML = '<div class="empty-list">Loading Cases…</div>';
  setNotice("Loading Cases…");
  try {
    const payload = await apiJson("/api/operations/cases?limit=50");
    state.cases = Array.isArray(payload.cases) ? payload.cases : [];
    renderCaseList();
    if (state.cases.length) {
      await selectCase(state.selectedCaseId || state.cases[0].case_id);
    } else {
      renderCase(null);
      setNotice("No Cases were returned.", "info");
    }
  } catch (error) {
    state.cases = [];
    renderCaseList();
    renderCase(null);
    setNotice(error.status === 401 ? "Sign in with Cognito to view Cases." : error.message, "warn");
  }
}

async function initialize() {
  try {
    await loadAuthConfig();
    await exchangeAuthCode();
    if (state.auth.required && !readSession()?.id_token) await refreshSession();
    updateAuthUi();
    if (state.auth.required && !readSession()?.id_token) {
      renderCase(null);
      setNotice("Sign in with Cognito to view Cases.", "info");
      return;
    }
    await loadCases();
  } catch (error) {
    updateAuthUi();
    renderCase(null);
    setNotice(error.message, "warn");
  }
}

document.querySelector("#refresh-cases")?.addEventListener("click", loadCases);
caseSearch?.addEventListener("input", renderCaseList);
signInButton?.addEventListener("click", startLogin);
signOutButton?.addEventListener("click", startLogout);

initialize();
