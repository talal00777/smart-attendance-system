import QrScanner from './vendor/qr-scanner.min.js';
import { passkeyFailure } from './passkey_feedback.js';
import { boundaryDiagnostic, locationFailure, checkpointLocationFeedback } from './location_diagnostics.js';
import { createPoller } from './polling.js';
import { createAcademicWorkspace } from './courses.js';

const $ = (selector) => document.querySelector(selector);
let academic = null, courseContext = null, courseFilter = null;
let me = null, sessions = [], scanner = null, processing = false, selected = null;
let currentSessionMeta = null, currentSessionSummary = null;
let activeBoundary = null, activeZones = [];
let qrTimer = null, qrGeneration = 0, lastAttempt = null, pendingAttempt = null, lastSubmission = null, lastServerTime = 0;
let qrExpiryTimer = null, qrRequest = null, qrCountdownTimer = null, qrLiveTimer = null;
let noticeTimer = null;
let managedStudents = [];
let refreshSequence = 0, refreshRequests = 0, routeGeneration = 0;
let sessionOffset = 0, studentOffset = 0, studentRequest = 0;
let auditOffset = 0, auditCategory = 'all', cachedExportSections = {}, exportPreviewSequence = 0, activeExportSection = 'sessions';
let currentRoute = { page: 'dashboard' };
const reasonDrafts = new Map(), choiceStates = new Map();

const AUDIT_CATEGORY_LABELS = {
  all: 'All events',
  auth: 'Auth & passkeys',
  attendance: 'Attendance & reviews',
  courses: 'Courses & rosters',
  sessions: 'Sessions & windows',
  boundaries: 'Boundaries',
  accounts: 'Accounts & access',
  exports: 'Exports & retention',
};

function debounce(handler) {
  let timer;
  return () => { clearTimeout(timer); timer = setTimeout(() => Promise.resolve(handler()).catch(noticeError), 300); };
}
function el(tag, content, className) {
  const node = document.createElement(tag);
  if (content !== undefined) node.textContent = content;
  if (className) node.className = className;
  return node;
}
function action(label, handler, className = '') {
  const button = el('button', label, className);
  button.type = 'button';
  button.addEventListener('click', async () => {
    button.disabled = true;
    try { await handler(); }
    catch (error) { noticeError(error); }
    finally { button.disabled = false; }
  });
  return button;
}
function field(label, input) {
  const node = el('label', label);
  node.append(input);
  return node;
}
function pageControls(page, change, label) {
  const controls = el('div', undefined, 'actions pagination');
  if (!page) return controls;
  const previous = action(`Previous ${label}`, () => change(Math.max(0, page.offset - page.limit)), 'quiet');
  const next = action(`Next ${label}`, () => change(page.next_offset), 'quiet');
  previous.disabled = page.offset === 0;
  next.disabled = !page.has_more;
  controls.append(previous, el('span', `Page ${Math.floor(page.offset / page.limit) + 1}`, 'session-meta'), next);
  return controls;
}
function confirmAction(message) {
  const dialog = $('#confirm-dialog');
  if (!dialog || typeof dialog.showModal !== 'function') return Promise.resolve(window.confirm(message));
  $('#confirm-message').textContent = message;
  return new Promise(resolve => {
    const done = () => {
      dialog.removeEventListener('close', done);
      resolve(dialog.returnValue === 'ok');
    };
    dialog.addEventListener('close', done);
    dialog.showModal();
  });
}
function dismissNotice() { clearTimeout(noticeTimer); $('#notice').hidden = true; }
function notice(message, error = false, persistent = false) {
  clearTimeout(noticeTimer);
  const node = $('#notice');
  const content = el('span', message);
  content.setAttribute('role', error ? 'alert' : 'status');
  const dismiss = el('button', '×', 'notice-dismiss');
  dismiss.type = 'button';
  dismiss.setAttribute('aria-label', 'Dismiss notification');
  dismiss.addEventListener('click', dismissNotice);
  node.replaceChildren(content, dismiss);
  node.hidden = false;
  node.className = error ? 'notice error' : 'notice';
  if (!error && !persistent) {
    noticeTimer = setTimeout(() => {
      if (!node.matches(':hover') && !node.contains(document.activeElement)) dismissNotice();
    }, 8000);
  }
}
function noticeError(error) {
  if (!error || error.handledAuth) return;
  notice(error.message || String(error), true);
}
function reveal(selector) {
  const node = $(selector);
  if (!node || node.hidden) return;
  node.setAttribute('tabindex', '-1');
  node.focus({ preventScroll: true });
  node.scrollIntoView({ behavior: 'instant', block: 'start' });
}

function forceSignOut(message = 'Your session ended (signed in elsewhere, expired, or revoked). Please sign in again.') {
  sessionPoller.stop();
  stopCamera();
  hideQR();
  clearPendingAttempt();
  lastAttempt = null;
  lastSubmission = null;
  me = null;
  academic = null;
  sessions = [];
  selected = null;
  currentSessionMeta = null;
  currentSessionSummary = null;
  courseContext = null;
  courseFilter = null;
  cachedExportSections = {};
  exportPreviewSequence++;
  $('#workspace').hidden = true;
  if ($('#app-shell')) $('#app-shell').hidden = true;
  if ($('#landing-shell')) $('#landing-shell').hidden = false;
  if ($('#sidebar-role-links')) $('#sidebar-role-links').replaceChildren();
  $('#app-sidebar')?.classList.remove('nav-open');
  $('#breadcrumb').hidden = true;
  $('#identity').textContent = '';
  $('#intro-hero').hidden = false;
  $('#auth-panel').hidden = false;
  loadTrialProgrammes();
  if (location.pathname !== '/' || location.search) {
    history.replaceState({}, '', '/');
  }
  notice(message, true, true);
}

const cookie = (name) => document.cookie.split('; ').find(part => part.startsWith(`${name}=`))?.slice(name.length + 1) || '';
async function api(path, data, signal) {
  const wasSignedIn = me !== null;
  const response = await fetch(`/api/v3${path}`, {
    method: data === undefined ? 'GET' : 'POST',
    credentials: 'same-origin',
    cache: 'no-store',
    signal,
    headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': cookie('attendance_csrf') },
    ...(data === undefined ? {} : { body: JSON.stringify(data) }),
  });
  let result = {};
  try {
    const contentType = response.headers.get('content-type') || '';
    if (contentType.includes('application/json')) result = await response.json();
    else {
      const text = await response.text();
      try { result = JSON.parse(text); } catch { result = {}; }
    }
  } catch { result = {}; }
  if (!response.ok) {
    if (response.status === 401 && wasSignedIn && !path.startsWith('/auth/')) {
      if (me !== null) forceSignOut();
      const authError = new Error(result.message || 'Session ended.');
      authError.status = 401;
      authError.state = result.state;
      authError.handledAuth = true;
      throw authError;
    }
    const fallback = response.status === 413
      ? 'Request exceeds the allowed size limit.'
      : response.status === 429
        ? 'Too many requests. Retry shortly.'
        : response.status >= 500
          ? `Server temporarily unavailable (HTTP ${response.status}). Check your result or retry; no absence was created.`
          : `Request failed (HTTP ${response.status}).`;
    const error = new Error(result.message || fallback);
    error.status = response.status;
    error.state = result.state;
    throw error;
  }
  return result;
}
function formData(form) { return Object.fromEntries(new FormData(form)); }
function decode(value) {
  const binary = atob(value.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4 - value.length % 4) % 4));
  return Uint8Array.from(binary, char => char.charCodeAt(0));
}
function encode(buffer) {
  const bytes = new Uint8Array(buffer);
  let binary = '';
  for (let i = 0; i < bytes.length; i += 8192) {
    binary += String.fromCharCode(...bytes.subarray(i, i + 8192));
  }
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}
function publicKey(options) {
  const result = { ...options, challenge: decode(options.challenge) };
  if (result.user) result.user = { ...result.user, id: decode(result.user.id) };
  for (const key of ['allowCredentials', 'excludeCredentials']) {
    if (result[key]) result[key] = result[key].map(item => ({ ...item, id: decode(item.id) }));
  }
  return result;
}
function credentialJSON(credential) {
  if (!credential) throw new Error('Device verification was cancelled.');
  const response = {};
  for (const key of ['clientDataJSON', 'attestationObject', 'authenticatorData', 'signature', 'userHandle']) {
    const value = credential.response[key];
    if (value && (key !== 'userHandle' || value.byteLength > 0)) response[key] = encode(value);
  }
  try {
    if (typeof credential.response.getTransports === 'function') response.transports = credential.response.getTransports();
  } catch { /* Optional transport hint not available in all mobile WebKit builds. */ }
  let clientExtensionResults = {};
  try {
    if (typeof credential.getClientExtensionResults === 'function') clientExtensionResults = credential.getClientExtensionResults();
  } catch { /* Ignore extension-result errors on older browsers. */ }
  return {
    id: credential.id,
    rawId: encode(credential.rawId),
    type: credential.type,
    response,
    clientExtensionResults,
  };
}
function safeDiagToken(value, fallback = 'UnknownError') {
  const cleaned = String(value || '').replace(/[^A-Za-z0-9_:-]/g, '').slice(0, 48);
  return cleaned || fallback;
}
function reportClientDiagnostic(phase, code, detail = '', elapsedMs = undefined) {
  try {
    const payload = { phase, code: safeDiagToken(code) };
    if (detail) payload.detail = safeDiagToken(detail, 'detail');
    if (Number.isFinite(elapsedMs) && elapsedMs >= 0) payload.elapsed_ms = Math.min(Math.round(elapsedMs), 600000);
    fetch('/api/v3/diagnostics/client-error', {
      method: 'POST',
      credentials: 'same-origin',
      cache: 'no-store',
      keepalive: true,
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }).catch(() => {});
  } catch { /* Never let diagnostic reporting affect user flows. */ }
}
function isMobileBrowser() {
  return /Android|iPhone|iPad|iPod|Mobile/i.test(navigator.userAgent || '');
}
function formatDurationLabel(seconds) {
  const secs = Math.max(1, Math.round(Number(seconds) || 0));
  if (secs >= 86400 && secs % 86400 === 0) {
    const days = secs / 86400;
    return `${days} ${days === 1 ? 'day' : 'days'}`;
  }
  if (secs >= 3600 && secs % 3600 === 0) {
    const hours = secs / 3600;
    return `${hours} ${hours === 1 ? 'hour' : 'hours'}`;
  }
  if (secs >= 60 && secs % 60 === 0) {
    const mins = secs / 60;
    return `${mins} ${mins === 1 ? 'minute' : 'minutes'}`;
  }
  return `${secs} ${secs === 1 ? 'second' : 'seconds'}`;
}
async function deviceVerify(options, registration = false, { preferHybridDesktop = false } = {}) {
  if (!window.PublicKeyCredential || !navigator.credentials) throw new Error('This browser needs a secure origin and passkey support.');
  const started = performance.now();
  const pk = publicKey(options);
  if (preferHybridDesktop && !isMobileBrowser() && !pk.hints) {
    // Non-binding WebAuthn Level 3 UI hint: surfaces phone QR + Bluetooth directly on desktop while allowing local passkeys.
    pk.hints = ['hybrid', 'client-device'];
  }
  let credential;
  try {
    credential = registration
      ? await navigator.credentials.create({ publicKey: pk })
      : await navigator.credentials.get({ publicKey: pk });
  } catch (error) {
    const elapsed = performance.now() - started;
    const baseMsg = passkeyFailure(error, registration, elapsed, options.timeout || 60000);
    const btHint = (preferHybridDesktop && !isMobileBrowser() && error?.name === 'NotAllowedError')
      ? ' If scanning a passkey QR code from a phone, verify Bluetooth is enabled on both devices.'
      : '';
    const wrapped = new Error(baseMsg + btHint);
    wrapped.passkeyErrorName = error?.name || '';
    wrapped.passkeyElapsedMs = Math.round(elapsed);
    throw wrapped;
  }
  return credentialJSON(credential);
}
function bind(form, handler) {
  $(form)?.addEventListener('submit', async event => {
    event.preventDefault();
    const button = event.submitter || event.target.querySelector('button:not([type="button"])');
    button.disabled = true;
    try { await handler(event.target); }
    catch (error) { noticeError(error); }
    finally { button.disabled = false; }
  });
}

/* Authentication handlers */
let pendingLogin = null;
function clearPendingLogin() {
  pendingLogin = null;
  if ($('#login-passkey-retry')) $('#login-passkey-retry').hidden = true;
}
let pendingRegister = null;
function clearPendingRegister() {
  pendingRegister = null;
  if ($('#register-passkey-retry')) $('#register-passkey-retry').hidden = true;
}
$('#login').addEventListener('click', async () => {
  clearPendingLogin();
  $('#login').disabled = true;
  try {
    const { challenge_id, options } = await api('/auth/login/options', {});
    const timeoutMs = Number(options.timeout) || 60000;
    const expiresAtMs = performance.now() + Math.max(5000, timeoutMs - 5000);
    try {
      const credential = await deviceVerify(options, false, { preferHybridDesktop: true });
      await api('/auth/login/complete', { challenge_id, credential });
      notice('Signed in securely.');
      await boot();
    } catch (error) {
      if (error?.passkeyErrorName === 'NotAllowedError' && performance.now() < expiresAtMs && $('#login-passkey-retry')) {
        pendingLogin = { challenge_id, options, expiresAtMs, timeoutMs };
        $('#login-passkey-retry').hidden = false;
        reportClientDiagnostic('login', 'NotAllowedError', 'fallback_shown', error.passkeyElapsedMs);
        notice(`${error.message} If your browser needs a direct tap, select "Continue sign-in" below.`, true, true);
        return;
      }
      if (error?.passkeyErrorName) reportClientDiagnostic('login', error.passkeyErrorName, 'failed', error.passkeyElapsedMs);
      throw error;
    }
  } catch (error) { noticeError(error); }
  finally { $('#login').disabled = false; }
});
$('#continue-login-passkey')?.addEventListener('click', async () => {
  if (!pendingLogin) return;
  const flow = pendingLogin;
  if (performance.now() >= flow.expiresAtMs) {
    clearPendingLogin();
    reportClientDiagnostic('login', 'ChallengeExpired', 'fallback_expired');
    notice(`The ${formatDurationLabel((flow.timeoutMs || 60000) / 1000)} sign-in challenge expired. Tap "Sign in" again.`, true);
    return;
  }
  const btn = $('#continue-login-passkey');
  btn.disabled = true;
  try {
    const credential = await deviceVerify(flow.options, false, { preferHybridDesktop: true });
    clearPendingLogin();
    await api('/auth/login/complete', { challenge_id: flow.challenge_id, credential });
    reportClientDiagnostic('login', 'Recovered', 'fallback_succeeded');
    notice('Signed in securely.');
    await boot();
  } catch (error) {
    if (error?.passkeyErrorName) reportClientDiagnostic('login', error.passkeyErrorName, 'fallback_failed', error.passkeyElapsedMs);
    if (error?.passkeyErrorName !== 'NotAllowedError' || performance.now() >= flow.expiresAtMs) clearPendingLogin();
    noticeError(error);
  } finally { btn.disabled = false; }
});
bind('#register-form', async form => {
  clearPendingRegister();
  const values = formData(form);
  const { challenge_id, options } = await api('/auth/register/options', { invitation: values.invitation });
  const timeoutMs = Number(options.timeout) || 60000;
  const expiresAtMs = performance.now() + Math.max(5000, timeoutMs - 5000);
  const limitLabel = formatDurationLabel(timeoutMs / 1000);
  notice(`Complete the device passkey setup now (${limitLabel} limit). Keep this tab open and Bluetooth enabled if scanning a QR code with your phone.`, false, true);
  try {
    const credential = await deviceVerify(options, true, { preferHybridDesktop: true });
    await api('/auth/register/complete', { challenge_id, credential, label: values.label || '' });
    form.reset();
    notice('Passkey registered. Your device verification stays on your device.');
    await boot();
  } catch (error) {
    if (error?.passkeyErrorName === 'NotAllowedError' && performance.now() < expiresAtMs && $('#register-passkey-retry')) {
      pendingRegister = { challenge_id, options, label: values.label || '', expiresAtMs, timeoutMs, form };
      $('#register-passkey-retry').hidden = false;
      reportClientDiagnostic('register', 'NotAllowedError', 'fallback_shown', error.passkeyElapsedMs);
      notice(`${error.message} If your browser needs a direct tap, select "Continue passkey setup" below.`, true, true);
      return;
    }
    if (error?.passkeyErrorName) reportClientDiagnostic('register', error.passkeyErrorName, 'failed', error.passkeyElapsedMs);
    throw error;
  }
});
$('#continue-register-passkey')?.addEventListener('click', async () => {
  if (!pendingRegister) return;
  const reg = pendingRegister;
  if (performance.now() >= reg.expiresAtMs) {
    clearPendingRegister();
    reportClientDiagnostic('register', 'ChallengeExpired', 'fallback_expired');
    notice(`The ${formatDurationLabel((reg.timeoutMs || 60000) / 1000)} registration challenge expired. Submit your invitation code again.`, true);
    return;
  }
  const btn = $('#continue-register-passkey');
  btn.disabled = true;
  try {
    const credential = await deviceVerify(reg.options, true, { preferHybridDesktop: true });
    clearPendingRegister();
    await api('/auth/register/complete', { challenge_id: reg.challenge_id, credential, label: reg.label });
    reportClientDiagnostic('register', 'Recovered', 'fallback_succeeded');
    reg.form.reset();
    notice('Passkey registered. Your device verification stays on your device.');
    await boot();
  } catch (error) {
    if (error?.passkeyErrorName) reportClientDiagnostic('register', error.passkeyErrorName, 'fallback_failed', error.passkeyElapsedMs);
    if (error?.passkeyErrorName !== 'NotAllowedError' || performance.now() >= reg.expiresAtMs) clearPendingRegister();
    noticeError(error);
  } finally { btn.disabled = false; }
});
let pendingTrialReg = null;
function clearPendingTrialReg() {
  pendingTrialReg = null;
  if ($('#trial-passkey-retry')) $('#trial-passkey-retry').hidden = true;
}
async function loadTrialProgrammes() {
  const wrap = $('#trial-programme-field');
  const select = $('#trial-programme-select');
  if (!wrap || !select) return;
  try {
    const res = await api('/trial/programmes');
    const progs = res.programmes || [];
    select.replaceChildren();
    if (!progs.length) {
      wrap.hidden = true;
      select.required = false;
      return;
    }
    const blank = el('option', 'Choose your programme & level…');
    blank.value = '';
    select.append(blank);
    for (const p of progs) {
      const opt = el('option', `${p.level} · ${p.code} — ${p.name}`);
      opt.value = p.id;
      select.append(opt);
    }
    select.required = true;
    wrap.hidden = false;
  } catch {
    wrap.hidden = true;
    select.required = false;
  }
}

