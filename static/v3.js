import QrScanner from './vendor/qr-scanner.min.js';
import { passkeyFailure } from './passkey_feedback.js';
import { boundaryDiagnostic, locationFailure, checkpointLocationFeedback } from './location_diagnostics.js';
import { createPoller } from './polling.js';
import { createAcademicWorkspace } from './courses.js';

const $ = (selector) => document.querySelector(selector);
let academic = null, courseContext = null, courseFilter = null;
let me = null, sessions = [], scanner = null, processing = false, selected = null;
let qrTimer = null, qrGeneration = 0, lastAttempt = null, pendingAttempt = null, lastSubmission = null, lastServerTime = 0;
let qrExpiryTimer = null, qrRequest = null, qrCountdownTimer = null, qrLiveTimer = null;
let noticeTimer = null;
let managedStudents = [];
let refreshSequence = 0, refreshRequests = 0;
let sessionOffset = 0, studentOffset = 0, studentRequest = 0, auditOffset = 0;
const reasonDrafts = new Map(), choiceStates = new Map();

function debounce(handler) {
  let timer;
  return () => { clearTimeout(timer); timer = setTimeout(() => Promise.resolve(handler()).catch(error => notice(error.message, true)), 300); };
}
function pageControls(page, change, label) {
  const controls = el('div', undefined, 'actions');
  if (!page) return controls;
  const previous = action(`Previous ${label}`, () => change(Math.max(0, page.offset - page.limit)), 'quiet');
  const next = action(`Next ${label}`, () => change(page.next_offset), 'quiet');
  previous.disabled = page.offset === 0; next.disabled = !page.has_more;
  controls.append(previous, el('span', `Page ${Math.floor(page.offset / page.limit) + 1}`), next);
  return controls;
}
const el = (tag, content, className) => {
  const node = document.createElement(tag);
  if (content !== undefined) node.textContent = content;
  if (className) node.className = className;
  return node;
};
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
  const dismiss = el('button', '×', 'notice-dismiss'); dismiss.type = 'button';
  dismiss.setAttribute('aria-label', 'Dismiss notification');
  dismiss.addEventListener('click', dismissNotice);
  node.replaceChildren(content, dismiss); node.hidden = false;
  node.className = error ? 'notice error' : 'notice';
  if (!error && !persistent) noticeTimer = setTimeout(() => {
    if (!node.matches(':hover') && !node.contains(document.activeElement)) dismissNotice();
  }, 8000);
}
function reveal(selector) {
  const node = $(selector);
  if (!node || node.hidden) return;
  node.setAttribute('tabindex', '-1');
  node.focus({ preventScroll: true });
  node.scrollIntoView({ behavior: 'instant', block: 'start' });
}
const cookie = (name) => document.cookie.split('; ').find(part => part.startsWith(`${name}=`))?.slice(name.length + 1) || '';
async function api(path, data, signal) {
  const response = await fetch(`/api/v3${path}`, {
    method: data === undefined ? 'GET' : 'POST', credentials: 'same-origin', cache: 'no-store', signal,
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
    const fallback = response.status >= 500
      ? `Server temporarily unavailable (HTTP ${response.status}). Check your result or retry; no absence was created.`
      : `Request failed (HTTP ${response.status}).`;
    const error = new Error(result.message || fallback); error.status = response.status; error.state = result.state; throw error;
  }
  return result;
}
function formData(form) { return Object.fromEntries(new FormData(form)); }
function decode(value) {
  const binary = atob(value.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4 - value.length % 4) % 4));
  return Uint8Array.from(binary, char => char.charCodeAt(0));
}
function encode(buffer) {
  return btoa(String.fromCharCode(...new Uint8Array(buffer))).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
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
    if (credential.response[key]) response[key] = encode(credential.response[key]);
  }
  if (credential.response.getTransports) response.transports = credential.response.getTransports();
  return { id: credential.id, rawId: encode(credential.rawId), type: credential.type,
    response, clientExtensionResults: credential.getClientExtensionResults() };
}
async function deviceVerify(options, registration = false) {
  if (!window.PublicKeyCredential || !navigator.credentials) throw new Error('This browser needs a secure origin and passkey support.');
  const started = performance.now();
  let credential;
  try {
    credential = registration
      ? await navigator.credentials.create({ publicKey: publicKey(options) })
      : await navigator.credentials.get({ publicKey: publicKey(options) });
  } catch (error) {
    const wrapped = new Error(passkeyFailure(error, registration, performance.now() - started, options.timeout || 60000));
    wrapped.passkeyErrorName = error?.name || '';
    throw wrapped;
  }
  return credentialJSON(credential);
}
function bind(form, handler) {
  $(form)?.addEventListener('submit', async event => {
    event.preventDefault(); const button = event.submitter || event.target.querySelector('button:not([type="button"])'); button.disabled = true;
    try { await handler(event.target); } catch (error) { notice(error.message, true); }
    finally { button.disabled = false; }
  });
}
$('#login').addEventListener('click', async () => {
  $('#login').disabled = true;
  try {
    const { challenge_id, options } = await api('/auth/login/options', {});
    const credential = await deviceVerify(options);
    await api('/auth/login/complete', { challenge_id, credential });
    notice('Signed in securely.'); await boot();
  } catch (error) { notice(error.message, true); }
  finally { $('#login').disabled = false; }
});
bind('#register-form', async form => {
  const values = formData(form);
  const { challenge_id, options } = await api('/auth/register/options', { invitation: values.invitation });
  notice('Complete the device passkey setup now. Registration currently has a 60-second limit; keep this tab open.', false, true);
  const credential = await deviceVerify(options, true);
  await api('/auth/register/complete', { challenge_id, credential, label: values.label || '' });
  form.reset(); notice('Passkey registered. Your device verification stays on your device.'); await boot();
});
$('#logout').addEventListener('click', async () => {
  try { await api('/auth/logout', {}); clearPendingAttempt(); stopCamera(); hideQR(); location.reload(); }
  catch (error) { notice(error.message, true); }
});

