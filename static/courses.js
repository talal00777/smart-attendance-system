export function createAcademicWorkspace({ api, el, field, action, pageControls, notice, noticeError, confirmAction, user, navigate, onCourseReady }) {
  const root = document.querySelector('#academic-panel');
  let generation = 0;

  function input(name, label, type = 'text') {
    const node = el('input');
    node.name = name;
    node.type = type;
    node.required = true;
    node.maxLength = type === 'date' ? 10 : 120;
    return { node, label: field(label, node) };
  }

  function formCard(title, submitLabel, handler, container) {
    const card = el('article', undefined, 'card');
    card.append(el('h2', title));
    const element = el('form', undefined, 'course-form');
    const button = el('button', submitLabel);
    button.type = 'submit';
    element.addEventListener('submit', async event => {
      event.preventDefault();
      if (!element.reportValidity()) return;
      button.disabled = true;
      try {
        await handler(Object.fromEntries(new FormData(element)), element);
      } catch (error) {
        noticeError(error);
      } finally {
        button.disabled = false;
      }
    });
    card.append(element);
    container.append(card);
    return { card, element, button };
  }

  async function picker(container, path, key, label, describe, { value = '', blank = false, changed } = {}) {
    const select = el('select');
    select.name = key;
    select.required = !blank;
    select.setAttribute('aria-label', label);
    const search = el('input');
    search.type = 'search';
    search.placeholder = `Find ${label.toLowerCase()}`;
    search.setAttribute('aria-label', `Find ${label.toLowerCase()}`);
    let next = 0, sequence = 0, timer;
    const more = action(`More ${label.toLowerCase()}`, () => load(true), 'quiet');
    const group = el('div', undefined, 'stack');
    group.append(field(label, select), search, more);
    container.append(group);

    async function load(append = false) {
      const ticket = ++sequence;
      const sep = path.includes('?') ? '&' : '?';
      const response = await api(`${path}${sep}limit=50&offset=${append ? next : 0}&q=${encodeURIComponent(search.value)}`);
      if (ticket !== sequence) return;
      const items = response[key];
      if (!append) {
        const selected = select.selectedOptions[0]?.cloneNode(true);
        select.replaceChildren();
        const defaultOpt = el('option', blank ? 'All semesters' : 'Choose…');
        defaultOpt.value = '';
        select.append(defaultOpt);
        if (selected?.value) select.append(selected);
      }
      for (const item of items) {
        if (![...select.options].some(option => option.value === item.id)) {
          const option = el('option', describe(item));
          option.value = item.id;
          select.append(option);
        }
      }
      if (value && [...select.options].some(option => option.value === value)) {
        select.value = value;
        value = '';
      }
      next = response.page?.next_offset;
      more.hidden = !response.page?.has_more;
    }

    search.addEventListener('input', () => {
      clearTimeout(timer);
      timer = setTimeout(() => load().catch(noticeError), 300);
    });
    if (changed) select.addEventListener('change', () => changed(select.value).catch(noticeError));
    await load();
    return select;
  }

  function courseQueryUrl(params) {
    const q = new URLSearchParams();
    for (const [k, v] of Object.entries(params)) {
      if (v !== null && v !== undefined && v !== '' && !(k === 'scope' && v === 'active') && !(k === 'offset' && Number(v) === 0)) {
        q.set(k, String(v));
      }
    }
    const qs = q.toString();
    return qs ? `/courses?${qs}` : '/courses';
  }

  async function renderCourses(query = {}) {
    const ticket = ++generation;
    root.replaceChildren();
    const state = {
      semester: query.semester || '',
      scope: query.scope || 'active',
      q: query.q || '',
      offset: Number(query.offset) || 0,
    };

    const filterCard = el('article', undefined, 'card');
    const controls = el('form', undefined, 'course-filters');
    filterCard.append(controls);
    root.append(filterCard);

    await picker(controls, '/semesters', 'semesters', 'Semester', s => s.label, {
      value: state.semester,
      blank: true,
      changed: semester => navigate(courseQueryUrl({ ...state, semester, offset: 0 })),
    });
    if (ticket !== generation) return;

    const scope = el('select');
    scope.setAttribute('aria-label', 'Course view');
    for (const [value, label] of [['active', 'Active courses'], ['archived', 'Archived courses'], ['all', 'All courses']]) {
      const option = el('option', label);
      option.value = value;
      scope.append(option);
    }
    scope.value = state.scope;
    controls.append(field('Course view', scope));
    scope.addEventListener('change', () => navigate(courseQueryUrl({ ...state, scope: scope.value, offset: 0 })).catch(noticeError));

    const search = el('input');
    search.type = 'search';
    search.value = state.q;
    search.maxLength = 120;
    search.placeholder = 'Code, title or section';
    const searchBtn = el('button', 'Search courses', 'quiet');
    searchBtn.type = 'submit';
    controls.append(field('Find a course or section', search), searchBtn);
    controls.addEventListener('submit', e => {
      e.preventDefault();
      navigate(courseQueryUrl({ ...state, q: search.value, offset: 0 })).catch(noticeError);
    });

    const result = await api(`/offerings?limit=12&offset=${state.offset}&scope=${encodeURIComponent(state.scope)}&semester_id=${encodeURIComponent(state.semester)}&q=${encodeURIComponent(state.q)}`);
    if (ticket !== generation) return;

    const cards = el('div', undefined, 'grid two');
    root.append(cards);
    for (const o of result.offerings) {
      const card = el('article', undefined, 'card session-card');
      const cardMeta = user.role === 'student'
        ? `${o.summary.sessions} classes · ${o.summary.present} present · ${o.summary.pending} pending review`
        : `${o.summary.sessions} ${o.summary.sessions === 1 ? 'class session' : 'class sessions'}`;
      card.append(
        el('span', o.semester_label, 'step'),
        el('h3', `${o.code} · ${o.title}`),
        el('p', `Section ${o.section} · ${o.professor_name}${o.boundary_zone && o.boundary_zone !== 'campus' ? ' · Zone: ' + o.boundary_zone : ''}`, 'session-meta'),
        el('p', cardMeta),
      );
      if (o.archived) card.append(el('span', 'Archived', 'badge neutral'));
      const footer = el('div', undefined, 'card-footer actions');
      footer.append(action('Open course', () => navigate(`/courses/${encodeURIComponent(o.id)}`)));
      card.append(footer);
      cards.append(card);
    }
    if (!result.offerings.length) {
      const empty = el('article', undefined, 'card');
      empty.append(el('p', 'No courses match this view.'));
      root.append(empty);
    }
    const footerBar = el('div', undefined, 'actions');
    footerBar.append(pageControls(result.page, offset => navigate(courseQueryUrl({ ...state, offset })), 'courses'));
    const legacyLink = el('a', 'Historical unassigned sessions', 'button-link quiet');
    legacyLink.href = '/sessions';
    footerBar.append(legacyLink);
    root.append(footerBar);
  }

  async function renderCourse(offeringId, activeTab = 'classes') {
    const ticket = ++generation;
    root.replaceChildren();
    const { offering: o } = await api(`/offerings/${encodeURIComponent(offeringId)}`);
    if (ticket !== generation) return;

    const canRoster = Boolean(o.can_manage || o.instructor_role === 'ta');
    const canRegister = user.role !== 'student';
    const canSettings = Boolean(o.can_administer || user.role === 'admin');
    const validTabs = ['classes'];
    if (canRoster) validTabs.push('roster');
    if (canRegister) validTabs.push('register');
    if (canSettings) validTabs.push('settings');
    const tab = validTabs.includes(activeTab) ? activeTab : 'classes';

    const headerCard = el('article', undefined, 'card');
    const overviewMeta = [
      `Lead professor: ${o.professor_name}`,
      ...(user.role !== 'student' && o.active_students !== undefined ? [`Active students: ${o.active_students}`] : []),
      ...(o.boundary_zone ? [`Boundary zone: ${o.boundary_zone}`] : []),
    ].join(' · ');
    headerCard.append(
      el('span', `${o.semester_label} · Section ${o.section}`, 'step'),
      el('h3', 'Course overview'),
      el('p', overviewMeta, 'session-meta'),
    );
    const counts = el('div', undefined, 'course-counts');
    if (user.role === 'student') {
      const labels = {
        sessions: 'Classes',
        present: 'Present',
        late: 'Late (included in present)',
        absent: 'Reviewed absent',
        pending: 'Pending review',
        incomplete: 'Incomplete',
        open_reviews: 'Open review requests',
      };
      for (const [key, label] of Object.entries(labels)) {
        counts.append(el('span', `${label}: ${o.summary[key]}`, 'badge'));
      }
      headerCard.append(counts, el('p', 'These counts reflect your own attendance records in this course.'));
    } else {
      counts.append(el('span', `Classes: ${o.summary.sessions}`, 'badge'));
      headerCard.append(counts);
    }
    if (o.archived) {
      headerCard.append(el('p', 'Archived course or semester. History and authorised review remain available.', 'badge neutral'));
    }
    const headerActions = el('div', undefined, 'actions');
    headerActions.append(action('Back to courses', () => navigate(`/courses?semester=${encodeURIComponent(o.semester_id)}`), 'quiet'));
    headerCard.append(headerActions);
    root.append(headerCard);

    if (validTabs.length > 1) {
      const tabBar = el('div', undefined, 'tab-bar');
      tabBar.setAttribute('role', 'tablist');
      const tabLabels = {
        classes: 'Classes',
        roster: 'Course roster',
        register: 'Attendance register',
        settings: 'Team & settings',
      };
      for (const key of validTabs) {
        const btn = action(tabLabels[key], () => navigate(`/courses/${encodeURIComponent(o.id)}?tab=${key}`), `tab-btn${tab === key ? ' active' : ''}`);
        tabBar.append(btn);
      }
      root.append(tabBar);
    }

    if (tab === 'roster' && canRoster) {
      await renderCourseRosterTab(o, ticket);
    } else if (tab === 'register' && canRegister) {
      await renderCourseRegisterTab(o, ticket);
    } else if (tab === 'settings' && canSettings) {
      await renderCourseSettingsTab(o, ticket);
    }

    if (ticket === generation) {
      await onCourseReady(o, tab);
    }
  }

  async function renderCourseRosterTab(o, ticket) {
    const card = el('article', undefined, 'card');
    card.append(el('h2', 'Course roster'));
    if (o.can_manage && !o.archived) {
      const enrolRow = el('div', undefined, 'form-row');
      const reference = el('input');
      reference.placeholder = 'Student reference / Neptun code';
      enrolRow.append(field('Enrol a student in this course', reference), action('Enrol in course', async () => {
        await api(`/offerings/${o.id}/enrol`, { reference: reference.value });
        reference.value = '';
        notice('Student enrolled. New class sessions will include this student.');
        await loadRoster();
      }));
      if (user.role === 'admin') {
        enrolRow.append(action('Enrol all registered students', async () => {
          const refs = [];
          let offset = 0;
          while (refs.length < 500) {
            const pageRes = await api(`/users?role=student&active=active&limit=100&offset=${offset}`);
            for (const u of pageRes.users) refs.push(u.reference);
            if (!pageRes.page?.has_more || !pageRes.users.length) break;
            offset = pageRes.page.next_offset;
          }
          if (!refs.length) { notice('No registered student accounts found yet.', true); return; }
          if (!await confirmAction(`Enrol all ${refs.length} active registered student(s) into ${o.code} (Section ${o.section})?`)) return;
          const res = await api(`/offerings/${o.id}/enrol/bulk`, { references: refs });
          notice(`Enrolled ${res.enrolled.length} student(s) into ${o.code}. Create a class session under Classes to include them.`);
          await loadRoster();
        }, 'quiet'));
      }
      card.append(enrolRow);

      const bulkDetails = el('details');
      bulkDetails.append(el('summary', 'Bulk enrol students (CSV)'));
      const bulkBody = el('div', undefined, 'details-body stack');
      const bulkArea = el('textarea');
      bulkArea.rows = 3;
      bulkArea.placeholder = 'One student reference per line';
      bulkBody.append(field('Student references CSV', bulkArea), action('Bulk enrol in course', async () => {
        const res = await api(`/offerings/${o.id}/enrol/bulk`, { csv: bulkArea.value });
        bulkArea.value = '';
        notice(`Enrolled ${res.enrolled.length} student(s).${res.missing.length ? ' Not found: ' + res.missing.join(', ') : ''}`);
        await loadRoster();
      }));
      bulkDetails.append(bulkBody);
      card.append(bulkDetails);
    }

    const filterForm = el('form', undefined, 'form-row');
    const filter = el('input');
    filter.type = 'search';
    filter.placeholder = 'Filter by name or reference';
    const filterBtn = el('button', 'Search roster', 'quiet');
    filterBtn.type = 'submit';
    filterForm.append(field('Find a course student', filter), filterBtn);
    filterForm.addEventListener('submit', e => { e.preventDefault(); loadRoster().catch(noticeError); });
    card.append(filterForm);

    const list = el('div');
    card.append(list);
    root.append(card);

    async function loadRoster(offset = 0) {
      const result = await api(`/offerings/${o.id}/roster?limit=25&offset=${offset}&q=${encodeURIComponent(filter.value)}`);
      if (ticket !== generation) return;
      list.replaceChildren();
      for (const student of result.students) {
        const row = el('div', undefined, 'roster-entry');
        row.append(el('span', `${student.name} (${student.reference}) · ${student.active ? 'Enrolled' : 'Withdrawn'}${student.account_active ? '' : ' · Account inactive'}`));
        if (o.can_manage && !o.archived) {
          row.append(action(student.active ? 'Withdraw from course' : 'Re-enrol', async () => {
            if (!await confirmAction('Update membership for future sessions? Existing session records will stay unchanged.')) return;
            await api(`/offerings/${o.id}/enrol`, { reference: student.reference, active: !student.active });
            await loadRoster(offset);
          }, 'quiet'));
        }
        list.append(row);
      }
      if (!result.students.length) list.append(el('p', 'No students match this course roster.'));
      list.append(pageControls(result.page, loadRoster, 'students'));
    }
    await loadRoster();
  }

  async function renderCourseRegisterTab(o, ticket) {
    const card = el('article', undefined, 'card');
    card.append(el('h2', 'Course attendance register'));
    const regForm = el('form', undefined, 'form-row');
    const search = el('input');
    search.type = 'search';
    search.maxLength = 120;
    search.placeholder = 'Student name or reference';
    const regBtn = el('button', 'Search register', 'quiet');
    regBtn.type = 'submit';
    const csvLink = el('a', 'Export register CSV', 'button-link quiet');
    csvLink.href = `/api/v3/offerings/${encodeURIComponent(o.id)}/register.csv`;
    regForm.append(field('Find a student in the register', search), regBtn, csvLink);
    card.append(regForm);
    const content = el('div');
    card.append(content);
    root.append(card);

    let registerSequence = 0;
    async function loadRegister(offset = 0, sessionOffset = 0) {
      const requestId = ++registerSequence;
      const result = await api(`/offerings/${o.id}/register?limit=25&offset=${offset}&session_offset=${sessionOffset}&q=${encodeURIComponent(search.value)}`);
      if (ticket !== generation || requestId !== registerSequence) return;
      content.replaceChildren();
      const table = el('table');
      const heading = el('tr');
      heading.append(el('th', 'Student'));
      for (const session of result.sessions) {
        const th = el('th');
        th.append(action(`${session.held_on || 'Undated'} | ${session.title}`, () => navigate(`/sessions/${encodeURIComponent(session.id)}`), 'quiet'));
        heading.append(th);
      }
      table.append(heading);
      const records = new Map(result.records.map(r => [`${r.user_id}/${r.session_id}`, r]));
      for (const student of result.students) {
        const row = el('tr');
        row.append(el('th', `${student.name} (${student.reference})`));
        for (const session of result.sessions) {
          const record = records.get(`${student.id}/${session.id}`);
          const label = !record
            ? 'Not enrolled'
            : record.result
              ? `${record.result.replaceAll('_', ' ')}${record.timing ? ' | ' + record.timing.replaceAll('_', ' ') : ''}`
              : record.start_stage ? 'START only' : record.end_stage ? 'END | awaiting START resolution' : 'Incomplete';
          row.append(el('td', label));
        }
        table.append(row);
      }
      const wrap = el('div', undefined, 'table-wrap');
      wrap.append(table);
      content.append(wrap);
      if (!result.students.length) content.append(el('p', 'No student records match this view.'));
      const pagers = el('div', undefined, 'actions');
      pagers.append(
        pageControls(result.page, next => loadRegister(next, sessionOffset), 'register students'),
        pageControls(result.session_page, next => loadRegister(offset, next), 'class dates'),
      );
      content.append(pagers);
    }
    regForm.addEventListener('submit', e => { e.preventDefault(); loadRegister().catch(noticeError); });
    await loadRegister();
  }

  async function renderCourseSettingsTab(o, ticket) {
    if (o.can_administer && !o.archived) {
      const grid = el('div', undefined, 'grid two');
      root.append(grid);

      const teamCard = el('article', undefined, 'card');
      teamCard.append(el('h2', 'Co-instructors & TAs'));
      const refInput = el('input');
      refInput.placeholder = 'Professor reference';
      const roleSelect = el('select');
      for (const [v, l] of [['co_instructor', 'Co-instructor (roster + sessions)'], ['ta', 'Teaching Assistant (checkpoints + reviews)']]) {
        const opt = el('option', l);
        opt.value = v;
        roleSelect.append(opt);
      }
      const addForm = el('div', undefined, 'stack');
      addForm.append(field('Professor reference', refInput), field('Role', roleSelect), action('Add teaching staff', async () => {
        await api(`/offerings/${o.id}/instructors`, { reference: refInput.value, role: roleSelect.value, active: true });
        refInput.value = '';
        notice('Teaching staff updated.');
        await loadTeam();
      }));
      const teamList = el('div');
      teamCard.append(addForm, teamList);
      grid.append(teamCard);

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
            notice('Staff member removed.');
            await loadTeam();
          }, 'quiet'));
          teamList.append(row);
        }
        if (!res.instructors.length) teamList.append(el('p', 'No co-instructors or TAs assigned.'));
      }
      await loadTeam();
      if (ticket !== generation) return;

      const editCard = el('article', undefined, 'card');
      editCard.append(el('h2', 'Section & boundary zone'));
      const secInput = el('input');
      secInput.value = o.section;
      secInput.maxLength = 40;
      const zoneInput = el('input');
      zoneInput.value = o.boundary_zone || 'campus';
      zoneInput.maxLength = 40;
      const editStack = el('div', undefined, 'stack');
      editStack.append(field('Section', secInput), field('Boundary zone key', zoneInput), action('Save offering settings', async () => {
        await api(`/offerings/${o.id}/edit`, { section: secInput.value, boundary_zone: zoneInput.value });
        notice('Offering updated.');
        await navigate(`/courses/${encodeURIComponent(o.id)}?tab=settings`, { replace: true });
      }));
      editCard.append(editStack);
      grid.append(editCard);
    }

    if (user.role === 'admin' && !o.archived) {
      const reassignCard = el('article', undefined, 'card');
      reassignCard.append(el('h2', 'Change assigned professor'));
      const select = await picker(reassignCard, '/users?role=professor&active=active', 'users', 'New professor', u => `${u.name} (${u.reference})`);
      if (ticket !== generation) return;
      reassignCard.append(action('Assign professor', async () => {
        if (!select.value) return notice('Choose a professor.', true);
        if (!await confirmAction('New sessions will use this professor. Existing sessions keep their current owner.')) return;
        await api(`/offerings/${o.id}/professor`, { professor_id: select.value });
        notice('Assigned professor updated.');
        await navigate(`/courses/${encodeURIComponent(o.id)}?tab=settings`, { replace: true });
      }));
      root.append(reassignCard);
    }

    if (o.can_administer) {
      const archiveCard = el('article', undefined, 'card');
      archiveCard.append(
        el('h2', o.archived_at ? 'Restore offering' : 'Archive offering'),
        el('p', 'Archiving preserves attendance history and review access while blocking new class sessions and checkpoints.'),
        action(o.archived_at ? 'Restore offering' : 'Archive offering', async () => {
          if (!await confirmAction('Change this offering’s archive status? Records will be retained.')) return;
          await api(`/offerings/${o.id}/archive`, { archived: !o.archived_at });
          notice(o.archived_at ? 'Offering restored.' : 'Offering archived.');
          await navigate(`/courses/${encodeURIComponent(o.id)}?tab=settings`, { replace: true });
        }, o.archived_at ? 'quiet' : 'danger'),
      );
      root.append(archiveCard);
    }
  }

  async function renderAdminAcademics() {
    const ticket = ++generation;
    root.replaceChildren();

    const topGrid = el('div', undefined, 'grid two');
    root.append(topGrid);

    const semester = formCard('Create semester', 'Create semester', async (values, formEl) => {
      await api('/semesters', values);
      formEl.reset();
      await renderAdminAcademics();
      notice('Semester created.');
    }, topGrid);
    for (const [key, label, type] of [['label', 'Semester name', 'text'], ['starts_on', 'Start date', 'date'], ['ends_on', 'End date', 'date']]) {
      semester.element.append(input(key, label, type).label);
    }
    semester.element.append(semester.button);

    const course = formCard('Create catalogue course', 'Create course', async (values, formEl) => {
      await api('/courses', values);
      formEl.reset();
      await renderAdminAcademics();
      notice('Course created.');
    }, topGrid);
    course.element.append(input('code', 'Course code').label, input('title', 'Course title').label, course.button);

    const offer = formCard('Offer a course this semester', 'Create offering', async values => {
      const result = await api('/offerings', {
        semester_id: values.semesters,
        course_id: values.courses,
        professor_id: values.users,
        section: values.section,
      });
      notice('Course offering created. Enrol its students under Course roster.');
      await navigate(`/courses/${encodeURIComponent(result.id)}`);
    }, root);
    await picker(offer.element, '/semesters', 'semesters', 'Offering semester', s => `${s.label}${s.archived_at ? ' (archived)' : ''}`);
    if (ticket !== generation) return;
    await picker(offer.element, '/courses', 'courses', 'Catalogue course', c => `${c.code} · ${c.title}${c.archived_at ? ' (archived)' : ''}`);
    if (ticket !== generation) return;
    await picker(offer.element, '/users?role=professor&active=active', 'users', 'Assigned professor', u => `${u.name} (${u.reference})`);
    if (ticket !== generation) return;
    offer.element.append(input('section', 'Section (for example A)').label, offer.button);

    const manageGrid = el('div', undefined, 'grid two');
    root.append(manageGrid);
    for (const [path, key, label] of [['/semesters', 'semesters', 'Manage semester'], ['/courses', 'courses', 'Manage catalogue course']]) {
      const card = el('article', undefined, 'card');
      card.append(el('h2', label));
      const choice = await picker(card, path, key, label, item => `${item.label || item.code}${item.archived_at ? ' (archived)' : ''}`);
      if (ticket !== generation) return;
      if (key === 'courses') {
        const titleInput = el('input');
        titleInput.placeholder = 'Updated course title';
        titleInput.maxLength = 120;
        card.append(field('Rename selected course', titleInput), action('Save course title', async () => {
          if (!choice.value) return notice('Choose a course.', true);
          await api(`/courses/${choice.value}/edit`, { title: titleInput.value });
          notice('Course title updated.');
          await renderAdminAcademics();
        }, 'quiet'));
      } else {
        const labelIn = el('input');
        labelIn.placeholder = 'Updated semester name';
        const startIn = el('input');
        startIn.type = 'date';
        const endIn = el('input');
        endIn.type = 'date';
        card.append(
          field('Updated semester name', labelIn),
          field('Updated start date', startIn),
          field('Updated end date', endIn),
          action('Save semester changes', async () => {
            if (!choice.value) return notice('Choose a semester.', true);
            await api(`/semesters/${choice.value}/edit`, { label: labelIn.value, starts_on: startIn.value, ends_on: endIn.value });
            notice('Semester updated.');
            await renderAdminAcademics();
          }, 'quiet'),
        );
      }
      const actions = el('div', undefined, 'actions');
      for (const archived of [true, false]) {
        actions.append(action(archived ? 'Archive' : 'Restore', async () => {
          if (!choice.value) return notice('Choose a record.', true);
          if (!await confirmAction('Change archive status? Existing records will be retained.')) return;
          await api(`${path}/${choice.value}/archive`, { archived });
          notice(archived ? 'Archived.' : 'Restored.');
          await renderAdminAcademics();
        }, 'quiet'));
      }
      card.append(actions);
      manageGrid.append(card);
    }
  }

  async function attachControls(container, sessionId) {
    const panel = el('details');
    panel.append(el('summary', 'Assign this existing session to a course'));
    const body = el('div', undefined, 'details-body stack');
    panel.append(body);
    container.append(panel);
    const select = await picker(body, '/offerings?scope=active', 'offerings', 'Target course', o => `${o.code} | ${o.semester_label} | ${o.section}`);
    const dateInput = el('input');
    dateInput.type = 'date';
    body.append(field('Class date (optional)', dateInput), action('Assign course', async () => {
      if (!select.value) return notice('Choose a course offering.', true);
      if (!await confirmAction('Assign this session to the selected course? Attendance and its roster will be preserved.')) return;
      await api(`/sessions/${sessionId}/offering`, { offering_id: select.value, ...(dateInput.value ? { held_on: dateInput.value } : {}) });
      notice('Session assigned to course.');
      await navigate(`/sessions/${encodeURIComponent(sessionId)}`, { replace: true });
    }));
  }

  return { renderCourses, renderCourse, renderAdminAcademics, attachControls };
}