bind('#trial-register-form', async form => {
  clearPendingTrialReg();
  const values = formData(form);
  const req = { name: values.name, reference: values.reference };
  if (values.programme_id) req.programme_id = values.programme_id;
  const { challenge_id, options } = await api('/auth/trial-register/options', req);
  const expiresAtMs = performance.now() + 55000;
  notice('Complete the device passkey setup now (under 60 seconds); keep this tab open.', false, true);
  try {
    const credential = await deviceVerify(options, true);
    await api('/auth/register/complete', { challenge_id, credential, label: values.label || '' });
    form.reset();
    notice('Registered and signed in securely.');
    await boot();
  } catch (error) {
    if (error?.passkeyErrorName === 'NotAllowedError' && performance.now() < expiresAtMs && $('#trial-passkey-retry')) {
      pendingTrialReg = { challenge_id, options, label: values.label || '', expiresAtMs, form };
      $('#trial-passkey-retry').hidden = false;
      reportClientDiagnostic('trial_register', 'NotAllowedError', 'fallback_shown', error.passkeyElapsedMs);
      notice('Your browser needs a direct tap to open passkey setup. Select "Continue passkey setup" now.', true, true);
      return;
    }
    if (error?.passkeyErrorName) reportClientDiagnostic('trial_register', error.passkeyErrorName, 'failed', error.passkeyElapsedMs);
    throw error;
  }
});
$('#continue-trial-passkey')?.addEventListener('click', async () => {
  if (!pendingTrialReg) return;
  const reg = pendingTrialReg;
  if (performance.now() >= reg.expiresAtMs) {
    clearPendingTrialReg();
    reportClientDiagnostic('trial_register', 'ChallengeExpired', 'fallback_expired');
    notice('The 60-second registration challenge expired. Tap "Register with passkey" again.', true);
    return;
  }
  const btn = $('#continue-trial-passkey');
  btn.disabled = true;
  try {
    // Synchronous WebAuthn call inside click handler preserves Safari/WebKit transient user activation.
    const credential = await deviceVerify(reg.options, true);
    clearPendingTrialReg();
    await api('/auth/register/complete', { challenge_id: reg.challenge_id, credential, label: reg.label });
    reportClientDiagnostic('trial_register', 'Recovered', 'fallback_succeeded');
    reg.form.reset();
    notice('Registered and signed in securely.');
    await boot();
  } catch (error) {
    if (error?.passkeyErrorName) reportClientDiagnostic('trial_register', error.passkeyErrorName, 'fallback_failed', error.passkeyElapsedMs);
    if (error?.passkeyErrorName !== 'NotAllowedError' || performance.now() >= reg.expiresAtMs) clearPendingTrialReg();
    noticeError(error);
  } finally { btn.disabled = false; }
});
$('#logout').addEventListener('click', async () => {
  try {
    await api('/auth/logout', {});
    forceSignOut('Signed out.');
    notice('Signed out.');
  } catch (error) { noticeError(error); }
});

/* Multi-page URL router */
function parseRoute(pathname, search) {
  const q = new URLSearchParams(search);
  if (pathname === '/' && q.get('view')) {
    const view = q.get('view');
    if (view === 'course' && q.get('offering')) {
      if (q.get('session')) return { redirect: `/sessions/${encodeURIComponent(q.get('session'))}` };
      return { redirect: `/courses/${encodeURIComponent(q.get('offering'))}` };
    }
    if (view === 'existing') return { redirect: '/sessions' };
    if (view === 'admin') return { redirect: '/admin/academics' };
    return { redirect: '/courses' };
  }
  const clean = pathname.length > 1 && pathname.endsWith('/') ? pathname.slice(0, -1) : pathname;
  if (clean === '/') return { page: 'dashboard' };
  if (clean === '/verify') return { page: 'verify' };
  if (clean === '/courses') {
    return {
      page: 'courses',
      query: {
        level: q.get('level') || '',
        programme: q.get('programme') || '',
        semester: q.get('semester') || '',
        scope: q.get('scope') || 'active',
        q: q.get('q') || '',
        offset: Number(q.get('offset')) || 0,
      },
    };
  }
  const courseOverviewMatch = clean.match(/^\/courses\/([^/]+)\/overview$/);
  if (courseOverviewMatch) {
    return {
      page: 'course-overview',
      offeringId: decodeURIComponent(courseOverviewMatch[1]),
      query: {
        status: q.get('status') || 'all',
        q: q.get('q') || '',
        offset: Number(q.get('offset')) || 0,
        session_offset: Number(q.get('session_offset')) || 0,
      },
    };
  }
  const courseMatch = clean.match(/^\/courses\/([^/]+)$/);
  if (courseMatch) return { page: 'course', offeringId: decodeURIComponent(courseMatch[1]), tab: q.get('tab') || 'classes' };
  if (clean === '/sessions') return { page: 'sessions' };
  const sessionMatch = clean.match(/^\/sessions\/([^/]+)$/);
  if (sessionMatch) return { page: 'session', sessionId: decodeURIComponent(sessionMatch[1]) };
  if (clean === '/exports') return { page: 'exports' };
  if (clean === '/account') return { page: 'account', section: q.get('section') || 'sessions' };
  if (clean === '/admin/academics') return { page: 'admin-academics' };
  if (clean === '/admin/boundaries') return { page: 'admin-boundaries' };
  if (clean === '/admin/accounts') return { page: 'admin-accounts', tab: q.get('tab') || 'provision' };
  if (clean === '/admin/audit') return { page: 'admin-audit', category: q.get('category') || 'all' };
  return { page: 'dashboard' };
}

async function navigate(path, { replace = false } = {}) {
  const target = new URL(path, location.origin);
  const full = target.pathname + target.search;
  if (full !== location.pathname + location.search) {
    history[replace ? 'replaceState' : 'pushState']({}, '', full);
  }
  await renderRoute();
}

function isCsvExportHref(href) {
  if (!href || !href.startsWith('/api/v3/')) return false;
  const url = new URL(href, location.origin);
  return (
    url.pathname.endsWith('/register.csv')
    || url.pathname.endsWith('/attendance.csv')
    || (url.pathname === '/api/v3/me/export' && url.searchParams.get('format') === 'csv')
  );
}

function filenameFromDisposition(header, fallback = 'attendance-export.csv') {
  if (!header) return fallback;
  const utf8Match = header.match(/filename\*=UTF-8''([^;\s]+)/i);
  if (utf8Match) {
    try { return decodeURIComponent(utf8Match[1]).replace(/[/\\]/g, '_'); } catch { /* fall through */ }
  }
  const plainMatch = header.match(/filename="?([^";\r\n]+)"?/i);
  if (plainMatch && plainMatch[1]) return plainMatch[1].replace(/[/\\]/g, '_');
  return fallback;
}

function exportFallbackMessage(status, state, retryAfter) {
  if (status === 413 || state === 'EXPORT_TOO_LARGE') {
    return 'Export exceeds the size limit. Request a smaller slice or paginate the export.';
  }
  if (status === 429 || state === 'RETRY_LATER') {
    return retryAfter
      ? `Export rate limit reached. Retry after ${retryAfter} seconds.`
      : 'Export rate limit reached. Retry shortly.';
  }
  if (status === 503 || state === 'EXPORT_BUSY') {
    return retryAfter
      ? `Export service is busy. Retry after ${retryAfter} seconds.`
      : 'Export service is busy. Retry shortly.';
  }
  if (status >= 500) {
    return `Server temporarily unavailable (HTTP ${status}). Retry shortly.`;
  }
  return `Export failed (HTTP ${status}).`;
}

async function downloadExportCsv(href, trigger = null) {
  if (trigger?.dataset.downloading === '1') return;
  const targetUserId = me?.id;
  if (trigger) {
    trigger.dataset.downloading = '1';
    trigger.setAttribute('aria-busy', 'true');
  }
  try {
    const response = await fetch(href, {
      method: 'GET',
      credentials: 'same-origin',
      cache: 'no-store',
    });
    if (!response.ok) {
      let result = {};
      try {
        const contentType = response.headers.get('content-type') || '';
        if (contentType.includes('application/json')) result = await response.json();
        else {
          const text = await response.text();
          try { result = JSON.parse(text); } catch { result = {}; }
        }
      } catch { result = {}; }
      if (response.status === 401 && me !== null) {
        forceSignOut();
        const authError = new Error(result.message || 'Session ended.');
        authError.status = 401;
        authError.state = result.state;
        authError.handledAuth = true;
        throw authError;
      }
      const retryAfter = response.headers.get('retry-after');
      const error = new Error(result.message || exportFallbackMessage(response.status, result.state, retryAfter));
      error.status = response.status;
      error.state = result.state;
      throw error;
    }
    const blob = await response.blob();
    if (!me || me.id !== targetUserId) return;
    const filename = filenameFromDisposition(response.headers.get('content-disposition'), 'attendance-export.csv');
    const url = URL.createObjectURL(blob);
    const tempLink = el('a');
    tempLink.href = url;
    tempLink.download = filename;
    tempLink.hidden = true;
    document.body.append(tempLink);
    try {
      tempLink.click();
    } finally {
      tempLink.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    }
    notice(`Downloaded ${filename}.`);
  } finally {
    if (trigger) {
      delete trigger.dataset.downloading;
      trigger.removeAttribute('aria-busy');
    }
  }
}

document.addEventListener('click', event => {
  const link = event.target.closest?.('a[href]');
  if (!link || !me) return;
  if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) return;
  if (link.target || link.hasAttribute('download')) return;
  const href = link.getAttribute('href');
  if (!href || !href.startsWith('/')) return;
  if (isCsvExportHref(href)) {
    event.preventDefault();
    downloadExportCsv(href, link).catch(noticeError);
    return;
  }
  if (href.startsWith('/api/')) return;
  event.preventDefault();
  navigate(href).catch(noticeError);
});
window.addEventListener('popstate', () => { if (me) renderRoute().catch(noticeError); });

function setBreadcrumb(items) {
  const bar = $('#breadcrumb');
  bar.replaceChildren();
  if (!items || items.length <= 1) {
    bar.hidden = true;
    return;
  }
  items.forEach((item, index) => {
    if (index > 0) bar.append(el('span', '/', 'breadcrumb-sep'));
    if (item.href && index < items.length - 1) {
      const a = el('a', item.label);
      a.href = item.href;
      bar.append(a);
    } else {
      bar.append(el('span', item.label));
    }
  });
  bar.hidden = false;
}

const ICON_PATHS = {
  book: ['M4 5.5A2.5 2.5 0 016.5 3H20v17H6.5A2.5 2.5 0 004 22V5.5z', 'M4 18.5A2.5 2.5 0 016.5 16H20'],
  calendar: ['M4 6h16v14H4z', 'M8 3v4', 'M16 3v4', 'M4 10h16'],
  download: ['M12 4v11', 'M7.5 11.5L12 16l4.5-4.5', 'M5 19h14'],
  key: ['M8 14a4 4 0 100-8 4 4 0 000 8z', 'M11.5 10H21v3', 'M17 10v3'],
  layers: ['M12 3l9 4.5-9 4.5-9-4.5L12 3z', 'M3 12l9 4.5 9-4.5', 'M3 16.5L12 21l9-4.5'],
  map: ['M12 21s-6-5.2-6-10a6 6 0 1112 0c0 4.8-6 10-6 10z', 'M12 13a2 2 0 100-4 2 2 0 000 4z'],
  users: ['M16 19v-1.5a3.5 3.5 0 00-3.5-3.5h-5A3.5 3.5 0 004 17.5V19', 'M10 10a3.5 3.5 0 100-7 3.5 3.5 0 000 7z', 'M20 19v-1.5a3 3 0 00-2.2-2.9', 'M16 3.4a3.2 3.2 0 010 6.2'],
  shield: ['M12 3l7 3v5c0 5-3.2 8.7-7 10-3.8-1.3-7-5-7-10V6l7-3z', 'M9.5 12.2l1.8 1.8 3.5-3.8'],
  history: ['M4 12a8 8 0 108-8c-2.8 0-5.2 1.4-6.6 3.5', 'M4 4v4h4', 'M12 8v4l2.8 1.8'],
};

function uiIcon(name) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('aria-hidden', 'true');
  svg.setAttribute('class', 'ui-icon');
  for (const d of (ICON_PATHS[name] || [])) {
    const p = document.createElementNS('http://www.w3.org/2000/svg', 'path');
    p.setAttribute('d', d);
    svg.append(p);
  }
  return svg;
}

function buildSidebar() {
  const host = $('#sidebar-role-links');
  if (!host || !me) return;
  host.replaceChildren();
  let items = [];
  if (me.role === 'student') {
    items = [
      { href: '/courses', label: 'Courses', icon: 'book', match: p => p === 'courses' || p === 'course' || p === 'course-overview' || p === 'session' },
      { href: '/account', label: 'My account', icon: 'key', match: p => p === 'account' },
    ];
  } else if (me.role === 'professor') {
    items = [
      { href: '/courses', label: 'Teaching', icon: 'book', match: p => p === 'courses' || p === 'course' || p === 'course-overview' || p === 'session' },
      { href: '/exports', label: 'Reports & CSV', icon: 'download', match: p => p === 'exports' },
      { href: '/account', label: 'My account', icon: 'key', match: p => p === 'account' },
    ];
  } else {
    items = [
      { href: '/courses', label: 'Courses', icon: 'book', match: p => p === 'courses' || p === 'course' || p === 'course-overview' || p === 'session' },
      { href: '/admin/academics', label: 'Academic setup', icon: 'layers', match: p => p === 'admin-academics' },
      { href: '/admin/boundaries', label: 'Campus boundaries', icon: 'map', match: p => p === 'admin-boundaries' },
      { href: '/admin/accounts', label: 'Accounts & access', icon: 'users', match: p => p === 'admin-accounts' },
      { href: '/admin/audit', label: 'Audit log', icon: 'shield', match: p => p === 'admin-audit' },
      { href: '/sessions', label: 'Unlinked sessions', icon: 'history', match: p => p === 'sessions' },
      { href: '/exports', label: 'Reports & CSV', icon: 'download', match: p => p === 'exports' },
      { href: '/account', label: 'My account', icon: 'key', match: p => p === 'account' },
    ];
  }
  for (const item of items) {
    const a = el('a', undefined, 'rail-link');
    a.href = item.href;
    a.dataset.railHref = item.href;
    a._match = item.match;
    a.append(uiIcon(item.icon), el('span', item.label));
    host.append(a);
  }
}

function updateSidebarActive() {
  const isHome = currentRoute.page === 'dashboard';
  $('#nav-home')?.classList.toggle('active', isHome);
  for (const link of document.querySelectorAll('#sidebar-role-links .rail-link')) {
    link.classList.toggle('active', Boolean(link._match?.(currentRoute.page)));
  }
  $('#app-sidebar')?.classList.remove('nav-open');
  if ($('#sidebar-toggle')) $('#sidebar-toggle').setAttribute('aria-expanded', 'false');
}

$('#sidebar-toggle')?.addEventListener('click', () => {
  const open = $('#app-sidebar').classList.toggle('nav-open');
  $('#sidebar-toggle').setAttribute('aria-expanded', String(open));
});

function setHeader(eyebrow, title, breadcrumbs = null) {
  $('#workspace-eyebrow').textContent = eyebrow;
  $('#workspace-title').textContent = title;
  updateSidebarActive();
  setBreadcrumb(breadcrumbs);
}

function hideAllViews() {
  stopCamera();
  hideQR();
  for (const id of [
    '#page-dashboard', '#academic-panel', '#sessions-view', '#student-session-view',
    '#session-detail', '#page-admin-boundaries', '#page-admin-accounts',
    '#page-admin-audit', '#page-exports', '#page-account',
  ]) {
    const node = $(id);
    if (node) node.hidden = true;
  }
  $('#session-pagination')?.remove();
}

