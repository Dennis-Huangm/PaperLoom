(() => {
  const workspace = document.querySelector('#report-library-workspace');
  if (!workspace) return;
  const {readJson} = window.PaperLoom || {};
  const decodeJson = (response, fallback) => readJson
    ? readJson(response, fallback)
    : response.json().catch(() => ({detail: fallback}));
  const revision = document.querySelector('#report-revision-dialog');
  if (revision) {
    const form = revision.querySelector('form');
    const fields = form.elements;
    const submit = form.querySelector('[type=submit]');
    const error = form.querySelector('.revision-error');
    const syncChoice = () => {
      const needsNumber = fields.stage.value === 'figure';
      fields.figure.closest('label').hidden = !needsNumber;
      fields.figure.disabled = !needsNumber;
      fields.figure.required = needsNumber;
      submit.disabled = !fields.stage.value || form.hasAttribute('aria-busy');
      error.hidden = true;
    };
    workspace.addEventListener('click', event => {
      const button = event.target.closest('.report-action-revise');
      if (!button) return;
      const row = button.closest('.report-row');
      form.reset();
      if (button.dataset.stage) fields.stage.value = button.dataset.stage;
      fields.arxiv_id.value = button.dataset.paperId;
      fields.report_id.value = row.dataset.reportId;
      revision.querySelector('#revision-paper').textContent = row.querySelector('h2').textContent.trim();
      syncChoice();
      revision.showModal();
    });
    form.addEventListener('change', syncChoice);
    revision.querySelectorAll('.revision-close, .revision-cancel').forEach(button =>
      button.addEventListener('click', () => { if (!form.hasAttribute('aria-busy')) revision.close(); }));
    revision.addEventListener('cancel', event => {
      if (form.hasAttribute('aria-busy')) event.preventDefault();
    });
    form.addEventListener('job-queued', () => revision.close());
    form.addEventListener('job-error', event => {
      error.textContent = event.detail;
      error.hidden = false;
    });
  }
  const filters = document.querySelector('.report-refinements');
  filters?.addEventListener('change', event => event.target.form.requestSubmit());
  const selection = history.state?.reportSelection;
  if (Array.isArray(selection)) {
    const {reportSelection, ...state} = history.state;
    history.replaceState(state, '');
    const selected = new Set(selection);
    const choices = workspace.querySelectorAll('.report-selection');
    choices.forEach(choice => { choice.checked = selected.has(choice.value); });
    choices[0]?.dispatchEvent(new Event('change'));
  }
  let pendingSaves = 0;
  let reloadAfterSave = false;
  async function saveReadingRecord(control, field, value) {
    const record = control.closest('.report-reading-record');
    const select = record.querySelector('select');
    const error = record.querySelector('.report-record-error');
    const controls = record.querySelectorAll('select, button');
    controls.forEach(input => { input.disabled = true; });
    pendingSaves++;
    error.hidden = true;
    try {
      const body = new URLSearchParams({report_id: record.closest('.report-row').dataset.reportId, [field]: value});
      const response = await fetch('/api/reports/reading-record', {method: 'POST', body});
      if (!response.ok) throw new Error('保存失败，请重试。');
      const saved = await decodeJson(response, '保存失败，请重试。');
      if (!saved || typeof saved.mark !== 'string') throw new Error('保存失败，请重试。');
      record.dataset.mark = select.value = saved.mark;
      record.dataset.rating = saved.rating;
      record.querySelectorAll('.report-stars button').forEach(button => {
        const stars = Number(button.dataset.rating);
        if (stars === 0) button.hidden = saved.rating === 0;
        else {
          button.firstElementChild.textContent = stars <= saved.rating ? '★' : '☆';
          button.setAttribute('aria-pressed', String(stars === saved.rating));
        }
      });
      const markFilter = filters?.querySelector('[name=mark]')?.value || '';
      if ((markFilter && markFilter !== saved.mark) ||
          (field === 'rating' && filters?.querySelector('[name=sort]')?.value === 'importance_desc')) {
        reloadAfterSave = true;
      }
    } catch {
      select.value = record.dataset.mark;
      error.textContent = '阅读记录保存失败，请重试。';
      error.hidden = false;
    } finally {
      controls.forEach(input => { input.disabled = false; });
      pendingSaves--;
      if (reloadAfterSave && !pendingSaves) {
        const selected = [...workspace.querySelectorAll('.report-selection:checked')].map(choice => choice.value);
        history.replaceState({...history.state, reportSelection: selected}, '');
        window.location.reload();
      }
    }
  }
  workspace.addEventListener('change', event => {
    if (event.target.matches('.report-mark-pill select')) saveReadingRecord(event.target, 'mark', event.target.value);
  });
  workspace.addEventListener('click', event => {
    const star = event.target.closest('.report-stars button');
    if (star) saveReadingRecord(star, 'rating', star.dataset.rating);
  });
  const panel = document.querySelector('#report-directory');
  const dialog = document.querySelector('#report-directory-dialog');
  const toggle = document.querySelector('#report-directory-toggle');
  const close = document.querySelector('#report-directory-close');
  const list = panel.querySelector('.report-directory-list');
  const links = [...panel.querySelectorAll('.report-directory-link')];
  const rows = links.map(link => document.getElementById(link.hash.slice(1)));
  const header = document.querySelector('.app-header');
  const narrow = window.matchMedia('(max-width:1100px)');
  const reducedMotion = window.matchMedia('(prefers-reduced-motion:reduce)');
  let collapsed = false;
  let current = -1;
  let frame = 0;

  const revealCurrent = () => {
    const link = links[current];
    if (!link || panel.hidden || (narrow.matches && !dialog.open)) return;
    // Scroll only the directory; scrollIntoView here would also move the page.
    const linkBox = link.getBoundingClientRect();
    const listBox = list.getBoundingClientRect();
    const scale = listBox.height / list.offsetHeight || 1;
    if (linkBox.top < listBox.top) list.scrollTop -= (listBox.top - linkBox.top) / scale;
    else if (linkBox.bottom > listBox.bottom) list.scrollTop += (linkBox.bottom - listBox.bottom) / scale;
  };

  const setCurrent = index => {
    if (index === current) return;
    if (current >= 0) {
      links[current]?.removeAttribute('aria-current');
      rows[current]?.classList.remove('is-current');
    }
    current = index;
    if (current >= 0) {
      links[current]?.setAttribute('aria-current', 'location');
      rows[current]?.classList.add('is-current');
      revealCurrent();
    }
  };

  const updateCurrent = () => {
    frame = 0;
    if (!narrow.matches && !collapsed) {
      const box = panel.getBoundingClientRect();
      const scale = box.width / panel.offsetWidth || 1;
      panel.style.setProperty('--reports-directory-viewport-top', `${Math.max(0, box.top / scale)}px`);
    }
    if (!rows.length) return;
    const threshold = header.getBoundingClientRect().bottom + 32;
    let index = 0;
    for (let i = 0; i < rows.length; i++) {
      if (rows[i].getBoundingClientRect().top > threshold) break;
      index = i;
    }
    // The final card may be too short to reach the top of the viewport.
    if (window.scrollY > 0 && window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 2) {
      index = rows.length - 1;
    }
    setCurrent(index);
  };
  const scheduleUpdate = () => {
    if (!frame) frame = window.requestAnimationFrame(updateCurrent);
  };

  const updateControls = () => {
    const expanded = narrow.matches ? dialog.open : !collapsed;
    toggle.hidden = !narrow.matches && expanded;
    toggle.setAttribute('aria-expanded', String(expanded));
    toggle.setAttribute('aria-controls', narrow.matches ? dialog.id : panel.id);
    close.setAttribute('aria-label', narrow.matches ? '关闭论文目录' : '收起论文目录');
    document.body.classList.toggle('report-directory-modal-open', narrow.matches && dialog.open);
  };

  const layout = () => {
    const focusInPanel = panel.contains(document.activeElement);
    if (dialog.open) dialog.close();
    if (narrow.matches) {
      dialog.append(panel);
      panel.hidden = false;
    } else {
      workspace.prepend(panel);
      panel.hidden = collapsed;
    }
    workspace.classList.toggle('directory-collapsed', narrow.matches || collapsed);
    updateControls();
    if (focusInPanel && (narrow.matches || collapsed)) toggle.focus({preventScroll: true});
    revealCurrent();
    scheduleUpdate();
  };

  close.hidden = false;
  toggle.addEventListener('click', () => {
    if (narrow.matches) {
      dialog.showModal();
      updateControls();
      revealCurrent();
      (links[current] || close).focus({preventScroll: true});
    } else {
      collapsed = false;
      layout();
      close.focus({preventScroll: true});
    }
  });
  close.addEventListener('click', () => {
    if (narrow.matches) dialog.close();
    else {
      collapsed = true;
      layout();
      toggle.focus({preventScroll: true});
    }
  });
  dialog.addEventListener('close', updateControls);
  dialog.addEventListener('click', event => {
    if (event.target !== dialog) return;
    const box = dialog.getBoundingClientRect();
    if (event.clientX < box.left || event.clientX > box.right || event.clientY < box.top || event.clientY > box.bottom) dialog.close();
  });
  links.forEach(link => link.addEventListener('click', event => {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    if (dialog.open) dialog.close();
    const index = links.indexOf(link);
    setCurrent(index);
    rows[index].focus({preventScroll: true});
    rows[index].scrollIntoView({block: 'start', behavior: reducedMotion.matches ? 'instant' : 'smooth'});
  }));

  const headerObserver = new ResizeObserver(() => {
    document.body.style.setProperty('--reports-sticky-top', `${header.offsetHeight + 16}px`);
    scheduleUpdate();
  });
  headerObserver.observe(header);
  narrow.addEventListener('change', layout);
  window.addEventListener('scroll', scheduleUpdate, {passive: true});
  window.addEventListener('resize', scheduleUpdate);

  let refreshing = false;
  let refreshPending = false;
  const sort = document.querySelector('#report-sort');
  const refreshOpenOrder = async () => {
    if (sort?.value !== 'opened_desc' || document.hidden) return;
    if (refreshing) {
      refreshPending = true;
      return;
    }
    refreshing = true;
    try {
      const response = await fetch(window.location.href, {cache: 'no-store'});
      if (!response.ok) return;
      const page = new DOMParser().parseFromString(await response.text(), 'text/html');
      if (!page.querySelector('#report-library-workspace') || document.hidden || sort.value !== 'opened_desc') return;
      const ids = [...page.querySelectorAll('.report-row')].map(row => row.dataset.reportId);
      if (ids.length === rows.length && ids.every((id, index) => id === rows[index].dataset.reportId)) return;
      const entries = new Map(rows.map((row, index) => [row.dataset.reportId, {row, link: links[index]}]));
      if (ids.length !== entries.size || ids.some(id => !entries.has(id))) {
        window.location.reload();
        return;
      }
      // Move existing nodes so bulk selections and their event handlers survive.
      setCurrent(-1);
      rows.splice(0, rows.length, ...ids.map(id => entries.get(id).row));
      links.splice(0, links.length, ...ids.map(id => entries.get(id).link));
      const table = rows[0].parentElement;
      rows.forEach((row, index) => {
        table.append(row);
        list.append(links[index]);
        links[index].querySelector('.report-directory-number').textContent = index + 1;
      });
      scheduleUpdate();
    } catch {
      // Keep the current usable list when the application is temporarily offline.
    } finally {
      refreshing = false;
      if (refreshPending) {
        refreshPending = false;
        refreshOpenOrder();
      }
    }
  };
  window.addEventListener('focus', refreshOpenOrder);
  document.addEventListener('visibilitychange', refreshOpenOrder);
  window.addEventListener('pageshow', event => {
    if (event.persisted) refreshOpenOrder();
  });
  window.PaperLoom?.disclosure?.install('.report-more');

  let syncBulkSelection = () => {};

  document.querySelector('.report-table')?.addEventListener('submit', async (event) => {
    const form = event.target;
    if (!form.matches('.report-delete-form')) return;
    event.preventDefault();
    if (!window.confirm('删除这篇论文的本地报告及对应 PDF、方法图？已删除方向的报告和文献库收藏会保留。')) {
      return;
    }
    const button = form.querySelector('button[type="submit"]');
    if (button?.disabled) return;
    if (button) button.disabled = true;
    try {
      const payload = await window.PaperLoom.requestJson(form.action, {method: 'POST', body: new FormData(form)}, '删除报告失败');
      const row = form.closest('.report-row');
      const index = rows.indexOf(row);
      if (index !== -1) {
        setCurrent(-1);
        const [removedLink] = links.splice(index, 1);
        rows.splice(index, 1);
        removedLink?.remove();
        row?.remove();
        links.forEach((link, i) => {
          const num = link.querySelector('.report-directory-number');
          if (num) num.textContent = String(i + 1);
        });
        const toggleCount = document.querySelector('#report-directory-toggle span');
        if (toggleCount) toggleCount.textContent = String(rows.length);
        const dirCount = document.querySelector('.report-directory-heading p');
        if (dirCount) dirCount.textContent = `当前列表 · ${rows.length} 篇`;
        syncBulkSelection();
        if (!rows.length) {
          window.location.reload();
          return;
        }
        scheduleUpdate();
      } else {
        row?.remove();
      }
      window.PaperLoom.toast(payload.message || '已删除该论文的本地报告');
    } catch (error) {
      if (button) button.disabled = false;
      window.PaperLoom.toast(error.message);
    }
  });

  document.querySelector('.report-table')?.addEventListener('submit', async (event) => {
    const form = event.target;
    if (!form.matches('.report-history-delete-form')) return;
    event.preventDefault();
    const count = Number(form.dataset.count || 0);
    const unfinished = Number(form.dataset.unfinished || 0);
    const others = Number(form.dataset.keptOthers || 0);
    const scope = unfinished > 0 ? `（含 ${unfinished} 份未生成完的残留）` : '';
    const kept = others > 0 ? `默认报告和列表中注明保留的 ${others} 份不会删除` : '默认报告不会删除';
    if (!window.confirm(`删除这篇论文的 ${count} 份历史报告${scope}？${kept}，历史报告的 PDF 和图片一并删除，此操作不可撤销。`)) {
      return;
    }
    const button = form.querySelector('button[type="submit"]');
    if (button?.disabled) return;
    if (button) button.disabled = true;
    try {
      const payload = await window.PaperLoom.requestJson(form.action, {method: 'POST', body: new FormData(form)}, '删除历史报告失败');
      const row = form.closest('.report-row');
      const history = form.closest('.report-history');
      history?.querySelectorAll('li:not([data-kept])').forEach((item) => item.remove());
      const remaining = history ? history.querySelectorAll('li').length : 0;
      if (remaining <= 1) {
        history?.remove();
      } else {
        const total = history.querySelector('summary span');
        if (total) total.textContent = `共 ${remaining} 份`;
        form.remove();
      }
      // The paper's remaining reports form a new set: later deletions confirm that one.
      if (payload.delete_token && row) {
        row.querySelectorAll('input[name="delete_tokens"]').forEach((input) => { input.value = payload.delete_token; });
        row.querySelectorAll('.report-selection').forEach((input) => { input.dataset.deleteToken = payload.delete_token; });
      }
      window.PaperLoom.toast(payload.message || '已删除历史报告');
    } catch (error) {
      if (button) button.disabled = false;
      window.PaperLoom.toast(error.message);
    }
  });

  const reportBulkForm = document.querySelector('#report-bulk-delete-form');
  if (reportBulkForm) {
    const getChoices = () => [...document.querySelectorAll('.report-selection')];
    const selectAll = document.querySelector('#report-select-all');
    const clear = document.querySelector('#report-selection-clear');
    const submit = reportBulkForm.querySelector('button[type="submit"]');
    const count = document.querySelector('#report-selection-count');
    let deleting = false;
    const updateSelection = () => {
      const choices = getChoices();
      const selected = choices.filter((choice) => choice.checked).length;
      count.textContent = `已选择 ${selected} 篇`;
      selectAll.checked = choices.length > 0 && selected === choices.length;
      selectAll.indeterminate = selected > 0 && selected < choices.length;
      clear.disabled = deleting || selected === 0;
      submit.disabled = deleting || selected === 0;
      choices.forEach((choice) => choice.closest('.report-row').classList.toggle('is-selected', choice.checked));
    };
    syncBulkSelection = updateSelection;
    getChoices().forEach((choice) => choice.addEventListener('change', updateSelection));
    selectAll.addEventListener('change', () => {
      getChoices().forEach((choice) => { choice.checked = selectAll.checked; });
      updateSelection();
    });
    clear.addEventListener('click', () => {
      getChoices().forEach((choice) => { choice.checked = false; });
      updateSelection();
    });
    reportBulkForm.addEventListener('submit', async (event) => {
      event.preventDefault();
      const choices = getChoices();
      const selected = choices.filter((choice) => choice.checked).length;
      if (deleting || !selected) return;
      if (!window.confirm(`删除所选 ${selected} 篇论文的本地报告及对应 PDF、方法图？此操作不可撤销。已删除方向的报告和文献库收藏会保留。`)) return;
      const body = new FormData(reportBulkForm);
      for (const choice of choices) if (choice.checked) body.append('delete_tokens', choice.dataset.deleteToken);
      deleting = true;
      choices.forEach((choice) => { choice.disabled = true; });
      selectAll.disabled = true;
      submit.textContent = '正在删除…';
      updateSelection();
      try {
        const response = await window.PaperLoom.scopedFetch(reportBulkForm.action, {method: 'POST', body});
        if (!response.ok) {
          const payload = await window.PaperLoom.readJson(response, '无法批量删除报告');
          throw new Error(typeof payload.detail === 'string' ? payload.detail : '无法批量删除报告');
        }
        window.location.assign(response.url);
      } catch (error) {
        window.PaperLoom.toast(error.message);
      } finally {
        deleting = false;
        getChoices().forEach((choice) => { choice.disabled = false; });
        selectAll.disabled = false;
        submit.innerHTML = '<i class="far fa-trash-alt" aria-hidden="true"></i>删除所选报告';
        updateSelection();
      }
    });
    updateSelection();
  }

  layout();
})();