function stopCamera() {
  if (scanner) { scanner.destroy(); scanner = null; }
  $('#camera-view').hidden = true; $('#stop-camera').hidden = true;
}
$('#stop-camera').addEventListener('click', stopCamera);
$('#camera').addEventListener('click', async () => {
  try {
    stopCamera(); $('#camera-view').hidden = false; $('#stop-camera').hidden = false;
    scanner = new QrScanner($('#camera-view'), result => { if (!processing) verifyCheckpoint(result.data); },
      { returnDetailedScanResult: true, preferredCamera: 'environment', maxScansPerSecond: 10 });
    await scanner.start();
  } catch (error) { stopCamera(); notice(`Camera unavailable: ${error.message || error}`, true); }
});
$('#qr-file').addEventListener('change', async event => {
  try {
    if (!event.target.files[0]) return;
    const result = await QrScanner.scanImage(event.target.files[0], { returnDetailedScanResult: true });
    await verifyCheckpoint(result.data);
  } catch (error) {
    notice(`Could not decode the QR image: ${error.message || error}. Use a sharp screenshot or crop around the complete QR, keeping its white border. No QR was submitted, so expiry has not been checked.`, true);
  }
  finally { event.target.value = ''; }
});
bind('#payload-form', form => verifyCheckpoint(formData(form).qr));
function locationSample() {
  return new Promise((resolve, reject) => {
    if (!navigator.geolocation) return reject(new Error('Location is not available in this browser.'));
    navigator.geolocation.getCurrentPosition(
      position => resolve({ latitude: position.coords.latitude, longitude: position.coords.longitude, accuracy_m: position.coords.accuracy }),
      error => reject(new Error(`${locationFailure(error)} No absence was created.`)),
      { enableHighAccuracy: true, maximumAge: 0, timeout: 12000 },
    );
  });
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
    credential: submission.credential, location: submission.location,
  });
  lastSubmission = null;
  clearPendingAttempt();
  $('#retry-submit').hidden = true;
  const message = checkpointLocationFeedback(result.message, result.state, submission.reportedAccuracy);
  notice(message || attendanceLabel(result.attendance), Boolean(message), Boolean(message));
  $('#attempt-status').textContent = message ? `${message} ${attendanceLabel(result.attendance)}` : attendanceLabel(result.attendance);
  reveal('#attempt-status');
  if (academic) await academic.start();
  else await refresh();
}
async function finishWithCredential(attempt, credential) {
  let reportedAccuracy, reachingComplete = false;
  try {
    const location = await locationSample();
    reportedAccuracy = location.accuracy_m;
    lastSubmission = { attemptId: attempt.attempt_id, credential, location, reportedAccuracy, deadline: attempt.deadline };
    reachingComplete = true;
    await submitCompletion(lastSubmission);
  } catch (error) {
    await handleAttemptError(error, attempt, false, reachingComplete, reportedAccuracy);
  }
}
async function handleAttemptError(error, attempt, allowGestureRetry, reachingComplete = false, reportedAccuracy = undefined) {
  const message = checkpointLocationFeedback(error.message, error.state, reportedAccuracy);
  const canRetryGesture = allowGestureRetry && attempt && error.passkeyErrorName === 'NotAllowedError'
    && performance.now() < attempt._localDeadlineMs;
  if (canRetryGesture) {
    pendingAttempt = attempt;
    notice(message, true);
    $('#attempt-status').textContent = `${message} Your scan is still accepted under the original 60-second limit — tap Continue passkey verification to prompt your device again, or cancel to record it for review.`;
    $('#continue-verify').hidden = false; $('#cancel-attempt').hidden = false;
    reveal('#attempt-status');
    return;
  }
  clearPendingAttempt();
  const retryable = reachingComplete && (!error.status || error.status === 429 || error.status >= 500);
  notice(message, true);
  if (retryable && lastSubmission) {
    $('#attempt-status').textContent = `${message} Your accepted scan is still open — click Retry verification submission or Check submitted result before the 60-second limit.`;
    $('#retry-submit').hidden = false; $('#retry-result').hidden = false;
  } else {
    lastSubmission = null; $('#retry-submit').hidden = true;
    $('#attempt-status').textContent = `${message} Verification incomplete. Rescan an open checkpoint or request review.`;
    if (lastAttempt) {
      $('#retry-result').hidden = false;
      try { await api(`/attempts/${lastAttempt}/failure`, {}); } catch { /* Result lookup handles an uncertain network response. */ }
    }
  }
  reveal('#attempt-status');
}
async function verifyCheckpoint(payload) {
  if (processing) return;
  let attempt = null;
  processing = true; lastAttempt = null; lastSubmission = null; clearPendingAttempt(); stopCamera();
  $('#retry-result').hidden = true; $('#retry-submit').hidden = true;
  try {
    if (!payload.startsWith('SAT3:')) throw new Error('This is not an attendance QR.');
    $('#attempt-status').textContent = 'Submitting scan…';
    attempt = await api('/attempts', { qr: payload });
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
  processing = true; $('#continue-verify').disabled = true;
  try {
    // Invoke navigator.credentials.get() synchronously inside this user tap (no prior await) for Safari/WebKit compatibility.
    const credential = await deviceVerify(attempt.options);
    clearPendingAttempt();
    await finishWithCredential(attempt, credential);
  } catch (error) {
    await handleAttemptError(error, attempt, true, false, undefined);
  } finally { processing = false; $('#continue-verify').disabled = false; }
});
$('#cancel-attempt')?.addEventListener('click', async () => {
  if (!pendingAttempt || processing) return;
  const attemptId = pendingAttempt.attempt_id;
  processing = true; clearPendingAttempt();
  try {
    await api(`/attempts/${attemptId}/failure`, {});
    notice('Verification cancelled and recorded for review. No absence was created.', true);
    $('#attempt-status').textContent = 'Verification cancelled and recorded for review. Rescan an open checkpoint or request review.';
    $('#retry-result').hidden = false;
    if (academic) await academic.start();
    else await refresh();
  } catch (error) { notice(error.message, true); }
  finally { processing = false; }
});
$('#retry-submit').addEventListener('click', async () => {
  if (!lastSubmission || processing) return;
  processing = true; $('#retry-submit').disabled = true;
  try { await submitCompletion(lastSubmission); }
  catch (error) {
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
    await refresh();
  } catch (error) { notice(error.message, true); }
});