function makeDashTile(iconName, category, title, description, buttons) {
  const card = el('article', undefined, 'dash-card');
  const top = el('div');
  const head = el('div', undefined, 'dash-card-head');
  head.append(uiIcon(iconName), el('span', category, 'block-tag'));
  top.append(head, el('h3', title), el('p', description));
  const actions = el('div', undefined, 'actions');
  for (const btn of buttons) {
    const a = el('a', btn.label, `button-link${btn.quiet ? ' quiet' : ''}`);
    a.href = btn.href;
    actions.append(a);
  }
  card.append(top, actions);
  return card;
}

async function refreshStudentDashboardLive(ticket = routeGeneration) {
  const data = await api('/sessions?scope=active&limit=25&offset=0');
  if (ticket !== routeGeneration || !me || me.role !== 'student' || currentRoute.page !== 'dashboard') return;
  const slot = $('#dashboard-live-slot');
  if (!slot) return;
  const live = (data.sessions || []).filter(s => !s.cancelled && s.windows.some(w => w.open));
  slot.replaceChildren();
  if (!live.length) return;
  const liveCard = el('article', undefined, 'card live-card');
  liveCard.append(el('span', 'LIVE NOW', 'block-tag'), el('h3', 'Open attendance checkpoints'));
  for (const s of live) {
    const openWindows = s.windows.filter(w => w.open);
    const doneStages = s.attendance?.checkpoints || [];
    const unverifiedOpen = openWindows.filter(w => !doneStages.includes(w.stage));
    const verifiedOpen = openWindows.filter(w => doneStages.includes(w.stage));
    const row = el('div', undefined, 'roster-entry');
    const left = el('div', undefined, 'roster-row-meta');
    const prefix = s.course ? `${s.course.code} (${s.course.section}) · ` : '';
    left.append(el('span', `${prefix}${s.held_on ? s.held_on + ' · ' : ''}${s.title}`));
    if (unverifiedOpen.length) {
      left.append(el('span', `${unverifiedOpen.map(w => w.stage).join(' / ')} open · Scan now`, 'badge pending'));
    } else if (verifiedOpen.length) {
      left.append(el('span', `${verifiedOpen.map(w => w.stage).join(' / ')} verified`, 'badge'));
    }
    const link = el('a', unverifiedOpen.length ? 'Open session & verify' : 'View session', unverifiedOpen.length ? 'button-link' : 'button-link quiet');
    link.href = `/sessions/${encodeURIComponent(s.id)}`;
    row.append(left, link);
    liveCard.append(row);
  }
  slot.append(liveCard);
}

async function renderDashboard(ticket) {
  const container = $('#page-dashboard');
  container.replaceChildren();
  const grid = el('div', undefined, 'dash-grid');
  if (me.role === 'student') {
    setHeader('STUDENT WORKSPACE', `Welcome, ${me.name}`);
    grid.append(
      makeDashTile('book', 'Courses', 'My courses', 'Open an enrolled course and its class session to verify attendance, view history, or request review.', [
        { label: 'Open my courses', href: '/courses' },
      ]),
      makeDashTile('key', 'Security & Data', 'My passkeys & data', 'Inspect your registered passkeys and download categorized CSV or JSON attendance exports.', [
        { label: 'Passkeys & data export', href: '/account', quiet: true },
      ]),
    );
    const liveSlot = el('div');
    liveSlot.id = 'dashboard-live-slot';
    liveSlot.setAttribute('aria-live', 'polite');
    container.append(liveSlot, grid);
    container.hidden = false;
    try {
      await refreshStudentDashboardLive(ticket);
    } catch { /* Non-fatal dashboard live check */ }
    if (ticket === routeGeneration) updatePolling(false);
    return;
  } else if (me.role === 'professor') {
    setHeader('FACULTY WORKSPACE', `Welcome, ${me.name}`);
    grid.append(
      makeDashTile('book', 'Teaching', 'My teaching', 'Select a course to create class sessions, open START/END checkpoints, display projector QR codes, and manage rosters.', [
        { label: 'Open my teaching', href: '/courses' },
      ]),
      makeDashTile('download', 'Reports', 'Reports & CSV exports', 'Download formula-safe attendance sheets by course register or class session.', [
        { label: 'Open exports', href: '/exports', quiet: true },
      ]),
      makeDashTile('key', 'Account', 'My passkeys & data', 'Inspect your enrolled passkeys and personal data export.', [
        { label: 'Passkeys & data', href: '/account', quiet: true },
      ]),
    );
  } else {
    setHeader('ADMINISTRATION', `Welcome, ${me.name}`);
    grid.append(
      makeDashTile('book', 'Courses', 'Courses & offerings', 'Browse semester offerings, course rosters, teaching teams, and registers.', [
        { label: 'Open courses', href: '/courses' },
      ]),
      makeDashTile('layers', 'Academics', 'Academic setup', 'Create, rename, or archive semesters, catalogue courses, and semester offerings.', [
        { label: 'Open academic setup', href: '/admin/academics' },
      ]),
      makeDashTile('map', 'Geofence', 'Campus boundaries', 'Review active zones, save circle or polygon versions, and test location.', [
        { label: 'Manage boundaries', href: '/admin/boundaries' },
      ]),
      makeDashTile('users', 'Directory', 'Accounts & access', 'Provision single or bulk CSV accounts, recover passkeys, and manage status.', [
        { label: 'Manage accounts', href: '/admin/accounts' },
      ]),
      makeDashTile('shield', 'Oversight', 'Audit log & integrations', 'Inspect categorized audit trails by event type and view OIDC/LTI 1.3 status.', [
        { label: 'Open audit log', href: '/admin/audit', quiet: true },
      ]),
      makeDashTile('history', 'Records', 'Historical sessions, exports & account', 'Map unlinked sessions to courses, download CSV reports, or inspect your passkeys.', [
        { label: 'Historical sessions', href: '/sessions', quiet: true },
        { label: 'Exports', href: '/exports', quiet: true },
        { label: 'My account', href: '/account', quiet: true },
      ]),
    );
  }
  container.append(grid);
  container.hidden = false;
}

async function renderRoute() {
  if (!me) return;
  const ticket = ++routeGeneration;
  const parsed = parseRoute(location.pathname, location.search);
  if (parsed.redirect) {
    history.replaceState({}, '', parsed.redirect);
    return renderRoute();
  }
  currentRoute = parsed;

  if (parsed.page.startsWith('admin-') && me.role !== 'admin') {
    notice('Administrator access is required for that page.', true);
    return navigate('/', { replace: true });
  }
  if (parsed.page === 'exports' && me.role === 'student') {
    notice('Staff access is required for course and session reports.', true);
    return navigate('/', { replace: true });
  }
  if (parsed.page === 'verify' && me.role !== 'student') {
    notice('Checkpoint scanning is for student accounts.', true);
    return navigate('/', { replace: true });
  }

  hideAllViews();
  selected = null;
  currentSessionMeta = null;
  currentSessionSummary = null;
  courseContext = null;
  courseFilter = null;

  if (parsed.page === 'dashboard') {
    await renderDashboard(ticket);
    return;
  }
  if (parsed.page === 'verify') {
    notice('Select a course and its class session to verify attendance.');
    return navigate('/courses', { replace: true });
  }
  if (parsed.page === 'courses') {
    const label = me.role === 'professor' ? 'My teaching' : me.role === 'admin' ? 'Courses & offerings' : 'My courses';
    setHeader('COURSES', label, [{ label: 'Dashboard', href: '/' }, { label }]);
    $('#academic-panel').hidden = false;
    await academic.renderCourses(parsed.query);
    return;
  }
  if (parsed.page === 'course') {
    const label = me.role === 'professor' ? 'My teaching' : me.role === 'admin' ? 'Courses' : 'My courses';
    setHeader('COURSE', 'Loading course…', [{ label: 'Dashboard', href: '/' }, { label, href: '/courses' }, { label: 'Course' }]);
    $('#academic-panel').hidden = false;
    await academic.renderCourse(parsed.offeringId, parsed.tab);
    return;
  }
  if (parsed.page === 'course-overview') {
    const label = me.role === 'professor' ? 'My teaching' : me.role === 'admin' ? 'Courses' : 'My courses';
    setHeader('COURSE OVERVIEW', 'Loading overview…', [{ label: 'Dashboard', href: '/' }, { label, href: '/courses' }, { label: 'Course overview' }]);
    $('#academic-panel').hidden = false;
    await academic.renderCourseOverview(parsed.offeringId, parsed.query);
    return;
  }
  if (parsed.page === 'sessions') {
    setHeader('HISTORICAL SESSIONS', 'Historical unassigned sessions', [{ label: 'Dashboard', href: '/' }, { label: 'Historical sessions' }]);
    courseFilter = 'none';
    sessionOffset = 0;
    $('#session-search').value = '';
    $('#session-scope').value = 'active';
    await configureSessionForm(null);
    if (ticket !== routeGeneration) return;
    $('#sessions-view').hidden = false;
    await refresh();
    return;
  }
  if (parsed.page === 'session') {
    setHeader('CLASS SESSION', 'Loading session…', [{ label: 'Dashboard', href: '/' }, { label: 'Session' }]);
    if (me.role === 'student') {
      await showStudentSession(parsed.sessionId);
      if (ticket === routeGeneration) updatePolling(false);
    } else {
      await showSession(parsed.sessionId);
    }
    return;
  }
  if (parsed.page === 'admin-academics') {
    setHeader('ADMINISTRATION', 'Academic setup', [{ label: 'Dashboard', href: '/' }, { label: 'Academic setup' }]);
    $('#academic-panel').hidden = false;
    await academic.renderAdminAcademics();
    return;
  }
  if (parsed.page === 'admin-boundaries') {
    setHeader('ADMINISTRATION', 'Campus boundaries', [{ label: 'Dashboard', href: '/' }, { label: 'Campus boundaries' }]);
    $('#page-admin-boundaries').hidden = false;
    await loadBoundariesPage();
    return;
  }
  if (parsed.page === 'admin-accounts') {
    setHeader('ADMINISTRATION', 'Accounts & access', [{ label: 'Dashboard', href: '/' }, { label: 'Accounts & access' }]);
    $('#page-admin-accounts').hidden = false;
    await loadAccountsPage(parsed.tab);
    return;
  }
  if (parsed.page === 'admin-audit') {
    setHeader('ADMINISTRATION', 'Audit log & integrations', [{ label: 'Dashboard', href: '/' }, { label: 'Audit log' }]);
    $('#page-admin-audit').hidden = false;
    await loadAuditPage(parsed.category);
    return;
  }
  if (parsed.page === 'exports') {
    setHeader('REPORTS', 'Categorized CSV exports', [{ label: 'Dashboard', href: '/' }, { label: 'Reports & exports' }]);
    $('#page-exports').hidden = false;
    await renderStaffExportsPage(ticket);
    return;
  }
  if (parsed.page === 'account') {
    setHeader('ACCOUNT', 'My passkeys & data export', [{ label: 'Dashboard', href: '/' }, { label: 'My account' }]);
    $('#page-account').hidden = false;
    await loadAccountPage(parsed.section);
  }
}

async function onOverviewReady(offering) {
  courseContext = offering;
  const courseListLabel = me.role === 'professor' ? 'My teaching' : me.role === 'admin' ? 'Courses' : 'My courses';
  setHeader('COURSE OVERVIEW', `${offering.code} · ${offering.title}`, [
    { label: 'Dashboard', href: '/' },
    { label: courseListLabel, href: '/courses' },
    { label: `${offering.code} (${offering.section})`, href: `/courses/${encodeURIComponent(offering.id)}` },
    { label: 'Course overview' },
  ]);
}

async function onCourseReady(offering, tab) {
  courseContext = offering;
  const courseListLabel = me.role === 'professor' ? 'My teaching' : me.role === 'admin' ? 'Courses' : 'My courses';
  setHeader('COURSE', `${offering.code} · ${offering.title}`, [
    { label: 'Dashboard', href: '/' },
    { label: courseListLabel, href: '/courses' },
    { label: `${offering.code} (${offering.section})` },
  ]);
  if (tab === 'classes') {
    courseFilter = offering.id;
    sessionOffset = 0;
    $('#session-search').value = '';
    $('#session-scope').value = 'active';
    await configureSessionForm(offering);
    $('#sessions-view').hidden = false;
    await refresh();
  } else {
    courseFilter = null;
    $('#sessions-view').hidden = true;
    $('#session-pagination')?.remove();
  }
}

async function configureSessionForm(offering) {
  const canCreate = me.role !== 'student' && (!offering || (offering.can_manage && !offering.archived));
  const form = $('#session-form');
  const directCard = $('#professor-tools');
  const legacyWrap = $('#standalone-create-wrap');
  const legacySlot = $('#standalone-create-slot');
  if (offering) {
    // Course-scoped class creation is prominent directly inside the course page.
    directCard.append(form);
    directCard.hidden = !canCreate;
    legacyWrap.hidden = true;
    legacyWrap.open = false;
  } else {
    // Legacy unlinked session creation is tucked inside a collapsed drawer on /sessions.
    directCard.hidden = true;
    legacyWrap.hidden = !canCreate;
    legacyWrap.open = false;
    if (canCreate) legacySlot.append(form);
  }
  $('#professor-field').hidden = me.role !== 'admin' || Boolean(offering);
  if (me.role === 'admin' && !offering) {
    await loadAccountChoice('#professor-select', 'professor');
  }
  let dateField = $('#class-date');
  if (!dateField) {
    dateField = el('input');
    dateField.id = 'class-date';
    dateField.name = 'held_on';
    dateField.type = 'date';
    $('#session-form').prepend(field('Class date', dateField));
  }
  dateField.parentElement.hidden = !offering;
  dateField.required = Boolean(offering);
  if (offering) {
    dateField.min = offering.starts_on;
    dateField.max = offering.ends_on;
    const today = new Date();
    const localDate = `${today.getFullYear()}-${String(today.getMonth() + 1).padStart(2, '0')}-${String(today.getDate()).padStart(2, '0')}`;
    dateField.value = localDate >= dateField.min && localDate <= dateField.max ? localDate : dateField.min;
  }
}

/* Camera & Student Checkpoint Verification */
let cameraStarting = false, cameraStartToken = 0, studentCanOpenCamera = true;
function stopCamera() {
  cameraStartToken++;
  if (scanner) { scanner.destroy(); scanner = null; }
  if ($('#camera-stage')) $('#camera-stage').hidden = true;
  $('#stop-camera').hidden = true;
}
async function openQrScanner(token) {
  $('#camera-stage').hidden = false;
  $('#stop-camera').hidden = false;
  const instance = new QrScanner($('#camera-view'), result => { if (!processing) verifyCheckpoint(result.data); },
    { returnDetailedScanResult: true, preferredCamera: 'environment', maxScansPerSecond: 10 });
  scanner = instance;
  try {
    await instance.start();
  } catch (err) {
    if (scanner === instance) scanner = null;
    try { instance.destroy(); } catch { /* Ignore cleanup failure on aborted camera stream. */ }
    throw err;
  }
  if (token !== cameraStartToken) {
    if (scanner === instance) scanner = null;
    try { instance.destroy(); } catch { /* Ignore cleanup failure on cancelled startup. */ }
    return false;
  }
  return true;
}
$('#stop-camera').addEventListener('click', stopCamera);
$('#camera').addEventListener('click', async () => {
  if (cameraStarting || processing) return;
  const camBtn = $('#camera');
  cameraStarting = true;
  camBtn.disabled = true;
  try {
    stopCamera();
    const token = ++cameraStartToken;
    if (!navigator.mediaDevices?.getUserMedia) {
      throw Object.assign(
        new Error('Camera access requires Safari on iPhone or Chrome on Android over HTTPS. Open this link in your main browser or ask your instructor for in-person verification.'),
        { name: 'UnsupportedBrowserError' },
      );
    }
    try {
      await openQrScanner(token);
    } catch (firstError) {
      if (firstError?.name !== 'AbortError' || token !== cameraStartToken) throw firstError;
      await new Promise(resolve => setTimeout(resolve, 250));
      if (token !== cameraStartToken) return;
      if (await openQrScanner(token)) {
        reportClientDiagnostic('camera_open', 'Recovered', 'abort_retry_succeeded');
      }
    }
  } catch (error) {
    stopCamera();
    const errName = error?.name || '';
    reportClientDiagnostic('camera_open', errName || 'QrScannerError', 'start_failed');
    const msg = (errName === 'UnsupportedBrowserError')
      ? error.message
      : (errName === 'NotAllowedError' || errName === 'PermissionDeniedError')
        ? 'Camera permission was denied. Allow camera access in your browser settings or ask your instructor for in-person verification.'
        : (errName === 'NotFoundError' || errName === 'DevicesNotFoundError')
          ? 'No camera was detected on this device. Ask your instructor for in-person verification.'
          : `Camera unavailable: ${error.message || error}`;
    notice(msg, true, true);
  } finally {
    cameraStarting = false;
    if (camBtn && !camBtn.hidden) camBtn.disabled = !studentCanOpenCamera;
  }
});

