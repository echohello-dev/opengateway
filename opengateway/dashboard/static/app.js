'use strict';

const TOKEN_KEY = 'og_dashboard_session';
const WS_KEY = 'og_dashboard_workspace';

const state = {
  token: sessionStorage.getItem(TOKEN_KEY) || '',
  me: null,
  workspaces: [],
  selectedWorkspace: sessionStorage.getItem(WS_KEY) || '',
  route: 'quickstart',
  params: new URLSearchParams(),
  quickstartKey: null,
  pendingReview: null,
  hashBound: false,
  renderedRoute: '',
  returnFocus: '',
};

class ApiError extends Error {
  constructor(status, code, message, data) {
    super(message || 'Request failed');
    this.status = status;
    this.code = code;
    this.data = data || null;
  }
}

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

function esc(value) {
  return String(value == null ? '' : value)
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#39;');
}

function apiPathId(value) {
  return String(value).split('/').map(encodeURIComponent).join('/');
}

function optNumber(value) {
  if (value === '' || value == null) return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function optList(value) {
  const cleaned = String(value == null ? '' : value).trim();
  if (!cleaned) return null;
  return cleaned.split(',').map((item) => item.trim()).filter(Boolean);
}

function fmtDate(value) {
  if (!value) return '—';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  return date.toLocaleString();
}

function fmtUsd(value) {
  if (value == null || value === '') return '—';
  const number = Number(value);
  if (!Number.isFinite(number)) return String(value);
  return `$${number.toFixed(Math.abs(number) < 0.01 && number !== 0 ? 6 : 4)}`;
}

function statusBadge(value) {
  const text = String(value == null ? 'unknown' : value);
  const ok = new Set(['active', 'ok', 'available', 'sent', 'success', 'accepted', 'priced', 'enabled', 'listed']);
  const warn = new Set(['paused', 'pending', 'degraded', 'needs_provider_key', 'restricted', 'not_listed', 'provider_off', 'warn', 'warning']);
  const danger = new Set(['revoked', 'disabled', 'expired', 'failed', 'error', 'archived', 'denied', 'cancelled']);
  const kind = ok.has(text) ? 'ok' : warn.has(text) ? 'warn' : danger.has(text) ? 'danger' : '';
  return `<span class="badge ${kind}">${esc(text)}</span>`;
}

function toast(message, kind = 'info') {
  const region = $('#toasts');
  if (!region) return;
  const item = document.createElement('div');
  item.className = `toast ${kind}`;
  item.textContent = message;
  region.appendChild(item);
  setTimeout(() => item.remove(), 6000);
}

function table(headers, rows, emptyMessage = 'Nothing to show yet.') {
  if (!rows.length) return `<p class="muted">${esc(emptyMessage)}</p>`;
  const head = headers.map((label) => `<th scope="col">${esc(label)}</th>`).join('');
  const body = rows
    // A row is either a list of cell HTML or a ready-made <tr> with its own attributes.
    .map((row) => (Array.isArray(row) ? `<tr>${row.map((cell) => `<td>${cell}</td>`).join('')}</tr>` : row))
    .join('');
  return `<div class="table-wrap"><table><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table></div>`;
}

function errorMessage(data, fallback) {
  if (data && data.error && data.error.message) return data.error.message;
  if (data && data.message) return data.message;
  return fallback || 'Request failed';
}

function errorCode(data) {
  return data && data.error && data.error.code ? data.error.code : 'request_failed';
}

async function fetchJson(url, options = {}) {
  let response;
  try {
    response = await fetch(url, options);
  } catch (err) {
    throw new ApiError(0, 'network_error', 'Network error — check the gateway is reachable.');
  }
  const text = await response.text();
  let data = null;
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      data = { raw: text };
    }
  }
  return { response, data };
}

function authHeaders() {
  if (!state.token) return {};
  if (state.token.startsWith('sess_')) return { 'X-OG-Session': state.token };
  return { Authorization: `Bearer ${state.token}` };
}

async function api(method, path, body, options = {}) {
  const headers = { Accept: 'application/json', ...authHeaders(), ...(options.headers || {}) };
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  const { response, data } = await fetchJson(path, {
    method,
    headers,
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  if (!response.ok) {
    const error = new ApiError(
      response.status,
      errorCode(data),
      errorMessage(data, `Request failed (${response.status})`),
      data,
    );
    if (response.status === 401 && !options.noAuth && state.token) {
      clearSession();
      showLogin();
    }
    throw error;
  }
  return data;
}

function can(scope) {
  return Boolean(state.me && state.me.principal && state.me.principal.scopes.includes(scope));
}

function isSession() {
  return Boolean(state.me && state.me.principal && state.me.principal.session);
}

function isOrgWide() {
  return Boolean(state.me && state.me.org_wide);
}

function workspaceLabel(id) {
  if (!id) return '—';
  const found = state.workspaces.find((item) => item.id === id);
  return found ? `${found.name} (${found.slug})` : String(id);
}

function workspaceName(id) {
  const found = state.workspaces.find((item) => item.id === id);
  return found ? found.name : String(id || '');
}

function wsQuery(extra = {}) {
  const params = new URLSearchParams();
  if (state.selectedWorkspace) params.set('workspace_id', state.selectedWorkspace);
  for (const [key, value] of Object.entries(extra)) {
    if (value !== undefined && value !== null && value !== '') params.set(key, value);
  }
  const text = params.toString();
  return text ? `?${text}` : '';
}

// A selector that finds the same control again after the view is re-rendered.
function focusKey(element) {
  if (!element || element === document.body) return '';
  if (element.id) return `#${CSS.escape(element.id)}`;
  const data = Array.from(element.attributes).filter((attr) => attr.name.startsWith('data-'));
  if (data.length) return data.map((attr) => `[${attr.name}="${CSS.escape(attr.value)}"]`).join('');
  if (element.type === 'submit' && element.form && element.form.id) {
    return `#${CSS.escape(element.form.id)} button[type="submit"]`;
  }
  return '';
}

function restoreFocus(key) {
  const target = (key && $(key)) || $('#main-content');
  if (target) target.focus({ preventScroll: true });
}

function onSubmit(form, handler) {
  if (!form) return;
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const buttons = $$('button[type="submit"]', form);
    const focused = document.activeElement;
    state.returnFocus = focusKey(event.submitter || focused);
    buttons.forEach((button) => { button.disabled = true; });
    try {
      await handler(event, form);
    } catch (err) {
      toast(err && err.message ? err.message : 'Request failed', 'error');
    } finally {
      buttons.forEach((button) => {
        if (document.body.contains(button)) button.disabled = false;
      });
      // Disabling the focused button drops focus to <body>; put it back.
      if (document.activeElement === document.body) {
        if (document.body.contains(focused)) focused.focus({ preventScroll: true });
        else restoreFocus(state.returnFocus);
      }
    }
  });
}

function onClick(element, handler) {
  if (!element) return;
  element.addEventListener('click', async (event) => {
    event.preventDefault();
    state.returnFocus = focusKey(element);
    try {
      await handler(event, element);
    } catch (err) {
      toast(err && err.message ? err.message : 'Request failed', 'error');
    }
  });
}

function formValues(form) {
  const values = {};
  for (const element of Array.from(form.elements)) {
    if (!element.name || element.disabled) continue;
    if (element.type === 'checkbox') {
      values[element.name] = element.checked;
    } else {
      values[element.name] = element.value;
    }
  }
  return values;
}

function renderReviewSummary(review, digest) {
  const data = review || {};
  const parts = [];
  parts.push(
    `<p><strong>Operation:</strong> ${esc(data.operation || 'change')}</p>`,
  );
  if (data.target) {
    parts.push(
      `<p><strong>Target:</strong> ${esc(data.target.type || '')} ${esc(data.target.id || '')}</p>`,
    );
  }
  parts.push(`<p><strong>Digest:</strong> <code>${esc(digest || '')}</code></p>`);
  const sections = [
    ['Changes', data.changes],
    ['Providers narrowed', data.providers_narrowed],
    ['Keys losing models', data.keys_losing_models],
    ['Keys suspended', data.keys_suspended],
    ['Limits lowered', data.limits_lowered],
    ['Budgets lowered', data.budgets_lowered],
    ['Non-compliant keys', data.non_compliant_keys],
    ['Remediation', data.remediation],
  ];
  for (const [title, value] of sections) {
    if (value == null || (Array.isArray(value) && value.length === 0)) continue;
    parts.push(`<h3>${esc(title)}</h3><pre>${esc(JSON.stringify(value, null, 2))}</pre>`);
  }
  if (data.remediation_options) {
    parts.push(
      `<h3>Remediation options</h3><p>${esc(JSON.stringify(data.remediation_options))}</p>`,
    );
  }
  return parts.join('');
}

function openReviewDialog(review, digest) {
  return new Promise((resolve) => {
    const dialog = $('#review-dialog');
    $('#review-body').innerHTML = renderReviewSummary(review, digest);
    state.pendingReview = resolve;
    const onClose = () => {
      dialog.removeEventListener('close', onClose);
      const pending = state.pendingReview;
      state.pendingReview = null;
      if (pending) pending(dialog.returnValue === 'confirm');
    };
    dialog.addEventListener('close', onClose);
    dialog.returnValue = '';
    if (typeof dialog.showModal === 'function') {
      dialog.showModal();
    } else {
      const ok = window.confirm('Apply this reviewed change?');
      dialog.removeEventListener('close', onClose);
      state.pendingReview = null;
      resolve(ok);
    }
  });
}

async function mutate(method, path, body = {}, successMessage = '') {
  let nextBody = body;
  for (let attempt = 0; attempt < 4; attempt += 1) {
    try {
      const result = await api(method, path, nextBody);
      if (successMessage) toast(successMessage, 'success');
      return result;
    } catch (err) {
      if (err.status === 409 && err.code === 'review_required') {
        const envelope = err.data || {};
        const review = envelope.review || (envelope.error && envelope.error.review);
        const digest = envelope.digest || (envelope.error && envelope.error.digest);
        const approved = await openReviewDialog(review, digest);
        if (!approved) return null;
        nextBody = { ...(body || {}), acknowledge: digest };
        continue;
      }
      throw err;
    }
  }
  throw new Error('The review digest kept changing. Refresh the resource and try again.');
}

function showSecret(title, secret, note) {
  $('#secret-status').textContent = '';
  $('#secret-title').textContent = title;
  $('#secret-note').textContent = note || '';
  const input = $('#secret-value');
  input.value = secret;
  const dialog = $('#secret-dialog');
  if (typeof dialog.showModal === 'function') {
    dialog.showModal();
    input.focus();
    input.select();
  } else {
    window.prompt(title, secret);
  }
}

function clearSession() {
  state.token = '';
  state.me = null;
  sessionStorage.removeItem(TOKEN_KEY);
}

function saveSessionToken(token) {
  state.token = token;
  sessionStorage.setItem(TOKEN_KEY, token);
}

function logout() {
  const current = state.me;
  const revoke = current
    && current.principal
    && current.principal.session
    && can('sessions:write')
    ? api('DELETE', `/admin/v1/sessions/${encodeURIComponent(current.principal.id)}`).catch(() => null)
    : Promise.resolve();
  revoke.finally(() => {
    clearSession();
    showLogin();
  });
}

// ── Login / bootstrap ────────────────────────────────────────────────────────