async function loadMyCredentials() {
  const box = $('#my-credentials-list');
  if (!box) return;
  const { credentials } = await api('/me/credentials');
  box.replaceChildren();
  for (const cred of credentials) {
    const row = el('div', undefined, 'roster-entry');
    const title = cred.label || `Passkey ${cred.id.slice(0, 8)}…`;
    const meta = `${cred.backed_up ? 'Synced' : 'Device-bound'} · ${cred.revoked ? 'Revoked' : 'Active'}${cred.last_used_at ? ' · Last used ' + new Date(cred.last_used_at * 1000).toLocaleString() : ''}`;
    row.append(el('span', `${title} — ${meta}`));
    box.append(row);
  }
  if (!credentials.length) box.append(el('p', 'No registered passkeys found.'));
}
$('#account-privacy-panel')?.addEventListener('toggle', () => {
  if ($('#account-privacy-panel').open) loadMyCredentials().catch(e => notice(e.message, true));
});
$('#export-my-data')?.addEventListener('click', async () => {
  try {
    const data = await api('/me/export');
    const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const link = el('a'); link.href = url; link.download = `attendance-data-${me.reference}.json`;
    link.click(); URL.revokeObjectURL(url);
    notice('Personal data export downloaded.');
  } catch (error) { notice(error.message, true); }
});

async function boot() {
  try { me = await api('/me'); }
  catch (error) {
    if (error.status !== 401) notice(error.message, true);
    return;
  }
  $('#identity').textContent = `${me.name} · ${me.role}`;
  $('#auth-panel').hidden = true; $('#workspace').hidden = false; $('#logout').hidden = false;
  $('#student-tools').hidden = me.role !== 'student'; $('#professor-tools').hidden = me.role === 'student';
  $('#admin-tools').hidden = me.role !== 'admin'; $('#professor-field').hidden = me.role !== 'admin';
  $('#workspace-title').textContent = me.role === 'student' ? 'My classes' : 'Classroom management';
  if (me.role === 'admin') await loadAdmin();
  if (!academic) academic = createAcademicWorkspace({ api, el, field, action, pageControls, notice, confirmAction, user: me, onNavigate: academicNavigate });
  await academic.start();
  reveal('#workspace-title');
}
async function academicNavigate(state) {
  hideQR(); selected = null; $('#session-detail').hidden = true;
  courseContext = state.context || null;
  courseFilter = state.view === 'existing' ? 'none' : courseContext?.id || null;
  sessionOffset = 0; $('#session-search').value = ''; $('#session-scope').value = 'active';
  const showSessions = Boolean(courseFilter) && !state.loading;
  $('#sessions').hidden = !showSessions;
  $('#session-scope').parentElement.parentElement.hidden = !showSessions;
  $('#session-pagination')?.remove();
  $('#admin-tools').hidden = !(me.role === 'admin' && state.view === 'admin');
  $('#professor-tools').hidden = !showSessions || me.role === 'student' || Boolean(courseContext && (!courseContext.can_manage || courseContext.archived));
  $('#professor-field').hidden = me.role !== 'admin' || Boolean(courseContext);
  let dateField = $('#class-date');
  if (!dateField) {
    dateField = el('input'); dateField.id = 'class-date'; dateField.name = 'held_on'; dateField.type = 'date';
    $('#session-form').prepend(field('Class date', dateField));
  }
  dateField.parentElement.hidden = !courseContext; dateField.required = Boolean(courseContext);
  if (courseContext) {
    dateField.min = courseContext.starts_on; dateField.max = courseContext.ends_on;
    const today = new Date();
    const localDate = `${today.getFullYear()}-${String(today.getMonth() + 1).padStart(2, '0')}-${String(today.getDate()).padStart(2, '0')}`;
    dateField.value = localDate >= dateField.min && localDate <= dateField.max ? localDate : dateField.min;
  }
  if (showSessions) {
    await refresh();
    if (state.session && me.role !== 'student') await showSession(state.session);
  } else sessions = [];
}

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