function requestPosition(options) {
  return new Promise((resolve, reject) => {
    navigator.geolocation.getCurrentPosition(
      position => resolve({ latitude: position.coords.latitude, longitude: position.coords.longitude, accuracy_m: position.coords.accuracy }),
      reject,
      options,
    );
  });
}
async function locationSample({ reportTelemetry = false } = {}) {
  if (!navigator.geolocation) {
    if (reportTelemetry) reportClientDiagnostic('geolocation', 'Unsupported', 'no_geolocation_api');
    throw new Error('Location is not available in this browser.');
  }
  const geoEnv = { userAgent: navigator.userAgent || '', hasTouch: (navigator.maxTouchPoints || 0) > 1 };
  const started = performance.now();
  try {
    return await requestPosition({ enableHighAccuracy: true, maximumAge: 0, timeout: 12000 });
  } catch (error) {
    const firstElapsed = performance.now() - started;
    if (error?.code === 2 || error?.code === 3) {
      const fallbackStarted = performance.now();
      try {
        const sample = await requestPosition({ enableHighAccuracy: false, maximumAge: 0, timeout: 10000 });
        if (reportTelemetry) {
          reportClientDiagnostic('geolocation', `PositionError:${error.code}`, 'network_fallback_ok', performance.now() - started);
        }
        return sample;
      } catch (fallbackError) {
        const fallbackElapsed = performance.now() - fallbackStarted;
        if (reportTelemetry) {
          reportClientDiagnostic('geolocation', `PositionError:${fallbackError?.code || error.code}`, 'network_fallback_failed', performance.now() - started);
        }
        throw new Error(`${locationFailure(fallbackError, { ...geoEnv, elapsedMs: fallbackElapsed })} No absence was created.`);
      }
    }
    if (reportTelemetry) {
      reportClientDiagnostic('geolocation', `PositionError:${error?.code || 0}`, 'failed', firstElapsed);
    }
    throw new Error(`${locationFailure(error, { ...geoEnv, elapsedMs: firstElapsed })} No absence was created.`);
  }
}
function attendanceLabel(result) {
  if (result.state) return `${result.state.replaceAll('_', ' ')}${result.timing ? ' · ' + result.timing.replaceAll('_', ' ') : ''}`;
  if (result.checkpoints.includes('END')) return 'End verified · awaiting start-window resolution';
  if (result.checkpoints.includes('START')) return 'Start verified · end verification required';
  return 'No checkpoint verified yet';
}
function clearPendingAttempt() {
  pendingAttempt = null;
  const cont = $('#continue-verify'); if (cont) cont.hidden = true;
  const cancel = $('#cancel-attempt'); if (cancel) cancel.hidden = true;
}
async function submitCompletion(submission) {
  $('#attempt-status').textContent = 'Confirming checkpoint…';
  const result = await api(`/attempts/${submission.attemptId}/complete`, {
    credential: submission.credential,
    location: submission.location,
  });
  lastSubmission = null;
  clearPendingAttempt();
  $('#retry-submit').hidden = true;
  const message = checkpointLocationFeedback(result.message, result.state, submission.reportedAccuracy);
  notice(message || attendanceLabel(result.attendance), Boolean(message), Boolean(message));
  $('#attempt-status').textContent = message ? `${message} ${attendanceLabel(result.attendance)}` : attendanceLabel(result.attendance);
  reveal('#attempt-status');
  if (me?.role === 'student' && currentRoute.page === 'session' && selected) {
    await showStudentSession(selected, { preserveStatus: true });
  }
}
async function finishWithCredential(attempt, credential) {
  let reportedAccuracy, reachingComplete = false;
  try {
    const location = await locationSample({ reportTelemetry: true });
    reportedAccuracy = location.accuracy_m;
    lastSubmission = { attemptId: attempt.attempt_id, credential, location, reportedAccuracy, deadline: attempt.deadline };
    reachingComplete = true;
    await submitCompletion(lastSubmission);
  } catch (error) {
    await handleAttemptError(error, attempt, false, reachingComplete, reportedAccuracy);
  }
}
async function handleAttemptError(error, attempt, allowGestureRetry, reachingComplete = false, reportedAccuracy = undefined) {
  if (error?.handledAuth) return;
  const message = checkpointLocationFeedback(error.message, error.state, reportedAccuracy);
  const canRetryGesture = allowGestureRetry && attempt && error.passkeyErrorName === 'NotAllowedError'
    && performance.now() < attempt._localDeadlineMs;
  if (canRetryGesture) {
    pendingAttempt = attempt;
    reportClientDiagnostic('checkpoint_passkey', 'NotAllowedError', 'fallback_shown', error.passkeyElapsedMs);
    notice(message, true);
    $('#attempt-status').textContent = `${message} Your scan is still accepted under the original 60-second limit — tap Continue passkey verification to prompt your device again, or cancel to record it for review.`;
    $('#continue-verify').hidden = false;
    $('#cancel-attempt').hidden = false;
    reveal('#attempt-status');
    return;
  }
  if (error?.passkeyErrorName) {
    reportClientDiagnostic('checkpoint_passkey', error.passkeyErrorName, 'failed', error.passkeyElapsedMs);
  }
  clearPendingAttempt();
  if (error?.state === 'ALREADY_VERIFIED') {
    lastSubmission = null;
    $('#retry-submit').hidden = true;
    notice(message);
    $('#attempt-status').textContent = message;
    reveal('#attempt-status');
    if (me?.role === 'student' && currentRoute.page === 'session' && selected) {
      await showStudentSession(selected, { preserveStatus: true });
    }
    return;
  }
  const retryable = reachingComplete && (!error.status || error.status === 429 || error.status >= 500);
  notice(message, true);
  if (retryable && lastSubmission) {
    $('#attempt-status').textContent = `${message} Your accepted scan is still open — click Retry verification submission or Check submitted result before the 60-second limit.`;
    $('#retry-submit').hidden = false;
    $('#retry-result').hidden = false;
  } else {
    lastSubmission = null;
    $('#retry-submit').hidden = true;
    $('#attempt-status').textContent = `${message} Verification incomplete. Rescan an open checkpoint or request review.`;
    if (lastAttempt) {
      $('#retry-result').hidden = false;
      try { await api(`/attempts/${lastAttempt}/failure`, {}); } catch { /* Result lookup handles uncertain network response. */ }
    }
  }
  reveal('#attempt-status');
}
async function verifyCheckpoint(payload) {
  if (processing) return;
  let attempt = null;
  processing = true;
  lastAttempt = null;
  lastSubmission = null;
  clearPendingAttempt();
  stopCamera();
  $('#retry-result').hidden = true;
  $('#retry-submit').hidden = true;
  try {
    if (!payload.startsWith('SAT3:')) throw new Error('This is not an attendance QR.');
    $('#attempt-status').textContent = 'Submitting scan…';
    const redeemBody = { qr: payload };
    if (selected) redeemBody.expected_session_id = selected;
    attempt = await api('/attempts', redeemBody);
    const remainingMs = Number.isFinite(attempt.deadline) && Number.isFinite(attempt.server_time)
      ? Math.max(0, (attempt.deadline - attempt.server_time) * 1000) : 60000;
    attempt._localDeadlineMs = performance.now() + remainingMs;
    lastAttempt = attempt.attempt_id;
    $('#attempt-status').textContent = `${attempt.session_title} | ${attempt.stage} scan accepted. Complete device and location verification now (under 60 seconds).`;
    reveal('#attempt-status');
    const credential = await deviceVerify(attempt.options);
    await finishWithCredential(attempt, credential);
  } catch (error) {
    await handleAttemptError(error, attempt, true, false, undefined);
  } finally { processing = false; }
}
$('#continue-verify')?.addEventListener('click', async () => {
  if (!pendingAttempt || processing) return;
  const attempt = pendingAttempt;
  processing = true;
  $('#continue-verify').disabled = true;
  try {
    // Synchronous call inside user click handler preserves transient user activation on Safari/WebKit.
    const credential = await deviceVerify(attempt.options);
    clearPendingAttempt();
    reportClientDiagnostic('checkpoint_passkey', 'Recovered', 'fallback_succeeded');
    await finishWithCredential(attempt, credential);
  } catch (error) {
    await handleAttemptError(error, attempt, true, false, undefined);
  } finally { processing = false; $('#continue-verify').disabled = false; }
});
$('#cancel-attempt')?.addEventListener('click', async () => {
  if (!pendingAttempt || processing) return;
  const attemptId = pendingAttempt.attempt_id;
  processing = true;
  clearPendingAttempt();
  try {
    await api(`/attempts/${attemptId}/failure`, {});
    notice('Verification cancelled and recorded for review. No absence was created.', true);
    $('#attempt-status').textContent = 'Verification cancelled and recorded for review. Rescan an open checkpoint or request review.';
    $('#retry-result').hidden = false;
  } catch (error) { noticeError(error); }
  finally { processing = false; }
});
$('#retry-submit').addEventListener('click', async () => {
  if (!lastSubmission || processing) return;
  processing = true;
  $('#retry-submit').disabled = true;
  try { await submitCompletion(lastSubmission); }
  catch (error) {
    if (error?.handledAuth) return;
    const retryable = !error.status || error.status === 429 || error.status >= 500;
    const message = checkpointLocationFeedback(error.message, error.state, lastSubmission?.reportedAccuracy);
    notice(message, true);
    $('#attempt-status').textContent = retryable
      ? `${message} Retry submission again or check the submitted result.`
      : `${message} Verification incomplete. Rescan an open checkpoint or request review.`;
    if (!retryable) { lastSubmission = null; $('#retry-submit').hidden = true; }
  } finally { processing = false; $('#retry-submit').disabled = false; }
});
$('#retry-result').addEventListener('click', async () => {
  try {
    const result = await api(`/attempts/${lastAttempt}`);
    notice(`${result.status}: ${attendanceLabel(result.attendance)}`);
    if (result.status !== 'OPEN') { lastSubmission = null; $('#retry-submit').hidden = true; }
  } catch (error) { noticeError(error); }
});

/* Admin: Campus Boundaries page (Active read-only summary + clear-after-save form) */
function toggleBoundaryShape() {
  const shape = $('#boundary-shape')?.value || 'circle';
  const isPoly = shape === 'polygon';
  $('#polygon-fields').hidden = !isPoly;
  for (const name of ['latitude', 'longitude', 'radius_m']) {
    const input = $('#boundary-form')?.elements[name];
    if (input) { input.required = !isPoly; input.parentElement.hidden = isPoly; }
  }
}
$('#boundary-shape')?.addEventListener('change', toggleBoundaryShape);
$('#clear-boundary-form')?.addEventListener('click', () => {
  const form = $('#boundary-form');
  form.reset();
  form.elements.zone_key.value = 'campus';
  $('#boundary-shape').value = 'circle';
  $('#boundary-advanced').open = false;
  toggleBoundaryShape();
  if ($('#boundary-diagnostic')) $('#boundary-diagnostic').textContent = '';
  notice('Boundary form cleared.');
});
$('#load-active-boundary')?.addEventListener('click', () => {
  if (!activeBoundary) return;
  const form = $('#boundary-form');
  form.elements.label.value = activeBoundary.label || '';
  form.elements.zone_key.value = activeBoundary.zone_key || 'campus';
  $('#boundary-shape').value = activeBoundary.shape || 'circle';
  form.elements.accuracy_limit_m.value = activeBoundary.accuracy_limit_m ?? '';
  if (activeBoundary.shape === 'polygon') {
    $('#boundary-polygon').value = activeBoundary.polygon ? JSON.stringify(activeBoundary.polygon) : '';
    $('#boundary-advanced').open = true;
  } else {
    form.elements.latitude.value = activeBoundary.latitude ?? '';
    form.elements.longitude.value = activeBoundary.longitude ?? '';
    form.elements.radius_m.value = activeBoundary.radius_m ?? '';
    $('#boundary-advanced').open = Boolean(activeBoundary.zone_key && activeBoundary.zone_key !== 'campus');
  }
  toggleBoundaryShape();
  notice('Loaded active boundary values into the form for editing.');
});

function renderActiveBoundarySummary() {
  const summary = $('#active-boundary-summary');
  const zonesBox = $('#boundary-zones-table');
  const loadBtn = $('#load-active-boundary');
  summary.replaceChildren();
  zonesBox.replaceChildren();
  if (!activeBoundary) {
    summary.append(el('p', 'No campus boundary has been configured yet. Save a boundary version below before students verify attendance.'));
    loadBtn.hidden = true;
    return;
  }
  loadBtn.hidden = false;
  const kv = el('div', undefined, 'kv-grid');
  const items = [
    ['Label', activeBoundary.label],
    ['Zone key', activeBoundary.zone_key || 'campus'],
    ['Shape', activeBoundary.shape || 'circle'],
    ['Max uncertainty', `${activeBoundary.accuracy_limit_m} m`],
  ];
  if (activeBoundary.shape === 'polygon') {
    items.push(['Polygon vertices', `${activeBoundary.polygon?.length || 0} points`]);
  } else {
    items.push(['Centre', `${activeBoundary.latitude}, ${activeBoundary.longitude}`], ['Radius', `${activeBoundary.radius_m} m`]);
  }
  for (const [k, v] of items) {
    const cell = el('div', undefined, 'kv-item');
    cell.append(el('span', k, 'kv-label'), el('span', String(v), 'kv-value'));
    kv.append(cell);
  }
  summary.append(kv);

  if (activeZones.length) {
    const table = el('table');
    const head = el('tr');
    for (const h of ['Zone key', 'Label', 'Shape', 'Radius / Points', 'Max uncertainty']) head.append(el('th', h));
    table.append(head);
    for (const z of activeZones) {
      const tr = el('tr');
      tr.append(
        el('td', z.zone_key),
        el('td', z.label),
        el('td', z.shape),
        el('td', z.shape === 'polygon' ? `${z.polygon?.length || 0} pts` : `${z.radius_m} m`),
        el('td', `${z.accuracy_limit_m} m`),
      );
      table.append(tr);
    }
    const wrap = el('div', undefined, 'table-wrap');
    wrap.append(table);
    zonesBox.append(wrap);
  }
}

function setupBoundaryDiagnostic() {
  if ($('#boundary-diagnostic')) return;
  const host = $('#boundary-diagnostic-wrap');
  const output = el('p');
  output.id = 'boundary-diagnostic';
  output.setAttribute('role', 'status');
  const button = action('Check this boundary on this device', async () => {
    const form = $('#boundary-form');
    const raw = formData(form);
    const hasAnyFormCircle = raw.latitude !== '' || raw.longitude !== '' || raw.radius_m !== '' || raw.accuracy_limit_m !== '';
    let target, sourceLabel;
    if (hasAnyFormCircle) {
      if (!form.reportValidity()) return;
      target = {
        latitude: Number(raw.latitude),
        longitude: Number(raw.longitude),
        radius_m: Number(raw.radius_m),
        accuracy_limit_m: Number(raw.accuracy_limit_m),
      };
      sourceLabel = 'entered form values';
    } else if (activeBoundary && activeBoundary.shape !== 'polygon') {
      target = {
        latitude: Number(activeBoundary.latitude),
        longitude: Number(activeBoundary.longitude),
        radius_m: Number(activeBoundary.radius_m),
        accuracy_limit_m: Number(activeBoundary.accuracy_limit_m),
      };
      sourceLabel = `active saved boundary (${activeBoundary.label})`;
    } else {
      notice('Enter circle coordinates in the form or save an active circle boundary first.', true);
      return;
    }
    output.textContent = `Requesting one location sample on this device (${sourceLabel})…`;
    try { output.textContent = boundaryDiagnostic(await locationSample(), target); }
    catch (error) { output.textContent = error.message; }
  }, 'quiet');
  const help = el('p', 'One-time diagnostic on this device using the entered form values (or the active saved circle boundary if the form is blank). It does not save the boundary, store location, or mark attendance.');
  const divider = el('details');
  divider.open = true;
  divider.append(el('summary', 'Local device location diagnostic'));
  const body = el('div', undefined, 'details-body stack');
  body.append(help, el('div', undefined, 'actions'), output);
  body.querySelector('.actions').append(button);
  divider.append(body);
  host.append(divider);
  $('#boundary-form').addEventListener('input', () => {
    output.textContent = 'Boundary form changed. Run the diagnostic again.';
  });
}

async function loadBoundariesPage() {
  setupBoundaryDiagnostic();
  toggleBoundaryShape();
  const { boundary, zones } = await api('/boundary');
  activeBoundary = boundary || null;
  activeZones = zones || [];
  renderActiveBoundarySummary();
}

bind('#boundary-form', async form => {
  const raw = formData(form);
  const payload = {
    label: raw.label,
    zone_key: raw.zone_key || 'campus',
    shape: raw.shape || 'circle',
    accuracy_limit_m: Number(raw.accuracy_limit_m),
  };
  if (payload.shape === 'polygon') {
    try { payload.polygon = JSON.parse(raw.polygon); }
    catch { throw new Error('Polygon must be valid JSON coordinates: [[lat, lon], ...].'); }
  } else {
    payload.latitude = Number(raw.latitude);
    payload.longitude = Number(raw.longitude);
    payload.radius_m = Number(raw.radius_m);
  }
  await api('/boundary', payload);
  form.reset();
  form.elements.zone_key.value = 'campus';
  $('#boundary-shape').value = 'circle';
  $('#boundary-advanced').open = false;
  toggleBoundaryShape();
  if ($('#boundary-diagnostic')) $('#boundary-diagnostic').textContent = '';
  notice('Boundary version saved. Form cleared; accepted attempts retain their previous boundary.');
  await loadBoundariesPage();
});

/* Admin: Accounts & Access page (3 clean sub-tabs) */
$('#accounts-tabs')?.addEventListener('click', event => {
  const btn = event.target.closest('[data-accounts-tab]');
  if (!btn) return;
  navigate(`/admin/accounts?tab=${encodeURIComponent(btn.dataset.accountsTab)}`).catch(noticeError);
});

