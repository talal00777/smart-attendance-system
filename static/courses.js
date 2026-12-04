const PROGRAMME_LEVELS = ['Foundation', 'Diploma', 'BSc', 'BA', 'MSc', 'MA', 'PhD'];

export function createAcademicWorkspace({ api, el, field, action, pageControls, notice, noticeError, confirmAction, user, navigate, onCourseReady, onOverviewReady }) {
  const root = document.querySelector('#academic-panel');
  let generation = 0;

  function programmeLabel(item) {
    return item?.programme_code ? `${item.programme_level} · ${item.programme_code}` : '';
  }

  function levelSelect(name, label, { blank = false, value = '' } = {}) {
    const select = el('select');
    select.name = name;
    select.required = !blank;
    select.setAttribute('aria-label', label);
    if (blank) {
      const opt = el('option', 'All levels');
      opt.value = '';
      select.append(opt);
    }
    for (const lvl of PROGRAMME_LEVELS) {
      const opt = el('option', lvl);
      opt.value = lvl;
      select.append(opt);
    }
    if (value) select.value = value;
    return { node: select, label: field(label, select) };
  }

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

  async function picker(container, path, key, label, describe, { value = '', blank = false, blankLabel = '', extraOptions = [], changed } = {}) {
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
        const defaultOpt = el('option', blank ? (blankLabel || 'All semesters') : 'Choose…');
        defaultOpt.value = '';
        select.append(defaultOpt);
        for (const [optVal, optLabel] of extraOptions) {
          const extra = el('option', optLabel);
          extra.value = optVal;
          select.append(extra);
        }
        if (selected?.value && ![...select.options].some(o => o.value === selected.value)) select.append(selected);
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
      level: query.level || '',
      programme: query.programme || '',
      semester: query.semester || '',
      scope: query.scope || 'active',
      q: query.q || '',
      offset: Number(query.offset) || 0,
    };

    const filterCard = el('article', undefined, 'card');
    const controls = el('form', undefined, 'course-filters');
    filterCard.append(controls);
    root.append(filterCard);

    const lvl = levelSelect('level', 'Degree level', { blank: true, value: state.level });
    controls.append(lvl.label);
    lvl.node.addEventListener('change', () => navigate(courseQueryUrl({ ...state, level: lvl.node.value, programme: '', offset: 0 })).catch(noticeError));

    const progPath = state.level ? `/programmes?scope=all&level=${encodeURIComponent(state.level)}` : '/programmes?scope=all';
    await picker(controls, progPath, 'programmes', 'Programme', p => `${p.level} · ${p.code} — ${p.name}`, {
      value: state.programme,
      blank: true,
      blankLabel: 'All programmes',
      extraOptions: user.role === 'admin' ? [['unassigned', 'Unassigned courses']] : [],
      changed: programme => navigate(courseQueryUrl({ ...state, programme, offset: 0 })),
    });
    if (ticket !== generation) return;

    await picker(controls, '/semesters', 'semesters', 'Semester', s => s.label, {
      value: state.semester,
      blank: true,
      blankLabel: 'All semesters',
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
    search.placeholder = 'Code, title, section or programme';
    const searchBtn = el('button', 'Search courses', 'quiet');
    searchBtn.type = 'submit';
    controls.append(field('Find a course or section', search), searchBtn);
    controls.addEventListener('submit', e => {
      e.preventDefault();
      navigate(courseQueryUrl({ ...state, q: search.value, offset: 0 })).catch(noticeError);
    });

    const qs = new URLSearchParams({
      limit: '12',
      offset: String(state.offset),
      scope: state.scope,
      semester_id: state.semester,
      programme_id: state.programme,
      level: state.level,
      q: state.q,
    });
    const result = await api(`/offerings?${qs}`);
    if (ticket !== generation) return;

    const cards = el('div', undefined, 'grid two');
    root.append(cards);
    for (const o of result.offerings) {
      const card = el('article', undefined, 'card session-card');
      const cardMeta = `${o.summary.sessions} ${o.summary.sessions === 1 ? 'class session' : 'class sessions'}`;
      const prog = programmeLabel(o);
      card.append(
        el('span', prog ? `${prog} · ${o.semester_label}` : o.semester_label, 'step'),
        el('h3', `${o.code} · ${o.title}`),
        el('p', `Section ${o.section}`, 'session-meta'),
        el('p', cardMeta),
      );
      if (o.archived) card.append(el('span', 'Archived', 'badge neutral'));
      const footer = el('div', undefined, 'card-footer actions');
      footer.append(
        action('Open course', () => navigate(`/courses/${encodeURIComponent(o.id)}`)),
        action('Course overview', () => navigate(`/courses/${encodeURIComponent(o.id)}/overview`), 'quiet'),
      );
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

    const headerCard = el('article', undefined, 'card card-stack');
    const overviewMeta = [
      `Classes: ${o.summary.sessions}`,
      ...(user.role !== 'student' && o.active_students !== undefined && o.active_students !== null ? [`Active students: ${o.active_students}`] : []),
    ].join(' · ');
    const prog = programmeLabel(o);
    headerCard.append(
      el('span', `${prog ? prog + ' · ' : ''}${o.semester_label} · Section ${o.section}`, 'step'),
      el('p', overviewMeta, 'session-meta'),
    );
    if (o.archived) {
      headerCard.append(el('p', 'Archived course or semester. History and authorised review remain available.', 'badge neutral'));
    }
    const headerActions = el('div', undefined, 'actions');
    headerActions.append(
      action('Course overview', () => navigate(`/courses/${encodeURIComponent(o.id)}/overview`)),
      action('Back to courses', () => navigate(`/courses?semester=${encodeURIComponent(o.semester_id)}`), 'quiet'),
    );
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
    const card = el('article', undefined, 'card card-stack');
    card.append(el('h2', 'Course roster'));
    const prog = programmeLabel(o);
    if (prog) {
      card.append(el('p', `Scoped to ${prog} · Section ${o.section}. Students from other programmes or other sections of this course are separated automatically.`, 'session-meta'));
    }
    let reloadEligible = null;
    if (o.can_manage && !o.archived) {
      const enrolRow = el('div', undefined, 'form-row');
      const reference = el('input');
      reference.placeholder = 'Student reference / Neptun code';
      enrolRow.append(field('Enrol a student in this course', reference), action('Enrol in course', async () => {
        await api(`/offerings/${o.id}/enrol`, { reference: reference.value });
        reference.value = '';
        notice('Student enrolled. New class sessions will include this student.');
        await loadRoster();
        if (reloadEligible) await reloadEligible();
      }));
      enrolRow.append(action('Enrol all eligible cohort students', async () => {
        const refs = [];
        let offset = 0;
        while (refs.length < 500) {
          const pageRes = await api(`/offerings/${o.id}/eligible-students?limit=100&offset=${offset}`);
          for (const u of pageRes.students || []) refs.push(u.reference);
          if (!pageRes.page?.has_more || !(pageRes.students || []).length) break;
          offset = pageRes.page.next_offset;
        }
        if (!refs.length) {
          notice(prog ? `No remaining eligible ${prog} students found for Section ${o.section}.` : 'No remaining eligible unassigned students found.', true);
          return;
        }
        const cohortTag = prog ? `eligible ${prog}` : 'eligible unassigned';
        if (!await confirmAction(`Enrol all ${refs.length} ${cohortTag} student(s) into ${o.code} (Section ${o.section})?`)) return;
        const res = await api(`/offerings/${o.id}/enrol/bulk`, { references: refs });
        const parts = [`Enrolled ${res.enrolled.length} student(s) into ${o.code} (Section ${o.section}).`];
        if (res.rejected?.length) parts.push(`Skipped ${res.rejected.length} ineligible/conflicting.`);
        notice(parts.join(' '));
        await loadRoster();
        if (reloadEligible) await reloadEligible();
      }, 'quiet'));
      card.append(enrolRow);

      const eligibleDetails = el('details');
      eligibleDetails.append(el('summary', prog ? `Browse eligible ${prog} students` : 'Browse eligible unassigned students'));
      const eligibleBody = el('div', undefined, 'details-body stack');
      const eligibleForm = el('form', undefined, 'form-row');
      const eligibleSearch = el('input');
      eligibleSearch.type = 'search';
      eligibleSearch.placeholder = 'Filter eligible cohort by name or reference';
      const eligibleBtn = el('button', 'Filter cohort', 'quiet');
      eligibleBtn.type = 'submit';
      eligibleForm.append(field('Find eligible student', eligibleSearch), eligibleBtn);
      const eligibleList = el('div');
      eligibleBody.append(eligibleForm, eligibleList);
      eligibleDetails.append(eligibleBody);
      card.append(eligibleDetails);

      reloadEligible = async (offset = 0) => {
        if (!eligibleDetails.open) return;
        const res = await api(`/offerings/${o.id}/eligible-students?limit=25&offset=${offset}&q=${encodeURIComponent(eligibleSearch.value)}`);
        if (ticket !== generation) return;
        eligibleList.replaceChildren();
        for (const s of res.students) {
          const row = el('div', undefined, 'cohort-entry');
          const tag = s.programme_code ? `${s.programme_level} · ${s.programme_code}` : 'Unassigned';
          row.append(
            el('span', `${s.name} (${s.reference}) · ${tag}`),
            action('Enrol', async () => {
              await api(`/offerings/${o.id}/enrol`, { reference: s.reference });
              notice(`Enrolled ${s.reference}.`);
              await loadRoster();
              await reloadEligible(offset);
            }, 'quiet'),
          );
          eligibleList.append(row);
        }
        if (!res.students.length) eligibleList.append(el('p', 'No eligible students remaining in this cohort.'));
        eligibleList.append(pageControls(res.page, reloadEligible, 'eligible students'));
      };
      eligibleForm.addEventListener('submit', e => { e.preventDefault(); reloadEligible(0).catch(noticeError); });
      eligibleDetails.addEventListener('toggle', () => { if (eligibleDetails.open) reloadEligible(0).catch(noticeError); });

      const bulkDetails = el('details');
      bulkDetails.append(el('summary', 'Bulk enrol students (CSV)'));
      const bulkBody = el('div', undefined, 'details-body stack');
      const bulkArea = el('textarea');
      bulkArea.rows = 3;
      bulkArea.placeholder = 'One student reference per line';
      bulkBody.append(field('Student references CSV', bulkArea), action('Bulk enrol in course', async () => {
        const res = await api(`/offerings/${o.id}/enrol/bulk`, { csv: bulkArea.value });
        bulkArea.value = '';
        const parts = [`Enrolled ${res.enrolled.length} student(s).`];
        if (res.missing?.length) parts.push('Not found: ' + res.missing.join(', ') + '.');
        if (res.rejected?.length) {
          parts.push('Rejected: ' + res.rejected.map(r => `${r.reference} (${r.code})`).join(', ') + '.');
        }
        notice(parts.join(' '), Boolean(res.rejected?.length && !res.enrolled.length));
        await loadRoster();
        if (reloadEligible) await reloadEligible();
      }));
      bulkDetails.append(bulkBody);
      card.append(bulkDetails);

      if (user.role === 'admin' && o.programme_id) {
        const overrideDetails = el('details');
        overrideDetails.append(el('summary', 'Cross-programme elective override (Admin)'));
        const overrideBody = el('div', undefined, 'details-body stack');
        const ovRef = el('input');
        ovRef.placeholder = 'Student reference';
        const ovReason = el('input');
        ovReason.maxLength = 300;
        ovReason.placeholder = 'Reason (e.g. Approved elective)';
        overrideBody.append(
          field('Student reference', ovRef),
          field('Override reason', ovReason),
          action('Enrol with cross-programme override', async () => {
            await api(`/offerings/${o.id}/enrol`, {
              reference: ovRef.value,
              allow_cross_programme: true,
              override_reason: ovReason.value,
            });
            ovRef.value = '';
            ovReason.value = '';
            notice('Cross-programme elective enrolment approved and audited.');
            await loadRoster();
          }, 'quiet'),
        );
        overrideDetails.append(overrideBody);
        card.append(overrideDetails);
      }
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
        const stuProg = student.programme_code ? ` · ${student.programme_level} ${student.programme_code}` : '';
        const crossTag = student.cross_programme ? ' · Cross-programme elective' : '';
        row.append(el('span', `${student.name} (${student.reference})${stuProg} · ${student.active ? 'Enrolled' : 'Withdrawn'}${crossTag}${student.account_active ? '' : ' · Account inactive'}`));
        if (o.can_manage && !o.archived) {
          row.append(action(student.active ? 'Withdraw from course' : 'Re-enrol', async () => {
            if (!await confirmAction('Update membership for future sessions? Existing session records will stay unchanged.')) return;
            await api(`/offerings/${o.id}/enrol`, { reference: student.reference, active: !student.active });
            await loadRoster(offset);
            if (reloadEligible) await reloadEligible();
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
    const card = el('article', undefined, 'card card-stack');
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
      const pagers = el('div', undefined, 'actions pagination');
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

      const teamCard = el('article', undefined, 'card card-stack');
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

      const editCard = el('article', undefined, 'card card-stack');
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
      const reassignCard = el('article', undefined, 'card card-stack');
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
      const archiveCard = el('article', undefined, 'card card-stack');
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

    const progForm = formCard('Create programme', 'Create programme', async (values, formEl) => {
      await api('/programmes', values);
      formEl.reset();
      await renderAdminAcademics();
      notice('Programme created.');
    }, topGrid);
    const progCode = input('code', 'Programme code (e.g. CS, CSE)');
    progCode.node.maxLength = 30;
    const progName = input('name', 'Programme name');
    const progLevel = levelSelect('level', 'Degree level', { value: 'BSc' });
    progForm.element.append(progCode.label, progName.label, progLevel.label, progForm.button);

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

    const midGrid = el('div', undefined, 'grid two');
    root.append(midGrid);

    const course = formCard('Create catalogue course', 'Create course', async (values, formEl) => {
      const payload = { code: values.code, title: values.title };
      if (values.programmes) payload.programme_id = values.programmes;
      await api('/courses', payload);
      formEl.reset();
      await renderAdminAcademics();
      notice('Course created.');
    }, midGrid);
    course.element.append(input('code', 'Course code').label, input('title', 'Course title').label);
    await picker(course.element, '/programmes?scope=active', 'programmes', 'Course programme & level', p => `${p.level} · ${p.code} — ${p.name}`, {
      blank: true,
      blankLabel: 'Unassigned (optional)',
    });
    if (ticket !== generation) return;
    course.element.append(course.button);

    const offer = formCard('Offer a course this semester', 'Create offering', async values => {
      const result = await api('/offerings', {
        semester_id: values.semesters,
        course_id: values.courses,
        professor_id: values.users,
        section: values.section,
      });
      notice('Course offering created. Enrol its students under Course roster.');
      await navigate(`/courses/${encodeURIComponent(result.id)}`);
    }, midGrid);
    await picker(offer.element, '/semesters', 'semesters', 'Offering semester', s => `${s.label}${s.archived_at ? ' (archived)' : ''}`);
    if (ticket !== generation) return;
    await picker(offer.element, '/courses', 'courses', 'Catalogue course', c => `${c.code} · ${c.title}${c.programme_code ? ` (${c.programme_level} ${c.programme_code})` : ''}${c.archived_at ? ' (archived)' : ''}`);
    if (ticket !== generation) return;
    await picker(offer.element, '/users?role=professor&active=active', 'users', 'Assigned professor', u => `${u.name} (${u.reference})`);
    if (ticket !== generation) return;
    offer.element.append(input('section', 'Section (for example A)').label, offer.button);

    const manageGrid = el('div', undefined, 'grid two');
    root.append(manageGrid);

    const manageProg = el('article', undefined, 'card card-stack');
    manageProg.append(el('h2', 'Manage programme'));
    const progChoice = await picker(manageProg, '/programmes?scope=all', 'programmes', 'Manage programme', p => `${p.level} · ${p.code} — ${p.name}${p.archived_at ? ' (archived)' : ''}`);
    if (ticket !== generation) return;
    const updCode = el('input');
    updCode.placeholder = 'Updated code (optional)';
    updCode.maxLength = 30;
    const updName = el('input');
    updName.placeholder = 'Updated programme name (optional)';
    updName.maxLength = 120;
    const updLevel = levelSelect('updated_level', 'Updated degree level', { blank: true });
    updLevel.node.options[0].textContent = 'Keep current level';
    manageProg.append(
      field('Updated programme code', updCode),
      field('Updated programme name', updName),
      updLevel.label,
      action('Save programme changes', async () => {
        if (!progChoice.value) return notice('Choose a programme.', true);
        const payload = {};
        if (updCode.value.trim()) payload.code = updCode.value.trim();
        if (updName.value.trim()) payload.name = updName.value.trim();
        if (updLevel.node.value) payload.level = updLevel.node.value;
        await api(`/programmes/${progChoice.value}/edit`, payload);
        notice('Programme updated.');
        await renderAdminAcademics();
      }, 'quiet'),
    );
    const progArchActions = el('div', undefined, 'actions');
    for (const archived of [true, false]) {
      progArchActions.append(action(archived ? 'Archive' : 'Restore', async () => {
        if (!progChoice.value) return notice('Choose a programme.', true);
        if (!await confirmAction('Change archive status? Existing records will be retained.')) return;
        await api(`/programmes/${progChoice.value}/archive`, { archived });
        notice(archived ? 'Programme archived.' : 'Programme restored.');
        await renderAdminAcademics();
      }, 'quiet'));
    }
    manageProg.append(progArchActions);
    manageGrid.append(manageProg);

    for (const [path, key, label] of [['/semesters', 'semesters', 'Manage semester'], ['/courses', 'courses', 'Manage catalogue course']]) {
      const card = el('article', undefined, 'card card-stack');
      card.append(el('h2', label));
      const choice = await picker(card, path, key, label, item => `${item.label || item.code}${item.programme_code ? ` (${item.programme_level} ${item.programme_code})` : ''}${item.archived_at ? ' (archived)' : ''}`);
      if (ticket !== generation) return;
      if (key === 'courses') {
        const titleInput = el('input');
        titleInput.placeholder = 'Updated course title (optional)';
        titleInput.maxLength = 120;
        const courseProgPicker = await picker(card, '/programmes?scope=active', 'programmes', 'Assign course programme', p => `${p.level} · ${p.code} — ${p.name}`, {
          blank: true,
          blankLabel: 'Keep / Unassigned',
          extraOptions: [['__clear__', 'Clear programme (Unassigned)']],
        });
        if (ticket !== generation) return;
        card.append(field('Rename selected course', titleInput), action('Save course changes', async () => {
          if (!choice.value) return notice('Choose a course.', true);
          const payload = {};
          if (titleInput.value.trim()) payload.title = titleInput.value.trim();
          if (courseProgPicker.value === '__clear__') payload.programme_id = null;
          else if (courseProgPicker.value) payload.programme_id = courseProgPicker.value;
          await api(`/courses/${choice.value}/edit`, payload);
          notice('Course updated.');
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

  function svgEl(tag, attrs = {}) {
    const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
    for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, String(v));
    return node;
  }

  function overviewUrl(offeringId, params) {
    const q = new URLSearchParams();
    for (const [k, v] of Object.entries(params)) {
      if (
        v !== null && v !== undefined && v !== ''
        && !(k === 'status' && v === 'all')
        && !((k === 'offset' || k === 'session_offset') && Number(v) === 0)
      ) {
        q.set(k, String(v));
      }
    }
    const qs = q.toString();
    return qs ? `/courses/${encodeURIComponent(offeringId)}/overview?${qs}` : `/courses/${encodeURIComponent(offeringId)}/overview`;
  }

  async function renderCourseOverview(offeringId, query = {}) {
    const ticket = ++generation;
    root.replaceChildren();
    const state = {
      status: query.status || 'all',
      q: query.q || '',
      offset: Number(query.offset) || 0,
      session_offset: Number(query.session_offset) || 0,
    };
    const data = await api(
      `/offerings/${encodeURIComponent(offeringId)}/overview?limit=25&offset=${state.offset}&session_limit=50&session_offset=${state.session_offset}&status=${encodeURIComponent(state.status)}&q=${encodeURIComponent(state.q)}`,
    );
    if (ticket !== generation) return;

    const o = data.offering;
    const totals = data.totals;
    if (onOverviewReady) await onOverviewReady(o);

    const seriesMeta = [
      { key: 'on_time', field: 'present_on_time', label: 'Present (on time)' },
      { key: 'late', field: 'present_late', label: 'Present (late)' },
      { key: 'pending', field: 'pending', label: 'Pending review' },
      { key: 'absent', field: 'absent', label: 'Reviewed absent' },
      { key: 'incomplete', field: 'incomplete', label: 'Incomplete' },
    ];

    const headerCard = el('article', undefined, 'card card-stack');
    const prog = programmeLabel(o);
    headerCard.append(el('span', `${prog ? prog + ' · ' : ''}${o.semester_label} · Section ${o.section}`, 'step'));
    const kpiGrid = el('div', undefined, 'overview-kpis');
    const kpiDefs = [
      { label: 'Classes held', value: totals.sessions_held, status: null },
      ...(data.scope === 'staff' && totals.active_students !== undefined && totals.active_students !== null
        ? [{ label: 'Active students', value: totals.active_students, status: null }]
        : []),
      { label: 'Present (on time)', value: totals.present_on_time, status: 'on_time' },
      { label: 'Present (late)', value: totals.present_late, status: 'late' },
      { label: 'Reviewed absent', value: totals.absent, status: 'absent' },
      { label: 'Pending review', value: totals.pending, status: 'pending' },
      { label: 'Incomplete', value: totals.incomplete, status: 'incomplete' },
      { label: 'Open reviews', value: totals.open_reviews, status: 'pending' },
    ];
    for (const def of kpiDefs) {
      const clickable = def.status !== null;
      const box = el(clickable ? 'button' : 'div', undefined, `kpi-card${clickable ? '' : ' static'}${clickable && state.status === def.status ? ' active' : ''}`);
      if (clickable) {
        box.type = 'button';
        box.addEventListener('click', () => {
          const next = state.status === def.status ? 'all' : def.status;
          navigate(overviewUrl(offeringId, {
            ...state,
            status: next,
            offset: 0,
            ...(data.scope === 'student' ? { session_offset: 0 } : {}),
          })).catch(noticeError);
        });
      }
      box.append(el('span', def.label, 'kpi-label'), el('span', String(def.value), 'kpi-value'));
      kpiGrid.append(box);
    }
    const navActions = el('div', undefined, 'actions');
    navActions.append(
      action('Back to course', () => navigate(`/courses/${encodeURIComponent(o.id)}`)),
      action('All courses', () => navigate(`/courses?semester=${encodeURIComponent(o.semester_id)}`), 'quiet'),
    );
    headerCard.append(kpiGrid, navActions);
    root.append(headerCard);

    if (data.scope === 'student') {
      const distCard = el('article', undefined, 'card card-stack');
      distCard.append(el('h2', 'Attendance distribution'));
      const totalClasses = totals.sessions_held;
      if (totalClasses > 0) {
        const svg = svgEl('svg', { viewBox: '0 0 600 44', class: 'overview-svg', role: 'img', 'aria-label': 'Attendance status distribution' });
        let cursor = 0;
        for (const s of seriesMeta) {
          const val = totals[s.field] || 0;
          if (!val) continue;
          const w = (val / totalClasses) * 600;
          const dimmed = state.status !== 'all' && state.status !== s.key;
          svg.append(svgEl('rect', {
            x: cursor.toFixed(2), y: 6, width: Math.max(2, w).toFixed(2), height: 32, rx: 4,
            class: `chart-bar-${s.key}${dimmed ? ' chart-dim' : ''}`,
          }));
          cursor += w;
        }
        const wrap = el('div', undefined, 'overview-chart-wrap');
        wrap.append(svg);
        const legend = el('div', undefined, 'chart-legend');
        for (const s of seriesMeta) {
          const pill = el('button', undefined, `legend-pill${state.status === s.key ? ' active' : ''}`);
          pill.type = 'button';
          pill.append(el('span', undefined, `legend-dot ${s.key}`), `${s.label}: ${totals[s.field]}`);
          pill.addEventListener('click', () => {
            const next = state.status === s.key ? 'all' : s.key;
            navigate(overviewUrl(offeringId, { ...state, status: next, offset: 0, session_offset: 0 })).catch(noticeError);
          });
          legend.append(pill);
        }
        distCard.append(legend, wrap);
      } else {
        distCard.append(el('p', 'No class sessions recorded yet.'));
      }
      root.append(distCard);

      const listCard = el('article', undefined, 'card card-stack');
      listCard.append(el('h2', 'Class session timeline'));
      const chips = el('div', undefined, 'filter-chips');
      for (const [val, lbl] of [['all', 'All'], ['on_time', 'On time'], ['late', 'Late'], ['pending', 'Pending review'], ['absent', 'Reviewed absent'], ['incomplete', 'Incomplete']]) {
        const chip = el('button', lbl, `filter-chip${state.status === val ? ' active' : ''}`);
        chip.type = 'button';
        chip.addEventListener('click', () => navigate(overviewUrl(offeringId, { ...state, status: val, offset: 0, session_offset: 0 })).catch(noticeError));
        chips.append(chip);
      }
      listCard.append(chips);
      if (data.sessions.length) {
        const table = el('table');
        const head = el('tr');
        for (const h of ['Date', 'Class', 'Checkpoints', 'Status', '']) head.append(el('th', h));
        table.append(head);
        for (const s of data.sessions) {
          const tr = el('tr');
          const statusLabel = s.state
            ? `${s.state.replaceAll('_', ' ')}${s.timing ? ' · ' + s.timing.replaceAll('_', ' ') : ''}`
            : (s.checkpoints.length ? `${s.checkpoints.join(' + ')} verified` : 'Incomplete');
          const linkCell = el('td');
          const link = el('a', 'Open session', 'button-link quiet');
          link.href = `/sessions/${encodeURIComponent(s.id)}`;
          linkCell.append(link);
          tr.append(
            el('td', s.held_on || '—'),
            el('td', s.title),
            el('td', s.checkpoints.join(' + ') || '—'),
            el('td', statusLabel),
            linkCell,
          );
          table.append(tr);
        }
        const wrap = el('div', undefined, 'table-wrap');
        wrap.append(table);
        listCard.append(wrap);
      } else {
        listCard.append(el('p', 'No sessions match this filter.'));
      }
      if (data.sessions_page) {
        listCard.append(pageControls(data.sessions_page, next => navigate(overviewUrl(offeringId, { ...state, session_offset: next })), 'sessions'));
      }
      root.append(listCard);
      return;
    }

    // Staff interactive session breakdown chart
    const chartCard = el('article', undefined, 'card card-stack');
    chartCard.append(el('h2', 'Attendance by class session'));
    if (data.sessions_page && (data.sessions_page.offset > 0 || data.sessions_page.has_more)) {
      const rangeText = data.sessions.length
        ? `Showing classes ${data.sessions_page.offset + 1}–${data.sessions_page.offset + data.sessions.length} of ${totals.sessions_held}`
        : `Showing 0 classes of ${totals.sessions_held}`;
      chartCard.append(el('p', rangeText, 'session-meta'));
    }
    let sessionScope = 'all';
    let focusSeries = seriesMeta.some(s => s.key === state.status) ? state.status : 'all';
    let selectedSessionId = data.sessions.length ? data.sessions[data.sessions.length - 1].id : null;

    const scopeBar = el('div', undefined, 'filter-chips');
    const legendBar = el('div', undefined, 'chart-legend');
    const chartWrap = el('div', undefined, 'overview-chart-wrap');
    const inspector = el('div', undefined, 'chart-inspector');
    chartCard.append(scopeBar, legendBar, chartWrap, inspector);

    function renderInspector(session) {
      inspector.replaceChildren();
      if (!session) {
        inspector.append(el('p', 'Select a class bar to inspect counts.'));
        return;
      }
      const meta = el('div', undefined, 'chart-inspector-meta');
      meta.append(el('strong', `${session.held_on ? session.held_on + ' · ' : ''}${session.title}`));
      const badges = el('div', undefined, 'chart-inspector-counts');
      badges.append(
        el('span', `Enrolled: ${session.enrolled}`, 'badge neutral'),
        el('span', `On time: ${session.present_on_time}`, 'badge'),
        el('span', `Late: ${session.present_late}`, 'badge pending'),
        el('span', `Pending: ${session.pending}`, 'badge pending'),
        el('span', `Reviewed absent: ${session.absent}`, 'badge neutral'),
        el('span', `Incomplete: ${session.incomplete}`, 'badge neutral'),
      );
      meta.append(badges);
      const openBtn = el('a', 'Open session', 'button-link quiet');
      openBtn.href = `/sessions/${encodeURIComponent(session.id)}`;
      inspector.append(meta, openBtn);
    }

    function renderChart() {
      scopeBar.replaceChildren();
      for (const [val, lbl] of [['all', 'All sessions'], ['recent', 'Latest 10'], ['review', 'Needs review']]) {
        const btn = el('button', lbl, `filter-chip${sessionScope === val ? ' active' : ''}`);
        btn.type = 'button';
        btn.addEventListener('click', () => { sessionScope = val; renderChart(); });
        scopeBar.append(btn);
      }

      legendBar.replaceChildren();
      for (const s of seriesMeta) {
        const pill = el('button', undefined, `legend-pill${focusSeries === s.key ? ' active' : ''}`);
        pill.type = 'button';
        pill.append(el('span', undefined, `legend-dot ${s.key}`), s.label);
        pill.addEventListener('click', () => {
          focusSeries = focusSeries === s.key ? 'all' : s.key;
          renderChart();
        });
        legendBar.append(pill);
      }

      let visible = data.sessions;
      if (sessionScope === 'recent') visible = data.sessions.slice(-10);
      else if (sessionScope === 'review') visible = data.sessions.filter(s => s.pending > 0 || s.open_reviews > 0 || s.absent > 0);

      chartWrap.replaceChildren();
      if (!visible.length) {
        chartWrap.append(el('p', 'No class sessions match this view.'));
        renderInspector(null);
        return;
      }
      if (!visible.some(s => s.id === selectedSessionId)) selectedSessionId = visible[visible.length - 1].id;

      const maxTotal = Math.max(1, ...visible.map(s => Math.max(s.enrolled, s.present_on_time + s.present_late + s.pending + s.absent + s.incomplete)));
      const padLeft = 44, padRight = 20, padTop = 18, padBottom = 42;
      const plotHeight = 200;
      const slotW = Math.max(58, Math.min(92, Math.floor(760 / Math.max(visible.length, 1))));
      const svgWidth = Math.max(820, padLeft + padRight + visible.length * slotW);
      const svgHeight = padTop + plotHeight + padBottom;
      const svg = svgEl('svg', {
        viewBox: `0 0 ${svgWidth} ${svgHeight}`,
        class: 'overview-svg',
        role: 'img',
        'aria-label': 'Attendance breakdown across class sessions',
      });

      const ticks = Math.min(4, maxTotal);
      for (let i = 0; i <= ticks; i++) {
        const ratio = i / ticks;
        const y = padTop + plotHeight - ratio * plotHeight;
        svg.append(svgEl('line', { x1: padLeft, y1: y.toFixed(1), x2: svgWidth - padRight, y2: y.toFixed(1), class: 'chart-grid-line' }));
        const lbl = svgEl('text', { x: padLeft - 8, y: (y + 4).toFixed(1), 'text-anchor': 'end', class: 'chart-axis-text' });
        lbl.textContent = String(Math.round(ratio * maxTotal));
        svg.append(lbl);
      }

      visible.forEach((session, idx) => {
        const x0 = padLeft + idx * slotW;
        const barW = Math.min(36, slotW - 14);
        const barX = x0 + (slotW - barW) / 2;
        const group = svgEl('g', {
          class: `chart-bar-group${session.id === selectedSessionId ? ' selected' : ''}`,
          tabindex: '0',
          role: 'button',
          'aria-label': `${session.held_on || ''} ${session.title}: ${session.present_on_time} on time, ${session.present_late} late, ${session.pending} pending, ${session.absent} absent, ${session.incomplete} incomplete`,
        });
        group.append(svgEl('rect', { x: x0 + 3, y: padTop - 4, width: slotW - 6, height: plotHeight + 8, class: 'chart-bar-bg' }));

        let yCursor = padTop + plotHeight;
        for (const s of seriesMeta) {
          const val = session[s.field] || 0;
          if (!val) continue;
          const segH = (val / maxTotal) * plotHeight;
          yCursor -= segH;
          const dimmed = focusSeries !== 'all' && focusSeries !== s.key;
          group.append(svgEl('rect', {
            x: barX.toFixed(1),
            y: yCursor.toFixed(1),
            width: barW.toFixed(1),
            height: Math.max(2, segH).toFixed(1),
            class: `chart-bar-${s.key}${dimmed ? ' chart-dim' : ''}`,
          }));
        }

        const labelText = session.held_on ? session.held_on.slice(5) : (session.title.length > 8 ? session.title.slice(0, 7) + '…' : session.title);
        const caption = svgEl('text', { x: (x0 + slotW / 2).toFixed(1), y: (padTop + plotHeight + 22).toFixed(1), 'text-anchor': 'middle', class: 'chart-axis-text' });
        caption.textContent = labelText;
        group.append(caption);

        const selectThis = () => {
          selectedSessionId = session.id;
          for (const node of svg.querySelectorAll('.chart-bar-group')) node.classList.toggle('selected', node === group);
          renderInspector(session);
        };
        group.addEventListener('click', selectThis);
        group.addEventListener('mouseenter', selectThis);
        group.addEventListener('keydown', e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); selectThis(); } });
        svg.append(group);
      });

      chartWrap.append(svg);
      renderInspector(visible.find(s => s.id === selectedSessionId) || visible[visible.length - 1]);
    }

    renderChart();
    if (data.sessions_page) {
      chartCard.append(pageControls(data.sessions_page, next => navigate(overviewUrl(offeringId, { ...state, session_offset: next })), 'sessions'));
    }
    root.append(chartCard);

    // Staff paginated student breakdown table
    const studentsCard = el('article', undefined, 'card card-stack');
    studentsCard.append(el('h2', 'Student attendance breakdown'));
    const statusChips = el('div', undefined, 'filter-chips');
    for (const [val, lbl] of [
      ['all', 'All students'],
      ['attention', 'Needs attention'],
      ['on_time', 'On time'],
      ['late', 'Late'],
      ['pending', 'Pending review'],
      ['absent', 'Reviewed absent'],
      ['incomplete', 'Incomplete'],
    ]) {
      const chip = el('button', lbl, `filter-chip${state.status === val ? ' active' : ''}`);
      chip.type = 'button';
      chip.addEventListener('click', () => navigate(overviewUrl(offeringId, { ...state, status: val, offset: 0 })).catch(noticeError));
      statusChips.append(chip);
    }
    const filterForm = el('form', undefined, 'form-row');
    const searchInput = el('input');
    searchInput.type = 'search';
    searchInput.value = state.q;
    searchInput.placeholder = 'Search by name or reference';
    const searchBtn = el('button', 'Search students', 'quiet');
    searchBtn.type = 'submit';
    filterForm.append(field('Find a student', searchInput), searchBtn);
    filterForm.addEventListener('submit', e => {
      e.preventDefault();
      navigate(overviewUrl(offeringId, { ...state, q: searchInput.value, offset: 0 })).catch(noticeError);
    });
    studentsCard.append(statusChips, filterForm);

    if (data.students.length) {
      const table = el('table');
      const head = el('tr');
      for (const h of ['Student', 'Classes', 'On time', 'Late', 'Pending review', 'Reviewed absent', 'Incomplete', 'Open reviews']) {
        head.append(el('th', h));
      }
      table.append(head);
      for (const s of data.students) {
        const tr = el('tr');
        tr.append(
          el('td', `${s.name} (${s.reference})${s.active ? '' : ' · inactive'}`),
          el('td', String(s.sessions)),
          el('td', String(s.present_on_time)),
          el('td', String(s.present_late)),
          el('td', String(s.pending)),
          el('td', String(s.absent)),
          el('td', String(s.incomplete)),
          el('td', String(s.open_reviews)),
        );
        table.append(tr);
      }
      const wrap = el('div', undefined, 'table-wrap');
      wrap.append(table);
      studentsCard.append(wrap);
    } else {
      studentsCard.append(el('p', 'No students match this filter.'));
    }
    if (data.students_page) {
      studentsCard.append(pageControls(data.students_page, next => navigate(overviewUrl(offeringId, { ...state, offset: next })), 'students'));
    }
    root.append(studentsCard);
  }

  return { renderCourses, renderCourse, renderCourseOverview, renderAdminAcademics, attachControls };
}