async function loadAdmin(reloadBoundary = true) {
  await Promise.all([loadAccountChoice('#professor-select', 'professor'), loadAccountChoice('#recovery-user', 'all')]);
  setupStudentManagement();
  setupAuditViewer();
  await renderStudents();
  if (reloadBoundary) {
    const { boundary, zones } = await api('/boundary');
    if (boundary) {
      $('#boundary-form').elements.zone_key.value = boundary.zone_key || 'campus';
      $('#boundary-shape').value = boundary.shape || 'circle';
      if ($('#boundary-advanced')) $('#boundary-advanced').open = boundary.shape === 'polygon' || Boolean(boundary.zone_key && boundary.zone_key !== 'campus');
      toggleBoundaryShape();
      for (const key of ['label', 'latitude', 'longitude', 'radius_m', 'accuracy_limit_m']) $('#boundary-form').elements[key].value = boundary[key];
      if (boundary.polygon) $('#boundary-polygon').value = JSON.stringify(boundary.polygon);
    }
    if (zones?.length && $('#boundary-zones')) {
      $('#boundary-zones').textContent = 'Active zones: ' + zones.map(z => `${z.zone_key} (${z.shape}, ${z.label})`).join(' · ');
    }
  }
  if (!$('#boundary-diagnostic')) {
    const output = el('p'); output.id = 'boundary-diagnostic'; output.setAttribute('role', 'status');
    const button = action('Check this boundary on this device', async () => {
      const form = $('#boundary-form');
      if (!form.reportValidity()) return;
      const values = formData(form);
      for (const key of ['latitude', 'longitude', 'radius_m', 'accuracy_limit_m']) values[key] = Number(values[key]);
      output.textContent = 'Requesting one location sample on this device…';
      try { output.textContent = boundaryDiagnostic(await locationSample(), values); }
      catch (error) { output.textContent = error.message; }
    }, 'quiet');
    const help = el('p', 'One-time diagnostic on this device using the current circle values. It does not save the boundary, store the location or mark attendance.', 'hint');
    $('#boundary-form').after(help, button, output);
    $('#boundary-form').addEventListener('input', () => { output.textContent = 'Boundary form changed. Run the diagnostic again.'; });
  }
}
async function loadAccountChoice(selector, role, append = false) {
  const select = $(selector);
  let state = choiceStates.get(selector);
  if (!state) {
    const search = el('input'); search.type = 'search'; search.maxLength = 120;
    const more = action('Load more accounts', () => loadAccountChoice(selector, role, true), 'quiet');
    const label = field(role === 'professor' ? 'Find professor' : 'Find recovery account', search);
    select.parentElement.after(label, more);
    state = { search, more, next: 0, sequence: 0 }; choiceStates.set(selector, state);
    search.addEventListener('input', debounce(() => loadAccountChoice(selector, role)));
  }
  const sequence = ++state.sequence, previous = select.value;
  const data = await api(`/users?role=${role}&active=active&limit=50&offset=${append ? state.next : 0}&q=${encodeURIComponent(state.search.value)}`);
  if (sequence !== state.sequence) return;
  if (!append) select.replaceChildren();
  for (const user of data.users) {
    const option = el('option', `${user.reference} · ${user.name}`); option.value = user.id; select.append(option);
  }
  if ([...select.options].some(option => option.value === previous)) select.value = previous;
  state.next = data.page?.next_offset || 0; state.more.hidden = !data.page?.has_more;
}
function setupStudentManagement() {
  if ($('#student-management')) return;
  const panel = el('article', undefined, 'card'); panel.id = 'student-management';
  panel.append(el('h2', 'Account access & passkeys'), el('p', 'Deactivation blocks access across all classes and cancels unfinished attempts. Attendance history is retained. Reactivation requires a fresh sign-in.'));
  const roleFilter = el('select'); roleFilter.id = 'account-role-scope';
  for (const [value, label] of [['student', 'Students'], ['professor', 'Professors'], ['admin', 'Administrators'], ['all', 'All roles']]) {
    const opt = el('option', label); opt.value = value; roleFilter.append(opt);
  }
  const filter = el('select'); filter.id = 'student-scope';
  for (const [value, label] of [['active', 'Active accounts'], ['inactive', 'Inactive accounts'], ['all', 'All statuses']]) {
    const option = el('option', label); option.value = value; filter.append(option);
  }
  const search = el('input'); search.type = 'search'; search.id = 'student-search';
  const controls = el('div', undefined, 'form-row');
  controls.append(field('Role', roleFilter), field('Status view', filter), field('Search name or reference', search));
  const list = el('div'); list.id = 'student-list';
  panel.append(controls, list); $('#admin-tools').append(panel);
  const reload = () => { studentOffset = 0; return renderStudents(); };
  roleFilter.addEventListener('change', () => reload().catch(error => notice(error.message, true)));
  filter.addEventListener('change', () => reload().catch(error => notice(error.message, true)));
  search.addEventListener('input', debounce(reload));
}
async function renderStudents() {
  const sequence = ++studentRequest;
  const role = $('#account-role-scope')?.value || 'student';
  const scope = $('#student-scope').value, query = $('#student-search').value.trim().toLowerCase();
  const result = await api(`/users?role=${role}&active=${scope}&q=${encodeURIComponent(query)}&limit=25&offset=${studentOffset}`);
  if (sequence !== studentRequest) return;
  managedStudents = result.users;
  const list = $('#student-list'); list.replaceChildren();
  for (const account of managedStudents) {
    const row = el('article', undefined, 'card');
    row.append(el('h3', `${account.name} (${account.reference})`), el('span', `${account.role} · ${account.active ? 'Active' : 'Inactive'}`, 'badge'));
    const reason = el('input'); reason.maxLength = 300;
    reason.value = reasonDrafts.get(account.id) || '';
    reason.addEventListener('input', () => reasonDrafts.set(account.id, reason.value));
    row.append(field(`Reason for changing ${account.reference} status`, reason));
    const btnLabel = account.role === 'student'
      ? (account.active ? 'Deactivate student' : 'Reactivate student')
      : (account.active ? 'Deactivate account' : 'Reactivate account');
    row.append(action(btnLabel, async () => {
      if (!reason.value.trim()) { notice('Enter a reason for this account status change.', true); reason.focus(); return; }
      const explanation = account.active ? 'This ends their access across all classes and cancels unfinished attempts. History is retained.' : 'The person must sign in again. Previous sessions and cancelled attempts stay invalid.';
      if (!await confirmAction(`${account.active ? 'Deactivate' : 'Reactivate'} ${account.reference}? ${explanation}`)) return;
      await api(`/users/${account.id}/status`, { active: !account.active, reason: reason.value });
      reasonDrafts.delete(account.id);
      notice(`Account ${account.active ? 'deactivated' : 'reactivated'}. History preserved.`);
      await loadAdmin(false); reveal('#student-management');
    }, account.active ? 'danger' : 'quiet'));
    const credPanel = el('details'); credPanel.append(el('summary', 'Passkeys & rename'));
    const renameIn = el('input'); renameIn.value = account.name; renameIn.maxLength = 120;
    credPanel.append(field('Display name', renameIn), action('Save name', async () => {
      await api(`/users/${account.id}/edit`, { name: renameIn.value });
      notice('Display name updated.'); await loadAdmin(false);
    }, 'quiet'));
    const credBox = el('div'); credPanel.append(credBox);
    credPanel.addEventListener('toggle', async () => {
      if (!credPanel.open) return;
      try {
        const { credentials } = await api(`/users/${account.id}/credentials`);
        credBox.replaceChildren();
        for (const cred of credentials) {
          const item = el('div', undefined, 'roster-entry');
          item.append(el('span', `${cred.label || cred.id.slice(0, 10) + '…'} · ${cred.backed_up ? 'Synced' : 'Device-bound'} · ${cred.revoked ? 'Revoked' : 'Active'}`));
          if (!cred.revoked) item.append(action('Revoke key', async () => {
            if (!await confirmAction(`Revoke this single passkey for ${account.reference}? Other passkeys stay active.`)) return;
            await api(`/users/${account.id}/credentials/${encodeURIComponent(cred.id)}/revoke`, { reason: 'Administrator individual credential revocation' });
            notice('Passkey revoked.'); credPanel.open = false;
          }, 'danger'));
          credBox.append(item);
        }
        if (!credentials.length) credBox.append(el('p', 'No passkeys registered.'));
      } catch (e) { notice(e.message, true); }
    });
    row.append(credPanel);
    list.append(row);
  }
  if (!list.childElementCount) list.append(el('p', 'No students match this view.'));
  list.append(pageControls(result.page, offset => { studentOffset = offset; return renderStudents(); }, 'accounts'));
}