async function loadAccountChoice(selector, role, append = false) {
  const select = $(selector);
  if (!select) return;
  let state = choiceStates.get(selector);
  if (!state) {
    const search = el('input');
    search.type = 'search';
    search.maxLength = 120;
    search.placeholder = 'Filter accounts…';
    const more = action('Load more accounts', () => loadAccountChoice(selector, role, true), 'quiet');
    const label = field(role === 'professor' ? 'Find professor' : 'Find recovery account', search);
    select.parentElement.after(label, more);
    state = { search, more, next: 0, sequence: 0 };
    choiceStates.set(selector, state);
    search.addEventListener('input', debounce(() => loadAccountChoice(selector, role)));
  }
  const sequence = ++state.sequence, previous = select.value;
  const data = await api(`/users?role=${role}&active=active&limit=50&offset=${append ? state.next : 0}&q=${encodeURIComponent(state.search.value)}`);
  if (sequence !== state.sequence) return;
  if (!append) select.replaceChildren();
  for (const user of data.users) {
    const option = el('option', `${user.reference} · ${user.name}`);
    option.value = user.id;
    select.append(option);
  }
  if ([...select.options].some(option => option.value === previous)) select.value = previous;
  state.next = data.page?.next_offset || 0;
  state.more.hidden = !data.page?.has_more;
}

const PROGRAMME_LEVELS = ['Foundation', 'Diploma', 'BSc', 'BA', 'MSc', 'MA', 'PhD'];
let cachedProgrammes = [];

async function fetchAdminProgrammes() {
  try {
    const res = await api('/programmes?scope=active&limit=100&offset=0');
    cachedProgrammes = res.programmes || [];
  } catch {
    cachedProgrammes = [];
  }
  return cachedProgrammes;
}

function populateProgrammeSelect(select, programmes, { blankLabel = 'Unassigned', extraOptions = [], preserve = true } = {}) {
  if (!select) return;
  const previous = preserve ? select.value : '';
  select.replaceChildren();
  const blank = el('option', blankLabel);
  blank.value = '';
  select.append(blank);
  for (const [val, lbl] of extraOptions) {
    const opt = el('option', lbl);
    opt.value = val;
    select.append(opt);
  }
  for (const p of programmes) {
    const opt = el('option', `${p.level} · ${p.code} — ${p.name}`);
    opt.value = p.id;
    select.append(opt);
  }
  if (previous && [...select.options].some(o => o.value === previous)) select.value = previous;
}

function syncUserRoleProgrammeVisibility() {
  const roleSel = $('#user-role-select');
  const progField = $('#user-programme-field');
  if (!roleSel || !progField) return;
  const isStudent = roleSel.value === 'student';
  progField.hidden = !isStudent;
  if (!isStudent && $('#user-programme-select')) $('#user-programme-select').value = '';
}
$('#user-role-select')?.addEventListener('change', syncUserRoleProgrammeVisibility);

async function refreshDirectoryFilterOptions() {
  const levelSel = $('#student-level-scope');
  const progSel = $('#student-programme-scope');
  const semSel = $('#student-semester-scope');
  const offSel = $('#student-offering-scope');
  const bulkProgSel = $('#bulk-assign-programme-select');
  if (!progSel || !semSel || !offSel) return;

  const selectedLevel = levelSel?.value || '';
  const allProgs = await fetchAdminProgrammes();
  const filteredProgs = selectedLevel ? allProgs.filter(p => p.level === selectedLevel) : allProgs;
  populateProgrammeSelect(progSel, filteredProgs, {
    blankLabel: 'All programmes',
    extraOptions: [['unassigned', 'Unassigned students']],
  });
  populateProgrammeSelect(bulkProgSel, allProgs, {
    blankLabel: 'Clear programme (Unassigned)',
  });

  try {
    const semRes = await api('/semesters?limit=50&offset=0');
    const prevSem = semSel.value;
    semSel.replaceChildren();
    const blankSem = el('option', 'All semesters');
    blankSem.value = '';
    semSel.append(blankSem);
    for (const s of semRes.semesters || []) {
      const opt = el('option', s.label);
      opt.value = s.id;
      semSel.append(opt);
    }
    if (prevSem && [...semSel.options].some(o => o.value === prevSem)) semSel.value = prevSem;
  } catch { /* Non-fatal */ }

  try {
    const qs = new URLSearchParams({ scope: 'all', limit: '50', offset: '0' });
    if (selectedLevel) qs.set('level', selectedLevel);
    if (progSel.value) qs.set('programme_id', progSel.value);
    if (semSel.value) qs.set('semester_id', semSel.value);
    const offRes = await api(`/offerings?${qs}`);
    const prevOff = offSel.value;
    offSel.replaceChildren();
    const blankOff = el('option', 'All courses & sections');
    blankOff.value = '';
    offSel.append(blankOff);
    for (const o of offRes.offerings || []) {
      const prefix = o.programme_code ? `${o.programme_level} ${o.programme_code} · ` : '';
      const opt = el('option', `${prefix}${o.code} · Sec ${o.section} (${o.semester_label})`);
      opt.value = o.id;
      offSel.append(opt);
    }
    if (prevOff && [...offSel.options].some(o => o.value === prevOff)) offSel.value = prevOff;
  } catch { /* Non-fatal */ }
}

function setupStudentManagement() {
  if ($('#student-management')) return;
  const panel = el('article', undefined, 'card card-stack');
  panel.id = 'student-management';
  panel.append(
    el('h2', 'Account access & passkeys'),
    el('p', 'Filter students by degree level, programme, semester, and course section. Deactivation blocks access across all classes while retaining history.'),
  );
  const roleFilter = el('select');
  roleFilter.id = 'account-role-scope';
  for (const [value, label] of [['student', 'Students'], ['professor', 'Professors'], ['admin', 'Administrators'], ['all', 'All roles']]) {
    const opt = el('option', label);
    opt.value = value;
    roleFilter.append(opt);
  }
  const filter = el('select');
  filter.id = 'student-scope';
  for (const [value, label] of [['active', 'Active accounts'], ['inactive', 'Inactive accounts'], ['all', 'All statuses']]) {
    const option = el('option', label);
    option.value = value;
    filter.append(option);
  }
  const levelFilter = el('select');
  levelFilter.id = 'student-level-scope';
  const blankLevel = el('option', 'All levels');
  blankLevel.value = '';
  levelFilter.append(blankLevel);
  for (const lvl of PROGRAMME_LEVELS) {
    const opt = el('option', lvl);
    opt.value = lvl;
    levelFilter.append(opt);
  }
  const progFilter = el('select');
  progFilter.id = 'student-programme-scope';
  const semFilter = el('select');
  semFilter.id = 'student-semester-scope';
  const offFilter = el('select');
  offFilter.id = 'student-offering-scope';

  const search = el('input');
  search.type = 'search';
  search.id = 'student-search';
  search.placeholder = 'Search by name or reference';
  const controls = el('div', undefined, 'form-row');
  controls.append(
    field('Role', roleFilter),
    field('Status view', filter),
    field('Degree level', levelFilter),
    field('Programme', progFilter),
    field('Semester', semFilter),
    field('Course & section', offFilter),
    field('Search name or reference', search),
  );

  const bulkAssign = el('details');
  bulkAssign.append(el('summary', 'Bulk assign students to a programme'));
  const bulkBody = el('div', undefined, 'details-body stack');
  const bulkProgSel = el('select');
  bulkProgSel.id = 'bulk-assign-programme-select';
  const bulkRefs = el('textarea');
  bulkRefs.rows = 3;
  bulkRefs.placeholder = 'One student reference per line';
  bulkBody.append(
    field('Target programme & level', bulkProgSel),
    field('Student references', bulkRefs),
    action('Assign programme to batch', async () => {
      const refs = bulkRefs.value.split(/[\r\n,]+/).map(v => v.trim()).filter(Boolean);
      if (!refs.length) return notice('Enter at least one student reference.', true);
      const res = await api('/users/bulk-programme', {
        programme_id: bulkProgSel.value || null,
        references: refs,
      });
      bulkRefs.value = '';
      notice(`Updated programme assignment for ${res.updated.length} student(s).`);
      await renderStudents();
    }, 'quiet'),
  );
  bulkAssign.append(bulkBody);

  const list = el('div');
  list.id = 'student-list';
  panel.append(controls, bulkAssign, list);
  $('#accounts-tab-directory').append(panel);

  const reload = () => { studentOffset = 0; return renderStudents(); };
  roleFilter.addEventListener('change', () => reload().catch(noticeError));
  filter.addEventListener('change', () => reload().catch(noticeError));
  levelFilter.addEventListener('change', async () => {
    progFilter.value = '';
    offFilter.value = '';
    await refreshDirectoryFilterOptions();
    await reload();
  });
  progFilter.addEventListener('change', async () => {
    offFilter.value = '';
    await refreshDirectoryFilterOptions();
    await reload();
  });
  semFilter.addEventListener('change', async () => {
    offFilter.value = '';
    await refreshDirectoryFilterOptions();
    await reload();
  });
  offFilter.addEventListener('change', () => reload().catch(noticeError));
  search.addEventListener('input', debounce(reload));
}

async function renderStudents() {
  const sequence = ++studentRequest;
  const role = $('#account-role-scope')?.value || 'student';
  const scope = $('#student-scope').value;
  const level = $('#student-level-scope')?.value || '';
  const programmeId = $('#student-programme-scope')?.value || '';
  const semesterId = $('#student-semester-scope')?.value || '';
  const offeringId = $('#student-offering-scope')?.value || '';
  const query = $('#student-search').value.trim().toLowerCase();
  const qs = new URLSearchParams({
    role,
    active: scope,
    q: query,
    limit: '25',
    offset: String(studentOffset),
  });
  if (level) qs.set('level', level);
  if (programmeId) qs.set('programme_id', programmeId);
  if (semesterId) qs.set('semester_id', semesterId);
  if (offeringId) qs.set('offering_id', offeringId);
  const result = await api(`/users?${qs}`);
  if (sequence !== studentRequest) return;
  managedStudents = result.users;
  const list = $('#student-list');
  list.replaceChildren();
  for (const account of managedStudents) {
    const row = el('article', undefined, 'card');
    const head = el('div', undefined, 'actions');
    head.append(
      el('h3', `${account.name} (${account.reference})`),
      el('span', `${account.role} · ${account.active ? 'Active' : 'Inactive'}`, account.active ? 'badge' : 'badge pending'),
    );
    if (account.role === 'student') {
      const progBadge = account.programme_code
        ? `${account.programme_level} · ${account.programme_code}`
        : 'Unassigned';
      head.append(el('span', progBadge, account.programme_code ? 'badge neutral' : 'badge pending'));
    }
    row.append(head);
    if (account.role === 'student' && Array.isArray(account.enrolments) && account.enrolments.length) {
      const enrolWrap = el('div', undefined, 'actions');
      for (const e of account.enrolments) {
        const lbl = `${e.code} · Sec ${e.section} (${e.semester_label})${e.cross_programme ? ' · Elective' : ''}`;
        enrolWrap.append(el('span', lbl, 'badge neutral'));
      }
      row.append(enrolWrap);
    }
    const reason = el('input');
    reason.maxLength = 300;
    reason.value = reasonDrafts.get(account.id) || '';
    reason.addEventListener('input', () => reasonDrafts.set(account.id, reason.value));
    const statusRow = el('div', undefined, 'form-row');
    const btnLabel = account.role === 'student'
      ? (account.active ? 'Deactivate student' : 'Reactivate student')
      : (account.active ? 'Deactivate account' : 'Reactivate account');
    statusRow.append(
      field(`Reason for changing ${account.reference} status`, reason),
      action(btnLabel, async () => {
        if (!reason.value.trim()) { notice('Enter a reason for this account status change.', true); reason.focus(); return; }
        const explanation = account.active
          ? 'This ends their access across all classes and cancels unfinished attempts. History is retained.'
          : 'The person must sign in again. Previous sessions and cancelled attempts stay invalid.';
        if (!await confirmAction(`${account.active ? 'Deactivate' : 'Reactivate'} ${account.reference}? ${explanation}`)) return;
        await api(`/users/${account.id}/status`, { active: !account.active, reason: reason.value });
        reasonDrafts.delete(account.id);
        notice(`Account ${account.active ? 'deactivated' : 'reactivated'}. History preserved.`);
        await renderStudents();
      }, account.active ? 'danger' : 'quiet'),
    );
    row.append(statusRow);

    const credPanel = el('details');
    credPanel.append(el('summary', account.role === 'student' ? 'Passkeys, programme & rename' : 'Passkeys & rename'));
    const credBody = el('div', undefined, 'details-body stack');
    const renameIn = el('input');
    renameIn.value = account.name;
    renameIn.maxLength = 120;
    const renameRow = el('div', undefined, 'form-row');
    renameRow.append(field('Display name', renameIn), action('Save name', async () => {
      await api(`/users/${account.id}/edit`, { name: renameIn.value });
      notice('Display name updated.');
      await renderStudents();
    }, 'quiet'));
    credBody.append(renameRow);
    if (account.role === 'student') {
      const progIn = el('select');
      populateProgrammeSelect(progIn, cachedProgrammes, { blankLabel: 'Unassigned', preserve: false });
      progIn.value = account.programme_id || '';
      const progRow = el('div', undefined, 'form-row');
      progRow.append(field('Student programme & level', progIn), action('Save programme', async () => {
        await api(`/users/${account.id}/edit`, { programme_id: progIn.value || null });
        notice('Student programme updated.');
        await renderStudents();
      }, 'quiet'));
      credBody.append(progRow);
    }
    const credBox = el('div');
    credBody.append(credBox);
    credPanel.append(credBody);
    async function loadCredentials() {
      const { credentials } = await api(`/users/${account.id}/credentials`);
      credBox.replaceChildren();
      for (const cred of credentials) {
        const item = el('div', undefined, 'roster-entry');
        item.append(el('span', `${cred.label || cred.id.slice(0, 10) + '…'} · ${cred.backed_up ? 'Synced' : 'Device-bound'} · ${cred.revoked ? 'Revoked' : 'Active'}`));
        if (!cred.revoked) {
          item.append(action('Revoke key', async () => {
            if (!await confirmAction(`Revoke this passkey for ${account.reference}? Active sign-in sessions and open verification attempts started with this passkey (plus any legacy unbound sessions) will end. Active sessions on other passkeys remain signed in.`)) return;
            const res = await api(`/users/${account.id}/credentials/${encodeURIComponent(cred.id)}/revoke`, { reason: 'Administrator individual credential revocation' });
            if (res && res.session_revoked) {
              forceSignOut('Passkey revoked. Sign in again with another active passkey.');
              return;
            }
            notice('Passkey revoked. Active sessions on that passkey ended; other passkeys remain signed in.');
            await loadCredentials();
          }, 'danger'));
        }
        credBox.append(item);
      }
      if (!credentials.length) credBox.append(el('p', 'No passkeys registered.'));
    }
    credPanel.addEventListener('toggle', async () => {
      if (!credPanel.open) return;
      try {
        await loadCredentials();
      } catch (error) { noticeError(error); }
    });
    row.append(credPanel);
    list.append(row);
  }
  if (!list.childElementCount) list.append(el('p', 'No accounts match this view.'));
  list.append(pageControls(result.page, offset => { studentOffset = offset; return renderStudents(); }, 'accounts'));
}

async function loadAccountsPage(tab = 'provision') {
  const activeTab = ['provision', 'directory', 'recovery'].includes(tab) ? tab : 'provision';
  for (const btn of document.querySelectorAll('#accounts-tabs [data-accounts-tab]')) {
    btn.classList.toggle('active', btn.dataset.accountsTab === activeTab);
  }
  $('#accounts-tab-provision').hidden = activeTab !== 'provision';
  $('#accounts-tab-directory').hidden = activeTab !== 'directory';
  $('#accounts-tab-recovery').hidden = activeTab !== 'recovery';
  if (activeTab === 'provision') {
    const progs = await fetchAdminProgrammes();
    populateProgrammeSelect($('#user-programme-select'), progs, { blankLabel: 'Unassigned' });
    populateProgrammeSelect($('#bulk-user-programme-select'), progs, { blankLabel: 'Unassigned (or per-row CSV)' });
    syncUserRoleProgrammeVisibility();
    if ($('#trial-qr-card')) {
      const qr = await api('/trial/landing-qr');
      $('#trial-qr-image').src = `data:image/svg+xml;base64,${btoa(qr.svg)}`;
      $('#trial-qr-url').textContent = qr.url;
    }
  } else if (activeTab === 'directory') {
    setupStudentManagement();
    await refreshDirectoryFilterOptions();
    await renderStudents();
  } else if (activeTab === 'recovery') {
    await loadAccountChoice('#recovery-user', 'all');
  }
}

$('#fullscreen-trial-qr')?.addEventListener('click', async () => {
  const card = $('#trial-qr-card');
  if (document.fullscreenElement === card) {
    await document.exitFullscreen?.();
  } else if (card.requestFullscreen) {
    try { await card.requestFullscreen(); }
    catch { card.classList.toggle('projector-mode'); }
  } else {
    card.classList.toggle('projector-mode');
  }
});

