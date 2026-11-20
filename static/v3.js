import QrScanner from './vendor/qr-scanner.min.js';
import { passkeyFailure } from './passkey_feedback.js';
import { boundaryDiagnostic, locationFailure, checkpointLocationFeedback } from './location_diagnostics.js';
import { createPoller } from './polling.js';

const $ = (selector) => document.querySelector(selector);
let me = null, sessions = [], scanner = null, processing = false, selected = null;
let qrTimer = null, qrGeneration = 0, lastAttempt = null;
let qrExpiryTimer = null, qrRequest = null;
let noticeTimer = null;
let managedStudents = [];
let refreshSequence = 0, refreshRequests = 0;
let sessionOffset = 0, studentOffset = 0, studentRequest = 0;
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
// Support cached HTML from an older backend until that process restarts.
if (!$('#session-scope')) {
  const controls = el('div', undefined, 'form-row');
  const scope = el('select'); scope.id = 'session-scope';
  for (const [value, label] of [['active', 'Active sessions'], ['archived', 'Archived sessions'], ['all', 'All sessions']]) {
    const option = el('option', label); option.value = value; scope.append(option);
  }
  const search = el('input'); search.id = 'session-search'; search.type = 'search';
  controls.append(field('Session view', scope), field('Find a session', search));
  $('#sessions').before(controls);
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
  const result = await response.json();
  if (!response.ok) {
    const error = new Error(result.message || 'Request failed.'); error.status = response.status; error.state = result.state; throw error;
  }
  return result;
}
function formData(form) { return Object.fromEntries(new FormData(form)); }
function decode(value) {
  const binary = atob(value.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4-value.length%4)%4));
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
    throw new Error(passkeyFailure(error, registration, performance.now() - started, options.timeout || 60000));
  }
  return credentialJSON(credential);
}
function bind(form, handler) {
  $(form).addEventListener('submit', async event => {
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
  const { challenge_id, options } = await api('/auth/register/options', formData(form));
  notice('Complete the phone passkey setup now. Registration currently has a 60-second limit; keep this tab open.', false, true);
  const credential = await deviceVerify(options, true);
  await api('/auth/register/complete', { challenge_id, credential });
  form.reset(); notice('Passkey registered. Your fingerprint stays on your device.'); await boot();
});
$('#logout').addEventListener('click', async () => {
  try { await api('/auth/logout', {}); stopCamera(); hideQR(); location.reload(); }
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
async function verifyCheckpoint(payload) {
  if (processing) return;
  let reportedAccuracy;
  processing = true; lastAttempt = null; stopCamera(); $('#retry-result').hidden = true;
  try {
    if (!payload.startsWith('SAT3:')) throw new Error('This is not an attendance QR.');
    $('#attempt-status').textContent = 'Submitting scan…';
    const attempt = await api('/attempts', { qr: payload });
    lastAttempt = attempt.attempt_id;
    $('#attempt-status').textContent = `${attempt.stage} scan accepted. Complete device and location verification now (under 60 seconds).`;
    reveal('#attempt-status');
    const credential = await deviceVerify(attempt.options);
    const location = await locationSample();
    reportedAccuracy = location.accuracy_m;
    $('#attempt-status').textContent = 'Confirming checkpoint…';
    const result = await api(`/attempts/${lastAttempt}/complete`, { credential, location });
    const message = checkpointLocationFeedback(result.message, result.state, reportedAccuracy);
    notice(message || attendanceLabel(result.attendance), Boolean(message), Boolean(message));
    $('#attempt-status').textContent = message ? `${message} ${attendanceLabel(result.attendance)}` : attendanceLabel(result.attendance);
    reveal('#attempt-status');
    await refresh();
  } catch (error) {
    const message = checkpointLocationFeedback(error.message, error.state, reportedAccuracy);
    notice(message, true); $('#attempt-status').textContent = `${message} Verification incomplete. Rescan an open checkpoint or request review.`;
    reveal('#attempt-status');
    if (lastAttempt) {
      $('#retry-result').hidden = false;
      try { await api(`/attempts/${lastAttempt}/failure`, {}); } catch { /* Result lookup handles an uncertain network response. */ }
    }
  } finally { processing = false; }
}
$('#retry-result').addEventListener('click', async () => {
  try {
    const result = await api(`/attempts/${lastAttempt}`);
    notice(`${result.status}: ${attendanceLabel(result.attendance)}`); await refresh();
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
  await refresh();
  reveal(me.role === 'student' ? '#student-tools' : '#workspace-title');
}
async function loadAdmin() {
  await Promise.all([loadAccountChoice('#professor-select', 'professor'), loadAccountChoice('#recovery-user', 'all')]);
  setupStudentManagement();
  await renderStudents();
  const { boundary } = await api('/boundary');
  if (boundary) for (const key of ['label', 'latitude', 'longitude', 'radius_m', 'accuracy_limit_m']) $('#boundary-form').elements[key].value = boundary[key];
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
    const help = el('p', 'One-time diagnostic on this device using the current form values. It does not save the boundary, store the location or mark attendance.', 'hint');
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
  panel.append(el('h2', 'Student accounts'), el('p', 'Deactivation blocks access across all classes. Attendance history is retained. Reactivation requires a fresh sign-in.'));
  const filter = el('select'); filter.id = 'student-scope';
  for (const [value, label] of [['active', 'Active students'], ['inactive', 'Inactive students'], ['all', 'All students']]) {
    const option = el('option', label); option.value = value; filter.append(option);
  }
  const search = el('input'); search.type = 'search'; search.id = 'student-search';
  const controls = el('div', undefined, 'form-row');
  controls.append(field('Student view', filter), field('Search name or reference', search));
  const list = el('div'); list.id = 'student-list';
  panel.append(controls, list); $('#admin-tools').append(panel);
  const reload = () => { studentOffset = 0; return renderStudents(); };
  filter.addEventListener('change', () => reload().catch(error => notice(error.message, true)));
  search.addEventListener('input', debounce(reload));
}
async function renderStudents() {
  const sequence = ++studentRequest;
  const scope = $('#student-scope').value, query = $('#student-search').value.trim().toLowerCase();
  const result = await api(`/users?role=student&active=${scope}&q=${encodeURIComponent(query)}&limit=25&offset=${studentOffset}`);
  if (sequence !== studentRequest) return;
  managedStudents = result.users;
  const list = $('#student-list'); list.replaceChildren();
  for (const student of managedStudents) {
    if (scope === 'active' && !student.active || scope === 'inactive' && student.active) continue;
    if (!`${student.reference} ${student.name}`.toLowerCase().includes(query)) continue;
    const row = el('article', undefined, 'card');
    row.append(el('h3', `${student.name} (${student.reference})`), el('span', student.active ? 'Active' : 'Inactive', 'badge'));
    const reason = el('input'); reason.maxLength = 300;
    reason.value = reasonDrafts.get(student.id) || '';
    reason.addEventListener('input', () => reasonDrafts.set(student.id, reason.value));
    row.append(field(`Reason for changing ${student.reference} status`, reason));
    row.append(action(student.active ? 'Deactivate student' : 'Reactivate student', async () => {
      if (!reason.value.trim()) { notice('Enter a reason for this account status change.', true); reason.focus(); return; }
      const explanation = student.active ? 'This ends their access across all classes and cancels unfinished attempts. History is retained.' : 'The student must sign in again. Previous sessions and cancelled attempts stay invalid.';
      if (!confirm(`${student.active ? 'Deactivate' : 'Reactivate'} ${student.reference}? ${explanation}`)) return;
      await api(`/users/${student.id}/status`, { active: !student.active, reason: reason.value });
      reasonDrafts.delete(student.id);
      notice(`Student ${student.active ? 'deactivated' : 'reactivated'}. Attendance history preserved.`);
      await loadAdmin(); reveal('#student-management');
    }, student.active ? 'danger' : 'quiet'));
    list.append(row);
  }
  if (!list.childElementCount) list.append(el('p', 'No students match this view.'));
  list.append(pageControls(result.page, offset => { studentOffset = offset; return renderStudents(); }, 'accounts'));
}
async function refresh() {
  if (!me) return;
  const sequence = ++refreshSequence;
  refreshRequests++;
  try {
    const result = await api(`/sessions?scope=${$('#session-scope').value}&limit=25&offset=${sessionOffset}&q=${encodeURIComponent($('#session-search').value)}`);
    if (sequence !== refreshSequence) return;
    sessions = result.sessions;
    renderSessions();
    $('#session-pagination')?.remove();
    const pager = pageControls(result.page, offset => { sessionOffset = offset; return refresh(); }, 'sessions');
    pager.id = 'session-pagination'; $('#sessions').after(pager);
  } finally { refreshRequests--; }
}
function renderSessions() {
  const container = $('#sessions'); container.replaceChildren();
  const query = $('#session-search').value.trim().toLowerCase();
  for (const session of sessions) {
    if (!session.title.toLowerCase().includes(query)) continue;
    const card = el('article', undefined, 'card'); card.append(el('span', 'CLASS SESSION', 'step'), el('h2', session.title));
    if (session.archived_at != null) card.append(el('span', 'Archived · history retained', 'badge'));
    for (const stage of ['START', 'END']) {
      const window = session.windows.find(w => w.stage === stage);
      card.append(el('p', `${stage}: ${window?.open ? 'Open until ' + new Date(window.closes_at * 1000).toLocaleTimeString() : 'Closed or not yet open'}`, 'session-meta'));
    }
    if (me.role === 'student') {
      card.append(el('span', attendanceLabel(session.attendance), 'badge'));
      const reason = el('select'); reason.setAttribute('aria-label', `Review reason for ${session.title}`);
      for (const [value, label] of [['TECHNICAL_ISSUE', 'Technical problem'], ['DISPUTED_RESULT', 'Dispute attendance'], ['OTHER', 'Other review']]) {
        const option = el('option', label); option.value = value; reason.append(option);
      }
      const request = action('Request review', async () => {
        await api(`/sessions/${session.id}/review-request`, { reason: reason.value }); notice('Review requested.'); await refresh();
      }, 'quiet');
      const box = el('div', undefined, 'review-row'); box.append(reason, request); card.append(box);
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
$('#refresh').addEventListener('click', () => refresh().catch(error => notice(error.message, true)));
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
  $('#session-detail').hidden = false; $('#detail-title').textContent = session.title;
  const controls = $('#detail-controls'); controls.replaceChildren();
  const archived = session.archived_at != null;
  controls.append(action(archived ? 'Restore session' : 'Archive session', async () => {
    if (!confirm(archived ? 'Restore this session? Old windows and QR codes will stay closed.' : 'Archive this session and preserve its records? Close checkpoints and let accepted attempts finish first.')) return;
    await api(`/sessions/${id}/archive`, { archived: !archived });
    hideQR(); $('#session-scope').value = archived ? 'active' : 'archived';
    sessionOffset = 0;
    notice(archived ? 'Session restored. Open a new checkpoint when ready.' : 'Session archived. History and review remain available.');
    await showSession(id);
  }, 'quiet'));
  if (archived) {
    controls.append(el('p', 'Archived session: attendance history and authorised review remain available. Restore it to open checkpoints or enrol students.'));
    await loadRoster(id); reveal('#session-detail'); return;
  }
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
    if (window?.open) {
      actions.append(action(`Display ${stage} QR`, () => showQR(window.id, stage), 'quiet'));
      actions.append(action(`Close ${stage}`, async () => { await api(`/windows/${window.id}/close`, {}); hideQR(); await showSession(id); }, 'quiet'));
      actions.append(action(`Cancel ${stage} attempts`, async () => {
        if (!confirm('Security cancellation also cancels in-flight attempts. Continue?')) return;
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
  const { attendance, page } = await api(`/sessions/${id}/attendance?limit=100&offset=${offset}`);
  const container = $('#roster'); container.replaceChildren(el('h3', 'Attendance & review'));
  const table = el('table'); const heading = el('tr');
  for (const label of ['Student', 'Checkpoints', 'Result']) heading.append(el('th', label)); table.append(heading);
  for (const row of attendance) {
    const tr = el('tr'); tr.append(el('td', `${row.name} (${row.reference})`), el('td', row.checkpoints.join(' + ') || '—'), el('td', attendanceLabel(row)));
    table.append(tr);
  }
  const wrap = el('div', undefined, 'table-wrap'); wrap.append(table); container.append(wrap);
  container.append(pageControls(page, next => loadRoster(id, next), 'students'));
  if (!attendance.length) container.append(el('p', 'No students enrolled yet.'));
  for (const student of attendance) {
    const request = student.review_reason ? { reason: student.review_reason } : null;
    const details = el('details'); details.append(el('summary', `Review ${student.name}${request ? ' · ' + request.reason.replaceAll('_', ' ') : ''}`));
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
    })); container.append(details);
  }
}
function hideQR() {
  clearTimeout(qrTimer); clearTimeout(qrExpiryTimer); qrRequest?.abort(); qrRequest = null;
  qrGeneration++; $('#qr-display').hidden = true; $('#qr-image').removeAttribute('src');
}
async function showQR(windowId, stage) {
  hideQR(); const generation = qrGeneration;
  $('#qr-display').hidden = false; $('#qr-stage').textContent = stage;
  $('#qr-status').textContent = 'Loading a fresh QR…';
  async function tick() {
    const request = new AbortController(); qrRequest = request;
    const started = performance.now();
    const requestTimeout = setTimeout(() => request.abort(), 5000);
    try {
      const qr = await api(`/windows/${windowId}/qr`, undefined, request.signal);
      if (generation !== qrGeneration) return;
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
      qrTimer = setTimeout(tick, 4000);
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
$('#close-detail').addEventListener('click', () => { hideQR(); selected = null; $('#session-detail').hidden = true; reveal('#sessions'); });
bind('#session-form', async form => {
  const session = await api('/sessions', formData(form));
  $('#session-scope').value = 'active'; $('#session-search').value = '';
  sessionOffset = 0;
  form.reset(); notice('Session created. Enrol students below.'); await showSession(session.id);
});
bind('#boundary-form', async form => {
  const data = formData(form); for (const key of ['latitude', 'longitude', 'radius_m', 'accuracy_limit_m']) data[key] = Number(data[key]);
  await api('/boundary', data); notice('Boundary version saved. Accepted attempts retain their previous boundary.');
});
function showInvitation(result) {
  $('#invitation-result').hidden = false;
  $('#invitation-result').textContent = `Single-use invitation (15 minutes): ${result.invitation}. Deliver directly after identity checking.`;
  reveal('#invitation-result');
}
bind('#user-form', async form => { showInvitation(await api('/users', formData(form))); form.reset(); await loadAdmin(); notice('Account provisioned. Deliver the invitation securely.'); });
bind('#recovery-form', async form => {
  if (!confirm('Revoke existing passkeys and sessions for this account?')) return;
  const data = formData(form); data.identity_checked = form.elements.identity_checked.checked;
  showInvitation(await api(`/users/${data.user_id}/recover`, data)); notice('Recovery invitation issued after identity recheck.');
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