function setupAuditViewer() {
  if ($('#audit-panel')) return;
  const panel = el('article', undefined, 'card'); panel.id = 'audit-panel';
  panel.append(el('h2', 'Audit log & integration status'));
  const intStatus = el('p', ''); intStatus.id = 'integrations-status';
  const form = el('form', undefined, 'form-row');
  const actionInput = el('input'); actionInput.id = 'audit-action'; actionInput.placeholder = 'Exact action (e.g. ATTENDANCE_REVIEWED)';
  const searchInput = el('input'); searchInput.id = 'audit-search'; searchInput.type = 'search'; searchInput.placeholder = 'Search details or target';
  const submit = el('button', 'Filter audit', 'quiet'); submit.type = 'submit';
  form.append(field('Action filter', actionInput), field('Search audit', searchInput), submit);
  const box = el('div'); box.id = 'audit-list';
  panel.append(intStatus, form, box);
  $('#admin-tools').append(panel);
  async function loadAudit(offset = 0) {
    auditOffset = offset;
    const qs = new URLSearchParams({ limit: '25', offset: String(offset), q: searchInput.value });
    if (actionInput.value.trim()) qs.set('action', actionInput.value.trim());
    const [res, status] = await Promise.all([api('/audit?' + qs), api('/integrations/status')]);
    intStatus.textContent = `OIDC SSO: ${status.oidc_sso.enabled ? 'Configured' : 'Disabled'} · LTI 1.3: ${status.lti_1_3.enabled ? 'Configured' : 'Disabled'}`;
    box.replaceChildren();
    const table = el('table');
    const head = el('tr');
    for (const h of ['Time', 'Actor', 'Action', 'Target', 'Details']) head.append(el('th', h));
    table.append(head);
    for (const row of res.audit) {
      const tr = el('tr');
      tr.append(
        el('td', new Date(row.created_at * 1000).toLocaleString()),
        el('td', row.actor_reference || row.actor_id || 'operator/system'),
        el('td', row.action),
        el('td', row.target),
        el('td', row.details),
      );
      table.append(tr);
    }
    const wrap = el('div', undefined, 'table-wrap'); wrap.append(table);
    box.append(wrap);
    if (!res.audit.length) box.append(el('p', 'No audit entries match this filter.'));
    box.append(pageControls(res.page, loadAudit, 'audit entries'));
  }
  form.addEventListener('submit', e => { e.preventDefault(); loadAudit(0).catch(err => notice(err.message, true)); });
  loadAudit(0).catch(() => {});
}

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
    pager.id = 'session-pagination'; $('#sessions').after(pager);
  } finally { refreshRequests--; }
}
function renderSessions() {
  const container = $('#sessions'); container.replaceChildren();
  for (const session of sessions) {
    const card = el('article', undefined, 'card'); card.append(el('span', 'CLASS SESSION', 'step'), el('h2', session.title));
    if (session.held_on) card.append(el('p', session.held_on, 'session-meta'));
    if (session.course) card.append(el('p', `${session.course.code} | ${session.course.semester_label} | ${session.course.section}`, 'session-meta'));
    if (session.cancelled) card.append(el('span', 'Cancelled', 'badge pending'));
    if (session.archived_at != null) card.append(el('span', 'Archived · history retained', 'badge'));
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
      const reason = el('select'); reason.setAttribute('aria-label', `Review reason for ${session.title}`);
      for (const [value, label] of [['TECHNICAL_ISSUE', 'Technical problem'], ['DISPUTED_RESULT', 'Dispute attendance'], ['OTHER', 'Other review']]) {
        const option = el('option', label); option.value = value; reason.append(option);
      }
      const requestBtn = action('Request review', async () => {
        await api(`/sessions/${session.id}/review-request`, { reason: reason.value }); notice('Review requested.'); await refresh();
      }, 'quiet');
      const box = el('div', undefined, 'review-row'); box.append(reason, requestBtn); card.append(box);
    } else card.append(action('Manage session', () => showSession(session.id)));
    container.append(card);
  }
  if (!container.childElementCount) container.append(el('p', 'No sessions match this view.'));
}
$('#session-search').addEventListener('input', debounce(() => { sessionOffset = 0; return refresh(); }));
$('#session-scope').addEventListener('change', () => {
  sessionOffset = 0;
  hideQR(); selected = null; $('#session-detail').hidden = true;
  refresh().catch(error => notice(error.message, true));
});
$('#refresh').addEventListener('click', () => {
  const op = (!($('#qr-display').hidden) && selected && me?.role !== 'student')
    ? loadRoster(selected)
    : (academic ? academic.start() : refresh());
  op.catch(error => notice(error.message, true));
});
function action(label, handler, className = '') {
  const button = el('button', label, className); button.type = 'button';
  button.addEventListener('click', async () => {
    button.disabled = true; try { await handler(); } catch (error) { notice(error.message, true); } finally { button.disabled = false; }
  }); return button;
}
function field(label, input) { const node = el('label', label); node.append(input); return node; }
async function showSession(id) {
  selected = id; await refresh();
  const session = sessions.find(s => s.id === id) || (await api(`/sessions/${id}`)).sessions[0]; if (!session) return;
  academic?.sessionLink(id);
  $('#session-detail').hidden = false; $('#detail-title').textContent = `${session.held_on ? session.held_on + ' | ' : ''}${session.title}`;
  const controls = $('#detail-controls'); controls.replaceChildren();
  const archived = session.archived_at != null;
  const topActions = el('div', undefined, 'actions');
  topActions.append(action(archived ? 'Restore session' : 'Archive session', async () => {
    if (!await confirmAction(archived ? 'Restore this session? Old windows and QR codes will stay closed.' : 'Archive this session and preserve its records? Close checkpoints and let accepted attempts finish first.')) return;
    await api(`/sessions/${id}/archive`, { archived: !archived });
    hideQR(); $('#session-scope').value = archived ? 'active' : 'archived';
    sessionOffset = 0;
    notice(archived ? 'Session restored. Open a new checkpoint when ready.' : 'Session archived. History and review remain available.');
    await showSession(id);
  }, 'quiet'));
  const csvLink = el('a', 'Export CSV', 'button-link quiet');
  csvLink.href = `/api/v3/sessions/${encodeURIComponent(id)}/attendance.csv`;
  topActions.append(csvLink);
  controls.append(topActions);
  if (me.role === 'admin' && !session.offering_id) await academic?.attachControls(controls, id);
  if (archived || session.course_archived || session.cancelled) {
    controls.append(el('p', session.cancelled
      ? 'This class session has been cancelled. Existing evidence remains available for review.'
      : 'Archived session, course or semester: history and authorised review remain available. Restore the archived records to open checkpoints or enrol students.'));
    await loadRoster(id); reveal('#session-detail'); return;
  }
  const editDetails = el('details'); editDetails.append(el('summary', 'Edit or cancel session'));
  const editTitle = el('input'); editTitle.value = session.title; editTitle.maxLength = 120;
  const editZone = el('input'); editZone.value = session.boundary_zone || ''; editZone.placeholder = 'Inherit course/campus zone';
  const editRow = el('div', undefined, 'form-row');
  editRow.append(field('Session title', editTitle), field('Boundary zone override', editZone), action('Save session', async () => {
    await api(`/sessions/${id}/edit`, { title: editTitle.value, boundary_zone: editZone.value || null });
    notice('Session updated.'); await showSession(id);
  }, 'quiet'));
  const cancelReason = el('input'); cancelReason.maxLength = 300; cancelReason.placeholder = 'Reason for cancelling class';
  const cancelRow = el('div', undefined, 'form-row');
  cancelRow.append(field('Cancellation reason', cancelReason), action('Cancel session', async () => {
    if (!cancelReason.value.trim()) { notice('Enter a reason to cancel this session.', true); return; }
    if (!await confirmAction('Cancel this class session? Active windows and open attempts will be cancelled; existing evidence moves to review.')) return;
    await api(`/sessions/${id}/cancel`, { reason: cancelReason.value });
    hideQR(); notice('Session cancelled.'); await showSession(id);
  }, 'danger'));
  editDetails.append(editRow, cancelRow); controls.append(editDetails);
  for (const stage of ['START', 'END']) {
    const row = el('div', undefined, 'card'); row.append(el('h3', `${stage} checkpoint`));
    const duration = el('input'); duration.type = 'number'; duration.min = '1'; duration.max = '1440'; duration.value = '5';
    duration.setAttribute('aria-label', `${stage} duration in minutes`);
    const actions = el('div', undefined, 'actions'); actions.append(field('Duration in minutes (professor selected)', duration));
    actions.append(action(`Open ${stage}`, async () => {
      await api(`/sessions/${id}/windows`, { stage, duration_seconds: Number(duration.value) * 60 });
      notice(`${stage} checkpoint opened.`); await showSession(id);
    }));
    const window = session.windows.find(w => w.stage === stage);
    const scheduled = window && !window.cancelled && window.closed_at == null && window.closes_at > (lastServerTime || Date.now() / 1000);
    if (window?.open) {
      actions.append(action(`Display ${stage} QR`, () => showQR(window.id, stage, id), 'quiet'));
    }
    if (window?.open || scheduled) {
      actions.append(action(`Close ${stage}`, async () => { await api(`/windows/${window.id}/close`, {}); hideQR(); await showSession(id); }, 'quiet'));
      actions.append(action(`Cancel ${stage} attempts`, async () => {
        if (!await confirmAction('Security cancellation also cancels in-flight attempts. Continue?')) return;
        await api(`/windows/${window.id}/close`, { cancel: true }); hideQR(); await showSession(id);
      }, 'danger'));
    }
    row.append(actions); controls.append(row);
  }
  const enrol = el('div', undefined, 'form-row'); const reference = el('input'); reference.placeholder = 'Student reference';
  enrol.append(field('Assign a provisioned student', reference), action('Enrol student', async () => {
    await api(`/sessions/${id}/enrol`, { reference: reference.value }); notice('Student enrolled.'); await showSession(id);
  })); controls.append(enrol);
  await loadRoster(id);
  reveal('#session-detail');
}
async function loadRoster(id, offset = 0) {
  const { attendance, page, summary } = await api(`/sessions/${id}/attendance?limit=100&offset=${offset}`);
  const container = $('#roster'); container.replaceChildren(el('h3', 'Attendance & review'));
  if (summary) {
    container.append(el('p', `Enrolled: ${summary.enrolled} · START verified: ${summary.start_verified} · END verified: ${summary.end_verified}`, 'session-meta'));
  }
  const table = el('table'); const heading = el('tr');
  for (const label of ['Student', 'Checkpoints', 'Result']) heading.append(el('th', label)); table.append(heading);
  for (const row of attendance) {
    const tr = el('tr');
    const cpLabel = (row.checkpoints.join(' + ') || '—') + (row.in_person_stages?.length ? ` (in-person: ${row.in_person_stages.join('+')})` : '');
    tr.append(el('td', `${row.name} (${row.reference})`), el('td', cpLabel), el('td', attendanceLabel(row)));
    table.append(tr);
  }
  const wrap = el('div', undefined, 'table-wrap'); wrap.append(table); container.append(wrap);
  container.append(pageControls(page, next => loadRoster(id, next), 'students'));
  if (!attendance.length) container.append(el('p', 'No students enrolled yet.'));
  for (const student of attendance) {
    const request = student.review_reason ? { reason: student.review_reason } : null;
    const details = el('details'); details.append(el('summary', `Review / in-person fallback: ${student.name}${request ? ' · ' + request.reason.replaceAll('_', ' ') : ''}`));
    const select = el('select'); select.setAttribute('aria-label', `Reviewed result for ${student.reference}`);
    for (const [value, label] of [['PRESENT:ON_TIME', 'Present · on time'], ['PRESENT:LATE', 'Present · late'], ['ABSENT:', 'Absent (human decision)'], ['PENDING_REVIEW:', 'Pending review']]) {
      const option = el('option', label); option.value = value; select.append(option);
    }
    const reason = el('input'); reason.maxLength = 300;
    details.append(field('Reviewed outcome', select), field('Reason (do not enter precise location or biometric data)', reason));
    details.append(action('Save reviewed result', async () => {
      const [state, timing] = select.value.split(':');
      await api(`/sessions/${id}/review`, { student_id: student.id, state, timing: timing || null, reason: reason.value });
      notice('Reviewed result saved with audit evidence.'); await loadRoster(id);
    }));
    const ipStage = el('select');
    for (const [v, l] of [['START', 'START checkpoint'], ['END', 'END checkpoint'], ['BOTH', 'Both START & END']]) {
      const opt = el('option', l); opt.value = v; ipStage.append(opt);
    }
    const ipReason = el('select');
    for (const [v, l] of [['ACCESSIBILITY', 'Accessibility accommodation'], ['DEVICE_UNAVAILABLE', 'No phone / dead battery'], ['TECHNICAL_FAILURE', 'Device/browser failure']]) {
      const opt = el('option', l); opt.value = v; ipReason.append(opt);
    }
    const ipRow = el('div', undefined, 'form-row');
    ipRow.append(field('In-person fallback stage', ipStage), field('Fallback reason', ipReason), action('Verify in person', async () => {
      await api(`/sessions/${id}/in-person`, { student_id: student.id, stage: ipStage.value, reason: ipReason.value });
      notice('In-person verification recorded with audit evidence.'); await loadRoster(id);
    }, 'quiet'));
    details.append(ipRow);
    container.append(details);
  }
}
function hideQR() {
  clearTimeout(qrTimer); clearTimeout(qrExpiryTimer); clearInterval(qrCountdownTimer); clearInterval(qrLiveTimer);
  qrRequest?.abort(); qrRequest = null;
  qrGeneration++;
  if (document.fullscreenElement === $('#qr-display')) document.exitFullscreen?.().catch(() => {});
  $('#qr-display').classList.remove('projector-mode');
  $('#qr-display').hidden = true; $('#qr-image').removeAttribute('src');
  $('#qr-countdown').hidden = true; $('#qr-live-count').textContent = '';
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
  hideQR(); const generation = qrGeneration;
  $('#qr-display').hidden = false; $('#qr-stage').textContent = stage;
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
      const verified = stage === 'START' ? summary.start_verified : summary.end_verified;
      $('#qr-live-count').textContent = `${stage} verified: ${verified} / ${summary.enrolled} enrolled`;
    } catch { /* Non-fatal live counter poll */ }
  }
  qrCountdownTimer = setInterval(updateCountdown, 1000);
  qrLiveTimer = setInterval(updateLiveCount, 5000);
  updateLiveCount();
  async function tick() {
    const request = new AbortController(); qrRequest = request;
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
      // Hide stale pixels conservatively; the server still decides validity.
      const remaining = (qr.expires_at - qr.server_time) * 1000 - (performance.now() - started);
      if (!Number.isFinite(remaining) || remaining <= 0) {
        $('#qr-image').removeAttribute('src');
        $('#qr-status').textContent = 'QR arrived too late to display. Requesting a fresh code…';
        qrTimer = setTimeout(tick, 1000); return;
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
        clearTimeout(qrExpiryTimer); $('#qr-image').removeAttribute('src');
        $('#qr-status').textContent = 'QR expired while loading. Requesting a fresh code…';
        qrTimer = setTimeout(tick, 1000); return;
      }
      $('#qr-status').textContent = 'Current QR · scan now';
      const remainingAfterDecode = (qr.expires_at - qr.server_time) * 1000 - (performance.now() - started);
      qrTimer = setTimeout(tick, Math.max(500, Math.min(4000, remainingAfterDecode - 1200)));
    } catch (error) {
      if (generation !== qrGeneration) return;
      clearTimeout(qrExpiryTimer); $('#qr-image').removeAttribute('src');
      if (error.state === 'WINDOW_CLOSED' || error.state === 'SESSION_ARCHIVED') {
        $('#qr-status').textContent = 'Checkpoint closed or cancelled; no new scans are accepted. An accepted attempt has its own 60-second deadline unless explicitly cancelled. Open a new checkpoint window to resume scanning.';
      } else if ([400, 401, 403, 404, 409].includes(error.status)) {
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
$('#close-detail').addEventListener('click', () => { academic?.sessionLink(null); hideQR(); selected = null; $('#session-detail').hidden = true; reveal('#sessions'); });
bind('#session-form', async form => {
  const values = formData(form);
  if (courseContext) values.offering_id = courseContext.id;
  const session = await api('/sessions', values);
  $('#session-scope').value = 'active'; $('#session-search').value = '';
  sessionOffset = 0;
  form.reset(); if (courseContext) $('#class-date').value = values.held_on;
  notice(courseContext ? 'Session created with the course roster.' : 'Session created. Enrol students below.'); await showSession(session.id);
});
bind('#boundary-form', async form => {
  const raw = formData(form);
  const payload = { label: raw.label, zone_key: raw.zone_key || 'campus', shape: raw.shape || 'circle', accuracy_limit_m: Number(raw.accuracy_limit_m) };
  if (payload.shape === 'polygon') {
    try { payload.polygon = JSON.parse(raw.polygon); }
    catch { throw new Error('Polygon must be valid JSON coordinates: [[lat, lon], ...].'); }
  } else {
    payload.latitude = Number(raw.latitude); payload.longitude = Number(raw.longitude); payload.radius_m = Number(raw.radius_m);
  }
  await api('/boundary', payload); notice('Boundary version saved. Accepted attempts retain their previous boundary.');
  await loadAdmin(true);
});
function showInvitation(result) {
  $('#invitation-result').hidden = false;
  const mins = Math.round((result.expires_in || 900) / 60);
  $('#invitation-result').textContent = `Single-use invitation (${mins} minutes): ${result.invitation}. Deliver directly after identity checking.`;
  reveal('#invitation-result');
}
bind('#user-form', async form => {
  const data = formData(form);
  if (data.ttl_seconds) data.ttl_seconds = Number(data.ttl_seconds);
  showInvitation(await api('/users', data)); form.reset(); await loadAdmin(false); notice('Account provisioned. Deliver the invitation securely.');
});
bind('#bulk-user-form', async form => {
  const data = formData(form);
  const res = await api('/users/bulk', {
    csv: data.csv, ttl_seconds: Number(data.ttl_seconds || 86400),
    skip_existing: form.elements.skip_existing.checked,
  });
  const lines = res.created.map(item => `${item.reference} (${item.role}): ${item.invitation}`);
  if (res.skipped.length) lines.push('Skipped existing: ' + res.skipped.join(', '));
  $('#bulk-invitation-result').hidden = false;
  $('#bulk-invitation-result').textContent = lines.join('\n') || 'No new accounts created.';
  form.reset(); await loadAdmin(false);
  notice(`Provisioned ${res.created.length} account(s). Deliver invitations securely.`);
});
bind('#recovery-form', async form => {
  const data = formData(form);
  const isAddDevice = data.mode === 'invite-device';
  if (!await confirmAction(isAddDevice
    ? 'Issue an additional-device invitation? Existing passkeys remain active.'
    : 'Revoke existing passkeys and sessions for this account?')) return;
  data.identity_checked = form.elements.identity_checked.checked;
  const endpoint = isAddDevice ? `/users/${data.user_id}/invite-device` : `/users/${data.user_id}/recover`;
  showInvitation(await api(endpoint, data));
  notice(isAddDevice ? 'Additional-device invitation issued.' : 'Recovery invitation issued after identity recheck.');
});
const sessionPoller = createPoller({
  poll: refresh,
  canPoll: () => me?.role === 'student' && !processing && !refreshRequests && !document.hidden && navigator.onLine,
  delay: () => sessions.some(session => session.windows.some(window => window.open)) ? 30000 : 60000,
});
function updatePolling() {
  sessionPoller.stop();
  if (!document.hidden && navigator.onLine) sessionPoller.start(true);
}
document.addEventListener('visibilitychange', updatePolling);
window.addEventListener('online', updatePolling);
window.addEventListener('offline', updatePolling);
window.addEventListener('pagehide', () => sessionPoller.stop());
await boot();
updatePolling();