function showInvitation(result, targetSelector = '#invitation-result') {
  const box = $(targetSelector);
  box.hidden = false;
  const lifetime = formatDurationLabel(result.expires_in || 900);
  box.textContent = `Single-use invitation (${lifetime}): ${result.invitation}. Deliver directly after identity checking.`;
  reveal(targetSelector);
}
bind('#user-form', async form => {
  const data = formData(form);
  if (data.ttl_seconds) data.ttl_seconds = Number(data.ttl_seconds);
  if (data.role !== 'student' || !data.programme_id) delete data.programme_id;
  showInvitation(await api('/users', data), '#invitation-result');
  form.reset();
  syncUserRoleProgrammeVisibility();
  notice('Account provisioned. Deliver the invitation securely.');
});
bind('#bulk-user-form', async form => {
  const data = formData(form);
  const payload = {
    csv: data.csv,
    ttl_seconds: Number(data.ttl_seconds || 86400),
    skip_existing: form.elements.skip_existing.checked,
  };
  if (data.programme_id) payload.programme_id = data.programme_id;
  const res = await api('/users/bulk', payload);
  const lines = res.created.map(item => `${item.reference} (${item.role}): ${item.invitation}`);
  if (res.skipped.length) lines.push('Skipped existing: ' + res.skipped.join(', '));
  $('#bulk-invitation-result').hidden = false;
  $('#bulk-invitation-result').textContent = lines.join('\n') || 'No new accounts created.';
  form.reset();
  notice(`Provisioned ${res.created.length} account(s). Deliver invitations securely.`);
});
bind('#recovery-form', async form => {
  const data = formData(form);
  const isAddDevice = data.mode === 'invite-device';
  if (!await confirmAction(isAddDevice
    ? 'Issue an additional-device invitation? Existing passkeys remain active.'
    : 'Revoke existing passkeys and sessions for this account?')) return;
  data.identity_checked = form.elements.identity_checked.checked;
  if (data.ttl_seconds) data.ttl_seconds = Number(data.ttl_seconds);
  const endpoint = isAddDevice ? `/users/${data.user_id}/invite-device` : `/users/${data.user_id}/recover`;
  showInvitation(await api(endpoint, data), '#recovery-invitation-result');
  notice(isAddDevice ? 'Additional-device invitation issued.' : 'Recovery invitation issued after identity recheck.');
});

/* Admin: Categorized Audit Log & Integration Status (/admin/audit) */
function formatAuditDetails(raw) {
  if (!raw) return '—';
  try {
    const parsed = typeof raw === 'string' ? JSON.parse(raw) : raw;
    if (!parsed || typeof parsed !== 'object') return String(raw);
    const parts = Object.entries(parsed)
      .filter(([, v]) => v !== null && v !== undefined && v !== '')
      .map(([k, v]) => `${k.replaceAll('_', ' ')}: ${typeof v === 'object' ? JSON.stringify(v) : v}`);
    return parts.join(' · ') || '—';
  } catch {
    return String(raw);
  }
}

async function loadAuditPage(category = 'all') {
  auditCategory = category || 'all';
  const container = $('#page-admin-audit');
  if (!$('#audit-panel')) {
    const intCard = el('article', undefined, 'card');
    intCard.append(el('h2', 'Integration status'));
    const intBox = el('div', undefined, 'actions');
    intBox.id = 'integrations-status';
    intCard.append(intBox);

    const panel = el('article', undefined, 'card');
    panel.id = 'audit-panel';
    panel.append(el('h2', 'Categorized audit log'), el('p', 'Filter events by category, action, or search term. Records are paginated at 25 entries per page.'));
    const tabBar = el('div', undefined, 'tab-bar');
    tabBar.id = 'audit-category-tabs';
    tabBar.setAttribute('role', 'tablist');

    const form = el('form', undefined, 'form-row');
    const actionInput = el('input');
    actionInput.id = 'audit-action';
    actionInput.placeholder = 'Exact action (e.g. ATTENDANCE_REVIEWED)';
    const searchInput = el('input');
    searchInput.id = 'audit-search';
    searchInput.type = 'search';
    searchInput.placeholder = 'Search details or target';
    const submit = el('button', 'Filter audit', 'quiet');
    submit.type = 'submit';
    form.append(field('Action filter', actionInput), field('Search audit', searchInput), submit);
    const box = el('div');
    box.id = 'audit-list';
    panel.append(tabBar, form, box);
    container.append(intCard, panel);

    form.addEventListener('submit', e => {
      e.preventDefault();
      fetchAudit(0).catch(noticeError);
    });
  }
  await fetchAudit(0);
}

async function fetchAudit(offset = 0) {
  auditOffset = offset;
  const qs = new URLSearchParams({
    limit: '25',
    offset: String(offset),
    category: auditCategory,
    q: $('#audit-search')?.value || '',
  });
  const exactAction = $('#audit-action')?.value?.trim();
  if (exactAction) qs.set('action', exactAction);
  const [res, status] = await Promise.all([api('/audit?' + qs), api('/integrations/status')]);

  const intBox = $('#integrations-status');
  intBox.replaceChildren(
    el('span', `OIDC SSO: ${status.oidc_sso.enabled ? 'Configured' : 'Disabled'}`, status.oidc_sso.enabled ? 'badge' : 'badge neutral'),
    el('span', `IMS LTI 1.3: ${status.lti_1_3.enabled ? 'Configured' : 'Disabled'}`, status.lti_1_3.enabled ? 'badge' : 'badge neutral'),
  );

  const tabBar = $('#audit-category-tabs');
  tabBar.replaceChildren();
  const counts = res.category_counts || {};
  for (const key of ['all', ...(res.categories || Object.keys(AUDIT_CATEGORY_LABELS).filter(k => k !== 'all'))]) {
    const label = `${AUDIT_CATEGORY_LABELS[key] || key} (${counts[key] ?? 0})`;
    const btn = action(label, () => navigate(`/admin/audit?category=${encodeURIComponent(key)}`), `tab-btn${auditCategory === key ? ' active' : ''}`);
    tabBar.append(btn);
  }

  const box = $('#audit-list');
  box.replaceChildren();
  const table = el('table');
  const head = el('tr');
  for (const h of ['Time', 'Category', 'Actor', 'Action', 'Target', 'Details']) head.append(el('th', h));
  table.append(head);
  for (const row of res.audit) {
    const tr = el('tr');
    const catCell = el('td');
    catCell.append(el('span', AUDIT_CATEGORY_LABELS[row.category] || row.category || 'other', 'badge neutral'));
    const detailCell = el('td', formatAuditDetails(row.details), 'details-cell');
    tr.append(
      el('td', new Date(row.created_at * 1000).toLocaleString()),
      catCell,
      el('td', row.actor_reference || row.actor_id || 'operator/system'),
      el('td', row.action),
      el('td', row.target),
      detailCell,
    );
    table.append(tr);
  }
  const wrap = el('div', undefined, 'table-wrap');
  wrap.append(table);
  box.append(wrap);
  if (!res.audit.length) box.append(el('p', 'No audit entries match this category or filter.'));
  box.append(pageControls(res.page, fetchAudit, 'audit entries'));
}

/* Staff: Categorized Reports & CSV Exports (/exports) */
async function renderStaffExportsPage(ticket) {
  const container = $('#page-exports');
  container.replaceChildren();
  const grid = el('div', undefined, 'grid two');
  container.append(grid);

  const courseCard = el('article', undefined, 'card');
  courseCard.append(el('h2', 'Course attendance registers (CSV)'), el('p', 'Formula-safe attendance matrix across all classes in a course offering.'));
  const courseList = el('div');
  courseCard.append(courseList);
  grid.append(courseCard);

  const sessionCard = el('article', undefined, 'card');
  sessionCard.append(el('h2', 'Class session attendance sheets (CSV)'), el('p', 'Formula-safe checkpoint, state, timing, and review report for a single class.'));
  const sessionList = el('div');
  sessionCard.append(sessionList);
  grid.append(sessionCard);

  async function loadCourseExports(offset = 0) {
    const data = await api(`/offerings?limit=15&offset=${offset}&scope=all`);
    if (ticket !== routeGeneration) return;
    courseList.replaceChildren();
    for (const o of data.offerings) {
      const row = el('div', undefined, 'roster-entry');
      row.append(el('span', `${o.code} · ${o.title} (${o.semester_label}, Sec ${o.section})`));
      const link = el('a', 'Download CSV', 'button-link quiet');
      link.href = `/api/v3/offerings/${encodeURIComponent(o.id)}/register.csv`;
      row.append(link);
      courseList.append(row);
    }
    if (!data.offerings.length) courseList.append(el('p', 'No course offerings available for export.'));
    courseList.append(pageControls(data.page, loadCourseExports, 'courses'));
  }

  async function loadSessionExports(offset = 0) {
    const data = await api(`/sessions?limit=15&offset=${offset}&scope=all`);
    if (ticket !== routeGeneration) return;
    sessionList.replaceChildren();
    for (const s of data.sessions) {
      const row = el('div', undefined, 'roster-entry');
      const meta = `${s.held_on ? s.held_on + ' · ' : ''}${s.title}${s.course ? ' (' + s.course.code + ')' : ''}`;
      row.append(el('span', meta));
      const link = el('a', 'Download CSV', 'button-link quiet');
      link.href = `/api/v3/sessions/${encodeURIComponent(s.id)}/attendance.csv`;
      row.append(link);
      sessionList.append(row);
    }
    if (!data.sessions.length) sessionList.append(el('p', 'No class sessions available for export.'));
    sessionList.append(pageControls(data.page, loadSessionExports, 'sessions'));
  }

  await Promise.all([loadCourseExports(0), loadSessionExports(0)]);
}

/* All roles: My Passkeys & Categorized Personal Data Export (/account) */
const EXPORT_SECTION_KEYS = {
  profile: 'profile',
  credentials: 'credentials',
  courses: 'course_enrolments',
  sessions: 'sessions',
  attempts: 'attempt_outcomes',
};

async function loadExportSection(section) {
  const targetUserId = me?.id;
  const ticket = ++exportPreviewSequence;
  const data = await api(`/me/export?section=${encodeURIComponent(section)}`);
  if (ticket !== exportPreviewSequence || !me || me.id !== targetUserId) return;
  const key = EXPORT_SECTION_KEYS[section];
  cachedExportSections[section] = key && key in data ? data[key] : data;
  renderExportPreview();
}

$('#export-category-tabs')?.addEventListener('click', event => {
  const btn = event.target.closest('[data-export-section]');
  if (!btn) return;
  activeExportSection = btn.dataset.exportSection;
  renderExportPreview();
});
$('#export-my-data')?.addEventListener('click', async () => {
  const btn = $('#export-my-data');
  btn.disabled = true;
  const targetUserId = me?.id;
  try {
    const data = await api('/me/export');
    if (!me || me.id !== targetUserId) return;
    for (const [sec, key] of Object.entries(EXPORT_SECTION_KEYS)) {
      if (key in data) cachedExportSections[sec] = data[key];
    }
    if (currentRoute.page === 'account') renderExportPreview();
    const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const link = el('a');
    link.href = url;
    link.download = `attendance-data-${me.reference}.json`;
    link.hidden = true;
    document.body.append(link);
    try {
      link.click();
    } finally {
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    }
    notice('Complete personal data archive (JSON) downloaded.');
  } catch (error) { noticeError(error); }
  finally { btn.disabled = false; }
});

function renderExportPreview() {
  for (const btn of document.querySelectorAll('#export-category-tabs [data-export-section]')) {
    btn.classList.toggle('active', btn.dataset.exportSection === activeExportSection);
  }
  const csvLink = $('#export-section-csv');
  if (csvLink) csvLink.href = `/api/v3/me/export?section=${encodeURIComponent(activeExportSection)}&format=csv`;
  const box = $('#my-export-preview');
  if (!box) return;
  box.replaceChildren();

  const section = activeExportSection;
  if (!Object.prototype.hasOwnProperty.call(cachedExportSections, section)) {
    const loadBtn = action('Load preview', () => loadExportSection(section), 'quiet');
    loadBtn.id = 'load-export-preview';
    const promptActions = el('div', undefined, 'actions');
    promptActions.append(loadBtn);
    box.append(el('p', 'Records are loaded on demand.', 'hint'), promptActions);
    return;
  }

  const sectionData = cachedExportSections[section];
  const refreshBtn = action('Refresh preview', () => loadExportSection(section), 'quiet');
  refreshBtn.id = 'load-export-preview';
  const previewActions = el('div', undefined, 'actions');
  previewActions.append(refreshBtn);

  if (section === 'profile') {
    const p = sectionData;
    if (p) {
      const kv = el('div', undefined, 'kv-grid');
      const profileRows = [
        ['Reference', p.reference],
        ['Name', p.name],
        ['Role', p.role],
        ...(p.role === 'student' ? [['Programme', p.programme_code ? `${p.programme_level} · ${p.programme_code} — ${p.programme_name}` : 'Unassigned']] : []),
        ['Status', p.active ? 'Active' : 'Inactive'],
        ['Created', new Date(p.created_at * 1000).toLocaleString()],
      ];
      for (const [k, v] of profileRows) {
        const item = el('div', undefined, 'kv-item');
        item.append(el('span', k, 'kv-label'), el('span', String(v), 'kv-value'));
        kv.append(item);
      }
      box.append(kv);
    } else {
      box.append(el('p', 'No records in this category.'));
    }
    box.append(previewActions);
    return;
  }

  const table = el('table');
  const head = el('tr');
  let rows = [];
  if (section === 'sessions') {
    for (const h of ['Date', 'Class', 'Checkpoints', 'Result', 'Review']) head.append(el('th', h));
    rows = (sectionData || []).map(s => [
      s.held_on || '—', s.title, s.attendance.checkpoints.join(' + ') || '—',
      attendanceLabel(s.attendance), s.review_request ? `${s.review_request.reason.replaceAll('_', ' ')} (${s.review_request.open ? 'Open' : 'Resolved'})` : '—',
    ]);
  } else if (section === 'courses') {
    for (const h of ['Semester', 'Course', 'Section', 'Membership']) head.append(el('th', h));
    rows = (sectionData || []).map(c => [
      c.semester, `${c.code} · ${c.title}`, c.section, c.active ? 'Enrolled' : 'Withdrawn',
    ]);
  } else if (section === 'attempts') {
    for (const h of ['Stage', 'Accepted', 'Status', 'Outcome', 'Geofence']) head.append(el('th', h));
    rows = (sectionData || []).map(a => [
      a.stage, new Date(a.accepted_at * 1000).toLocaleString(), a.status, a.outcome || '—', a.geofence_result || '—',
    ]);
  } else if (section === 'credentials') {
    for (const h of ['Label', 'Type', 'Status', 'Created', 'Last used']) head.append(el('th', h));
    rows = (sectionData || []).map(c => [
      c.label || `Passkey ${c.id.slice(0, 8)}…`, c.backed_up ? 'Synced' : 'Device-bound',
      c.revoked ? 'Revoked' : 'Active', new Date(c.created_at * 1000).toLocaleString(),
      c.last_used_at ? new Date(c.last_used_at * 1000).toLocaleString() : 'Never',
    ]);
  }
  table.append(head);
  for (const vals of rows) {
    const tr = el('tr');
    for (const v of vals) tr.append(el('td', String(v)));
    table.append(tr);
  }
  const wrap = el('div', undefined, 'table-wrap');
  wrap.append(table);
  box.append(wrap);
  if (!rows.length) box.append(el('p', 'No records in this category.'));
  box.append(previewActions);
}

async function loadAccountPage(section = 'sessions') {
  activeExportSection = ['sessions', 'courses', 'attempts', 'credentials', 'profile'].includes(section) ? section : 'sessions';
  const targetUserId = me?.id;
  const ticket = routeGeneration;
  const credRes = await api('/me/credentials');
  if (ticket !== routeGeneration || !me || me.id !== targetUserId) return;
  const credBox = $('#my-credentials-list');
  credBox.replaceChildren();
  if (credRes.credentials.length) {
    const table = el('table');
    const head = el('tr');
    for (const h of ['Device label', 'Type', 'Status', 'Last used']) head.append(el('th', h));
    table.append(head);
    for (const c of credRes.credentials) {
      const tr = el('tr');
      tr.append(
        el('td', c.label || `Passkey ${c.id.slice(0, 8)}…`),
        el('td', c.backed_up ? 'Synced' : 'Device-bound'),
        el('td', c.revoked ? 'Revoked' : 'Active'),
        el('td', c.last_used_at ? new Date(c.last_used_at * 1000).toLocaleString() : 'Not yet recorded'),
      );
      table.append(tr);
    }
    const wrap = el('div', undefined, 'table-wrap');
    wrap.append(table);
    credBox.append(wrap);
  } else {
    credBox.append(el('p', 'No registered passkeys found.'));
  }
  renderExportPreview();
}

/* Sessions list & Dedicated Session Detail page (/sessions, /sessions/<id>) */
async function refresh() {
  if (!me || !courseFilter) return;
  const sequence = ++refreshSequence;
  refreshRequests++;
  try {
    const result = await api(`/sessions?scope=${$('#session-scope').value}&limit=25&offset=${sessionOffset}&q=${encodeURIComponent($('#session-search').value)}&offering_id=${encodeURIComponent(courseFilter)}`);
    if (sequence !== refreshSequence) return;
    sessions = result.sessions;
    if (Number.isFinite(result.server_time)) lastServerTime = result.server_time;
    renderSessions();
    $('#session-pagination')?.remove();
    const pager = pageControls(result.page, offset => { sessionOffset = offset; return refresh(); }, 'sessions');
    pager.id = 'session-pagination';
    $('#sessions').after(pager);
  } finally { refreshRequests--; }
}

