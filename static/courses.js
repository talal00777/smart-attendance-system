export function createAcademicWorkspace({ api, el, field, action, pageControls, notice, confirmAction, user, onNavigate }) {
  const root = el('section'); root.id = 'academic-panel';
  const nav = el('nav', undefined, 'workspace-nav'); nav.setAttribute('aria-label', 'Workspace');
  document.querySelector('#workspace > .section-title').after(nav, root);
  let state = {}, generation = 0;
  const courseLabel = user.role === 'professor' ? 'My teaching' : user.role === 'admin' ? 'Courses' : 'My courses';
  nav.append(action(courseLabel, () => navigate({ view: 'courses' }), 'quiet'),
    action('Existing sessions', () => navigate({ view: 'existing' }), 'quiet'));
  if (user.role === 'admin') nav.append(action('Administration', () => navigate({ view: 'admin' }), 'quiet'));
  function urlState() {
    const q = new URLSearchParams(location.search);
    return { view: q.get('view') || 'courses', offering: q.get('offering'), session: q.get('session'),
      semester: q.get('semester') || '', scope: q.get('scope') || 'active', q: q.get('q') || '', offset: Number(q.get('offset')) || 0 };
  }
  async function navigate(next, replace = false) {
    const q = new URLSearchParams();
    for (const [key, value] of Object.entries(next)) if (value !== null && value !== undefined && value !== '') q.set(key, String(value));
    history[replace ? 'replaceState' : 'pushState']({}, '', `${location.pathname}?${q}`);
    await render();
  }
  function sessionLink(id) {
    const q = new URLSearchParams(location.search);
    if ((q.get('session') || null) === (id || null)) return;
    if (id) q.set('session', id); else q.delete('session');
    history.pushState({}, '', `${location.pathname}?${q}`); state.session = id;
  }
  function input(name, label, type = 'text') {
    const node = el('input'); node.name = name; node.type = type; node.required = true;
    node.maxLength = type === 'date' ? 10 : 120;
    return { node, label: field(label, node) };
  }
  function form(title, submitLabel, handler, container = root) {
    const card = el('article', undefined, 'card'); card.append(el('h2', title));
    const element = el('form', undefined, 'course-form');
    const button = el('button', submitLabel); button.type = 'submit';
    element.addEventListener('submit', async event => {
      event.preventDefault(); if (!element.reportValidity()) return;
      button.disabled = true;
      try { await handler(Object.fromEntries(new FormData(element))); }
      catch (error) { notice(error.message, true); } finally { button.disabled = false; }
    });
    card.append(element); container.append(card);
    return { element, button };
  }
  async function picker(container, path, key, label, describe, { value = '', blank = false, changed } = {}) {
    const select = el('select'); select.name = key; select.required = !blank;
    select.setAttribute('aria-label', label);
    const search = el('input'); search.type = 'search'; search.placeholder = `Find ${label.toLowerCase()}`;
    search.setAttribute('aria-label', `Find ${label.toLowerCase()}`);
    let next = 0, sequence = 0, timer;
    const more = action(`More ${label.toLowerCase()}`, () => load(true), 'quiet');
    container.append(field(label, select), search, more);
    async function load(append = false) {
      const ticket = ++sequence;
      const response = await api(`${path}${path.includes('?') ? '&' : '?'}limit=50&offset=${append ? next : 0}&q=${encodeURIComponent(search.value)}`);
      if (ticket !== sequence) return;
      const items = response[key];
      if (!append) {
        const selected = select.selectedOptions[0]?.cloneNode(true);
        select.replaceChildren();
        if (blank) { const option = el('option', 'All semesters'); option.value = ''; select.append(option); }
        else { const option = el('option', 'Choose…'); option.value = ''; select.append(option); }
        if (selected?.value) select.append(selected);
      }
      for (const item of items) if (![...select.options].some(option => option.value === item.id)) {
        const option = el('option', describe(item)); option.value = item.id; select.append(option);
      }
      if (value && [...select.options].some(option => option.value === value)) { select.value = value; value = ''; }
      next = response.page?.next_offset; more.hidden = !response.page?.has_more;
    }
    search.addEventListener('input', () => { clearTimeout(timer); timer = setTimeout(() => load().catch(e => notice(e.message, true)), 300); });
    if (changed) select.addEventListener('change', () => changed(select.value).catch(e => notice(e.message, true)));
    await load(); return select;
  }
  async function renderCourses(ticket) {
    root.append(el('h2', courseLabel));
    const controls = el('form', undefined, 'course-filters'); root.append(controls);
    await picker(controls, '/semesters', 'semesters', 'Semester', s => s.label,
      { value: state.semester, blank: true, changed: semester => navigate({ ...state, semester, offset: 0 }) });
    if (ticket !== generation) return;
    const scope = el('select'); scope.setAttribute('aria-label', 'Course view');
    for (const [value, label] of [['active', 'Active courses'], ['archived', 'Archived courses'], ['all', 'All courses']]) {
      const option = el('option', label); option.value = value; scope.append(option);
    }
    scope.value = state.scope; controls.append(field('Course view', scope));
    scope.addEventListener('change', () => navigate({ ...state, scope: scope.value, offset: 0 }).catch(e => notice(e.message, true)));
    const search = el('input'); search.type = 'search'; search.value = state.q; search.maxLength = 120;
    const searchBtn = el('button', 'Search courses', 'quiet'); searchBtn.type = 'submit';
    controls.append(field('Find a course or section', search), searchBtn);
    controls.addEventListener('submit', e => {
      e.preventDefault();
      navigate({ ...state, q: search.value, offset: 0 }).catch(err => notice(err.message, true));
    });
    const result = await api(`/offerings?limit=12&offset=${state.offset}&scope=${encodeURIComponent(state.scope)}&semester_id=${encodeURIComponent(state.semester)}&q=${encodeURIComponent(state.q)}`);
    if (ticket !== generation) return;
    const cards = el('div', undefined, 'grid two'); root.append(cards);
    for (const o of result.offerings) {
      const card = el('article', undefined, 'card');
      card.append(el('span', o.semester_label, 'step'), el('h3', `${o.code} · ${o.title}`),
        el('p', `Section ${o.section} · ${o.professor_name}${o.boundary_zone && o.boundary_zone !== 'campus' ? ' · Zone: ' + o.boundary_zone : ''}`));
      card.append(el('p', `${o.summary.sessions} classes | ${o.summary.present} present records | ${o.summary.pending} pending review`, 'hint'));
      if (o.archived) card.append(el('span', 'Archived', 'badge'));
      card.append(action('Open course', () => navigate({ view: 'course', offering: o.id })));
      cards.append(card);
    }
    if (!result.offerings.length) root.append(el('p', 'No courses match this view. Existing class records are available under Existing sessions.'));
    root.append(pageControls(result.page, offset => navigate({ ...state, offset }), 'courses'));
  }
  async function renderCourse(ticket) {
    const { offering: o } = await api(`/offerings/${encodeURIComponent(state.offering)}`);
    if (ticket !== generation) return;
    root.append(action('Back to courses', () => navigate({ view: 'courses', semester: o.semester_id }), 'quiet'),
      el('h2', `${o.code} · ${o.title}`),
      el('p', `${o.semester_label} · Section ${o.section} · ${o.professor_name}${o.boundary_zone ? ' · Boundary zone: ' + o.boundary_zone : ''}`));
    const counts = el('div', undefined, 'course-counts');
    const labels = { sessions: 'Classes', present: 'Present', late: 'Late (included in present)', absent: 'Reviewed absent', pending: 'Pending review', incomplete: 'Incomplete', open_reviews: 'Open review requests' };
    for (const [key, label] of Object.entries(labels)) counts.append(el('span', `${label}: ${o.summary[key]}`, 'badge'));
    root.append(counts, el('p', user.role === 'student' ? 'These are your records for this course.' : `Counts cover student records in sessions you can manage.${o.active_students !== undefined ? ` Active students: ${o.active_students}.` : ''}`, 'hint'));
    if (o.archived) root.append(el('p', 'Archived course or semester. History and authorised review remain available.'));
    if (o.can_administer) {
      root.append(action(o.archived_at ? 'Restore offering' : 'Archive offering', async () => {
        if (!await confirmAction('Change this offering’s archive status? Records will be retained.')) return;
        await api(`/offerings/${o.id}/archive`, { archived: !o.archived_at }); await render();
      }, 'quiet'));
    }
    if (o.can_manage || o.instructor_role === 'ta') {
      const rosterPanel = el('details'); rosterPanel.append(el('summary', 'Course roster')); root.append(rosterPanel);
      const rosterControls = el('div', undefined, 'form-row'); rosterPanel.append(rosterControls);
      if (o.can_manage && !o.archived) {
        const reference = el('input'); reference.placeholder = 'Student reference';
        rosterControls.append(field('Enrol a student in this course', reference), action('Enrol in course', async () => {
          await api(`/offerings/${o.id}/enrol`, { reference: reference.value }); reference.value = '';
          notice('Student enrolled. New class sessions will include this student.'); await loadRoster();
        }));
      }
      const filterForm = el('form', undefined, 'form-row');
      const filter = el('input'); filter.type = 'search';
      const filterBtn = el('button', 'Search roster', 'quiet'); filterBtn.type = 'submit';
      filterForm.append(field('Find a course student', filter), filterBtn);
      filterForm.addEventListener('submit', e => { e.preventDefault(); loadRoster().catch(err => notice(err.message, true)); });
      rosterPanel.append(filterForm);
      if (o.can_manage && !o.archived) {
        const bulkDetails = el('details'); bulkDetails.append(el('summary', 'Bulk enrol students (CSV)'));
        const bulkArea = el('textarea'); bulkArea.rows = 3; bulkArea.placeholder = 'One student reference per line';
        bulkDetails.append(field('Student references CSV', bulkArea), action('Bulk enrol in course', async () => {
          const res = await api(`/offerings/${o.id}/enrol/bulk`, { csv: bulkArea.value });
          bulkArea.value = '';
          notice(`Enrolled ${res.enrolled.length} student(s).${res.missing.length ? ' Not found: ' + res.missing.join(', ') : ''}`);
          await loadRoster();
        }));
        rosterPanel.append(bulkDetails);
      }
      const list = el('div'); rosterPanel.append(list);
      async function loadRoster(offset = 0) {
        const result = await api(`/offerings/${o.id}/roster?limit=25&offset=${offset}&q=${encodeURIComponent(filter.value)}`);
        if (ticket !== generation) return;
        list.replaceChildren();
        for (const student of result.students) {
          const row = el('div', undefined, 'roster-entry');
          row.append(el('span', `${student.name} (${student.reference}) · ${student.active ? 'Enrolled' : 'Withdrawn'}${student.account_active ? '' : ' · Account inactive'}`));
          if (o.can_manage && !o.archived) row.append(action(student.active ? 'Withdraw from course' : 'Re-enrol', async () => {
            if (!await confirmAction('Update membership for future sessions? Existing session records will stay unchanged.')) return;
            await api(`/offerings/${o.id}/enrol`, { reference: student.reference, active: !student.active }); await loadRoster(offset);
          }, 'quiet'));
          list.append(row);
        }
        if (!result.students.length) list.append(el('p', 'No students match this course roster.'));
        list.append(pageControls(result.page, loadRoster, 'students'));
      }
      await loadRoster();
      if (ticket !== generation) return;
    }
    if (o.can_administer && !o.archived) {
      const teamPanel = el('details'); teamPanel.append(el('summary', 'Co-instructors & TAs')); root.append(teamPanel);
      const teamList = el('div');
      const refInput = el('input'); refInput.placeholder = 'Professor reference';
      const roleSelect = el('select');
      for (const [v, l] of [['co_instructor', 'Co-instructor (roster + sessions)'], ['ta', 'Teaching Assistant (checkpoints + reviews)']]) {
        const opt = el('option', l); opt.value = v; roleSelect.append(opt);
      }
      const addRow = el('div', undefined, 'form-row');
      addRow.append(field('Professor reference', refInput), field('Role', roleSelect), action('Add teaching staff', async () => {
        await api(`/offerings/${o.id}/instructors`, { reference: refInput.value, role: roleSelect.value, active: true });
        refInput.value = ''; notice('Teaching staff updated.'); await loadTeam();
      }));
      teamPanel.append(addRow, teamList);
      async function loadTeam() {
        const res = await api(`/offerings/${o.id}/instructors`);
        if (ticket !== generation) return;
        teamList.replaceChildren();
        for (const staff of res.instructors) {
          const row = el('div', undefined, 'roster-entry');
          row.append(el('span', `${staff.name} (${staff.reference}) · ${staff.role.replace('_', ' ')}`));
          row.append(action('Remove', async () => {
            if (!await confirmAction(`Remove ${staff.reference} from this offering?`)) return;
            await api(`/offerings/${o.id}/instructors`, { reference: staff.reference, active: false });
            notice('Staff member removed.'); await loadTeam();
          }, 'quiet'));
          teamList.append(row);
        }
        if (!res.instructors.length) teamList.append(el('p', 'No co-instructors or TAs assigned.', 'hint'));
      }
      teamPanel.addEventListener('toggle', () => { if (teamPanel.open) loadTeam().catch(e => notice(e.message, true)); });
      const editOffer = el('details'); editOffer.append(el('summary', 'Edit section or boundary zone')); root.append(editOffer);
      const secInput = el('input'); secInput.value = o.section; secInput.maxLength = 40;
      const zoneInput = el('input'); zoneInput.value = o.boundary_zone || 'campus'; zoneInput.maxLength = 40;
      const editRow = el('div', undefined, 'form-row');
      editRow.append(field('Section', secInput), field('Boundary zone key', zoneInput), action('Save offering settings', async () => {
        await api(`/offerings/${o.id}/edit`, { section: secInput.value, boundary_zone: zoneInput.value });
        notice('Offering updated.'); await render();
      }));
      editOffer.append(editRow);
    }
    if (user.role !== 'student') {
      const register = el('details'); register.append(el('summary', 'Course attendance register')); root.append(register);
      const regForm = el('form', undefined, 'form-row');
      const search = el('input'); search.type = 'search'; search.maxLength = 120;
      const regBtn = el('button', 'Search register', 'quiet'); regBtn.type = 'submit';
      const csvLink = el('a', 'Export register CSV', 'button-link quiet');
      csvLink.href = `/api/v3/offerings/${encodeURIComponent(o.id)}/register.csv`;
      regForm.append(field('Find a student in the register', search), regBtn, csvLink);
      regForm.addEventListener('submit', e => { e.preventDefault(); loadRegister().catch(err => notice(err.message, true)); });
      register.append(regForm);
      const content = el('div'); register.append(content);
      let registerSequence = 0;
      async function loadRegister(offset = 0, sessionOffset = 0) {
        const requestId = ++registerSequence;
        const result = await api(`/offerings/${o.id}/register?limit=25&offset=${offset}&session_offset=${sessionOffset}&q=${encodeURIComponent(search.value)}`);
        if (ticket !== generation || requestId !== registerSequence) return;
        content.replaceChildren();
        const table = el('table'); const heading = el('tr'); heading.append(el('th', 'Student'));
        for (const session of result.sessions) {
          const th = el('th'); th.append(action(`${session.held_on || 'Undated'} | ${session.title}`, () => navigate({ view: 'course', offering: o.id, session: session.id }), 'quiet')); heading.append(th);
        }
        table.append(heading);
        const records = new Map(result.records.map(r => [`${r.user_id}/${r.session_id}`, r]));
        for (const student of result.students) {
          const row = el('tr'); row.append(el('th', `${student.name} (${student.reference})`));
          for (const session of result.sessions) {
            const record = records.get(`${student.id}/${session.id}`);
            const label = !record ? 'Not enrolled' : record.result ? `${record.result.replaceAll('_', ' ')}${record.timing ? ' | ' + record.timing.replaceAll('_', ' ') : ''}` : record.start_stage ? 'START only' : record.end_stage ? 'END | awaiting START resolution' : 'Incomplete';
            row.append(el('td', label));
          }
          table.append(row);
        }
        const wrap = el('div', undefined, 'table-wrap'); wrap.append(table); content.append(wrap);
        if (!result.students.length) content.append(el('p', 'No student records match this view.'));
        content.append(pageControls(result.page, next => loadRegister(next, sessionOffset), 'register students'), pageControls(result.session_page, next => loadRegister(offset, next), 'class dates'));
      }
      register.addEventListener('toggle', () => { if (register.open) loadRegister().catch(error => notice(error.message, true)); });
    }
    if (user.role === 'admin' && !o.archived) {
      const reassignment = el('details'); reassignment.append(el('summary', 'Change assigned professor')); root.append(reassignment);
      const select = await picker(reassignment, '/users?role=professor&active=active', 'users', 'New professor', u => `${u.name} (${u.reference})`);
      if (ticket !== generation) return;
      reassignment.append(action('Assign professor', async () => {
        if (!select.value) return notice('Choose a professor.', true);
        if (!await confirmAction('New sessions will use this professor. Existing sessions keep their current owner.')) return;
        await api(`/offerings/${o.id}/professor`, { professor_id: select.value }); await render();
      }));
    }
    if (ticket === generation) await onNavigate({ ...state, context: o });
  }
  async function renderAdmin(ticket) {
    root.append(el('h2', 'Academic setup'));
    const semester = form('Create semester', 'Create semester', async values => {
      await api('/semesters', values); notice('Semester created.'); await render();
    });
    for (const [key, label, type] of [['label', 'Semester name', 'text'], ['starts_on', 'Start date', 'date'], ['ends_on', 'End date', 'date']]) semester.element.append(input(key, label, type).label);
    semester.element.append(semester.button);
    const course = form('Create catalogue course', 'Create course', async values => {
      await api('/courses', values); notice('Course created.'); await render();
    });
    course.element.append(input('code', 'Course code').label, input('title', 'Course title').label, course.button);
    const offer = form('Offer a course this semester', 'Create offering', async values => {
      const result = await api('/offerings', { semester_id: values.semesters, course_id: values.courses, professor_id: values.users, section: values.section });
      notice('Course offering created. Add its students before creating class sessions.'); await navigate({ view: 'course', offering: result.id });
    });
    await picker(offer.element, '/semesters', 'semesters', 'Offering semester', s => `${s.label}${s.archived_at ? ' (archived)' : ''}`);
    if (ticket !== generation) return;
    await picker(offer.element, '/courses', 'courses', 'Catalogue course', c => `${c.code} · ${c.title}${c.archived_at ? ' (archived)' : ''}`);
    if (ticket !== generation) return;
    await picker(offer.element, '/users?role=professor&active=active', 'users', 'Assigned professor', u => `${u.name} (${u.reference})`);
    if (ticket !== generation) return;
    offer.element.append(input('section', 'Section (for example A)').label, offer.button);
    for (const [path, key, label] of [['/semesters', 'semesters', 'Manage semester'], ['/courses', 'courses', 'Manage catalogue course']]) {
      const panel = el('details'); panel.append(el('summary', label)); root.append(panel);
      const choice = await picker(panel, path, key, label, item => `${item.label || item.code}${item.archived_at ? ' (archived)' : ''}`);
      if (ticket !== generation) return;
      if (key === 'courses') {
        const titleInput = el('input'); titleInput.placeholder = 'Updated course title'; titleInput.maxLength = 120;
        panel.append(field('Rename selected course', titleInput), action('Save course title', async () => {
          if (!choice.value) return notice('Choose a course.', true);
          await api(`/courses/${choice.value}/edit`, { title: titleInput.value });
          notice('Course title updated.'); await render();
        }, 'quiet'));
      } else {
        const labelIn = el('input'); labelIn.placeholder = 'Updated semester name';
        const startIn = el('input'); startIn.type = 'date';
        const endIn = el('input'); endIn.type = 'date';
        panel.append(field('Updated semester name', labelIn), field('Updated start date', startIn), field('Updated end date', endIn),
          action('Save semester changes', async () => {
            if (!choice.value) return notice('Choose a semester.', true);
            await api(`/semesters/${choice.value}/edit`, { label: labelIn.value, starts_on: startIn.value, ends_on: endIn.value });
            notice('Semester updated.'); await render();
          }, 'quiet'));
      }
      const actions = el('div', undefined, 'actions');
      for (const archived of [true, false]) actions.append(action(archived ? 'Archive' : 'Restore', async () => {
        if (!choice.value) return notice('Choose a record.', true);
        if (!await confirmAction('Change archive status? Existing records will be retained.')) return;
        await api(`${path}/${choice.value}/archive`, { archived }); notice(archived ? 'Archived.' : 'Restored.'); await render();
      }, 'quiet'));
      panel.append(actions);
    }
    if (ticket !== generation) return;
  }
  async function render() {
    const ticket = ++generation; state = urlState(); root.replaceChildren();
    await onNavigate({ ...state, loading: true });
    try {
      if (state.view === 'course' && state.offering) await renderCourse(ticket);
      else if (state.view === 'admin' && user.role === 'admin') await renderAdmin(ticket);
      else if (state.view === 'existing') { root.append(el('h2', 'Existing sessions'), el('p', 'Classes that have not been assigned to a course.')); await onNavigate(state); }
      else await renderCourses(ticket);
    } catch (error) { if (ticket === generation) { root.append(el('p', error.message)); notice(error.message, true); } }
  }
  window.addEventListener('popstate', () => render().catch(error => notice(error.message, true)));
  async function attachControls(container, session) {
    const panel = el('details'); panel.append(el('summary', 'Assign this existing session to a course')); container.append(panel);
    const select = await picker(panel, '/offerings?scope=active', 'offerings', 'Target course', o => `${o.code} | ${o.semester_label} | ${o.section}`);
    const dateInput = el('input'); dateInput.type = 'date';
    panel.append(field('Class date (optional)', dateInput), action('Assign course', async () => {
      if (!select.value) return notice('Choose a course offering.', true);
      if (!await confirmAction('Assign this session to the selected course? Attendance and its roster will be preserved.')) return;
      await api(`/sessions/${session}/offering`, { offering_id: select.value, ...(dateInput.value ? { held_on: dateInput.value } : {}) });
      await navigate({ view: 'course', offering: select.value, session });
    }));
  }
  return { start: render, navigate, sessionLink, attachControls, state: () => state };
}