function showLogin() {
  state.me = null;
  state.workspaces = [];
  const app = $('#app');
  app.innerHTML = `
    <main class="login-wrap" id="main-content" tabindex="-1">
      <div class="page-heading">
        <h1>OpenGateway Dashboard</h1>
        <p>Sign in with a dashboard session, bootstrap the first owner account with the master key,
           or accept an invite token to create an account.</p>
      </div>
      <div class="login-grid">
        <section class="card" aria-labelledby="login-bootstrap-title">
          <h2 id="login-bootstrap-title">Bootstrap with master key</h2>
          <p class="muted">Exchanges the root key for a signed-in dashboard session. The master key is
             not stored in this browser.</p>
          <form id="bootstrap-form" class="grid">
            <div class="field">
              <label for="bootstrap-email">Owner email</label>
              <input id="bootstrap-email" name="email" type="email" autocomplete="username" required />
            </div>
            <div class="field">
              <label for="bootstrap-name">Display name</label>
              <input id="bootstrap-name" name="name" type="text" autocomplete="name" value="Dashboard owner" />
            </div>
            <div class="field">
              <label for="bootstrap-root">Master key</label>
              <input id="bootstrap-root" name="root_key" type="password" autocomplete="off" required />
              <span class="hint">ROOT_KEY value from the gateway environment.</span>
            </div>
            <div class="btn-row"><button type="submit" class="btn btn-primary">Create owner session</button></div>
          </form>
        </section>
        <section class="card" aria-labelledby="login-signin-title">
          <h2 id="login-signin-title">Sign in with session</h2>
          <p class="muted">Paste a dashboard session token (<code>sess_...</code>) issued by this gateway.</p>
          <form id="signin-form" class="grid">
            <div class="field">
              <label for="signin-token">Dashboard session token</label>
              <input id="signin-token" name="token" type="password" autocomplete="off" required />
            </div>
            <div class="btn-row"><button type="submit" class="btn btn-primary">Sign in</button></div>
          </form>
        </section>
        <section class="card" aria-labelledby="login-invite-title">
          <h2 id="login-invite-title">Accept invite / create account</h2>
          <p class="muted">Use an invite token from an administrator. Accepting it creates your account
             and signs you in.</p>
          <form id="invite-form" class="grid">
            <div class="field">
              <label for="invite-token">Invite token</label>
              <input id="invite-token" name="token" type="password" autocomplete="off" required />
            </div>
            <div class="field">
              <label for="invite-name">Display name</label>
              <input id="invite-name" name="name" type="text" autocomplete="name" />
            </div>
            <div class="btn-row"><button type="submit" class="btn btn-primary">Accept invite</button></div>
          </form>
        </section>
      </div>
    </main>
  `;

  onSubmit($('#bootstrap-form'), async () => {
    const values = formValues($('#bootstrap-form'));
    const { response, data } = await fetchJson('/admin/v1/sessions', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${values.root_key}` },
      body: JSON.stringify({
        email: values.email,
        name: values.name,
        role: 'owner',
        ttl_hours: 12,
      }),
    });
    if (!response.ok) {
      throw new ApiError(response.status, errorCode(data), errorMessage(data, 'Bootstrap failed'), data);
    }
    saveSessionToken(data.session_token);
    toast('Owner session created', 'success');
    await enterApp();
  });

  onSubmit($('#signin-form'), async () => {
    const token = formValues($('#signin-form')).token.trim();
    if (!token.startsWith('sess_')) {
      throw new Error('Enter a dashboard session token starting with sess_');
    }
    saveSessionToken(token);
    try {
      await loadMe();
      await enterApp();
    } catch (err) {
      clearSession();
      throw err;
    }
  });

  onSubmit($('#invite-form'), async () => {
    const values = formValues($('#invite-form'));
    const { response, data } = await fetchJson('/dashboard/api/invites/accept', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ token: values.token, name: values.name }),
    });
    if (!response.ok) {
      throw new ApiError(response.status, errorCode(data), errorMessage(data, 'Invite failed'), data);
    }
    saveSessionToken(data.session_token);
    toast('Invite accepted — signed in', 'success');
    await enterApp();
  });
}

// ── Shell and routing ────────────────────────────────────────────────────────

const NAV_ITEMS = [
  { id: 'quickstart', label: 'Quickstart', scopes: [] },
  { id: 'providers', label: 'Providers', scopes: ['credentials:read'] },
  { id: 'models', label: 'Models & routing', scopes: ['providers:read'] },
  { id: 'keys', label: 'API keys', scopes: ['keys:read'] },
  { id: 'workspaces', label: 'Workspaces & members', scopes: ['workspaces:read', 'roles:read'] },
  { id: 'spend', label: 'Spend & budgets', scopes: ['usage:read', 'policies:read'] },
  { id: 'alerts', label: 'Alerts & delivery', scopes: ['usage:read', 'policies:read'] },
  { id: 'traces', label: 'Traces', scopes: ['observability:read'] },
  { id: 'audit', label: 'Audit log', scopes: ['audit:read'] },
  { id: 'adminkeys', label: 'Admin keys', scopes: ['admin_keys:read'] },
];

function canSeeRoute(routeId) {
  const item = NAV_ITEMS.find((entry) => entry.id === routeId);
  if (!item) return false;
  if (!item.scopes.length) return true;
  return item.scopes.some((scope) => can(scope));
}

function parseHash() {
  const raw = window.location.hash.replace(/^#\/?/, '');
  const [pathPart, queryPart] = raw.split('?');
  state.route = pathPart || 'quickstart';
  state.params = new URLSearchParams(queryPart || '');
}

function navigate(route) {
  window.location.hash = `#/${route}`;
}

function renderShell() {
  const principal = state.me.principal;
  const roleText = principal.org_roles.length
    ? principal.org_roles.join(', ')
    : principal.preset || principal.kind;
  const wsOptions = [];
  if (state.me.org_wide) wsOptions.push(`<option value="">All workspaces</option>`);
  for (const workspace of state.workspaces) {
    wsOptions.push(
      `<option value="${esc(workspace.id)}" ${state.selectedWorkspace === workspace.id ? 'selected' : ''}>${esc(workspace.name)} (${esc(workspace.slug)})</option>`,
    );
  }
  const navLinks = NAV_ITEMS.filter((item) => canSeeRoute(item.id))
    .map(
      (item) =>
        `<li><a href="#/${item.id}" data-nav="${item.id}">${esc(item.label)}</a></li>`,
    )
    .join('');
  const versionNote = principal.session
    ? ''
    : '<span class="badge warn">Not a dashboard session — sensitive actions are disabled</span>';
  const app = $('#app');
  app.innerHTML = `
    <header class="topbar">
      <div class="brand">OpenGateway<span class="version">dashboard</span></div>
      <div>
        <label for="workspace-select">Workspace</label>
        <select id="workspace-select" aria-label="Workspace selector">${wsOptions.join('')}</select>
      </div>
      <div class="spacer"></div>
      <div class="user-info">
        ${versionNote}
        <span class="badge info">${esc(roleText)}</span>
        <span>${esc(principal.label || principal.id)}</span>
        <button type="button" id="signout-button" class="btn btn-sm">Sign out</button>
      </div>
    </header>
    <div class="layout">
      <nav aria-label="Primary">
        <ul>${navLinks}</ul>
      </nav>
      <main id="main-content" tabindex="-1">
        <div id="view"></div>
      </main>
    </div>
  `;
  const select = $('#workspace-select');
  select.addEventListener('change', () => {
    state.selectedWorkspace = select.value;
    sessionStorage.setItem(WS_KEY, state.selectedWorkspace);
    renderRoute();
  });
  onClick($('#signout-button'), logout);
}

function updateActiveNav() {
  $$('nav a[data-nav]').forEach((anchor) => {
    if (anchor.dataset.nav === state.route) {
      anchor.setAttribute('aria-current', 'page');
    } else {
      anchor.removeAttribute('aria-current');
    }
  });
}

// Pages load their data as they render, so run one render at a time; otherwise a
// slow page finishing late overwrites the one the user has since opened.
let renderQueue = Promise.resolve();

function renderRoute() {
  renderQueue = renderQueue.then(renderCurrentRoute, renderCurrentRoute);
  return renderQueue;
}

async function renderCurrentRoute() {
  if (!state.me) return;
  updateActiveNav();
  const view = $('#view');
  // Re-rendering the same page keeps the keyboard user's place; a new page starts at the top.
  const samePage = state.renderedRoute === state.route;
  const keepFocus = samePage ? focusKey(document.activeElement) || state.returnFocus : '';
  state.renderedRoute = state.route;
  if (!canSeeRoute(state.route)) {
    view.innerHTML = `
      <div class="page-heading"><h1>Not available</h1>
      <p>Your role does not grant access to this dashboard page.</p></div>
      <div class="note warn">The server enforces the same permission boundary on every endpoint.</div>
    `;
    return;
  }
  const renderers = {
    quickstart: renderQuickstart,
    providers: renderProviders,
    models: renderModels,
    keys: renderKeys,
    workspaces: renderWorkspaces,
    spend: renderSpend,
    alerts: renderAlerts,
    traces: renderTraces,
    audit: renderAudit,
    adminkeys: renderAdminKeys,
  };
  const renderer = renderers[state.route] || renderQuickstart;
  try {
    await renderer(view);
  } catch (err) {
    view.innerHTML = `
      <div class="page-heading"><h1>Could not load page</h1></div>
      <div class="note danger">${esc(err.message || 'Request failed')}</div>
    `;
  }
  if (!$('dialog[open]')) restoreFocus(keepFocus);
}

async function loadMe() {
  const me = await api('GET', '/admin/v1/me');
  state.me = me;
  state.workspaces = me.workspaces || [];
  if (state.selectedWorkspace && !state.workspaces.some((w) => w.id === state.selectedWorkspace)) {
    state.selectedWorkspace = '';
  }
  if (!me.org_wide && !state.selectedWorkspace && state.workspaces.length) {
    state.selectedWorkspace = state.workspaces[0].id;
  }
  if (me.org_wide && state.selectedWorkspace === null) state.selectedWorkspace = '';
  sessionStorage.setItem(WS_KEY, state.selectedWorkspace);
  return me;
}

async function enterApp() {
  await loadMe();
  renderShell();
  parseHash();
  if (!canSeeRoute(state.route)) state.route = 'quickstart';
  // Bind before the first render, or navigation during that load is ignored.
  if (!state.hashBound) {
    state.hashBound = true;
    window.addEventListener('hashchange', async () => {
      parseHash();
      await renderRoute();
    });
  }
  await renderRoute();
}

// ── Shared render helpers ────────────────────────────────────────────────────

function pageHeading(title, subtitle) {
  return `<div class="page-heading"><h1>${esc(title)}</h1>${subtitle ? `<p>${esc(subtitle)}</p>` : ''}</div>`;
}

function providerCredentialFormHtml(creds, prefix) {
  if (!creds || !creds.providers || !creds.providers.length) return '';
  const providerOptions = creds.providers
    .map((item) => `<option value="${esc(item.provider)}">${esc(item.provider)}</option>`)
    .join('');
  return `
    <form id="${prefix}-cred-form" class="form-grid">
      <div class="field">
        <label for="${prefix}-provider">Provider</label>
        <select id="${prefix}-provider" name="provider">${providerOptions}</select>
      </div>
      <div class="field">
        <label for="${prefix}-credential">Credential</label>
        <select id="${prefix}-credential" name="credential"></select>
      </div>
      <div class="field">
        <label for="${prefix}-value">Value</label>
        <input id="${prefix}-value" name="value" type="password" autocomplete="off" required />
        <span class="hint">Stored encrypted when a KEK is configured; never listed back.</span>
      </div>
      <div class="field">
        <button type="submit" class="btn btn-primary">Save credential</button>
      </div>
    </form>
  `;
}

function bindProviderCredentialForm(creds, prefix, onSaved) {
  const form = $(`#${prefix}-cred-form`);
  if (!form) return;
  const providerSelect = form.querySelector('[name="provider"]');
  const credentialSelect = form.querySelector('[name="credential"]');
  const update = () => {
    const provider = creds.providers.find((item) => item.provider === providerSelect.value);
    const list = provider ? provider.credentials : [];
    credentialSelect.innerHTML = list
      .map(
        (item) =>
          `<option value="${esc(item.name)}" data-kind="${esc(item.kind)}">${esc(item.name)} (${esc(item.kind)}) — ${esc(item.description)}</option>`,
      )
      .join('');
  };
  providerSelect.addEventListener('change', update);
  update();
  onSubmit(form, async () => {
    const selected = credentialSelect.selectedOptions[0];
    const name = credentialSelect.value;
    const provider = providerSelect.value;
    const kind = selected ? selected.dataset.kind : 'key';
    const value = form.querySelector('[name="value"]').value;
    if (!value) throw new Error('Enter a credential value');
    await mutate(
      'PUT',
      `/admin/v1/provider-credentials/${encodeURIComponent(name)}`,
      { provider, kind, value },
      'Provider credential saved',
    );
    form.querySelector('[name="value"]').value = '';
    if (onSaved) await onSaved();
  });
}

function renderTraceCard(trace) {
  if (!trace) return '<p class="muted">No trace available yet.</p>';
  const tokens = trace.total_tokens != null ? trace.total_tokens : (trace.tokens && trace.tokens.total_tokens) || 0;
  return `
    <div class="result-grid">
      <div class="stat"><div class="label">Request ID</div><div class="value"><code>${esc(trace.request_id)}</code></div></div>
      <div class="stat"><div class="label">Model</div><div class="value">${esc(trace.model || '—')}</div></div>
      <div class="stat"><div class="label">Provider</div><div class="value">${esc(trace.provider || '—')}${trace.fallback_used ? ' (fallback)' : ''}</div></div>
      <div class="stat"><div class="label">Outcome</div><div class="value">${statusBadge(trace.outcome)} ${trace.status_code != null ? `HTTP ${esc(trace.status_code)}` : ''}</div></div>
      <div class="stat"><div class="label">Tokens</div><div class="value">${esc(tokens)}</div></div>
      <div class="stat"><div class="label">Cost</div><div class="value">${esc(fmtUsd(trace.cost_usd))}</div></div>
      <div class="stat"><div class="label">Duration</div><div class="value">${trace.duration_ms != null ? `${esc(trace.duration_ms)} ms` : '—'}</div></div>
      <div class="stat"><div class="label">Key</div><div class="value">${esc(trace.key_masked || '—')}</div></div>
    </div>
  `;
}

// ── Quickstart ───────────────────────────────────────────────────────────────

async function fetchTraceWithRetry(requestId) {
  let lastError = null;
  for (let attempt = 0; attempt < 3; attempt += 1) {
    try {
      return await api('GET', `/observability/traces/${encodeURIComponent(requestId)}`);
    } catch (err) {
      lastError = err;
      if (err.status !== 404) throw err;
      await new Promise((resolve) => setTimeout(resolve, 350));
    }
  }
  throw lastError;
}

async function renderQuickstart(view) {
  view.innerHTML = pageHeading(
    'Quickstart',
    'Connect a provider, create an API key, send a first request and inspect its trace and cost.',
  ) + '<p class="muted">Loading quickstart…</p>';

  const canCred = can('credentials:read');
  const canKeys = can('keys:write');
  const canModels = can('providers:read');
  const canObs = can('observability:read');
  const canWs = can('workspaces:write');
  const wsId = state.selectedWorkspace || (state.workspaces[0] && state.workspaces[0].id) || '';

  let creds = null;
  let credError = '';
  if (canCred) {
    try {
      creds = await api('GET', '/admin/v1/provider-credentials');
    } catch (err) {
      credError = err.message;
    }
  }
  let models = [];
  if (canModels) {
    try {
      const query = wsId ? `?workspace_id=${encodeURIComponent(wsId)}` : '';
      models = (await api('GET', `/admin/v1/models${query}`)).models || [];
    } catch {
      models = [];
    }
  }
  let recentTraces = [];
  if (canObs) {
    try {
      recentTraces = (await api('GET', '/observability/traces?limit=5')).traces || [];
    } catch {
      recentTraces = [];
    }
  }
  let obsStatus = null;
  try {
    obsStatus = await api('GET', '/observability/status', undefined, { noAuth: true });
  } catch {
    obsStatus = null;
  }

  const credentialRows = creds
    ? creds.credentials.map(
        (item) => `
          <tr>
            <td><code>${esc(item.name)}</code></td>
            <td>${esc(item.provider)}</td>
            <td>${esc(item.kind)}</td>
            <td>${statusBadge(item.source)}</td>
            <td>${esc(fmtDate(item.updated_at))}</td>
          </tr>`,
      )
    : [];

  const providerSection = canCred
    ? `
      <section class="card" aria-labelledby="qs-provider-title">
        <h2 id="qs-provider-title"><span class="step-number">1</span>Connect a provider</h2>
        ${credError ? `<div class="note danger">${esc(credError)}</div>` : ''}
        ${credentialsTableOrEmpty(credentialRows)}
        ${can('credentials:write') ? providerCredentialFormHtml(creds, 'qs') : '<p class="muted">Your role has read-only provider credential access.</p>'}
      </section>`
    : `<section class="card"><h2><span class="step-number">1</span>Connect a provider</h2>
       <p class="muted">Your role does not include <code>credentials:read</code>; an administrator can connect providers.</p></section>`;

  const workspaceOptions = state.workspaces
    .map(
      (workspace) =>
        `<option value="${esc(workspace.id)}" ${workspace.id === wsId ? 'selected' : ''}>${esc(workspace.name)} (${esc(workspace.slug)})</option>`,
    )
    .join('');
  let keySection = '';
  if (!state.workspaces.length) {
    keySection = `
      <section class="card" aria-labelledby="qs-key-title">
        <h2 id="qs-key-title"><span class="step-number">2</span>Create an API key</h2>
        <p class="muted">No workspace exists yet. Create one first.</p>
        ${canWs ? `
          <form id="qs-ws-form" class="form-grid">
            <div class="field"><label for="qs-ws-slug">Workspace slug</label>
              <input id="qs-ws-slug" name="slug" type="text" required pattern="[a-z0-9][a-z0-9\\-]*" /></div>
            <div class="field"><label for="qs-ws-name">Workspace name</label>
              <input id="qs-ws-name" name="name" type="text" required /></div>
            <div class="field"><button type="submit" class="btn btn-primary">Create workspace</button></div>
          </form>` : '<p class="muted">Your role cannot create workspaces.</p>'}
      </section>`;
  } else {
    keySection = `
      <section class="card" aria-labelledby="qs-key-title">
        <h2 id="qs-key-title"><span class="step-number">2</span>Create an API key</h2>
        ${state.quickstartKey ? `
          <div class="note warn">Key ready in memory for this tab: <code>${esc(state.quickstartKey.key.fingerprint)}</code>.
            The full secret was shown once at creation and is held only in this tab to send the test request.</div>
          <div class="btn-row">
            <button type="button" id="qs-clear-key" class="btn btn-sm">Clear key from memory</button>
          </div>` : ''}
        ${canKeys ? `
          <form id="qs-key-form" class="form-grid">
            <div class="field">
              <label for="qs-key-ws">Workspace</label>
              <select id="qs-key-ws" name="workspace_id">${workspaceOptions}</select>
            </div>
            <div class="field">
              <label for="qs-key-name">Key name</label>
              <input id="qs-key-name" name="name" type="text" value="quickstart" required />
            </div>
            <div class="field">
              <button type="submit" class="btn btn-primary">Create key</button>
            </div>
          </form>
          <p class="muted">Secrets are shown once on creation and never appear in key lists again.</p>
        ` : '<p class="muted">Your role does not include <code>keys:write</code>.</p>'}
      </section>`;
  }

  const availableModels = models.filter((row) => row.dialect === 'openai');
  const defaultModel = (availableModels.find((row) => row.availability === 'available') || availableModels[0] || {}).id || 'gpt-4o-mini';
  const sendDisabled = !state.quickstartKey ? 'disabled' : '';
  const requestSection = `
    <section class="card" aria-labelledby="qs-request-title">
      <h2 id="qs-request-title"><span class="step-number">3</span>Send your first request</h2>
      ${state.quickstartKey ? `<p class="muted">Using key <code>${esc(state.quickstartKey.key.fingerprint)}</code> in workspace ${esc(workspaceLabel(state.quickstartKey.workspaceId))}.</p>`
        : '<div class="note warn">Create a key above first (or clear and recreate it after closing the secret dialog).</div>'}
      <div class="form-grid">
        <div class="field">
          <label for="qs-model">Model</label>
          <input id="qs-model" type="text" value="${esc(defaultModel)}" list="qs-model-list" />
          <datalist id="qs-model-list">${availableModels.map((row) => `<option value="${esc(row.id)}"></option>`).join('')}</datalist>
        </div>
      </div>
      <div class="field mt-sm">
        <label for="qs-prompt">Prompt</label>
        <textarea id="qs-prompt" rows="2">Say hello from OpenGateway</textarea>
      </div>
      <div class="btn-row mt-sm">
        <button type="button" id="qs-send" class="btn btn-primary" ${sendDisabled}>Send test request</button>
      </div>
      <h3>Copy the curl request</h3>
      <pre id="qs-curl">curl -X POST ${esc(window.location.origin)}/v1/chat/completions \\
  -H "Authorization: Bearer &lt;YOUR_API_KEY&gt;" \\
  -H "Content-Type: application/json" \\
  -H "X-OG-Project: dashboard-quickstart" \\
  -d '{"model":"${esc(defaultModel)}","messages":[{"role":"user","content":"Say hello from OpenGateway"}]}'</pre>
      <div class="btn-row">
        <button type="button" id="qs-copy-curl" class="btn btn-sm">Copy curl</button>
      </div>
      <div id="qs-result" aria-live="polite"></div>
    </section>`;

  const traceSection = `
    <section class="card" aria-labelledby="qs-trace-title">
      <h2 id="qs-trace-title"><span class="step-number">4</span>See the trace and cost</h2>
      <div id="qs-trace">
        ${obsStatus ? `<p class="muted">Observability: ${statusBadge(obsStatus.state)} · recording ${obsStatus.recording ? 'on' : 'off'} · backend ${esc(obsStatus.backend)}</p>` : ''}
        ${canObs ? '' : '<div class="note warn">Your role does not include <code>observability:read</code>; send the request and ask an administrator to inspect the trace.</div>'}
        ${recentTraces.length ? `<h3>Recent traces</h3>${table(
          ['Time', 'Request', 'Model', 'Outcome', 'Cost'],
          recentTraces.map((trace) => [
            esc(fmtDate(trace.timestamp)),
            `<code>${esc(trace.request_id)}</code>`,
            esc(trace.model || '—'),
            statusBadge(trace.outcome),
            esc(fmtUsd(trace.cost_usd)),
          ]),
        )}` : '<p class="muted">No traces recorded yet. Send a request to see one here.</p>'}
      </div>
    </section>`;

  view.innerHTML = pageHeading(
    'Quickstart',
    'Connect a provider, create an API key, send a first request and inspect its trace and cost.',
  ) + providerSection + keySection + requestSection + traceSection;

  bindProviderCredentialForm(creds, 'qs', async () => {
    await renderRoute();
  });

  onSubmit($('#qs-ws-form'), async () => {
    const values = formValues($('#qs-ws-form'));
    await mutate(
      'POST',
      '/admin/v1/workspaces',
      { slug: values.slug, name: values.name, purpose: 'project' },
      'Workspace created',
    );
    await loadMe();
    renderShell();
    await renderRoute();
  });

  onSubmit($('#qs-key-form'), async () => {
    const values = formValues($('#qs-key-form'));
    const workspaceId = values.workspace_id;
    const result = await mutate('POST', `/admin/v1/workspaces/${encodeURIComponent(workspaceId)}/keys`, {
      name: values.name,
    });
    if (!result || !result.key) return;
    state.quickstartKey = { secret: result.key.secret, key: result.key, workspaceId };
    showSecret(
      'API key created',
      result.key.secret,
      'Copy this secret now. It is shown once and never listed again by the API.',
    );
    toast('API key created', 'success');
    await renderRoute();
  });

  onClick($('#qs-clear-key'), async () => {
    state.quickstartKey = null;
    toast('Key cleared from tab memory');
    await renderRoute();
  });

  onClick($('#qs-copy-curl'), async () => {
    const text = $('#qs-curl').textContent;
    try {
      await navigator.clipboard.writeText(text);
      toast('curl request copied', 'success');
    } catch {
      toast('Could not copy automatically; select the text to copy', 'error');
    }
  });

  onClick($('#qs-send'), async () => {
    if (!state.quickstartKey) throw new Error('Create a key first');
    const model = $('#qs-model').value.trim();
    const prompt = $('#qs-prompt').value;
    if (!model) throw new Error('Enter a model id');
    const requestId = `req-dash-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
    const resultBox = $('#qs-result');
    resultBox.innerHTML = '<p class="muted">Sending request…</p>';
    const { response, data } = await fetchJson('/v1/chat/completions', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Authorization: `Bearer ${state.quickstartKey.secret}`,
        'X-Request-Id': requestId,
        'X-OG-Project': 'dashboard-quickstart',
        'X-OG-Tags': 'dashboard-quickstart',
      },
      body: JSON.stringify({ model, messages: [{ role: 'user', content: prompt }] }),
    });
    if (!response.ok) {
      resultBox.innerHTML = `
        <div class="note danger"><strong>Request failed (${esc(response.status)}):</strong>
          ${esc(errorMessage(data, 'Request failed'))}</div>
        <p class="muted">Request ID: <code>${esc(requestId)}</code></p>`;
      return;
    }
    const content = data && data.choices && data.choices[0] && data.choices[0].message
      ? data.choices[0].message.content
      : JSON.stringify(data);
    resultBox.innerHTML = `
      <div class="note"><strong>Response (${esc(response.status)}):</strong>
        <pre>${esc(content)}</pre>
        <p class="muted">Request ID: <code>${esc(requestId)}</code></p>
      </div>`;
    if (!can('observability:read')) {
      return;
    }
    const traceBox = $('#qs-trace');
    traceBox.innerHTML = '<p class="muted">Loading trace…</p>';
    try {
      const trace = await fetchTraceWithRetry(requestId);
      traceBox.innerHTML = `
        ${renderTraceCard(trace)}
        <div class="btn-row mt-sm">
          <a class="btn btn-sm" href="#/traces?request_id=${encodeURIComponent(requestId)}">Open full trace</a>
        </div>`;
    } catch (err) {
      traceBox.innerHTML = `<div class="note warn">Trace not available yet: ${esc(err.message)}
        <button type="button" id="qs-refresh-trace" class="btn btn-sm">Retry trace</button></div>`;
      onClick($('#qs-refresh-trace'), async () => {
        const trace = await fetchTraceWithRetry(requestId);
        traceBox.innerHTML = renderTraceCard(trace);
      });
    }
  });
}

function credentialsTableOrEmpty(rows) {
  if (!rows.length) return '<p class="muted">No provider credentials configured yet.</p>';
  const head = ['Credential', 'Provider', 'Kind', 'Source', 'Updated'].map((label) => `<th scope="col">${esc(label)}</th>`).join('');
  return `<div class="table-wrap"><table><thead><tr>${head}</tr></thead><tbody>${rows.join('')}</tbody></table></div>`;
}

// ── Providers ────────────────────────────────────────────────────────────────

async function renderProviders(view) {
  view.innerHTML = pageHeading('Providers', 'Connect provider API keys and inspect key pools and workload identities.') + '<p class="muted">Loading providers…</p>';
  if (!can('credentials:read')) {
    view.innerHTML = pageHeading('Providers', 'Your role cannot manage provider credentials.') +
      '<div class="note warn">Requires <code>credentials:read</code>.</div>';
    return;
  }
  const creds = await api('GET', '/admin/v1/provider-credentials');
  let pools = null;
  let identities = null;
  try { pools = await api('GET', '/admin/v1/provider-key-pools'); } catch { pools = null; }
  try { identities = await api('GET', '/admin/v1/workload-identities'); } catch { identities = null; }

  const rows = creds.credentials.map((item) => `
    <tr>
      <td><code>${esc(item.name)}</code></td>
      <td>${esc(item.provider)}</td>
      <td>${esc(item.kind)}</td>
      <td>${statusBadge(item.source)}</td>
      <td>${esc(fmtDate(item.updated_at))}</td>
      <td>${(item.companion_keys || []).map((key) => `<code>${esc(key)}</code>`).join(' ')}</td>
      <td>
        ${can('credentials:write') && item.source === 'store'
          ? `<button type="button" class="btn btn-sm btn-danger" data-delete-cred="${esc(item.name)}">Delete stored</button>`
          : '<span class="muted">—</span>'}
      </td>
    </tr>`);

  view.innerHTML = pageHeading(
    'Providers',
    'Connect provider API keys and inspect key pools and workload identities.',
  ) + `
    <section class="card" aria-labelledby="providers-creds-title">
      <h2 id="providers-creds-title">Provider credentials</h2>
      ${can('credentials:write') ? providerCredentialFormHtml(creds, 'providers') : '<p class="muted">Read-only access: saving requires <code>credentials:write</code>.</p>'}
      ${table(['Credential', 'Provider', 'Kind', 'Source', 'Updated', 'Companions', 'Actions'], rows, 'No provider credentials configured yet.')}
    </section>
    <section class="card">
      <h2>Provider key pools</h2>
      ${pools ? table(
        ['Pool', 'Provider', 'Entries'],
        (pools.pools || []).map((pool) => [
          esc(pool.id || pool.name || '—'),
          esc(pool.provider || '—'),
          `<pre>${esc(JSON.stringify(pool.entries || pool, null, 2))}</pre>`,
        ]),
        'No key pools configured.',
      ) : '<p class="muted">No key pool data available.</p>'}
    </section>
    <section class="card">
      <h2>Workload identities</h2>
      ${identities ? table(
        ['Principal', 'Provider', 'Details'],
        (identities.principals || []).map((item) => [
          esc(item.name || item.id || '—'),
          esc(item.provider || '—'),
          `<pre>${esc(JSON.stringify(item, null, 2))}</pre>`,
        ]),
        'No workload identities configured.',
      ) : '<p class="muted">No workload identity data available.</p>'}
    </section>
  `;

  bindProviderCredentialForm(creds, 'providers', async () => renderRoute());
  $$('[data-delete-cred]').forEach((button) => {
    onClick(button, async () => {
      const name = button.dataset.deleteCred;
      if (!window.confirm(`Delete stored credential ${name}?`)) return;
      await mutate('DELETE', `/admin/v1/provider-credentials/${encodeURIComponent(name)}`, undefined, 'Credential deleted');
      await renderRoute();
    });
  });
}

// ── Models & routing ─────────────────────────────────────────────────────────

async function renderModels(view) {
  view.innerHTML = pageHeading('Models & routing', 'Inspect model availability, provider order, workspace access policy and router explanations.') + '<p class="muted">Loading models…</p>';
  if (!can('providers:read')) {
    view.innerHTML = pageHeading('Models & routing', 'Your role cannot view routing.') +
      '<div class="note warn">Requires <code>providers:read</code>.</div>';
    return;
  }
  const query = state.selectedWorkspace ? `?workspace_id=${encodeURIComponent(state.selectedWorkspace)}` : '';
  const [modelsResp, strategiesResp, routersResp] = await Promise.all([
    api('GET', `/admin/v1/models${query}`),
    api('GET', '/admin/v1/strategies'),
    api('GET', '/admin/v1/routers'),
  ]);
  let policy = null;
  let policyError = '';
  if (state.selectedWorkspace && can('policies:read')) {
    try {
      policy = await api('GET', `/admin/v1/workspaces/${encodeURIComponent(state.selectedWorkspace)}/policy`);
    } catch (err) {
      policyError = err.message;
    }
  }
  const models = modelsResp.models || [];
  const strategies = strategiesResp.strategies || [];
  const routers = routersResp.routers || [];

  const modelRows = models.map((row) => {
    const providers = (row.providers || []).map((provider) => provider.provider || provider.id).join(' → ');
    const pricing = row.pricing
      ? `in ${esc(fmtUsd(row.pricing.input_per_1k))} / out ${esc(fmtUsd(row.pricing.output_per_1k))}`
      : '—';
    return `
      <tr data-model-row data-search="${esc([row.id, row.dialect, row.availability, providers].join(' ').toLowerCase())}">
        <td><code>${esc(row.id)}</code>${row.router ? ' <span class="badge info">router</span>' : ''}
          ${row.aliases && row.aliases.length ? `<div class="muted">aliases: ${esc(row.aliases.join(', '))}</div>` : ''}</td>
        <td>${esc(row.dialect)}</td>
        <td>${statusBadge(row.availability)}</td>
        <td>${row.enabled ? statusBadge('enabled') : statusBadge('disabled')} ${row.listed ? statusBadge('listed') : ''}</td>
        <td>${esc(providers || '—')}${row.provider_order_override ? `<div class="muted">override: ${esc(row.provider_order_override.join(' → '))}</div>` : ''}</td>
        <td>${pricing}</td>
        <td>${row.strategy ? `<code>${esc(row.strategy.id)}</code> (${esc(row.strategy.type)})` : '—'}</td>
      </tr>`;
  });

  const policyForm = state.selectedWorkspace
    ? (policy
      ? `
        <form id="policy-form" class="form-grid">
          <div class="field"><label for="policy-models">Model allowlist</label>
            <input id="policy-models" name="model_allowlist" type="text" placeholder="all models" value="${esc((policy.policy.model_allowlist || []).join(', '))}" />
            <span class="hint">Comma-separated; empty means unrestricted.</span></div>
          <div class="field"><label for="policy-providers">Provider allowlist</label>
            <input id="policy-providers" name="provider_allowlist" type="text" placeholder="all providers" value="${esc((policy.policy.provider_allowlist || []).join(', '))}" /></div>
          <div class="field"><label for="policy-rpm">RPM limit</label>
            <input id="policy-rpm" name="rpm_limit" type="number" min="0" step="1" value="${esc(policy.policy.rpm_limit ?? '')}" /></div>
          <div class="field"><label for="policy-tpm">TPM limit</label>
            <input id="policy-tpm" name="tpm_limit" type="number" min="0" step="1" value="${esc(policy.policy.tpm_limit ?? '')}" /></div>
          <div class="field"><label for="policy-max-tokens">Max token budget</label>
            <input id="policy-max-tokens" name="max_budget" type="number" min="0" step="1" value="${esc(policy.policy.max_budget ?? '')}" /></div>
          <div class="field"><label for="policy-max-cost">Max cost USD</label>
            <input id="policy-max-cost" name="max_cost_usd" type="number" min="0" step="0.01" value="${esc(policy.policy.max_cost_usd ?? '')}" /></div>
          <div class="field"><label for="policy-lifetime">Max key lifetime days</label>
            <input id="policy-lifetime" name="max_key_lifetime_days" type="number" min="1" step="1" value="${esc(policy.policy.max_key_lifetime_days ?? '')}" /></div>
          <div class="field">
            <button type="submit" class="btn btn-primary" ${can('policies:write') ? '' : 'disabled'}>Save policy</button>
          </div>
        </form>
        <p class="muted">Access-reducing changes (narrowing allowlists or lowering limits/budgets) return a review digest and require confirmation.</p>`
      : policyError ? `<div class="note danger">${esc(policyError)}</div>` : '<p class="muted">No policy data.</p>')
    : '<div class="note">Select a workspace in the header to view and edit its access policy.</div>';

  const routerRows = routers.map((router) => `
    <tr>
      <td><code>${esc(router.id)}</code> ${router.builtin ? '<span class="badge">built-in</span>' : ''}<div class="muted">${esc(router.description || '')}</div></td>
      <td><code>${esc(router.strategy)}</code><div class="muted">${esc(router.strategy_type || '')}</div></td>
      <td>${router.enabled ? statusBadge('enabled') : statusBadge('disabled')} ${router.listed ? statusBadge('listed') : ''}</td>
      <td>${esc((router.members || []).join(', ') || 'all eligible models')}</td>
      <td><button type="button" class="btn btn-sm" data-explain-router="${esc(router.id)}">Explain</button></td>
    </tr>`);

  const strategyRows = strategies.map((strategy) => `
    <tr>
      <td><code>${esc(strategy.id)}</code></td>
      <td>${esc(strategy.type || '')}</td>
      <td><pre>${esc(JSON.stringify(strategy.pipeline || strategy.rules || {}, null, 2))}</pre></td>
      <td>${esc(strategy.source || '')}</td>
    </tr>`);

  view.innerHTML = pageHeading(
    'Models & routing',
    'Inspect model availability, provider order, workspace access policy and router explanations.',
  ) + `
    <section class="card" aria-labelledby="models-list-title">
      <h2 id="models-list-title">Models ${state.selectedWorkspace ? `in ${esc(workspaceLabel(state.selectedWorkspace))}` : '(all workspaces)'}</h2>
      <div class="field max-w-24">
        <label for="model-search">Filter models</label>
        <input id="model-search" type="search" placeholder="model, provider, availability…" />
      </div>
      ${table(
        ['Model', 'Dialect', 'Availability', 'State', 'Provider order', 'Pricing / 1k', 'Strategy'],
        modelRows.map((row) => row),
        'No models configured.',
      )}
    </section>
    <section class="card" aria-labelledby="policy-title">
      <h2 id="policy-title">Workspace access & provider order policy</h2>
      ${policyForm}
    </section>
    <section class="card" aria-labelledby="routers-title">
      <h2 id="routers-title">Routers</h2>
      ${table(['Router', 'Strategy', 'State', 'Members', 'Explanation'], routerRows, 'No routers configured.')}
      <div id="router-explanation" aria-live="polite"></div>
      <div class="form-grid mt-sm">
        <div class="field"><label for="explain-dialect">Explain dialect</label>
          <select id="explain-dialect">
            <option value="openai">openai</option><option value="anthropic">anthropic</option>
            <option value="responses">responses</option><option value="gemini">gemini</option>
          </select></div>
        <div class="field"><label for="explain-order">Provider order override</label>
          <input id="explain-order" type="text" placeholder="e.g. anthropic,openai" /></div>
        <div class="field"><label for="explain-allow">Provider allowlist</label>
          <input id="explain-allow" type="text" placeholder="e.g. openai,anthropic" /></div>
      </div>
    </section>
    <section class="card" aria-labelledby="strategies-title">
      <h2 id="strategies-title">Strategies</h2>
      ${table(['Strategy', 'Type', 'Pipeline / rules', 'Source'], strategyRows, 'No strategies configured.')}
    </section>
  `;

  const searchInput = $('#model-search');
  searchInput.addEventListener('input', () => {
    const needle = searchInput.value.trim().toLowerCase();
    $$('[data-model-row]').forEach((row) => {
      row.hidden = Boolean(needle) && !row.dataset.search.includes(needle);
    });
  });

  onSubmit($('#policy-form'), async () => {
    const values = formValues($('#policy-form'));
    const body = {
      model_allowlist: optList(values.model_allowlist),
      provider_allowlist: optList(values.provider_allowlist),
      max_budget: optNumber(values.max_budget),
      max_cost_usd: optNumber(values.max_cost_usd),
      rpm_limit: optNumber(values.rpm_limit),
      tpm_limit: optNumber(values.tpm_limit),
      max_key_lifetime_days: optNumber(values.max_key_lifetime_days),
    };
    const result = await mutate(
      'PUT',
      `/admin/v1/workspaces/${encodeURIComponent(state.selectedWorkspace)}/policy`,
      body,
      'Workspace policy updated',
    );
    if (result) await renderRoute();
  });

  $$('[data-explain-router]').forEach((button) => {
    onClick(button, async () => {
      const routerId = button.dataset.explainRouter;
      const payload = { dialect: $('#explain-dialect').value };
      const order = optList($('#explain-order').value);
      const allow = optList($('#explain-allow').value);
      if (order) payload.provider_order = order;
      if (allow) payload.provider_allow = allow;
      const target = $('#router-explanation');
      target.innerHTML = '<p class="muted">Evaluating router…</p>';
      const explanation = await api(
        'POST',
        `/admin/v1/routers/${apiPathId(routerId)}/explain`,
        payload,
      );
      const rankedRows = (explanation.ranked || []).map((item) => [
        esc(item.rank),
        `<code>${esc(item.model)}</code>${item.selected ? ' <span class="badge ok">selected</span>' : ''}`,
        esc(item.provider || '—'),
        `<pre>${esc(JSON.stringify(item.facts || {}, null, 2))}</pre>`,
      ]);
      const excludedRows = (explanation.excluded || []).map((item) => [
        `<code>${esc(item.model)}</code>`,
        esc(item.reason || ''),
        `<pre>${esc(JSON.stringify(item.reasons || [], null, 2))}</pre>`,
      ]);
      target.innerHTML = `
        <h3>Explanation for <code>${esc(explanation.router || routerId)}</code></h3>
        <p class="muted">Strategy <code>${esc(explanation.strategy && explanation.strategy.id)}</code>
          · evidence digest <code>${esc(explanation.evidence_digest || '')}</code></p>
        <h4>Ranked</h4>
        ${table(['Rank', 'Model', 'Provider', 'Facts'], rankedRows, 'No eligible members.')}
        <h4>Excluded</h4>
        ${table(['Model', 'Reason', 'Details'], excludedRows, 'No excluded members.')}
      `;
    });
  });
}

// ── API keys ─────────────────────────────────────────────────────────────────

async function renderKeys(view) {
  view.innerHTML = pageHeading('API keys', 'Create, rotate and revoke workspace and personal inference keys. Secrets are shown once.') + '<p class="muted">Loading keys…</p>';
  if (!can('keys:read')) {
    view.innerHTML = pageHeading('API keys', 'Your role cannot view API keys.') +
      '<div class="note warn">Requires <code>keys:read</code>.</div>';
    return;
  }
  const query = state.selectedWorkspace ? `?workspace_id=${encodeURIComponent(state.selectedWorkspace)}` : '';
  const keysResp = await api('GET', `/admin/v1/keys${query}`);
  const keys = keysResp.keys || [];
  let users = [];
  if (can('roles:read')) {
    try { users = (await api('GET', '/admin/v1/users')).users || []; } catch { users = []; }
  }
  const workspaceOptions = state.workspaces
    .map((workspace) => `<option value="${esc(workspace.id)}" ${workspace.id === state.selectedWorkspace ? 'selected' : ''}>${esc(workspace.name)} (${esc(workspace.slug)})</option>`)
    .join('');
  const userOptions = users
    .map((user) => `<option value="${esc(user.id)}">${esc(user.email)}</option>`)
    .join('');

  const keyRows = keys.map((key) => {
    const limits = [
      key.max_budget != null ? `tokens ${key.max_budget} (used ${key.budget_used})` : '',
      key.max_cost_usd != null ? `cost $${key.max_cost_usd}` : '',
      key.rpm_limit != null ? `rpm ${key.rpm_limit}` : '',
      key.tpm_limit != null ? `tpm ${key.tpm_limit}` : '',
    ].filter(Boolean).join(', ') || '—';
    const actions = [];
    if (can('keys:write')) {
      if (key.status === 'active') {
        actions.push(`<button type="button" class="btn btn-sm" data-key-action="disable" data-id="${esc(key.id)}">Disable</button>`);
      }
      if (key.status === 'disabled') {
        actions.push(`<button type="button" class="btn btn-sm" data-key-action="enable" data-id="${esc(key.id)}">Enable</button>`);
      }
      if (key.status !== 'revoked') {
        actions.push(`<button type="button" class="btn btn-sm" data-key-rotate="${esc(key.id)}">Rotate</button>`);
        actions.push(`<button type="button" class="btn btn-sm btn-danger" data-key-revoke="${esc(key.id)}">Revoke</button>`);
      }
      actions.push(`<button type="button" class="btn btn-sm" data-key-edit="${esc(key.id)}">Edit</button>`);
    }
    return `
      <tr>
        <td>${esc(key.name)}<div class="muted">${esc(key.id)}</div></td>
        <td>${esc(workspaceLabel(key.workspace_id))}</td>
        <td>${esc(key.kind)}${key.owner_user_id ? `<div class="muted">${esc(key.owner_user_id)}</div>` : ''}</td>
        <td>${statusBadge(key.status)}</td>
        <td><code>${esc(key.fingerprint || '—')}</code></td>
        <td>${key.models && key.models.length ? esc(key.models.join(', ')) : '<span class="muted">all allowed</span>'}</td>
        <td>${esc(limits)}</td>
        <td>${esc(fmtDate(key.expires_at))}</td>
        <td><div class="btn-row">${actions.join('') || '<span class="muted">—</span>'}</div></td>
      </tr>`;
  });

  view.innerHTML = pageHeading(
    'API keys',
    'Create, rotate and revoke workspace and personal inference keys. Secrets are shown once.',
  ) + `
    ${state.selectedWorkspace ? '' : '<div class="note">Showing keys across all accessible workspaces. Select a workspace in the header to scope lists.</div>'}
    ${can('keys:write') ? `
      <section class="card" aria-labelledby="keys-create-title">
        <h2 id="keys-create-title">Create key</h2>
        ${state.workspaces.length ? `
        <form id="key-create-form" class="form-grid">
          <div class="field"><label for="key-ws">Workspace</label>
            <select id="key-ws" name="workspace_id" required>${workspaceOptions}</select></div>
          <div class="field"><label for="key-name">Name</label>
            <input id="key-name" name="name" type="text" required /></div>
          <div class="field"><label for="key-kind">Kind</label>
            <select id="key-kind" name="kind">
              <option value="workspace">workspace</option>
              <option value="personal">personal</option>
            </select></div>
          <div class="field"><label for="key-owner">Owner (personal keys)</label>
            <select id="key-owner" name="owner_user_id"><option value="">—</option>${userOptions}</select></div>
          <div class="field"><label for="key-models">Models allowlist</label>
            <input id="key-models" name="models" type="text" placeholder="comma-separated, empty = unrestricted" /></div>
          <div class="field"><label for="key-expires">Expires at (ISO-8601)</label>
            <input id="key-expires" name="expires_at" type="text" placeholder="2030-01-01T00:00:00Z" /></div>
          <div class="field"><label for="key-max-tokens">Token budget</label>
            <input id="key-max-tokens" name="max_budget" type="number" min="0" step="1" /></div>
          <div class="field"><label for="key-max-cost">Cost budget USD</label>
            <input id="key-max-cost" name="max_cost_usd" type="number" min="0" step="0.01" /></div>
          <div class="field"><label for="key-rpm">RPM limit</label>
            <input id="key-rpm" name="rpm_limit" type="number" min="0" step="1" /></div>
          <div class="field"><label for="key-tpm">TPM limit</label>
            <input id="key-tpm" name="tpm_limit" type="number" min="0" step="1" /></div>
          <div class="field"><button type="submit" class="btn btn-primary">Create key</button></div>
        </form>` : '<p class="muted">Create a workspace first before creating keys.</p>'}
      </section>` : ''}
    <section class="card" aria-labelledby="keys-list-title">
      <h2 id="keys-list-title">Keys</h2>
      ${table(
        ['Name', 'Workspace', 'Kind', 'Status', 'Fingerprint', 'Models', 'Limits', 'Expires', 'Actions'],
        keyRows,
        'No keys in this scope yet.',
      )}
      <div id="key-edit-panel" aria-live="polite"></div>
    </section>
  `;

  onSubmit($('#key-create-form'), async () => {
    const values = formValues($('#key-create-form'));
    const body = { name: values.name, kind: values.kind };
    if (values.kind === 'personal') {
      if (!values.owner_user_id) throw new Error('Personal keys require an owner');
      body.owner_user_id = values.owner_user_id;
    }
    const models = optList(values.models);
    if (models) body.models = models;
    if (values.expires_at) body.expires_at = values.expires_at;
    const numbers = {
      max_budget: optNumber(values.max_budget),
      max_cost_usd: optNumber(values.max_cost_usd),
      rpm_limit: optNumber(values.rpm_limit),
      tpm_limit: optNumber(values.tpm_limit),
    };
    for (const [key, number] of Object.entries(numbers)) {
      if (number != null) body[key] = number;
    }
    const result = await mutate('POST', `/admin/v1/workspaces/${encodeURIComponent(values.workspace_id)}/keys`, body);
    if (result && result.key && result.key.secret) {
      showSecret(
        'API key created',
        result.key.secret,
        'Copy this secret now. It is shown once and never listed again by the API.',
      );
      toast('API key created', 'success');
      await renderRoute();
    }
  });

  $$('[data-key-action]').forEach((button) => {
    onClick(button, async () => {
      const action = button.dataset.keyAction;
      const id = button.dataset.id;
      await mutate('POST', `/admin/v1/keys/${encodeURIComponent(id)}/${action}`, {}, `Key ${action}d`);
      await renderRoute();
    });
  });
  $$('[data-key-rotate]').forEach((button) => {
    onClick(button, async () => {
      const id = button.dataset.keyRotate;
      const result = await mutate('POST', `/admin/v1/keys/${encodeURIComponent(id)}/rotate`, {});
      if (result && result.key && result.key.secret) {
        showSecret('API key rotated', result.key.secret, 'The previous secret remains valid during the grace window. Copy this one now.');
        await renderRoute();
      }
    });
  });
  $$('[data-key-revoke]').forEach((button) => {
    onClick(button, async () => {
      const id = button.dataset.keyRevoke;
      if (!window.confirm('Revoke this key? This cannot be undone.')) return;
      await mutate('POST', `/admin/v1/keys/${encodeURIComponent(id)}/revoke`, {}, 'Key revoked');
      await renderRoute();
    });
  });
  $$('[data-key-edit]').forEach((button) => {
    onClick(button, async () => {
      const key = keys.find((item) => item.id === button.dataset.keyEdit);
      if (!key) return;
      const panel = $('#key-edit-panel');
      panel.innerHTML = `
        <form id="key-edit-form" class="card">
          <h3>Edit key ${esc(key.name)} (<code>${esc(key.id)}</code>)</h3>
          <div class="form-grid">
            <div class="field"><label for="edit-key-name">Name</label>
              <input id="edit-key-name" name="name" type="text" value="${esc(key.name)}" /></div>
            <div class="field"><label for="edit-key-models">Models allowlist</label>
              <input id="edit-key-models" name="models" type="text" value="${esc((key.models || []).join(', '))}" placeholder="empty = unrestricted" /></div>
            <div class="field"><label for="edit-key-expires">Expires at (ISO-8601)</label>
              <input id="edit-key-expires" name="expires_at" type="text" value="${esc(key.expires_at || '')}" /></div>
            <div class="field"><label for="edit-key-max-tokens">Token budget</label>
              <input id="edit-key-max-tokens" name="max_budget" type="number" min="0" step="1" value="${esc(key.max_budget ?? '')}" /></div>
            <div class="field"><label for="edit-key-max-cost">Cost budget USD</label>
              <input id="edit-key-max-cost" name="max_cost_usd" type="number" min="0" step="0.01" value="${esc(key.max_cost_usd ?? '')}" /></div>
            <div class="field"><label for="edit-key-rpm">RPM limit</label>
              <input id="edit-key-rpm" name="rpm_limit" type="number" min="0" step="1" value="${esc(key.rpm_limit ?? '')}" /></div>
            <div class="field"><label for="edit-key-tpm">TPM limit</label>
              <input id="edit-key-tpm" name="tpm_limit" type="number" min="0" step="1" value="${esc(key.tpm_limit ?? '')}" /></div>
            <div class="field"><button type="submit" class="btn btn-primary">Save key changes</button></div>
          </div>
          <p class="muted">Reducing models, limits, budgets or expiry requires review-before-apply.</p>
        </form>`;
      // Panels open below the table, so take focus there instead of leaving it on the row.
      $('#edit-key-name').focus();
      onSubmit($('#key-edit-form'), async () => {
        const values = formValues($('#key-edit-form'));
        const body = {
          name: values.name,
          models: optList(values.models),
          expires_at: values.expires_at || null,
          max_budget: optNumber(values.max_budget),
          max_cost_usd: optNumber(values.max_cost_usd),
          rpm_limit: optNumber(values.rpm_limit),
          tpm_limit: optNumber(values.tpm_limit),
        };
        const result = await mutate('PATCH', `/admin/v1/keys/${encodeURIComponent(key.id)}`, body, 'Key updated');
        if (result) await renderRoute();
      });
    });
  });
}

// ── Workspaces & members ─────────────────────────────────────────────────────

async function renderWorkspaces(view) {
  view.innerHTML = pageHeading('Workspaces & members', 'Manage workspaces, users, invites and role assignments with server-enforced scopes.') + '<p class="muted">Loading workspaces…</p>';
  if (!can('workspaces:read') && !can('roles:read')) {
    view.innerHTML = pageHeading('Workspaces & members', 'Your role cannot view workspaces or members.') +
      '<div class="note warn">Requires <code>workspaces:read</code> or <code>roles:read</code>.</div>';
    return;
  }
  const results = await Promise.allSettled([
    can('workspaces:read') ? api('GET', '/admin/v1/workspaces') : Promise.resolve({ workspaces: [] }),
    can('roles:read') ? api('GET', '/admin/v1/users') : Promise.resolve({ users: [] }),
    can('roles:read') ? api('GET', '/admin/v1/invites') : Promise.resolve({ invites: [] }),
    can('roles:read') ? api('GET', '/admin/v1/role-assignments?limit=200') : Promise.resolve({ role_assignments: [] }),
    api('GET', '/admin/v1/authz'),
  ]);
  const value = (index, fallback) => (results[index].status === 'fulfilled' ? results[index].value : fallback);
  const workspaces = value(0, { workspaces: [] }).workspaces || [];
  const users = value(1, { users: [] }).users || [];
  const invites = value(2, { invites: [] }).invites || [];
  const assignments = value(3, { role_assignments: [] }).role_assignments || [];
  const authz = value(4, {});

  const wsRows = workspaces.map((ws) => {
    const actions = [];
    if (can('workspaces:write')) {
      if (ws.status === 'active') actions.push(`<button type="button" class="btn btn-sm" data-ws-action="pause" data-id="${esc(ws.id)}">Pause</button>`);
      if (ws.status === 'paused') {
        actions.push(`<button type="button" class="btn btn-sm" data-ws-action="resume" data-id="${esc(ws.id)}">Resume</button>`);
      }
      if (ws.status === 'active' || ws.status === 'paused') {
        actions.push(`<button type="button" class="btn btn-sm btn-danger" data-ws-action="archive" data-id="${esc(ws.id)}">Archive</button>`);
      }
      if (ws.status === 'archived') actions.push(`<button type="button" class="btn btn-sm" data-ws-action="restore" data-id="${esc(ws.id)}">Restore</button>`);
      actions.push(`<button type="button" class="btn btn-sm" data-ws-rename="${esc(ws.id)}">Rename</button>`);
    }
    return `
      <tr>
        <td>${esc(ws.name)}</td>
        <td><code>${esc(ws.slug)}</code></td>
        <td>${esc(ws.purpose || '—')}</td>
        <td>${statusBadge(ws.status)}</td>
        <td>${esc(fmtDate(ws.created_at))}</td>
        <td><div class="btn-row">${actions.join('') || '<span class="muted">—</span>'}</div></td>
      </tr>`;
  });

  const userRows = users.map((user) => {
    const roles = assignments
      .filter((assignment) => assignment.user_id === user.id && assignment.active !== false)
      .map((assignment) => `${assignment.role}${assignment.workspace_id ? ` @ ${workspaceName(assignment.workspace_id)}` : ' (org)'}`);
    return `
      <tr>
        <td>${esc(user.email)}</td>
        <td>${esc(user.name || '—')}</td>
        <td>${statusBadge(user.status)}</td>
        <td>${esc(roles.join('; ') || '—')}</td>
        <td>${esc(fmtDate(user.created_at))}</td>
        <td>${isOrgWide() && can('roles:write')
          ? `<button type="button" class="btn btn-sm" data-user-toggle="${esc(user.id)}" data-status="${esc(user.status)}">${user.status === 'active' ? 'Disable' : 'Enable'}</button>`
          : '<span class="muted">—</span>'}</td>
      </tr>`;
  });

  const inviteRows = invites.map((invite) => `
    <tr>
      <td>${esc(invite.email)}</td>
      <td>${esc(invite.name || '—')}</td>
      <td>${esc(invite.org_role || '—')}</td>
      <td>${esc(invite.workspace_id ? workspaceLabel(invite.workspace_id) : '—')}</td>
      <td>${esc(invite.workspace_role || '—')}</td>
      <td>${statusBadge(invite.status)}</td>
      <td>${esc(fmtDate(invite.expires_at))}</td>
      <td>${can('roles:write') && invite.status === 'pending'
        ? `<button type="button" class="btn btn-sm btn-danger" data-invite-revoke="${esc(invite.id)}">Revoke</button>`
        : '<span class="muted">—</span>'}</td>
    </tr>`);

  const assignmentRows = assignments.map((assignment) => `
    <tr>
      <td>${esc(assignment.user_id)}</td>
      <td>${esc(assignment.role)}</td>
      <td>${esc(assignment.scope)}</td>
      <td>${esc(assignment.workspace_id ? workspaceLabel(assignment.workspace_id) : 'organisation')}</td>
      <td>${assignment.active ? statusBadge('active') : statusBadge('expired')}</td>
      <td>${esc(fmtDate(assignment.expires_at))}</td>
      <td>${can('roles:write') && assignment.revoked_at == null
        ? `<button type="button" class="btn btn-sm btn-danger" data-assignment-revoke="${esc(assignment.id)}">Revoke</button>`
        : '<span class="muted">—</span>'}</td>
    </tr>`);

  const workspaceOptions = workspaces
    .map((workspace) => `<option value="${esc(workspace.id)}">${esc(workspace.name)} (${esc(workspace.slug)})</option>`)
    .join('');
  const userOptions = users
    .map((user) => `<option value="${esc(user.id)}">${esc(user.email)}</option>`)
    .join('');

  view.innerHTML = pageHeading(
    'Workspaces & members',
    'Manage workspaces, users, invites and role assignments with server-enforced scopes.',
  ) + `
    ${can('workspaces:write') ? `
      <section class="card" aria-labelledby="ws-create-title">
        <h2 id="ws-create-title">Create workspace</h2>
        <form id="ws-create-form" class="form-grid">
          <div class="field"><label for="ws-slug">Slug (immutable)</label>
            <input id="ws-slug" name="slug" type="text" required pattern="[a-z0-9][a-z0-9\\-]*" /></div>
          <div class="field"><label for="ws-name">Name</label>
            <input id="ws-name" name="name" type="text" required /></div>
          <div class="field"><label for="ws-purpose">Purpose</label>
            <select id="ws-purpose" name="purpose">
              <option value="project">project</option><option value="team">team</option>
              <option value="app">app</option><option value="environment">environment</option>
              <option value="sandbox">sandbox</option>
            </select></div>
          <div class="field"><button type="submit" class="btn btn-primary">Create workspace</button></div>
        </form>
      </section>` : ''}
    <section class="card" aria-labelledby="ws-list-title">
      <h2 id="ws-list-title">Workspaces</h2>
      ${table(['Name', 'Slug', 'Purpose', 'Status', 'Created', 'Actions'], wsRows, 'No accessible workspaces.')}
      <div id="ws-rename-panel" aria-live="polite"></div>
    </section>
    ${can('roles:read') ? `
      <section class="card" aria-labelledby="members-title">
        <h2 id="members-title">Members</h2>
        ${isOrgWide() && can('roles:write') ? `
          <form id="user-create-form" class="form-grid">
            <div class="field"><label for="new-user-email">New user email</label>
              <input id="new-user-email" name="email" type="email" required /></div>
            <div class="field"><label for="new-user-name">Name</label>
              <input id="new-user-name" name="name" type="text" /></div>
            <div class="field"><button type="submit" class="btn btn-primary">Create user</button></div>
          </form>` : ''}
        ${table(['Email', 'Name', 'Status', 'Roles', 'Created', 'Actions'], userRows, 'No accessible users.')}
      </section>
      <section class="card" aria-labelledby="roles-title">
        <h2 id="roles-title">Role assignments</h2>
        ${can('roles:write') ? `
          <form id="role-assign-form" class="form-grid">
            <div class="field"><label for="role-user">User</label>
              <select id="role-user" name="user_id" required>${userOptions}</select></div>
            <div class="field"><label for="role-scope">Scope</label>
              <select id="role-scope" name="scope">
                <option value="workspace">workspace</option>
                <option value="org" ${isOrgWide() ? '' : 'disabled'}>organisation</option>
              </select></div>
            <div class="field"><label for="role-workspace">Workspace</label>
              <select id="role-workspace" name="workspace_id"><option value="">—</option>${workspaceOptions}</select></div>
            <div class="field"><label for="role-role">Role</label>
              <select id="role-role" name="role">
                ${(authz.workspace_roles || []).map((role) => `<option value="${esc(role)}">${esc(role)}</option>`).join('')}
              </select></div>
            <div class="field"><label for="role-expires">Expires at (ISO-8601)</label>
              <input id="role-expires" name="expires_at" type="text" placeholder="optional" /></div>
            <div class="field"><button type="submit" class="btn btn-primary">Assign role</button></div>
          </form>
          <p class="muted">Sensitive grants (org owner/admin, workspace_admin) require a signed-in dashboard session and are enforced by the server.</p>` : ''}
        ${table(['User', 'Role', 'Scope', 'Workspace', 'Active', 'Expires', 'Actions'], assignmentRows, 'No role assignments.')}
        <details>
          <summary>Role and scope reference</summary>
          <p class="muted">Organisation roles: ${esc((authz.org_roles || []).join(', '))}. Workspace roles: ${esc((authz.workspace_roles || []).join(', '))}.</p>
          <pre>${esc(JSON.stringify(authz.admin_key_presets || {}, null, 2))}</pre>
        </details>
      </section>
      <section class="card" aria-labelledby="invites-title">
        <h2 id="invites-title">Invites</h2>
        ${can('roles:write') ? `
          <form id="invite-create-form" class="form-grid">
            <div class="field"><label for="invite-email">Email</label>
              <input id="invite-email" name="email" type="email" required /></div>
            <div class="field"><label for="invite-create-name">Name</label>
              <input id="invite-create-name" name="name" type="text" /></div>
            <div class="field"><label for="invite-org-role">Organisation role</label>
              <select id="invite-org-role" name="org_role">
                <option value="">none</option>
                ${(authz.org_roles || []).map((role) => `<option value="${esc(role)}">${esc(role)}</option>`).join('')}
              </select></div>
            <div class="field"><label for="invite-workspace">Workspace</label>
              <select id="invite-workspace" name="workspace_id"><option value="">—</option>${workspaceOptions}</select></div>
            <div class="field"><label for="invite-workspace-role">Workspace role</label>
              <select id="invite-workspace-role" name="workspace_role">
                <option value="">none</option>
                ${(authz.workspace_roles || []).map((role) => `<option value="${esc(role)}">${esc(role)}</option>`).join('')}
              </select></div>
            <div class="field"><label for="invite-expires">Expires at (ISO-8601)</label>
              <input id="invite-expires" name="expires_at" type="text" placeholder="optional" /></div>
            <div class="field"><button type="submit" class="btn btn-primary">Create invite</button></div>
          </form>
          <p class="muted">Invite tokens are shown once so the invitee can accept it on the sign-in screen.</p>` : ''}
        ${table(['Email', 'Name', 'Org role', 'Workspace', 'Workspace role', 'Status', 'Expires', 'Actions'], inviteRows, 'No invites.')}
      </section>` : ''}
  `;

  onSubmit($('#ws-create-form'), async () => {
    const values = formValues($('#ws-create-form'));
    await mutate(
      'POST',
      '/admin/v1/workspaces',
      { slug: values.slug, name: values.name, purpose: values.purpose },
      'Workspace created',
    );
    await loadMe();
    renderShell();
    await renderRoute();
  });

  $$('[data-ws-action]').forEach((button) => {
    onClick(button, async () => {
      const id = button.dataset.id;
      const action = button.dataset.wsAction;
      if (action === 'archive' && !window.confirm('Archive this workspace? All keys must be revoked first.')) return;
      await mutate('POST', `/admin/v1/workspaces/${encodeURIComponent(id)}/${action}`, {});
      await loadMe();
      renderShell();
      await renderRoute();
    });
  });

  $$('[data-ws-rename]').forEach((button) => {
    onClick(button, async () => {
      const ws = workspaces.find((item) => item.id === button.dataset.wsRename);
      if (!ws) return;
      const panel = $('#ws-rename-panel');
      panel.innerHTML = `
        <form id="ws-rename-form" class="card">
          <h3>Rename workspace <code>${esc(ws.slug)}</code></h3>
          <div class="form-grid">
            <div class="field"><label for="ws-rename-name">Name</label>
              <input id="ws-rename-name" name="name" type="text" value="${esc(ws.name)}" required /></div>
            <div class="field"><button type="submit" class="btn btn-primary">Save name</button></div>
          </div>
        </form>`;
      $('#ws-rename-name').focus();
      onSubmit($('#ws-rename-form'), async () => {
        const values = formValues($('#ws-rename-form'));
        await mutate('PATCH', `/admin/v1/workspaces/${encodeURIComponent(ws.id)}`, { name: values.name }, 'Workspace renamed');
        await loadMe();
        renderShell();
        await renderRoute();
      });
    });
  });

  onSubmit($('#user-create-form'), async () => {
    const values = formValues($('#user-create-form'));
    await mutate('POST', '/admin/v1/users', { email: values.email, name: values.name }, 'User created');
    await renderRoute();
  });

  $$('[data-user-toggle]').forEach((button) => {
    onClick(button, async () => {
      const nextStatus = button.dataset.status === 'active' ? 'disabled' : 'active';
      await mutate('PATCH', `/admin/v1/users/${encodeURIComponent(button.dataset.userToggle)}`, { status: nextStatus }, `User ${nextStatus}`);
      await renderRoute();
    });
  });

  const roleScope = $('#role-scope');
  const roleSelect = $('#role-role');
  const roleWorkspace = $('#role-workspace');
  if (roleScope && roleSelect) {
    const updateRoleOptions = () => {
      const options = roleScope.value === 'org' ? (authz.org_roles || []) : (authz.workspace_roles || []);
      roleSelect.innerHTML = options.map((role) => `<option value="${esc(role)}">${esc(role)}</option>`).join('');
      if (roleWorkspace) roleWorkspace.disabled = roleScope.value === 'org';
    };
    roleScope.addEventListener('change', updateRoleOptions);
    updateRoleOptions();
  }

  onSubmit($('#role-assign-form'), async () => {
    const values = formValues($('#role-assign-form'));
    const body = { role: values.role };
    if (values.scope === 'workspace') {
      if (!values.workspace_id) throw new Error('Choose a workspace for a workspace role');
      body.workspace_id = values.workspace_id;
    }
    if (values.expires_at) body.expires_at = values.expires_at;
    await mutate('POST', `/admin/v1/users/${encodeURIComponent(values.user_id)}/roles`, body, 'Role assigned');
    await renderRoute();
  });

  $$('[data-assignment-revoke]').forEach((button) => {
    onClick(button, async () => {
      if (!window.confirm('Revoke this role assignment?')) return;
      await mutate('DELETE', `/admin/v1/role-assignments/${encodeURIComponent(button.dataset.assignmentRevoke)}`, undefined, 'Role revoked');
      await renderRoute();
    });
  });

  onSubmit($('#invite-create-form'), async () => {
    const values = formValues($('#invite-create-form'));
    const body = { email: values.email, name: values.name };
    if (values.org_role) body.org_role = values.org_role;
    if (values.workspace_id && values.workspace_role) {
      body.workspace_id = values.workspace_id;
      body.workspace_role = values.workspace_role;
    }
    if (values.expires_at) body.expires_at = values.expires_at;
    const result = await mutate('POST', '/admin/v1/invites', body);
    if (result && result.invite && result.invite.token) {
      showSecret(
        'Invite created',
        result.invite.token,
        'Share this single-use token with the invitee. It is shown once; they can accept it on the sign-in screen.',
      );
      await renderRoute();
    }
  });

  $$('[data-invite-revoke]').forEach((button) => {
    onClick(button, async () => {
      if (!window.confirm('Revoke this invite?')) return;
      await mutate('DELETE', `/admin/v1/invites/${encodeURIComponent(button.dataset.inviteRevoke)}`, undefined, 'Invite revoked');
      await renderRoute();
    });
  });
}

// ── Spend & budgets ──────────────────────────────────────────────────────────

async function renderSpend(view) {
  view.innerHTML = pageHeading('Spend & budgets', 'Review settled spend and manage budgets, thresholds and limits.') + '<p class="muted">Loading spend…</p>';
  if (!can('usage:read') && !can('policies:read')) {
    view.innerHTML = pageHeading('Spend & budgets', 'Your role cannot view spend.') +
      '<div class="note warn">Requires <code>usage:read</code> or <code>policies:read</code>.</div>';
    return;
  }
  const query = state.selectedWorkspace ? `?workspace_id=${encodeURIComponent(state.selectedWorkspace)}&limit=200` : '?limit=200';
  const results = await Promise.allSettled([
    can('usage:read') ? api('GET', `/admin/v1/spend${query}`) : Promise.resolve(null),
    can('policies:read') ? api('GET', `/admin/v1/budgets${wsQuery()}`) : Promise.resolve({ budgets: [] }),
  ]);
  const report = results[0].status === 'fulfilled' ? results[0].value : null;
  const budgets = results[1].status === 'fulfilled' ? (results[1].value || { budgets: [] }).budgets || [] : [];
  const records = report ? report.records || [] : [];

  const budgetRows = budgets.map((budget) => `
    <tr>
      <td><code>${esc(budget.id)}</code></td>
      <td>${esc(budget.scope)}</td>
      <td>${esc(budget.target)}</td>
      <td>${esc(budget.window)}</td>
      <td>${esc(fmtUsd(budget.limit_usd))}</td>
      <td>${statusBadge(budget.on_limit)}</td>
      <td>${budget.thresholds && budget.thresholds.length ? esc(budget.thresholds.join(', ')) : 'default'}</td>
      <td>${esc(budget.workspace_id ? workspaceLabel(budget.workspace_id) : '—')}</td>
      <td>${can('policies:write') ? `
        <div class="btn-row">
          <button type="button" class="btn btn-sm" data-budget-edit="${esc(budget.id)}">Edit</button>
          <button type="button" class="btn btn-sm btn-danger" data-budget-delete="${esc(budget.id)}">Delete</button>
        </div>` : '<span class="muted">—</span>'}</td>
    </tr>`);

  const recordRows = records.map((row) => `
    <tr>
      <td>${esc(fmtDate(row.occurred_at))}</td>
      <td>${esc(row.model || '—')}</td>
      <td>${esc(row.key_id || '—')}</td>
      <td>${esc(row.workspace_id ? workspaceLabel(row.workspace_id) : '—')}</td>
      <td>${esc(row.total_tokens)}</td>
      <td>${esc(fmtUsd(row.cost_usd))}</td>
      <td>${row.priced ? statusBadge('priced') : statusBadge('pending')}</td>
      <td>${row.request_id ? `<code>${esc(row.request_id)}</code>` : '—'}</td>
    </tr>`);

  const workspaceOptions = state.workspaces
    .map((workspace) => `<option value="${esc(workspace.id)}" ${workspace.id === state.selectedWorkspace ? 'selected' : ''}>${esc(workspace.name)} (${esc(workspace.slug)})</option>`)
    .join('');

  view.innerHTML = pageHeading(
    'Spend & budgets',
    'Review settled spend and manage budgets, thresholds and limits.',
  ) + `
    ${report ? `
      <section class="card" aria-labelledby="spend-summary-title">
        <h2 id="spend-summary-title">Spend summary</h2>
        <div class="result-grid">
          <div class="stat"><div class="label">Total cost</div><div class="value">${esc(fmtUsd(report.total_cost_usd))}</div></div>
          <div class="stat"><div class="label">Total tokens</div><div class="value">${esc(report.total_tokens)}</div></div>
          <div class="stat"><div class="label">Records</div><div class="value">${esc(report.count)}</div></div>
          <div class="stat"><div class="label">Unpriced records</div><div class="value">${esc(report.unpriced_count)}</div></div>
        </div>
        <h3>Settled spend ledger</h3>
        ${table(['Time', 'Model', 'Key', 'Workspace', 'Tokens', 'Cost', 'Priced', 'Request'], recordRows, 'No spent records in this scope.')}
        ${can('policies:write') ? `
          <details>
            <summary>Reprice unpriced spend</summary>
            <form id="reprice-form" class="form-grid">
              <div class="field"><label for="reprice-model">Model</label><input id="reprice-model" name="model" type="text" required /></div>
              <div class="field"><label for="reprice-input">Input USD / 1k tokens</label><input id="reprice-input" name="input_price_per_1k" type="number" min="0" step="0.0001" required /></div>
              <div class="field"><label for="reprice-output">Output USD / 1k tokens</label><input id="reprice-output" name="output_price_per_1k" type="number" min="0" step="0.0001" required /></div>
              <div class="field"><button type="submit" class="btn">Reprice</button></div>
            </form>
          </details>` : ''}
      </section>` : '<div class="note warn">Your role cannot read the spend ledger.</div>'}
    <section class="card" aria-labelledby="budgets-title">
      <h2 id="budgets-title">Budgets</h2>
      ${can('policies:write') ? `
        <form id="budget-create-form" class="form-grid">
          <div class="field"><label for="budget-scope">Scope</label>
            <select id="budget-scope" name="scope">
              <option value="workspace">workspace</option><option value="key">key</option>
              <option value="person">person</option><option value="model">model</option>
              <option value="organisation">organisation</option><option value="group">group</option>
            </select></div>
          <div class="field"><label for="budget-target">Target</label>
            <input id="budget-target" name="target" type="text" placeholder="workspace id, key id, model or *" /></div>
          <div class="field"><label for="budget-workspace">Workspace</label>
            <select id="budget-workspace" name="workspace_id"><option value="">—</option>${workspaceOptions}</select></div>
          <div class="field"><label for="budget-limit">Limit USD</label>
            <input id="budget-limit" name="limit_usd" type="number" min="0.01" step="0.01" required /></div>
          <div class="field"><label for="budget-window">Window</label>
            <select id="budget-window" name="window">
              <option value="month">month</option><option value="day">day</option>
              <option value="week">week</option><option value="total">total</option>
            </select></div>
          <div class="field"><label for="budget-mode">On limit</label>
            <select id="budget-mode" name="on_limit">
              <option value="refuse">refuse</option><option value="alert">alert only</option>
            </select></div>
          <div class="field"><label for="budget-unknown">Unknown price</label>
            <select id="budget-unknown" name="unknown_price">
              <option value="deny">deny</option><option value="allow">allow</option>
            </select></div>
          <div class="field"><label for="budget-thresholds">Thresholds %</label>
            <input id="budget-thresholds" name="thresholds" type="text" placeholder="50,80,100" /></div>
          <div class="field"><button type="submit" class="btn btn-primary">Create budget</button></div>
        </form>` : ''}
      ${table(['ID', 'Scope', 'Target', 'Window', 'Limit', 'Mode', 'Thresholds', 'Workspace', 'Actions'], budgetRows, 'No budgets in this scope.')}
      <div id="budget-edit-panel" aria-live="polite"></div>
    </section>
  `;

  onSubmit($('#budget-create-form'), async () => {
    const values = formValues($('#budget-create-form'));
    const body = {
      scope: values.scope,
      target: values.target || null,
      workspace_id: values.workspace_id || null,
      limit_usd: Number(values.limit_usd),
      window: values.window,
      on_limit: values.on_limit,
      unknown_price: values.unknown_price,
    };
    const thresholds = optList(values.thresholds);
    if (thresholds) body.thresholds = thresholds.map(Number);
    await mutate('POST', '/admin/v1/budgets', body, 'Budget created');
    await renderRoute();
  });

  $$('[data-budget-delete]').forEach((button) => {
    onClick(button, async () => {
      if (!window.confirm('Delete this budget?')) return;
      await mutate('DELETE', `/admin/v1/budgets/${encodeURIComponent(button.dataset.budgetDelete)}`, undefined, 'Budget deleted');
      await renderRoute();
    });
  });

  $$('[data-budget-edit]').forEach((button) => {
    onClick(button, async () => {
      const budget = budgets.find((item) => item.id === button.dataset.budgetEdit);
      if (!budget) return;
      const panel = $('#budget-edit-panel');
      panel.innerHTML = `
        <form id="budget-edit-form" class="card">
          <h3>Edit budget <code>${esc(budget.id)}</code></h3>
          <div class="form-grid">
            <div class="field"><label for="budget-edit-limit">Limit USD</label>
              <input id="budget-edit-limit" name="limit_usd" type="number" min="0.01" step="0.01" value="${esc(budget.limit_usd)}" /></div>
            <div class="field"><label for="budget-edit-window">Window</label>
              <select id="budget-edit-window" name="window">
                ${['day', 'week', 'month', 'total'].map((window) => `<option value="${window}" ${budget.window === window ? 'selected' : ''}>${window}</option>`).join('')}
              </select></div>
            <div class="field"><label for="budget-edit-mode">On limit</label>
              <select id="budget-edit-mode" name="on_limit">
                <option value="refuse" ${budget.on_limit === 'refuse' ? 'selected' : ''}>refuse</option>
                <option value="alert" ${budget.on_limit === 'alert' ? 'selected' : ''}>alert only</option>
              </select></div>
            <div class="field"><label for="budget-edit-thresholds">Thresholds %</label>
              <input id="budget-edit-thresholds" name="thresholds" type="text" value="${esc((budget.thresholds || []).join(', '))}" /></div>
            <div class="field"><button type="submit" class="btn btn-primary">Save budget</button></div>
          </div>
        </form>`;
      $('#budget-edit-limit').focus();
      onSubmit($('#budget-edit-form'), async () => {
        const values = formValues($('#budget-edit-form'));
        const body = {
          limit_usd: Number(values.limit_usd),
          window: values.window,
          on_limit: values.on_limit,
        };
        const thresholds = optList(values.thresholds);
        body.thresholds = thresholds ? thresholds.map(Number) : [];
        await mutate('PATCH', `/admin/v1/budgets/${encodeURIComponent(budget.id)}`, body, 'Budget updated');
        await renderRoute();
      });
    });
  });

  onSubmit($('#reprice-form'), async () => {
    const values = formValues($('#reprice-form'));
    await mutate(
      'POST',
      '/admin/v1/spend/reprice',
      {
        model: values.model,
        input_price_per_1k: Number(values.input_price_per_1k),
        output_price_per_1k: Number(values.output_price_per_1k),
      },
      'Unpriced spend repriced',
    );
    await renderRoute();
  });
}

// ── Alerts & delivery ────────────────────────────────────────────────────────

async function renderAlerts(view) {
  view.innerHTML = pageHeading('Alerts & delivery', 'Budget threshold alerts, delivery channels and retry log. Secrets are redacted after creation.') + '<p class="muted">Loading alerts…</p>';
  if (!can('usage:read') && !can('policies:read')) {
    view.innerHTML = pageHeading('Alerts & delivery', 'Your role cannot view alerts.') +
      '<div class="note warn">Requires <code>usage:read</code> or <code>policies:read</code>.</div>';
    return;
  }
  const results = await Promise.allSettled([
    can('usage:read') ? api('GET', '/admin/v1/alerts?limit=100') : Promise.resolve(null),
    can('policies:read') ? api('GET', '/admin/v1/alert-channels') : Promise.resolve({ channels: [] }),
    can('usage:read') ? api('GET', '/admin/v1/alert-deliveries?limit=100') : Promise.resolve({ deliveries: [] }),
  ]);
  const alertData = results[0].status === 'fulfilled' ? results[0].value : null;
  const channels = results[1].status === 'fulfilled' ? (results[1].value || { channels: [] }).channels || [] : [];
  const deliveries = results[2].status === 'fulfilled' ? (results[2].value || { deliveries: [] }).deliveries || [] : [];
  const alerts = alertData ? alertData.alerts || [] : [];

  const alertRows = alerts.map((alert) => `
    <tr>
      <td>${esc(fmtDate(alert.created_at))}</td>
      <td>${esc(alert.scope)}</td>
      <td>${esc(alert.target || '—')}</td>
      <td>${esc(alert.window)}</td>
      <td>${esc(alert.threshold_percent != null ? `${alert.threshold_percent}%` : (alert.thresholds || []).join(', '))}</td>
      <td>${esc(alert.message || '')}</td>
      <td>${alert.amounts_visible
        ? `${esc(fmtUsd(alert.spent_usd))} / ${esc(fmtUsd(alert.limit_usd))}`
        : '<span class="muted">redacted</span>'}</td>
      <td>${alert.read ? statusBadge('read') : statusBadge('pending')}</td>
      <td>${!alert.read && can('usage:read')
        ? `<button type="button" class="btn btn-sm" data-alert-read="${esc(alert.id)}">Mark read</button>`
        : '<span class="muted">—</span>'}</td>
    </tr>`);

  const channelRows = channels.map((channel) => `
    <tr>
      <td>${esc(channel.name)}<div class="muted">${esc(channel.id)}</div></td>
      <td>${esc(channel.kind)}</td>
      <td>${esc(channel.recipient_role)}</td>
      <td>${esc(channel.workspace_id ? workspaceLabel(channel.workspace_id) : 'organisation')}</td>
      <td><pre>${esc(JSON.stringify(channel.config || {}, null, 2))}</pre></td>
      <td>${channel.has_secrets ? statusBadge('active') + ' secrets stored' : '<span class="muted">none</span>'}</td>
      <td>${can('policies:write') ? `
        <div class="btn-row">
          <button type="button" class="btn btn-sm" data-channel-test="${esc(channel.id)}">Test</button>
          <button type="button" class="btn btn-sm btn-danger" data-channel-delete="${esc(channel.id)}">Delete</button>
        </div>` : '<span class="muted">—</span>'}</td>
    </tr>`);

  const deliveryRows = deliveries.map((delivery) => `
    <tr>
      <td>${esc(delivery.alert_id || '—')}</td>
      <td>${esc(delivery.channel_id || '—')}</td>
      <td>${esc(delivery.channel_kind || delivery.kind || '—')}</td>
      <td>${statusBadge(delivery.status)}</td>
      <td>${esc(delivery.attempts != null ? `${delivery.attempts}/${delivery.max_attempts || '—'}` : '—')}</td>
      <td>${esc(delivery.last_error || '—')}</td>
      <td>${esc(fmtDate(delivery.next_attempt_at))}</td>
      <td>${esc(fmtDate(delivery.sent_at))}</td>
      <td>${can('policies:write')
        ? `<button type="button" class="btn btn-sm" data-delivery-retry="${esc(delivery.id)}">Retry</button>`
        : '<span class="muted">—</span>'}</td>
    </tr>`);

  const workspaceOptions = state.workspaces
    .map((workspace) => `<option value="${esc(workspace.id)}" ${workspace.id === state.selectedWorkspace ? 'selected' : ''}>${esc(workspace.name)} (${esc(workspace.slug)})</option>`)
    .join('');

  view.innerHTML = pageHeading(
    'Alerts & delivery',
    'Budget threshold alerts, delivery channels and retry log. Secrets are redacted after creation.',
  ) + `
    <section class="card" aria-labelledby="alerts-title">
      <h2 id="alerts-title">Budget alerts ${alertData ? `<span class="badge warn">${esc(alertData.unread_count)} unread</span>` : ''}</h2>
      ${alertData ? table(
        ['Time', 'Scope', 'Target', 'Window', 'Threshold', 'Message', 'Spent / limit', 'State', 'Actions'],
        alertRows,
        'No visible alerts.',
      ) : '<p class="muted">Your role cannot view the alert inbox.</p>'}
      ${can('usage:read') ? `
        <div class="btn-row mt-sm">
          <button type="button" id="alerts-read-all" class="btn btn-sm">Mark all read</button>
        </div>` : ''}
      ${can('policies:write') ? `
        <div class="btn-row mt-xs">
          <button type="button" id="alerts-evaluate" class="btn btn-sm">Evaluate budgets now</button>
          <button type="button" id="deliveries-process" class="btn btn-sm">Process due deliveries</button>
        </div>` : ''}
    </section>
    <section class="card" aria-labelledby="channels-title">
      <h2 id="channels-title">Delivery channels</h2>
      ${can('policies:write') ? `
        <form id="channel-create-form" class="form-grid">
          <div class="field"><label for="channel-name">Name</label>
            <input id="channel-name" name="name" type="text" required /></div>
          <div class="field"><label for="channel-kind">Kind</label>
            <select id="channel-kind" name="kind">
              <option value="email">email</option><option value="slack">slack</option>
              <option value="slack_app">slack_app</option>
            </select></div>
          <div class="field"><label for="channel-to">Email recipients</label>
            <input id="channel-to" name="to" type="text" placeholder="ops@example.com" /></div>
          <div class="field"><label for="channel-webhook">Slack webhook URL</label>
            <input id="channel-webhook" name="webhook_url" type="password" autocomplete="off" /></div>
          <div class="field"><label for="channel-slack-channel">Slack channel (app)</label>
            <input id="channel-slack-channel" name="channel" type="text" placeholder="#alerts" /></div>
          <div class="field"><label for="channel-bot-token">Slack bot token (app)</label>
            <input id="channel-bot-token" name="bot_token" type="password" autocomplete="off" /></div>
          <div class="field"><label for="channel-role">Recipient role</label>
            <select id="channel-role" name="recipient_role">
              <option value="admin">admin</option><option value="owner">owner</option>
              <option value="finance">finance</option><option value="workspace_admin">workspace_admin</option>
              <option value="viewer">viewer</option>
            </select></div>
          <div class="field"><label for="channel-workspace">Workspace</label>
            <select id="channel-workspace" name="workspace_id"><option value="">organisation</option>${workspaceOptions}</select></div>
          <div class="field"><button type="submit" class="btn btn-primary">Create channel</button></div>
        </form>
        <p class="muted">Webhook URLs, bot tokens and passwords are never returned after creation; only <code>has_secrets</code> is shown.</p>` : ''}
      ${table(['Name', 'Kind', 'Recipient role', 'Scope', 'Config (redacted)', 'Secrets', 'Actions'], channelRows, 'No delivery channels configured.')}
      <details>
        <summary>Test-send an alert</summary>
        ${can('policies:write') ? `
          <form id="test-send-form" class="form-grid">
            <div class="field"><label for="test-send-kind">Kind</label>
              <select id="test-send-kind" name="kind"><option value="email">email</option><option value="slack">slack</option></select></div>
            <div class="field"><label for="test-send-to">Email to</label><input id="test-send-to" name="to" type="email" /></div>
            <div class="field"><label for="test-send-webhook">Webhook URL</label><input id="test-send-webhook" name="webhook_url" type="password" autocomplete="off" /></div>
            <div class="field"><label for="test-send-channel">Channel ID</label><input id="test-send-channel" name="channel_id" type="text" /></div>
            <div class="field"><button type="submit" class="btn">Send test</button></div>
          </form>` : '<p class="muted">Requires policies:write.</p>'}
      </details>
    </section>
    <section class="card" aria-labelledby="deliveries-title">
      <h2 id="deliveries-title">Delivery log</h2>
      ${can('usage:read') ? table(
        ['Alert', 'Channel', 'Kind', 'Status', 'Attempts', 'Last error', 'Next attempt', 'Sent', 'Actions'],
        deliveryRows,
        'No deliveries yet.',
      ) : '<p class="muted">Your role cannot view delivery history.</p>'}
    </section>
  `;

  $$('[data-alert-read]').forEach((button) => {
    onClick(button, async () => {
      await mutate('POST', `/admin/v1/alerts/${encodeURIComponent(button.dataset.alertRead)}/read`, {}, 'Alert marked read');
      await renderRoute();
    });
  });
  onClick($('#alerts-read-all'), async () => {
    await mutate('POST', '/admin/v1/alerts/read-all', {}, 'All alerts marked read');
    await renderRoute();
  });
  onClick($('#alerts-evaluate'), async () => {
    const result = await mutate('POST', '/admin/v1/alerts/evaluate', {}, 'Budgets evaluated');
    if (result) toast(`Created ${result.created_count || 0} alerts`, 'success');
    await renderRoute();
  });
  onClick($('#deliveries-process'), async () => {
    const result = await mutate('POST', '/admin/v1/alert-deliveries/process', {}, 'Due deliveries processed');
    if (result) toast(`Processed ${result.count || 0} deliveries`, 'success');
    await renderRoute();
  });

  onSubmit($('#channel-create-form'), async () => {
    const values = formValues($('#channel-create-form'));
    const config = {};
    if (values.kind === 'email') {
      if (!values.to) throw new Error('Email channels require recipients');
      config.to = values.to;
    } else if (values.kind === 'slack') {
      if (!values.webhook_url) throw new Error('Slack channels require a webhook URL');
      config.webhook_url = values.webhook_url;
    } else {
      if (!values.bot_token || !values.channel) throw new Error('Slack app channels require a bot token and channel');
      config.bot_token = values.bot_token;
      config.channel = values.channel;
    }
    const body = {
      name: values.name,
      kind: values.kind,
      config,
      recipient_role: values.recipient_role,
    };
    if (values.workspace_id) body.workspace_id = values.workspace_id;
    const result = await mutate('POST', '/admin/v1/alert-channels', body, 'Delivery channel created');
    if (result) await renderRoute();
  });

  $$('[data-channel-test]').forEach((button) => {
    onClick(button, async () => {
      const result = await mutate('POST', `/admin/v1/alert-channels/${encodeURIComponent(button.dataset.channelTest)}/test`, {}, 'Test send completed');
      if (result) toast(`Test send: ${result.status || result.delivered || 'done'}`, 'success');
    });
  });
  $$('[data-channel-delete]').forEach((button) => {
    onClick(button, async () => {
      if (!window.confirm('Delete this delivery channel?')) return;
      await mutate('DELETE', `/admin/v1/alert-channels/${encodeURIComponent(button.dataset.channelDelete)}`, undefined, 'Channel deleted');
      await renderRoute();
    });
  });
  $$('[data-delivery-retry]').forEach((button) => {
    onClick(button, async () => {
      const result = await mutate('POST', `/admin/v1/alert-deliveries/${encodeURIComponent(button.dataset.deliveryRetry)}/retry`, {}, 'Delivery retried');
      if (result) toast(`Delivery status: ${(result.delivery && result.delivery.status) || 'updated'}`, 'success');
      await renderRoute();
    });
  });
  onSubmit($('#test-send-form'), async () => {
    const values = formValues($('#test-send-form'));
    const body = { kind: values.kind };
    if (values.to) body.to = values.to;
    if (values.webhook_url) body.webhook_url = values.webhook_url;
    if (values.channel_id) body.channel_id = values.channel_id;
    const result = await mutate('POST', '/admin/v1/alerts/test-send', body, 'Test send completed');
    if (result) toast(`Test send: ${result.status || result.delivered || 'done'}`, 'success');
  });
}

// ── Traces ───────────────────────────────────────────────────────────────────

function renderTraceDetail(trace) {
  const attempts = (trace.attempts || []).map((attempt) => [
    esc(attempt.provider || '—'),
    esc(attempt.model || attempt.upstream_model || '—'),
    statusBadge(attempt.outcome || 'unknown'),
    esc(attempt.status_code != null ? attempt.status_code : '—'),
    esc(attempt.error_code || '—'),
    esc(attempt.duration_ms != null ? `${attempt.duration_ms} ms` : '—'),
  ]);
  const textBlocks = ['prompt_text', 'response_text', 'tool_text']
    .filter((field) => trace[field])
    .map((field) => `<h4>${esc(field)}</h4><pre>${esc(trace[field])}</pre>`)
    .join('');
  return `
    ${renderTraceCard(trace)}
    <div class="result-grid mt-sm">
      <div class="stat"><div class="label">Timestamp</div><div class="value">${esc(fmtDate(trace.timestamp))}</div></div>
      <div class="stat"><div class="label">Workspace</div><div class="value">${esc(trace.workspace || '—')}</div></div>
      <div class="stat"><div class="label">Key ID</div><div class="value">${esc(trace.key_id || '—')}</div></div>
      <div class="stat"><div class="label">Session</div><div class="value">${esc(trace.session_id || '—')}</div></div>
      <div class="stat"><div class="label">Project</div><div class="value">${esc(trace.project || '—')}</div></div>
      <div class="stat"><div class="label">Tags</div><div class="value">${esc((trace.tags || []).join(', ') || '—')}</div></div>
      <div class="stat"><div class="label">Text captured</div><div class="value">${trace.text_captured ? 'yes' : 'no'}</div></div>
      <div class="stat"><div class="label">Error</div><div class="value">${esc(trace.error_code || '—')} ${esc(trace.error_message || '')}</div></div>
    </div>
    <h3>Attempts</h3>
    ${table(['Provider', 'Model', 'Outcome', 'Status', 'Error', 'Duration'], attempts, 'No attempts recorded.')}
    ${textBlocks ? `<div class="note warn"><strong>Captured text is sensitive.</strong>${textBlocks}</div>` : ''}
  `;
}

async function renderTraces(view) {
  view.innerHTML = pageHeading('Traces', 'Search request metadata traces and inspect attempts, tokens, cost and privacy settings.') + '<p class="muted">Loading traces…</p>';
  if (!can('observability:read')) {
    view.innerHTML = pageHeading('Traces', 'Your role cannot view traces.') +
      '<div class="note warn">Requires <code>observability:read</code>.</div>';
    return;
  }
  let status = null;
  try { status = await api('GET', '/observability/status', undefined, { noAuth: true }); } catch { status = null; }
  const filters = {
    project: state.params.get('project') || '',
    model: state.params.get('model') || '',
    outcome: '',
    status_code: '',
    session_id: '',
  };
  const trace = await loadTraceSearch(filters.project, filters.model, '', '', '');

  view.innerHTML = pageHeading(
    'Traces',
    'Search request metadata traces and inspect attempts, tokens, cost and privacy settings.',
  ) + `
    <section class="card" aria-labelledby="obs-status-title">
      <h2 id="obs-status-title">Observability status</h2>
      ${status ? `
        <p>${statusBadge(status.state)} recording ${status.recording ? 'on' : 'off'}
          ${status.pinned ? '<span class="badge">pinned by TRACE_ENABLED</span>' : ''}
          · backend <code>${esc(status.backend)}</code>
          · text capture ${status.text_capture_enabled ? 'enabled' : 'disabled'}</p>
        <p class="muted">Retention: ${esc(status.retention && status.retention.max_age_days)} days,
          ${esc(status.retention && status.retention.max_bytes)} bytes cap
          ${status.last_error ? `· last error: ${esc(status.last_error)}` : ''}</p>
        ${can('observability:write') ? `
          <button type="button" id="trace-toggle" class="btn btn-sm" ${status.pinned ? 'disabled' : ''}>
            ${status.recording ? 'Disable recording' : 'Enable recording'}
          </button>` : ''}
      ` : '<p class="muted">Status unavailable.</p>'}
    </section>
    <section class="card" aria-labelledby="trace-search-title">
      <h2 id="trace-search-title">Search traces</h2>
      <form id="trace-search-form" class="form-grid">
        <div class="field"><label for="trace-project">Project</label>
          <input id="trace-project" name="project" type="text" value="${esc(filters.project)}" /></div>
        <div class="field"><label for="trace-model">Model</label>
          <input id="trace-model" name="model" type="text" value="${esc(filters.model)}" /></div>
        <div class="field"><label for="trace-outcome">Outcome</label>
          <select id="trace-outcome" name="outcome">
            <option value="">any</option><option value="success">success</option>
            <option value="error">error</option><option value="cancelled">cancelled</option>
          </select></div>
        <div class="field"><label for="trace-status">HTTP status</label>
          <input id="trace-status" name="status_code" type="number" min="100" max="599" /></div>
        <div class="field"><label for="trace-session">Session ID</label>
          <input id="trace-session" name="session_id" type="text" /></div>
        <div class="field"><label for="trace-lookup">Look up request ID</label>
          <input id="trace-lookup" name="request_id" type="text" placeholder="req-..." /></div>
        <div class="field"><button type="submit" class="btn btn-primary">Search</button></div>
      </form>
      <div id="trace-list">${renderTraceList(trace, filters)}</div>
    </section>
    <section class="card" aria-labelledby="trace-detail-title">
      <h2 id="trace-detail-title">Request detail</h2>
      <div id="trace-detail" aria-live="polite"><p class="muted">Select a trace to inspect it.</p></div>
    </section>
  `;

  onClick($('#trace-toggle'), async () => {
    if (!status) return;
    const result = await mutate('POST', '/observability/trace-recording', { enabled: !status.recording }, 'Recording toggle updated');
    if (result) await renderRoute();
  });

  onSubmit($('#trace-search-form'), async () => {
    const values = formValues($('#trace-search-form'));
    if (values.request_id) {
      const detail = await api('GET', `/observability/traces/${encodeURIComponent(values.request_id)}`);
      $('#trace-detail').innerHTML = renderTraceDetail(detail);
      return;
    }
    const result = await loadTraceSearch(values.project, values.model, values.outcome, values.status_code, values.session_id);
    $('#trace-list').innerHTML = renderTraceList(result, values);
  });

  bindTraceRows();

  const requestedId = state.params.get('request_id');
  if (requestedId) {
    try {
      const detail = await api('GET', `/observability/traces/${encodeURIComponent(requestedId)}`);
      $('#trace-detail').innerHTML = renderTraceDetail(detail);
    } catch (err) {
      $('#trace-detail').innerHTML = `<div class="note danger">${esc(err.message)}</div>`;
    }
  }
}

async function loadTraceSearch(project, model, outcome, statusCode, sessionId) {
  const params = new URLSearchParams({ limit: '100' });
  if (project) params.set('project', project);
  if (model) params.set('model', model);
  if (outcome) params.set('outcome', outcome);
  if (statusCode) params.set('status_code', statusCode);
  if (sessionId) params.set('session_id', sessionId);
  const response = await api('GET', `/observability/traces?${params.toString()}`);
  return response;
}

function renderTraceList(response, filters) {
  const traces = (response && response.traces) || [];
  const rows = traces.map((trace) => `
    <tr>
      <td>${esc(fmtDate(trace.timestamp))}</td>
      <td><button type="button" class="btn btn-sm" data-trace-open="${esc(trace.request_id)}">${esc(trace.request_id)}</button></td>
      <td>${esc(trace.model || '—')}</td>
      <td>${esc(trace.provider || '—')}${trace.fallback_used ? ' (fallback)' : ''}</td>
      <td>${statusBadge(trace.outcome)} ${trace.status_code != null ? esc(trace.status_code) : ''}</td>
      <td>${esc(trace.total_tokens != null ? trace.total_tokens : (trace.tokens && trace.tokens.total_tokens) || 0)}</td>
      <td>${esc(fmtUsd(trace.cost_usd))}</td>
      <td>${trace.duration_ms != null ? `${esc(trace.duration_ms)} ms` : '—'}</td>
      <td>${esc(trace.key_masked || '—')}</td>
      <td>${esc(trace.workspace || '—')}</td>
    </tr>`);
  return table(
    ['Time', 'Request', 'Model', 'Provider', 'Outcome', 'Tokens', 'Cost', 'Duration', 'Key', 'Workspace'],
    rows,
    'No traces match these filters.',
  );
}

function bindTraceRows() {
  $$('[data-trace-open]').forEach((button) => {
    onClick(button, async () => {
      const requestId = button.dataset.traceOpen;
      const detailBox = $('#trace-detail');
      detailBox.innerHTML = '<p class="muted">Loading trace…</p>';
      const detail = await api('GET', `/observability/traces/${encodeURIComponent(requestId)}`);
      detailBox.innerHTML = renderTraceDetail(detail);
    });
  });
}

// ── Audit log ────────────────────────────────────────────────────────────────

async function renderAudit(view) {
  view.innerHTML = pageHeading('Audit log', 'Control-plane mutations and runtime authentication/configuration audit events.') + '<p class="muted">Loading audit events…</p>';
  if (!can('audit:read')) {
    view.innerHTML = pageHeading('Audit log', 'Your role cannot view the audit log.') +
      '<div class="note warn">Requires <code>audit:read</code>.</div>';
    return;
  }
  const results = await Promise.allSettled([
    api('GET', '/admin/v1/audit-events?limit=200'),
    api('GET', '/admin/v1/audit?limit=200'),
  ]);
  const controlEvents = results[0].status === 'fulfilled' ? results[0].value.events || [] : [];
  const runtimeEvents = results[1].status === 'fulfilled' ? results[1].value.events || [] : [];

  const controlRows = controlEvents.map((event) => `
    <tr data-audit-row data-search="${esc(JSON.stringify(event).toLowerCase())}">
      <td>${esc(fmtDate(event.timestamp))}</td>
      <td>${esc(event.action)}</td>
      <td>${esc(event.target_type || '')}<div class="muted">${esc(event.target_id || '')}</div></td>
      <td>${esc(event.actor && (event.actor.label || event.actor.id) || '—')}<div class="muted">${esc(event.actor && event.actor.kind)}</div></td>
      <td><pre>${esc(JSON.stringify(event.details || {}, null, 2))}</pre></td>
      <td>${event.review_digest ? `<code>${esc(event.review_digest.slice(0, 16))}…</code>` : '—'}</td>
    </tr>`);
  const runtimeRows = runtimeEvents.map((event) => `
    <tr data-audit-row data-search="${esc(JSON.stringify(event).toLowerCase())}">
      <td>${esc(fmtDate(event.timestamp))}</td>
      <td>${esc(event.actor || '—')}</td>
      <td>${esc(event.action || '—')}</td>
      <td>${esc(event.target || '—')}</td>
      <td>${statusBadge(event.outcome || 'success')}</td>
      <td><pre>${esc(JSON.stringify(event.details || {}, null, 2))}</pre></td>
    </tr>`);

  view.innerHTML = pageHeading(
    'Audit log',
    'Control-plane mutations and runtime authentication/configuration audit events.',
  ) + `
    <div class="field max-w-28">
      <label for="audit-filter">Filter events</label>
      <input id="audit-filter" type="search" placeholder="action, actor, target, details…" />
    </div>
    <section class="card" aria-labelledby="audit-control-title">
      <h2 id="audit-control-title">Control-plane mutations</h2>
      ${table(['Time', 'Action', 'Target', 'Actor', 'Details', 'Review digest'], controlRows, 'No control-plane audit events.')}
    </section>
    <section class="card" aria-labelledby="audit-runtime-title">
      <h2 id="audit-runtime-title">Runtime audit (auth and configuration)</h2>
      ${table(['Time', 'Actor', 'Action', 'Target', 'Outcome', 'Details'], runtimeRows, 'No runtime audit events.')}
    </section>
  `;
  const filter = $('#audit-filter');
  filter.addEventListener('input', () => {
    const needle = filter.value.trim().toLowerCase();
    $$('[data-audit-row]').forEach((row) => {
      row.hidden = Boolean(needle) && !row.dataset.search.includes(needle);
    });
  });
}

// ── Admin keys ───────────────────────────────────────────────────────────────

async function renderAdminKeys(view) {
  view.innerHTML = pageHeading('Admin keys', 'Least-privilege management keys. Creating, rotating or revoking requires a dashboard session.') + '<p class="muted">Loading admin keys…</p>';
  if (!can('admin_keys:read')) {
    view.innerHTML = pageHeading('Admin keys', 'Your role cannot view admin keys.') +
      '<div class="note warn">Requires <code>admin_keys:read</code>.</div>';
    return;
  }
  const [keysResp, authz] = await Promise.all([
    api('GET', '/admin/v1/admin-keys'),
    api('GET', '/admin/v1/authz'),
  ]);
  const adminKeys = keysResp.admin_keys || [];
  const presets = authz.admin_key_presets || {};
  const presetOptions = Object.keys(presets)
    .map((name) => `<option value="${esc(name)}">${esc(name)}</option>`)
    .join('');
  const workspaceOptions = state.workspaces
    .map((workspace) => `<option value="${esc(workspace.id)}">${esc(workspace.name)} (${esc(workspace.slug)})</option>`)
    .join('');

  const rows = adminKeys.map((key) => `
    <tr>
      <td>${esc(key.name)}<div class="muted">${esc(key.id)}</div></td>
      <td>${esc(key.preset || '—')}</td>
      <td>${statusBadge(key.status)}</td>
      <td><code>${esc(key.fingerprint || '—')}</code></td>
      <td>${esc(key.workspace_id ? workspaceLabel(key.workspace_id) : 'organisation')}</td>
      <td>${esc(fmtDate(key.expires_at))}</td>
      <td>${can('admin_keys:write') && isSession() ? `
        <div class="btn-row">
          ${key.status !== 'revoked' ? `
            <button type="button" class="btn btn-sm" data-admin-key-rotate="${esc(key.id)}">Rotate</button>
            <button type="button" class="btn btn-sm btn-danger" data-admin-key-revoke="${esc(key.id)}">Revoke</button>` : ''}
        </div>` : '<span class="muted">—</span>'}</td>
    </tr>`);

  view.innerHTML = pageHeading(
    'Admin keys',
    'Least-privilege management keys. Creating, rotating or revoking requires a dashboard session.',
  ) + `
    ${can('admin_keys:write') ? `
      <section class="card" aria-labelledby="admin-keys-create-title">
        <h2 id="admin-keys-create-title">Create admin key</h2>
        ${isSession() ? `
          <form id="admin-key-create-form" class="form-grid">
            <div class="field"><label for="admin-key-name">Name</label>
              <input id="admin-key-name" name="name" type="text" required /></div>
            <div class="field"><label for="admin-key-preset">Preset</label>
              <select id="admin-key-preset" name="preset">${presetOptions}</select></div>
            <div class="field"><label for="admin-key-scopes">Narrow scopes (comma-separated)</label>
              <input id="admin-key-scopes" name="scopes" type="text" placeholder="optional subset of preset" /></div>
            <div class="field"><label for="admin-key-workspace">Workspace (optional)</label>
              <select id="admin-key-workspace" name="workspace_id"><option value="">organisation</option>${workspaceOptions}</select></div>
            <div class="field"><label for="admin-key-expires">Expires at (ISO-8601)</label>
              <input id="admin-key-expires" name="expires_at" type="text" placeholder="optional" /></div>
            <div class="field"><button type="submit" class="btn btn-primary">Create admin key</button></div>
          </form>` : '<div class="note warn">Sign in with a dashboard session to create admin keys; root keys and admin keys cannot mint them.</div>'}
      </section>` : ''}
    <section class="card" aria-labelledby="admin-keys-list-title">
      <h2 id="admin-keys-list-title">Admin keys</h2>
      ${table(['Name', 'Preset', 'Status', 'Fingerprint', 'Workspace', 'Expires', 'Actions'], rows, 'No admin keys.')}
      <details>
        <summary>Preset scopes</summary>
        <pre>${esc(JSON.stringify(presets, null, 2))}</pre>
      </details>
    </section>
  `;

  onSubmit($('#admin-key-create-form'), async () => {
    const values = formValues($('#admin-key-create-form'));
    const body = { name: values.name, preset: values.preset };
    const scopes = optList(values.scopes);
    if (scopes) body.scopes = scopes;
    if (values.workspace_id) body.workspace_id = values.workspace_id;
    if (values.expires_at) body.expires_at = values.expires_at;
    const result = await mutate('POST', '/admin/v1/admin-keys', body);
    if (result && result.admin_key && result.admin_key.secret) {
      showSecret('Admin key created', result.admin_key.secret, 'Copy this secret now. It is shown once and never listed again.');
      await renderRoute();
    }
  });

  $$('[data-admin-key-rotate]').forEach((button) => {
    onClick(button, async () => {
      const result = await mutate('POST', `/admin/v1/admin-keys/${encodeURIComponent(button.dataset.adminKeyRotate)}/rotate`, {});
      if (result && result.admin_key && result.admin_key.secret) {
        showSecret('Admin key rotated', result.admin_key.secret, 'The previous admin key secret remains valid during the grace window.');
        await renderRoute();
      }
    });
  });
  $$('[data-admin-key-revoke]').forEach((button) => {
    onClick(button, async () => {
      if (!window.confirm('Revoke this admin key?')) return;
      await mutate('POST', `/admin/v1/admin-keys/${encodeURIComponent(button.dataset.adminKeyRevoke)}/revoke`, {}, 'Admin key revoked');
      await renderRoute();
    });
  });
}

// ── Boot ─────────────────────────────────────────────────────────────────────

function bindDialogs() {
  // The hash is the router, so the skip link must move focus without changing it.
  $('.skip-link').addEventListener('click', (event) => {
    event.preventDefault();
    $('#main-content').focus();
  });
  // A dialog cannot return focus to a control that was re-rendered while it was open.
  $$('dialog').forEach((dialog) => {
    dialog.addEventListener('close', () => {
      if (document.activeElement === document.body) restoreFocus(state.returnFocus);
    });
  });
  const copyButton = $('#secret-copy');
  if (copyButton) {
    copyButton.addEventListener('click', async () => {
      const input = $('#secret-value');
      input.select();
      try {
        await navigator.clipboard.writeText(input.value);
        // Toasts are inert behind a modal dialog, so report the result inside it.
        $('#secret-status').textContent = 'Secret copied to clipboard';
      } catch {
        $('#secret-status').textContent = 'Select the secret and copy it manually';
      }
    });
  }
}

async function boot() {
  bindDialogs();
  if (!state.token) {
    showLogin();
    return;
  }
  try {
    await enterApp();
  } catch (err) {
    clearSession();
    showLogin();
    toast(err.message || 'Session expired — sign in again', 'error');
  }
}

document.addEventListener('DOMContentLoaded', boot);