function renderSessions() {
  const container = $('#sessions');
  container.replaceChildren();
  for (const session of sessions) {
    const card = el('article', undefined, 'card session-card');
    card.append(el('span', 'CLASS SESSION', 'step'), el('h3', session.title));
    if (session.held_on) card.append(el('p', session.held_on, 'session-meta'));
    if (session.course) card.append(el('p', `${session.course.code} · ${session.course.semester_label} · Section ${session.course.section}`, 'session-meta'));
    if (session.cancelled) card.append(el('span', 'Cancelled', 'badge pending'));
    if (session.archived_at != null) card.append(el('span', 'Archived · history retained', 'badge neutral'));
    for (const stage of ['START', 'END']) {
      const window = session.windows.find(w => w.stage === stage);
      card.append(el('p', `${stage}: ${window?.open ? 'Open until ' + new Date(window.closes_at * 1000).toLocaleTimeString() : 'Closed or not yet open'}`, 'session-meta'));
    }
    if (me.role === 'student') {
      card.append(el('span', attendanceLabel(session.attendance), 'badge'));
      if (session.review_request) {
        const rr = session.review_request;
        card.append(el('p', rr.open
          ? `Review requested (${rr.reason.replaceAll('_', ' ')}) · awaiting staff review`
          : `Review request resolved (${rr.reason.replaceAll('_', ' ')})`, 'session-meta'));
      }
      const hasOpen = !session.cancelled && session.archived_at == null && session.windows.some(w => w.open);
      const footer = el('div', undefined, 'card-footer actions');
      footer.append(action(hasOpen ? 'Open session & verify' : 'Open session', () => navigate(`/sessions/${encodeURIComponent(session.id)}`), hasOpen ? '' : 'quiet'));
      card.append(footer);
    } else {
      const footer = el('div', undefined, 'card-footer actions');
      footer.append(action('Manage session', () => navigate(`/sessions/${encodeURIComponent(session.id)}`)));
      card.append(footer);
    }
    container.append(card);
  }
  if (!container.childElementCount) {
    const empty = el('article', undefined, 'card');
    empty.append(el('p', 'No sessions match this view.'));
    container.append(empty);
  }
}

async function showStudentSession(id, { preserveStatus = false } = {}) {
  selected = id;
  const res = await api(`/sessions/${encodeURIComponent(id)}`);
  if (Number.isFinite(res.server_time)) lastServerTime = res.server_time;
  const session = res.sessions?.[0];
  if (!session) {
    notice('Session not found.', true);
    return navigate('/courses', { replace: true });
  }
  const parentHref = session.offering_id ? `/courses/${encodeURIComponent(session.offering_id)}` : '/sessions';
  const parentLabel = session.course ? `${session.course.code} (${session.course.section})` : 'Historical sessions';
  const crumbs = [{ label: 'Dashboard', href: '/' }];
  if (session.course) crumbs.push({ label: 'My courses', href: '/courses' });
  crumbs.push({ label: parentLabel, href: parentHref }, { label: session.title });
  const progPrefix = session.course?.programme_code ? `${session.course.programme_level} · ${session.course.programme_code} · ` : '';
  setHeader(session.course ? `${progPrefix}${session.course.code} · ${session.course.semester_label}` : 'CLASS SESSION',
    `${session.held_on ? session.held_on + ' | ' : ''}${session.title}`, crumbs);

  const summary = $('#student-session-summary');
  summary.replaceChildren();
  const topRow = el('div', undefined, 'actions');
  topRow.append(
    el('span', attendanceLabel(session.attendance), 'badge'),
    ...(session.cancelled ? [el('span', 'Cancelled', 'badge pending')] : []),
    ...(session.archived_at != null ? [el('span', 'Archived · history retained', 'badge neutral')] : []),
  );
  const kv = el('div', undefined, 'kv-grid');
  const startWin = session.windows.find(w => w.stage === 'START');
  const endWin = session.windows.find(w => w.stage === 'END');
  const kvItems = [
    ...(session.course ? [['Course', `${session.course.code} · ${session.course.course_title} (Sec ${session.course.section})`]] : []),
    ['Class', `${session.held_on ? session.held_on + ' · ' : ''}${session.title}`],
    ['START checkpoint', startWin?.open ? 'Open until ' + new Date(startWin.closes_at * 1000).toLocaleTimeString() : 'Closed or not yet open'],
    ['END checkpoint', endWin?.open ? 'Open until ' + new Date(endWin.closes_at * 1000).toLocaleTimeString() : 'Closed or not yet open'],
  ];
  for (const [k, v] of kvItems) {
    const cell = el('div', undefined, 'kv-item');
    cell.append(el('span', k, 'kv-label'), el('span', v, 'kv-value'));
    kv.append(cell);
  }
  const backActions = el('div', undefined, 'actions');
  backActions.append(action(session.offering_id ? 'Back to course' : 'Back to historical sessions', () => navigate(parentHref), 'quiet'));
  summary.append(el('h3', 'Session attendance status'), topRow, kv, backActions);

  const canVerify = !session.cancelled && session.archived_at == null && !session.course_archived;
  $('#student-tools').hidden = !canVerify;
  if (!preserveStatus) {
    $('#attempt-status').textContent = '';
    clearPendingAttempt();
    $('#retry-submit').hidden = true;
    $('#retry-result').hidden = true;
  }
  const doneStages = session.attendance?.checkpoints || [];
  const openWindows = session.windows.filter(w => w.open);
  const openUnverified = openWindows.filter(w => !doneStages.includes(w.stage));
  const openVerified = openWindows.filter(w => doneStages.includes(w.stage));
  const bothVerified = doneStages.includes('START') && doneStages.includes('END');
  studentCanOpenCamera = canVerify && !bothVerified && openUnverified.length > 0;
  const camBtn = $('#camera');
  const banner = $('#student-verify-banner');
  $('#student-verify-context').textContent = session.course
    ? `Live camera scan for ${session.course.code} — ${session.title}.`
    : `Live camera scan for ${session.title}.`;
  if (bothVerified) {
    stopCamera();
    camBtn.hidden = true;
    banner.textContent = `Attendance verified (${attendanceLabel(session.attendance)}).`;
    banner.className = 'verify-banner';
    banner.hidden = false;
  } else if (openUnverified.length) {
    camBtn.hidden = false;
    camBtn.disabled = cameraStarting;
    camBtn.textContent = `Scan ${openUnverified[0].stage} QR`;
    banner.hidden = true;
  } else if (openVerified.length) {
    stopCamera();
    camBtn.hidden = true;
    banner.textContent = `${openVerified.map(w => w.stage).join(' & ')} checkpoint verified for this session.`;
    banner.className = 'verify-banner';
    banner.hidden = false;
  } else if (doneStages.includes('START')) {
    stopCamera();
    camBtn.hidden = false;
    camBtn.disabled = true;
    camBtn.textContent = 'Waiting for END checkpoint';
    banner.textContent = 'START verified. Waiting for END checkpoint to open.';
    banner.className = 'verify-banner waiting';
    banner.hidden = false;
  } else {
    stopCamera();
    camBtn.hidden = false;
    camBtn.disabled = true;
    camBtn.textContent = 'No open checkpoint';
    banner.textContent = 'No checkpoint is currently open for this session.';
    banner.className = 'verify-banner waiting';
    banner.hidden = false;
  }

  const reviewCard = $('#student-session-review');
  reviewCard.replaceChildren(el('h3', 'Attendance review'));
  if (session.review_request) {
    const rr = session.review_request;
    reviewCard.append(el('p', rr.open
      ? `Review requested (${rr.reason.replaceAll('_', ' ')}) · awaiting staff review.`
      : `Review request resolved (${rr.reason.replaceAll('_', ' ')}).`, 'badge pending'));
  } else {
    reviewCard.append(el('p', 'If a technical issue or boundary uncertainty prevented verification, submit a review request for your instructor.'));
  }
  const reason = el('select');
  reason.setAttribute('aria-label', `Review reason for ${session.title}`);
  for (const [value, label] of [['TECHNICAL_ISSUE', 'Technical problem'], ['DISPUTED_RESULT', 'Dispute attendance'], ['OTHER', 'Other review']]) {
    const option = el('option', label);
    option.value = value;
    reason.append(option);
  }
  const revRow = el('div', undefined, 'form-row');
  revRow.append(field('Review reason', reason), action('Request review', async () => {
    await api(`/sessions/${session.id}/review-request`, { reason: reason.value });
    notice('Review requested.');
    await showStudentSession(id, { preserveStatus: true });
  }, 'quiet'));
  reviewCard.append(revRow);

  $('#student-session-view').hidden = false;
}

$('#session-search').addEventListener('input', debounce(() => { sessionOffset = 0; return refresh(); }));
$('#session-scope').addEventListener('change', () => {
  sessionOffset = 0;
  refresh().catch(noticeError);
});
$('#refresh').addEventListener('click', () => {
  const op = (!($('#qr-display').hidden) && selected && me?.role !== 'student')
    ? loadRoster(selected)
    : renderRoute();
  op.catch(noticeError);
});

let rosterFilter = 'all';

function renderSessionRosterAlert(id, summary) {
  const slot = $('#session-roster-alert');
  if (!slot) return;
  if (!currentSessionMeta || currentSessionMeta.id !== id || !currentSessionMeta.editable || !summary) {
    slot.replaceChildren();
    slot.dataset.alertKey = '';
    slot.hidden = true;
    return;
  }
  const enrolled = Number(summary.enrolled || 0);
  const missing = Number(summary.missing_course_students || 0);
  const alertKey = `${id}:${enrolled}:${missing}:${currentSessionMeta.offering_id || ''}`;
  if (slot.dataset.alertKey === alertKey) return;
  slot.dataset.alertKey = alertKey;
  slot.replaceChildren();
  if (missing > 0) {
    const noun = missing === 1 ? 'student' : 'students';
    const verb = missing === 1 ? 'is' : 'are';
    const text = enrolled === 0
      ? `0 students are enrolled in this class session, while ${missing} active ${noun} in the course roster ${verb} not in this session yet.`
      : `${missing} active ${noun} in the course roster ${verb} not in this class session yet (${enrolled} currently enrolled).`;
    const banner = el('div', undefined, 'verify-banner roster-alert');
    banner.setAttribute('role', 'status');
    banner.append(
      el('span', text),
      action('Sync course roster into this session', async () => {
        const res = await api(`/sessions/${id}/sync-roster`, {});
        notice(res.added
          ? `Added ${res.added} ${res.added === 1 ? 'student' : 'students'} from the course roster into this session.`
          : 'Course roster is already synced with this session.');
        await loadRoster(id);
      }),
    );
    slot.append(banner);
    slot.hidden = false;
    return;
  }
  if (enrolled === 0 && currentSessionMeta.offering_id) {
    const banner = el('div', undefined, 'verify-banner waiting roster-alert');
    banner.setAttribute('role', 'status');
    const link = el('a', 'Open course roster', 'button-link quiet');
    link.href = `/courses/${encodeURIComponent(currentSessionMeta.offering_id)}?tab=roster`;
    banner.append(
      el('span', '0 students are enrolled in this class session. Enrol students in the course roster, then sync this session.'),
      link,
    );
    slot.append(banner);
    slot.hidden = false;
    return;
  }
  slot.hidden = true;
}

async function showSession(id) {
  if (selected !== id) rosterFilter = 'all';
  selected = id;
  currentSessionSummary = null;
  const res = await api(`/sessions/${encodeURIComponent(id)}`);
  if (Number.isFinite(res.server_time)) lastServerTime = res.server_time;
  const session = res.sessions?.[0];
  if (!session) {
    notice('Session not found.', true);
    return navigate('/sessions', { replace: true });
  }
  const parentHref = session.offering_id ? `/courses/${encodeURIComponent(session.offering_id)}` : '/sessions';
  const parentLabel = session.course ? `${session.course.code} (${session.course.section})` : 'Existing sessions';
  const crumbs = [{ label: 'Dashboard', href: '/' }];
  if (session.course) crumbs.push({ label: me.role === 'professor' ? 'My teaching' : 'Courses', href: '/courses' });
  crumbs.push({ label: parentLabel, href: parentHref }, { label: session.title });
  setHeader('CLASS SESSION', `${session.held_on ? session.held_on + ' | ' : ''}${session.title}`, crumbs);

  $('#session-detail').hidden = false;
  $('#detail-title').textContent = `${session.held_on ? session.held_on + ' | ' : ''}${session.title}`;
  $('#close-detail').textContent = session.offering_id ? 'Back to course' : 'Back to sessions';
  $('#close-detail').dataset.backHref = parentHref;

  const controls = $('#detail-controls');
  controls.replaceChildren();
  const archived = session.archived_at != null;
  const editable = !(archived || session.course_archived || session.cancelled);
  currentSessionMeta = { id, offering_id: session.offering_id || null, editable };
  const topActions = el('div', undefined, 'actions');
  topActions.append(action(archived ? 'Restore session' : 'Archive session', async () => {
    if (!await confirmAction(archived
      ? 'Restore this session? Old windows and QR codes will stay closed.'
      : 'Archive this session and preserve its records? Close checkpoints and let accepted attempts finish first.')) return;
    await api(`/sessions/${id}/archive`, { archived: !archived });
    hideQR();
    notice(archived ? 'Session restored. Open a new checkpoint when ready.' : 'Session archived. History and review remain available.');
    await showSession(id);
  }, 'quiet'));
  const csvLink = el('a', 'Export CSV', 'button-link quiet');
  csvLink.href = `/api/v3/sessions/${encodeURIComponent(id)}/attendance.csv`;
  topActions.append(csvLink);
  controls.append(topActions);

  if (me.role === 'admin' && !session.offering_id) {
    await academic?.attachControls(controls, id);
  }
  if (!editable) {
    controls.append(el('p', session.cancelled
      ? 'This class session has been cancelled. Existing evidence remains available for review.'
      : 'Archived session, course or semester: history and authorised review remain available. Restore the archived records to open checkpoints or enrol students.'));
    await loadRoster(id);
    reveal('#session-detail');
    return;
  }

  const rosterAlertSlot = el('div');
  rosterAlertSlot.id = 'session-roster-alert';
  rosterAlertSlot.hidden = true;
  controls.append(rosterAlertSlot);

  const cpGrid = el('div', undefined, 'grid two');
  for (const stage of ['START', 'END']) {
    const row = el('div', undefined, 'card');
    row.append(el('h3', `${stage} checkpoint`));
    const duration = el('input');
    duration.type = 'number';
    duration.min = '1';
    duration.max = '1440';
    duration.value = '5';
    duration.setAttribute('aria-label', `${stage} duration in minutes`);
    const durWrap = el('div', undefined, 'input-unit-wrap');
    durWrap.append(duration, el('span', 'min', 'input-unit'));
    const durLabel = el('label', 'Duration', 'compact-field');
    durLabel.append(durWrap);
    const actionsRow = el('div', undefined, 'form-row');
    actionsRow.append(durLabel, action(`Open ${stage}`, async () => {
      let liveSummary = currentSessionSummary;
      try {
        const check = await api(`/sessions/${id}/attendance?limit=1&offset=0`);
        if (check?.summary) {
          liveSummary = check.summary;
          currentSessionSummary = check.summary;
          renderSessionRosterAlert(id, check.summary);
        }
      } catch { /* Proceed with cached summary if pre-open check fails transiently. */ }
      const enrolled = Number(liveSummary?.enrolled ?? 0);
      const missing = Number(liveSummary?.missing_course_students ?? 0);
      if (missing > 0) {
        const noun = missing === 1 ? 'student' : 'students';
        const verb = missing === 1 ? 'is' : 'are';
        const prompt = enrolled === 0
          ? `0 students are enrolled in this class session, while ${missing} active ${noun} in the course roster ${verb} not in this session yet. Sync the course roster into this session and open ${stage}?`
          : `${missing} active ${noun} in the course roster ${verb} not in this class session yet (${enrolled} currently enrolled). Sync the course roster into this session and open ${stage}?`;
        if (!await confirmAction(prompt)) return;
        const synced = await api(`/sessions/${id}/sync-roster`, {});
        if (synced.added) {
          notice(`Added ${synced.added} ${synced.added === 1 ? 'student' : 'students'} from the course roster into this session.`);
        }
      } else if (enrolled === 0) {
        if (!await confirmAction(`This class session currently has 0 enrolled students. Open ${stage} anyway?`)) return;
      }
      await api(`/sessions/${id}/windows`, { stage, duration_seconds: Number(duration.value) * 60 });
      notice(`${stage} checkpoint opened.`);
      await showSession(id);
    }));
    const btnRow = el('div', undefined, 'actions');
    const win = session.windows.find(w => w.stage === stage);
    const scheduled = win && !win.cancelled && win.closed_at == null && win.closes_at > (lastServerTime || Date.now() / 1000);
    if (win?.open) {
      btnRow.append(action(`Display ${stage} QR`, () => showQR(win.id, stage, id), 'quiet'));
    }
    if (win?.open || scheduled) {
      btnRow.append(action(`Close ${stage}`, async () => {
        await api(`/windows/${win.id}/close`, {});
        hideQR();
        await showSession(id);
      }, 'quiet'));
      btnRow.append(action(`Cancel ${stage} attempts`, async () => {
        if (!await confirmAction('Security cancellation also cancels in-flight attempts. Continue?')) return;
        await api(`/windows/${win.id}/close`, { cancel: true });
        hideQR();
        await showSession(id);
      }, 'danger'));
    }
    row.append(actionsRow);
    if (btnRow.childElementCount) row.append(btnRow);
    cpGrid.append(row);
  }
  controls.append(cpGrid);

  const enrol = el('div', undefined, 'form-row');
  const reference = el('input');
  reference.placeholder = 'Student reference';
  enrol.append(field('Assign a provisioned student', reference), action('Enrol student', async () => {
    await api(`/sessions/${id}/enrol`, { reference: reference.value });
    notice('Student enrolled.');
    await showSession(id);
  }));
  if (session.offering_id) {
    const manualEnrolDetails = el('details');
    manualEnrolDetails.append(el('summary', 'Add an individual course student'));
    const manualBody = el('div', undefined, 'details-body stack');
    manualBody.append(
      el('p', 'Active course-roster students are added automatically when a session is created.', 'session-meta'),
      enrol,
    );
    manualEnrolDetails.append(manualBody);
    controls.append(manualEnrolDetails);
  } else {
    controls.append(enrol);
  }

  const editDetails = el('details');
  editDetails.append(el('summary', 'Edit or cancel session'));
  const editBody = el('div', undefined, 'details-body stack');
  const editTitle = el('input');
  editTitle.value = session.title;
  editTitle.maxLength = 120;
  const editZone = el('input');
  editZone.value = session.boundary_zone || '';
  editZone.placeholder = 'Inherit course/campus zone';
  const editRow = el('div', undefined, 'form-row');
  editRow.append(field('Session title', editTitle), field('Boundary zone override', editZone), action('Save session', async () => {
    await api(`/sessions/${id}/edit`, { title: editTitle.value, boundary_zone: editZone.value || null });
    notice('Session updated.');
    await showSession(id);
  }, 'quiet'));
  const cancelReason = el('input');
  cancelReason.maxLength = 300;
  cancelReason.placeholder = 'Reason for cancelling class';
  const cancelRow = el('div', undefined, 'form-row');
  cancelRow.append(field('Cancellation reason', cancelReason), action('Cancel session', async () => {
    if (!cancelReason.value.trim()) { notice('Enter a reason to cancel this session.', true); return; }
    if (!await confirmAction('Cancel this class session? Active windows and open attempts will be cancelled; existing evidence moves to review.')) return;
    await api(`/sessions/${id}/cancel`, { reason: cancelReason.value });
    hideQR();
    notice('Session cancelled.');
    await showSession(id);
  }, 'danger'));
  editBody.append(editRow, cancelRow);
  editDetails.append(editBody);
  controls.append(editDetails);

  await loadRoster(id);
  reveal('#session-detail');
}

async function loadRoster(id, offset = 0) {
  const { attendance, page, summary } = await api(`/sessions/${id}/attendance?limit=100&offset=${offset}`);
  if (selected === id && summary) {
    currentSessionSummary = summary;
    renderSessionRosterAlert(id, summary);
  }
  const container = $('#roster');
  container.replaceChildren(el('h3', 'Attendance & review'));
  if (summary) {
    const missingPart = summary.missing_course_students > 0
      ? ` · Missing from course roster: ${summary.missing_course_students}`
      : '';
    container.append(el('p', `Enrolled: ${summary.enrolled} · START verified: ${summary.start_verified} · END verified: ${summary.end_verified}${missingPart}`, 'session-meta'));
  }

  const isPending = r => r.state === 'PENDING_REVIEW' || Boolean(r.review_reason);
  const isVerified = r => r.state === 'PRESENT';
  const isUnverified = r => r.state !== 'PRESENT' && r.state !== 'ABSENT';
  const counts = {
    all: attendance.length,
    unverified: attendance.filter(isUnverified).length,
    pending: attendance.filter(isPending).length,
    verified: attendance.filter(isVerified).length,
  };
  const chips = el('div', undefined, 'filter-chips');
  for (const [key, label] of [
    ['all', `All (${counts.all})`],
    ['unverified', `Unverified (${counts.unverified})`],
    ['pending', `Pending review (${counts.pending})`],
    ['verified', `Verified (${counts.verified})`],
  ]) {
    const chip = el('button', label, `filter-chip${rosterFilter === key ? ' active' : ''}`);
    chip.type = 'button';
    chip.addEventListener('click', () => {
      rosterFilter = key;
      renderRosterRows();
    });
    chips.append(chip);
  }
  const rowsHost = el('div');
  container.append(chips, rowsHost);

  function renderRosterRows() {
    for (const btn of chips.querySelectorAll('.filter-chip')) {
      const idx = [...chips.children].indexOf(btn);
      const keys = ['all', 'unverified', 'pending', 'verified'];
      btn.classList.toggle('active', keys[idx] === rosterFilter);
    }
    rowsHost.replaceChildren();
    const filtered = attendance.filter(r => {
      if (rosterFilter === 'unverified') return isUnverified(r);
      if (rosterFilter === 'pending') return isPending(r);
      if (rosterFilter === 'verified') return isVerified(r);
      return true;
    });
    const table = el('table');
    const heading = el('tr');
    for (const label of ['Student', 'Checkpoints', 'Result']) heading.append(el('th', label));
    table.append(heading);
    for (const row of filtered) {
      const tr = el('tr');
      const cpLabel = (row.checkpoints.join(' + ') || '—') + (row.in_person_stages?.length ? ` (in-person: ${row.in_person_stages.join('+')})` : '');
      tr.append(el('td', `${row.name} (${row.reference})`), el('td', cpLabel), el('td', attendanceLabel(row)));
      table.append(tr);
    }
    const wrap = el('div', undefined, 'table-wrap');
    wrap.append(table);
    rowsHost.append(wrap);
    if (!attendance.length) rowsHost.append(el('p', 'No students enrolled yet.'));
    else if (!filtered.length) rowsHost.append(el('p', 'No students match this filter.'));
    if (filtered.length) {
      const accordions = el('div', undefined, 'review-accordions');
      for (const student of filtered) {
        const req = student.review_reason ? { reason: student.review_reason } : null;
        const details = el('details');
        details.append(el('summary', `Review / in-person fallback: ${student.name}${req ? ' · ' + req.reason.replaceAll('_', ' ') : ''}`));
        const body = el('div', undefined, 'details-body stack');
        const select = el('select');
        select.setAttribute('aria-label', `Reviewed result for ${student.reference}`);
        for (const [value, label] of [['PRESENT:ON_TIME', 'Present · on time'], ['PRESENT:LATE', 'Present · late'], ['ABSENT:', 'Absent (human decision)'], ['PENDING_REVIEW:', 'Pending review']]) {
          const option = el('option', label);
          option.value = value;
          select.append(option);
        }
        const reason = el('input');
        reason.maxLength = 300;
        const revRow = el('div', undefined, 'form-row');
        revRow.append(field('Reviewed outcome', select), field('Reason (no precise location or biometric data)', reason), action('Save reviewed result', async () => {
          const [state, timing] = select.value.split(':');
          await api(`/sessions/${id}/review`, { student_id: student.id, state, timing: timing || null, reason: reason.value });
          notice('Reviewed result saved with audit evidence.');
          await loadRoster(id, offset);
        }));
        const ipStage = el('select');
        for (const [v, l] of [['START', 'START checkpoint'], ['END', 'END checkpoint'], ['BOTH', 'Both START & END']]) {
          const opt = el('option', l);
          opt.value = v;
          ipStage.append(opt);
        }
        const ipReason = el('select');
        for (const [v, l] of [['ACCESSIBILITY', 'Accessibility accommodation'], ['DEVICE_UNAVAILABLE', 'No phone / dead battery'], ['TECHNICAL_FAILURE', 'Device/browser failure']]) {
          const opt = el('option', l);
          opt.value = v;
          ipReason.append(opt);
        }
        const ipRow = el('div', undefined, 'form-row');
        ipRow.append(field('In-person fallback stage', ipStage), field('Fallback reason', ipReason), action('Verify in person', async () => {
          await api(`/sessions/${id}/in-person`, { student_id: student.id, stage: ipStage.value, reason: ipReason.value });
          notice('In-person verification recorded with audit evidence.');
          await loadRoster(id, offset);
        }, 'quiet'));
        body.append(revRow, ipRow);
        details.append(body);
        accordions.append(details);
      }
      rowsHost.append(accordions);
    }
  }

  renderRosterRows();
  container.append(pageControls(page, next => loadRoster(id, next), 'students'));
}

/* QR Display & Fullscreen Projector */
function hideQR() {
  clearTimeout(qrTimer); clearTimeout(qrExpiryTimer); clearInterval(qrCountdownTimer); clearInterval(qrLiveTimer);
  qrRequest?.abort(); qrRequest = null;
  qrGeneration++;
  if (document.fullscreenElement === $('#qr-display')) document.exitFullscreen?.().catch(() => {});
  $('#qr-display').classList.remove('projector-mode');
  $('#qr-display').hidden = true;
  $('#qr-image').removeAttribute('src');
  $('#qr-countdown').hidden = true;
  $('#qr-live-count').textContent = '';
}
$('#fullscreen-qr')?.addEventListener('click', async () => {
  const display = $('#qr-display');
  if (document.fullscreenElement === display) {
    await document.exitFullscreen?.();
  } else if (display.requestFullscreen) {
    try { await display.requestFullscreen(); }
    catch { display.classList.toggle('projector-mode'); }
  } else {
    display.classList.toggle('projector-mode');
  }
});
async function showQR(windowId, stage, sessionId = selected) {
  hideQR();
  const generation = qrGeneration;
  $('#qr-display').hidden = false;
  $('#qr-stage').textContent = stage;
  $('#qr-status').textContent = 'Loading a fresh QR…';
  let windowClosesAt = null, serverOffsetMs = 0;
  function updateCountdown() {
    if (generation !== qrGeneration || !Number.isFinite(windowClosesAt)) return;
    const secs = Math.max(0, Math.ceil(windowClosesAt - (Date.now() + serverOffsetMs) / 1000));
    const mins = Math.floor(secs / 60), rem = secs % 60;
    $('#qr-countdown').textContent = `Closes in ${String(mins).padStart(2, '0')}:${String(rem).padStart(2, '0')}`;
    $('#qr-countdown').hidden = false;
  }
  async function updateLiveCount() {
    if (generation !== qrGeneration || !sessionId) return;
    try {
      const { summary } = await api(`/sessions/${sessionId}/attendance?limit=1&offset=0`);
      if (generation !== qrGeneration || !summary) return;
      if (selected === sessionId) {
        currentSessionSummary = summary;
        renderSessionRosterAlert(sessionId, summary);
      }
      const verified = stage === 'START' ? summary.start_verified : summary.end_verified;
      $('#qr-live-count').textContent = `${stage} verified: ${verified} / ${summary.enrolled} enrolled`;
    } catch { /* Non-fatal live counter poll */ }
  }
  qrCountdownTimer = setInterval(updateCountdown, 1000);
  qrLiveTimer = setInterval(updateLiveCount, 5000);
  updateLiveCount();
  async function tick() {
    const request = new AbortController();
    qrRequest = request;
    const started = performance.now();
    const requestTimeout = setTimeout(() => request.abort(), 5000);
    try {
      const qr = await api(`/windows/${windowId}/qr`, undefined, request.signal);
      if (generation !== qrGeneration) return;
      if (Number.isFinite(qr.closes_at) && Number.isFinite(qr.server_time)) {
        windowClosesAt = qr.closes_at;
        serverOffsetMs = qr.server_time * 1000 - Date.now();
        updateCountdown();
      }
      clearTimeout(qrExpiryTimer);
      const remaining = (qr.expires_at - qr.server_time) * 1000 - (performance.now() - started);
      if (!Number.isFinite(remaining) || remaining <= 0) {
        $('#qr-image').removeAttribute('src');
        $('#qr-status').textContent = 'QR arrived too late to display. Requesting a fresh code…';
        qrTimer = setTimeout(tick, 1000);
        return;
      }
      $('#qr-status').textContent = 'Loading a fresh QR…';
      $('#qr-image').src = `data:image/svg+xml;base64,${btoa(qr.svg)}`;
      qrExpiryTimer = setTimeout(() => {
        if (generation !== qrGeneration) return;
        $('#qr-image').removeAttribute('src');
        $('#qr-status').textContent = 'QR expired. Waiting for a fresh code…';
      }, remaining);
      await $('#qr-image').decode();
      if (generation !== qrGeneration) return;
      if ((qr.expires_at - qr.server_time) * 1000 <= performance.now() - started) {
        clearTimeout(qrExpiryTimer);
        $('#qr-image').removeAttribute('src');
        $('#qr-status').textContent = 'QR expired while loading. Requesting a fresh code…';
        qrTimer = setTimeout(tick, 1000);
        return;
      }
      $('#qr-status').textContent = 'Current QR · scan now';
      const remainingAfterDecode = (qr.expires_at - qr.server_time) * 1000 - (performance.now() - started);
      qrTimer = setTimeout(tick, Math.max(500, Math.min(4000, remainingAfterDecode - 1200)));
    } catch (error) {
      if (generation !== qrGeneration || error?.handledAuth) return;
      clearTimeout(qrExpiryTimer);
      $('#qr-image').removeAttribute('src');
      if (error.state === 'WINDOW_CLOSED' || error.state === 'SESSION_ARCHIVED') {
        $('#qr-status').textContent = 'Checkpoint closed or cancelled; no new scans are accepted. An accepted attempt has its own 60-second deadline unless explicitly cancelled. Open a new checkpoint window to resume scanning.';
      } else if ([400, 403, 404, 409].includes(error.status)) {
        $('#qr-status').textContent = `${error.message} Refresh the page and sign in again if required.`;
      } else {
        $('#qr-status').textContent = 'QR refresh interrupted. The old code has been hidden; retrying in 2 seconds…';
        qrTimer = setTimeout(tick, 2000);
      }
    } finally {
      clearTimeout(requestTimeout);
      if (qrRequest === request) qrRequest = null;
    }
  }
  await tick();
  if (generation === qrGeneration) reveal('#qr-display');
}

$('#hide-qr').addEventListener('click', hideQR);
$('#close-detail').addEventListener('click', () => {
  const href = $('#close-detail').dataset.backHref || '/sessions';
  navigate(href).catch(noticeError);
});
bind('#session-form', async form => {
  const values = formData(form);
  if (courseContext) values.offering_id = courseContext.id;
  const session = await api('/sessions', values);
  form.reset();
  if (courseContext) $('#class-date').value = values.held_on;
  notice(courseContext ? 'Session created with the course roster.' : 'Session created. Enrol students below.');
  await navigate(`/sessions/${encodeURIComponent(session.id)}`);
});

/* Boot & Background Polling */
function updateBrowserCompatWarning() {
  const banner = $('#browser-compat-warning');
  if (!banner) return;
  const ua = navigator.userAgent || '';
  const restrictedWebView = /\b(FBAN|FBAV|Instagram|Line\/|MicroMessenger|Snapchat)\b|;\s*wv\)/i.test(ua);
  let warning = '';
  if (!window.PublicKeyCredential || !navigator.credentials) {
    warning = 'Passkeys are unavailable in this browser. Open this address in Safari (iPhone) or Chrome (Android).';
    reportClientDiagnostic('browser_compat', 'NoWebAuthn', 'landing_warning');
  } else if (restrictedWebView) {
    warning = 'In-app browsers often block passkeys and camera access. Open this address in Safari (iPhone) or Chrome (Android).';
    reportClientDiagnostic('browser_compat', 'WebView', 'landing_warning');
  }
  banner.textContent = warning;
  banner.hidden = !warning;
}
window.addEventListener('error', event => {
  reportClientDiagnostic('js_runtime', event?.error?.name || 'WindowError', 'uncaught');
});
window.addEventListener('unhandledrejection', event => {
  const err = event?.reason;
  if (err?.handledAuth) return;
  reportClientDiagnostic('js_runtime', err?.name || 'UnhandledRejection', 'promise');
});
async function boot() {
  updateBrowserCompatWarning();
  cachedExportSections = {};
  exportPreviewSequence++;
  try { me = await api('/me'); }
  catch (error) {
    if (error.status !== 401) noticeError(error);
    loadTrialProgrammes();
    return;
  }
  $('#identity').textContent = `${me.name} · ${me.role}`;
  if ($('#landing-shell')) $('#landing-shell').hidden = true;
  if ($('#app-shell')) $('#app-shell').hidden = false;
  $('#intro-hero').hidden = true;
  $('#auth-panel').hidden = true;
  $('#workspace').hidden = false;
  buildSidebar();
  academic = createAcademicWorkspace({
    api, el, field, action, pageControls, notice, noticeError, confirmAction, user: me, navigate, onCourseReady, onOverviewReady,
  });
  await renderRoute();
  updatePolling(false);
}

const sessionPoller = createPoller({
  poll: () => {
    if (currentRoute.page === 'dashboard') {
      return refreshStudentDashboardLive(routeGeneration);
    }
    if (currentRoute.page === 'session' && selected) {
      return showStudentSession(selected, { preserveStatus: true }).catch(noticeError);
    }
    return refresh().catch(noticeError);
  },
  canPoll: () => me?.role === 'student'
    && (currentRoute.page === 'dashboard' || Boolean(courseFilter) || (currentRoute.page === 'session' && Boolean(selected)))
    && !processing && !scanner && !cameraStarting && !refreshRequests && !document.hidden && navigator.onLine,
  delay: () => {
    if (currentRoute.page === 'dashboard') return 12000;
    if (currentRoute.page === 'session') return 15000;
    return sessions.some(session => session.windows.some(window => window.open)) ? 30000 : 60000;
  },
});
function updatePolling(soon = true) {
  sessionPoller.stop();
  if (me && !document.hidden && navigator.onLine) sessionPoller.start(soon);
}
document.addEventListener('visibilitychange', () => updatePolling(true));
window.addEventListener('online', () => updatePolling(true));
window.addEventListener('offline', () => updatePolling(false));
window.addEventListener('pagehide', () => sessionPoller.stop());

await boot();
