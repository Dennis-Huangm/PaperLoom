(() => {
const renderSummaryMath = root => window.PaperLoomMath?.render(root);

// Carry the direction shown by this page through every asynchronous operation.
const scopedFetch = (url, options = {}) => {
  const headers = new Headers(options.headers || {});
  headers.set('X-Paperloom-Profile', document.body.dataset.profileId || '');
  return fetch(url, {...options, headers});
};

const readJson = async (response, fallbackMessage = '') => {
  const fallback = fallbackMessage || `请求失败（HTTP ${response.status}），请稍后重试`;
  try {
    return await response.json();
  } catch {
    return {detail: fallback};
  }
};

const requestJson = async (url, options = {}, fallbackMessage = '') => {
  const headers = new Headers(options.headers || {});
  if (!headers.has('Accept')) headers.set('Accept', 'application/json');
  const response = await scopedFetch(url, {...options, headers});
  const payload = await readJson(response, fallbackMessage);
  if (!response.ok) {
    throw new Error(typeof payload.detail === 'string' && payload.detail ? payload.detail : (fallbackMessage || `请求失败（HTTP ${response.status}）`));
  }
  return payload;
};

const installResizer = (handle, {
  canDrag = () => true,
  bodyClass = 'is-resizing-split',
  activeClass = 'is-dragging',
  onStart,
  onMove,
  onEnd,
  onReset,
  onKey,
}) => {
  if (!handle) return;
  let dragging = false;
  let pointerId = null;
  let startState = null;

  const stop = () => {
    if (!dragging) return;
    dragging = false;
    if (pointerId !== null) {
      try {
        if (handle.hasPointerCapture?.(pointerId)) handle.releasePointerCapture(pointerId);
      } catch { /* Ignore pointer capture release errors. */ }
      pointerId = null;
    }
    if (activeClass) handle.classList.remove(activeClass);
    if (bodyClass) document.body.classList.remove(bodyClass);
    onEnd?.(startState);
    startState = null;
  };

  handle.addEventListener('pointerdown', (event) => {
    if (event.button !== 0 || !canDrag(event)) return;
    event.preventDefault();
    dragging = true;
    pointerId = event.pointerId;
    startState = onStart ? onStart(event) : {startX: event.clientX, startY: event.clientY};
    handle.setPointerCapture(event.pointerId);
    if (activeClass) handle.classList.add(activeClass);
    if (bodyClass) document.body.classList.add(bodyClass);
  });
  handle.addEventListener('pointermove', (event) => {
    if (dragging) onMove?.(event, startState);
  });
  handle.addEventListener('pointerup', stop);
  handle.addEventListener('pointercancel', stop);
  handle.addEventListener('lostpointercapture', stop);
  if (onReset) handle.addEventListener('dblclick', () => { if (canDrag()) onReset(); });
  if (onKey) {
    handle.addEventListener('keydown', (event) => {
      if (canDrag(event)) onKey(event);
    });
  }
};

const disclosure = {
  install(selector) {
    if (!document.querySelector(selector)) return;
    document.addEventListener('click', (event) => {
      const current = event.target.closest(selector);
      document.querySelectorAll(`${selector}[open]`).forEach((menu) => {
        if (menu !== current) menu.open = false;
      });
    });
    document.addEventListener('keydown', (event) => {
      if (event.key !== 'Escape') return;
      document.querySelectorAll(`${selector}[open]`).forEach((menu) => {
        menu.open = false;
        menu.querySelector('summary')?.focus();
      });
    });
  },
};

let toastTimer = null;
const toast = (message) => {
  const node = document.querySelector('#toast');
  if (!node) return;
  window.clearTimeout(toastTimer);
  node.textContent = message;
  node.classList.add('show');
  toastTimer = window.setTimeout(() => node.classList.remove('show'), 3600);
};

const jobIcon = (status) => {
  if (status === 'succeeded') return 'fas fa-check';
  if (status === 'succeeded_with_warnings' || status === 'interrupted') return 'fas fa-exclamation-triangle';
  if (status === 'failed' || status === 'cancelled') return 'fas fa-times';
  return 'fas fa-circle-notch';
};

const activeJobStatuses = ['queued', 'running', 'cancelling'];
const jobPollTimers = new Map();
const jobWarningCounts = new Map();

async function showReportRetryPlan(button, note) {
  button.disabled = true;
  delete button.dataset.previewToken;
  try {
    const plan = await requestJson(
      `/api/jobs/${button.dataset.retryJob}/retry-preview`,
      {cache: 'no-store'},
      '读取恢复设置失败',
    );
    if (plan.message) {
      let details = note.querySelector('.retry-plan');
      if (!details) {
        details = document.createElement('span');
        details.className = 'retry-plan';
        note.append(details);
      }
      details.textContent = ` ${plan.message}`;
    }
    button.dataset.previewToken = plan.token || '';
  } catch (error) {
    toast(error.message);
  } finally {
    button.disabled = false;
  }
}

document.querySelectorAll('[data-report-retry]').forEach(button => {
  showReportRetryPlan(button, button.closest('article').querySelector('.job-recovery-note'));
});

const updateJobElapsed = (time) => {
  const label = time.dataset.label || (time.dataset.stepStartedAt ? '本步用时' : '总用时');
  const start = Date.parse(time.dataset.stepStartedAt || time.dataset.createdAt);
  const end = activeJobStatuses.includes(time.dataset.status)
    ? Date.now() : Date.parse(time.dataset.updatedAt);
  if (!Number.isFinite(start) || !Number.isFinite(end)) {
    time.textContent = `${label}未知`;
    return;
  }
  const seconds = Math.max(0, Math.floor((end - start) / 1000));
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor(seconds % 3600 / 60);
  time.textContent = `${label} ${hours ? `${hours}小时` : ''}${hours || minutes ? `${minutes}分` : ''}${seconds % 60}秒`;
  time.dateTime = `PT${seconds}S`;
};

const refreshJobElapsed = () => document.querySelectorAll('time.job-elapsed, time[data-step-started-at]').forEach(updateJobElapsed);
refreshJobElapsed();
if (document.querySelector('#job-list')) window.setInterval(refreshJobElapsed, 1000);

const liveTimer = (start, label) => {
  const timer = document.createElement('time');
  timer.dataset.stepStartedAt = start;
  timer.dataset.status = 'running';
  timer.dataset.label = label;
  updateJobElapsed(timer);
  return timer;
};

const renderModelRequest = (request) => {
  const line = document.createElement('p');
  line.className = 'job-model-request';
  line.textContent = request.detail;
  if (request.chars) {
    line.append(` · 已收 ${request.chars} 字符 · `, liveTimer(request.last_content_at, '距上次正文更新'));
  }
  line.append(' · ', liveTimer(request.started_at, '本次请求用时'), ` · 读取超时设置为 ${request.timeout}`);
  return line;
};

const renderJob = (job) => {
  const list = document.querySelector('#job-list');
  if (!list) return;
  const trackingJobs = list.closest('details#tracking-jobs');
  if (trackingJobs && activeJobStatuses.includes(job.status)) trackingJobs.open = true;
  list.querySelector('.queue-empty')?.remove();
  let node = list.querySelector(`[data-job-id="${job.id}"]`);
  if (!node) {
    node = document.createElement('article');
    node.dataset.jobId = job.id;
    list.prepend(node);
  }
  node.dataset.jobStatus = job.status;
  node.className = `job job-${job.status}`;
  node.replaceChildren();

  const indicator = document.createElement('span');
  indicator.className = 'job-indicator';
  const icon = document.createElement('i');
  icon.className = jobIcon(job.status);
  icon.setAttribute('aria-hidden', 'true');
  indicator.append(icon);

  const copy = document.createElement('div');
  copy.className = 'job-copy';
  const title = document.createElement('strong');
  title.className = 'job-title';
  title.textContent = job.label;
  copy.append(title);
  if (job.paper_title && ['succeeded', 'succeeded_with_warnings'].includes(job.status)) {
    const paperTitle = document.createElement('p');
    paperTitle.className = 'job-paper-title';
    paperTitle.textContent = job.paper_title;
    copy.append(paperTitle);
  }
  const detail = document.createElement('p');
  detail.className = 'job-detail';
  detail.textContent = job.progress == null ? job.detail : `${job.progress}% · ${job.detail}`;
  if (job.progress === 100 && job.report_progress?.obsidian_synced) {
    detail.append(' · Obsidian 同步完成');
  }
  const requests = job.status === 'running' ? Object.values(job.model_requests || {}) : [];
  if (job.status === 'running' && job.step_started_at && !requests.length) {
    detail.append(' · ', liveTimer(job.step_started_at, '本步用时'));
  }
  copy.append(detail);
  requests.forEach(request => copy.append(renderModelRequest(request)));
  if (job.report_progress && Object.keys(job.report_progress).length) {
    const steps = document.createElement('p');
    const state = job.report_progress;
    steps.textContent = `全文进度：解析${state.parsed ? '已保存' : '未完成'} · 分片 ${state.chunks_done}/${state.chunks_total || '待确定'} · 精读${state.fact_draft ? '未完成（已交付事实底稿）' : state.report_ready ? '已保存' : '未完成'}；恢复时校验兼容性`;
    copy.append(steps);
  }
  if (job.submitted_detail) {
    const submitted = document.createElement('p');
    submitted.textContent = `提交内容：${job.submitted_detail}${job.retry_of ? ` · 恢复自 ${job.retry_of}` : ''}`;
    copy.append(submitted);
  }
  if (job.warnings?.length) {
    const warnings = document.createElement('ul');
    warnings.className = 'job-warnings';
    job.warnings.forEach((warning) => {
      const item = document.createElement('li');
      const component = document.createElement('strong');
      component.textContent = `${warning.component}：`;
      item.append(component, document.createTextNode(warning.message));
      warnings.append(item);
    });
    copy.append(warnings);
  }

  const time = document.createElement('time');
  time.className = 'job-elapsed';
  time.dataset.createdAt = job.created_at;
  time.dataset.updatedAt = job.updated_at;
  time.dataset.status = job.status;
  time.title = '从提交起计算，含排队时间';
  updateJobElapsed(time);
  node.append(indicator, copy, time);
  const actions = document.createElement('span');
  actions.className = 'job-actions';
  if (['interrupted', 'failed', 'cancelled'].includes(job.status) || (job.status === 'succeeded_with_warnings' && job.report_progress?.resumable)) {
    const note = document.createElement('p');
    note.className = 'job-recovery-note';
    note.textContent = job.recovery_note || '';
    copy.append(note);
    if (job.retry_job_id) {
      const label = document.createElement('span');
      label.textContent = '已创建恢复任务';
      actions.append(label);
    } else if (job.recoverable && job.profile_id === (document.body.dataset.profileId || '')) {
      const retry = document.createElement('button');
      retry.type = 'button';
      retry.className = 'job-cancel';
      retry.dataset.retryJob = job.id;
      retry.textContent = job.kind === 'report' ? '继续全文分析' : '重新执行';
      actions.append(retry);
      if (job.kind === 'report') {
        retry.dataset.reportRetry = '';
        showReportRetryPlan(retry, note);
      }
    } else if (job.recoverable) {
      const label = document.createElement('span');
      label.textContent = `切换到 ${job.profile_id} 后恢复`;
      actions.append(label);
    }
  }
  if (job.result_url) {
    const link = document.createElement('a');
    link.href = job.result_url;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    link.textContent = job.kind === 'report' && activeJobStatuses.includes(job.status) ? '查看本地报告' : '打开结果';
    actions.append(link);
  }
  if (job.status === 'queued' || job.status === 'running') {
    const cancel = document.createElement('button');
    cancel.type = 'button';
    cancel.className = 'job-cancel';
    cancel.dataset.cancelJob = job.id;
    cancel.textContent = '取消任务';
    actions.append(cancel);
  } else if (job.status === 'cancelling') {
    const cancelling = document.createElement('span');
    cancelling.className = 'job-cancelling-label';
    cancelling.textContent = '取消中';
    actions.append(cancelling);
  }
  node.append(actions);
  list.dispatchEvent(new CustomEvent('paperloom:job-rendered', {detail: {job, node}}));
};

const pollJob = async (jobId) => {
  window.clearTimeout(jobPollTimers.get(jobId));
  try {
    const response = await scopedFetch(`/api/jobs/${jobId}`);
    if (response.status === 404) {
      jobPollTimers.delete(jobId);
      return;
    }
    if (!response.ok) {
      jobPollTimers.set(jobId, window.setTimeout(() => pollJob(jobId), 3000));
      return;
    }
    const job = await readJson(response, '读取任务状态失败');
    if (!job || !job.status) {
      jobPollTimers.set(jobId, window.setTimeout(() => pollJob(jobId), 3000));
      return;
    }
    const warnings = Array.isArray(job.warnings) ? job.warnings : [];
    const previousWarningCount = jobWarningCounts.get(jobId) || 0;
    if (activeJobStatuses.includes(job.status) && warnings.length > previousWarningCount) {
      const warning = warnings.at(-1);
      toast(`${warning.component}异常：${warning.message}`);
    }
    jobWarningCounts.set(jobId, warnings.length);
    renderJob(job);
    if (activeJobStatuses.includes(job.status)) {
      jobPollTimers.set(jobId, window.setTimeout(() => pollJob(jobId), 1000));
    } else if (job.status === 'succeeded') {
      jobPollTimers.delete(jobId);
      toast(`${job.label}已完成`);
    } else if (job.status === 'succeeded_with_warnings') {
      jobPollTimers.delete(jobId);
      toast(`${job.label}已完成，但有 ${warnings.length} 个组件异常`);
    } else if (job.status === 'cancelled') {
      jobPollTimers.delete(jobId);
      toast(`${job.label}已取消`);
    } else {
      jobPollTimers.delete(jobId);
      toast(`${job.label}失败：${job.detail}`);
    }
  } catch (_) {
    jobPollTimers.set(jobId, window.setTimeout(() => pollJob(jobId), 3000));
  }
};

document.querySelector('#job-list')?.addEventListener('click', async (event) => {
  const remove = event.target.closest('[data-delete-job]');
  if (remove) {
    if (!window.confirm('删除这条已结束的任务记录？检索结果、已收藏论文和阅读报告会保留。')) return;
    remove.disabled = true;
    try {
      const jobId = remove.dataset.deleteJob;
      await requestJson(`/api/jobs/${jobId}`, {method: 'DELETE'}, '无法删除任务记录');
      window.clearTimeout(jobPollTimers.get(jobId));
      jobPollTimers.delete(jobId);
      jobWarningCounts.delete(jobId);
      remove.closest('[data-job-id]').remove();
      const list = document.querySelector('#job-list');
      if (!list.children.length) {
        const empty = document.createElement('p');
        empty.className = 'queue-empty';
        empty.textContent = '暂无任务记录';
        list.append(empty);
      }
      toast('任务记录已删除');
    } catch (error) {
      remove.disabled = false;
      toast(error.message);
    }
    return;
  }
  const retry = event.target.closest('[data-retry-job]');
  if (retry) {
    if (retry.hasAttribute('data-report-retry') && retry.dataset.previewToken === undefined) {
      await showReportRetryPlan(retry, retry.closest('article').querySelector('.job-recovery-note'));
      return;
    }
    retry.disabled = true;
    try {
      const payload = await requestJson(`/api/jobs/${retry.dataset.retryJob}/retry`, {
        method: 'POST', body: new URLSearchParams({preview_token: retry.dataset.previewToken || ''}),
      }, '无法重新执行任务');
      const previousId = retry.dataset.retryJob;
      window.clearTimeout(jobPollTimers.get(previousId));
      jobPollTimers.delete(previousId);
      jobWarningCounts.delete(previousId);
      retry.closest('[data-job-id]')?.remove();
      renderJob(payload);
      if (activeJobStatuses.includes(payload.status)) pollJob(payload.id);
      toast('已打开恢复任务');
    } catch (error) {
      retry.disabled = false;
      if (retry.hasAttribute('data-report-retry')) {
        await showReportRetryPlan(retry, retry.closest('article').querySelector('.job-recovery-note'));
      }
      toast(error.message);
    }
    return;
  }
  const button = event.target.closest('[data-cancel-job]');
  if (!button) return;
  button.disabled = true;
  button.textContent = '正在取消…';
  try {
    const payload = await requestJson(`/api/jobs/${button.dataset.cancelJob}/cancel`, {method: 'POST'}, '无法取消任务');
    renderJob(payload);
    toast(payload.status === 'cancelled' ? '任务已取消' : '已发送取消请求');
    if (payload.status === 'cancelling') pollJob(payload.id);
  } catch (error) {
    button.disabled = false;
    button.textContent = '取消任务';
    toast(error.message);
  }
});

document.querySelector('#clear-job-history')?.addEventListener('click', async (event) => {
  if (!window.confirm('清除所有已结束的后台任务记录？生成的报告和推荐结果会保留，运行中的任务不会受影响。')) return;
  const button = event.currentTarget;
  button.disabled = true;
  try {
    const payload = await requestJson('/api/jobs/completed', {method: 'DELETE'}, '无法清除任务记录');
    if (payload.deleted) {
      window.location.assign('/generate');
    } else {
      toast('没有可清除的已结束任务');
      button.disabled = false;
    }
  } catch (error) {
    button.disabled = false;
    toast(error.message);
  }
});

const bindJobForm = (form, afterSubmit = () => {}, validate = null) => {
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (validate && !validate()) return;
    if (form.getAttribute('aria-busy') === 'true') return;
    form.setAttribute('aria-busy', 'true');
    const button = form.querySelector('button[type="submit"]');
    const original = button?.innerHTML;
    if (button) {
      button.disabled = true;
      button.textContent = '已加入队列…';
    }
    try {
      const payload = await requestJson(form.action, {method: 'POST', body: new FormData(form)}, '无法创建任务');
      form.dispatchEvent(new Event('job-queued'));
      renderJob(payload);
      toast('任务已加入后台队列，可继续浏览其他页面');
      pollJob(payload.id);
    } catch (error) {
      form.dispatchEvent(new CustomEvent('job-error', {detail: error.message}));
      toast(error.message);
    } finally {
      form.removeAttribute('aria-busy');
      if (button) {
        button.disabled = false;
        button.innerHTML = original;
      }
      afterSubmit();
    }
  });
};

const comparisonForm = document.querySelector('#comparison-form');
const validateComparison = () => {
  if (!comparisonForm) return true;
  const selected = [...comparisonForm.querySelectorAll('input[name="papers"]:checked')];
  const distinct = new Set(selected.map(node => node.dataset.paperId)).size === selected.length;
  const valid = selected.length >= 2 && selected.length <= 5 && distinct;
  document.querySelector('#comparison-count').textContent = `已选 ${selected.length} 篇` + (!distinct ? '，同一论文只能选一个版本' : !valid ? '，请选择 2–5 篇' : '，版本将在提交时固定');
  comparisonForm.querySelector('button[type="submit"]').disabled = !valid;
  return valid;
};
if (comparisonForm) {
  comparisonForm.addEventListener('change', validateComparison);
  document.querySelector('#comparison-search').addEventListener('input', (event) => {
    const query = event.target.value.trim().toLowerCase();
    comparisonForm.querySelectorAll('.comparison-choice').forEach(node => { node.hidden = !node.dataset.search.includes(query); });
  });
  validateComparison();
}

document.querySelectorAll('.job-form:not(.conference-search-form)').forEach((form) => {
  bindJobForm(
    form,
    () => { if (form.id === 'comparison-form') validateComparison(); },
    form.id === 'comparison-form' ? validateComparison : null,
  );
});

const zoteroLocationDialog = document.querySelector('#zotero-location-dialog');
const zoteroLocationSelect = document.querySelector('#zotero-location-select');
let pendingZoteroForm = null;

const submitZoteroForm = async (form, collectionKey) => {
  const button = form.querySelector('button[type="submit"]');
  const original = button?.innerHTML;
  if (button) {
    button.disabled = true;
    button.textContent = '正在保存…';
  }
  try {
    const formData = new FormData(form);
    formData.set('collection_key', collectionKey);
    const response = await scopedFetch(form.action, {method: 'POST', body: formData});
    const payload = await readJson(response, 'Zotero 保存失败');
    if (payload.receipt_url) {
      let receiptLink = form.querySelector('.collection-receipt');
      if (!receiptLink) { receiptLink = document.createElement('a'); receiptLink.className = 'collection-receipt'; form.append(receiptLink); }
      receiptLink.href = payload.receipt_url;
      receiptLink.textContent = '查看收录回执';
    }
    if (!response.ok) throw new Error(payload.detail || 'Zotero 保存失败');
    toast(payload.message || '已保存到 Zotero');
  } catch (error) {
    toast(error.message);
  } finally {
    if (button) {
      button.disabled = false;
      button.innerHTML = original;
    }
  }
};

document.querySelectorAll('.zotero-form').forEach((form) => {
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    try {
      const payload = await requestJson('/api/zotero/collections', {}, '无法读取 Zotero 分类');
      zoteroLocationSelect.replaceChildren();
      const defaultOption = document.createElement('option');
      defaultOption.value = '';
      defaultOption.textContent = `默认分类：${payload.default_name || 'PaperLoom'}`;
      zoteroLocationSelect.append(defaultOption);
      const rootOption = document.createElement('option');
      rootOption.value = '__root__';
      rootOption.textContent = '我的文库（不新增分类）';
      zoteroLocationSelect.append(rootOption);
      (payload.collections || []).forEach((collection) => {
        const option = document.createElement('option');
        option.value = collection.key;
        option.textContent = collection.label;
        zoteroLocationSelect.append(option);
      });
      pendingZoteroForm = form;
      zoteroLocationDialog.showModal();
      zoteroLocationSelect.focus();
    } catch (error) {
      toast(error.message);
    }
  });
});

document.querySelector('#zotero-location-cancel')?.addEventListener('click', () => {
  pendingZoteroForm = null;
  zoteroLocationDialog.close();
});

document.querySelector('#zotero-location-confirm')?.addEventListener('click', () => {
  const form = pendingZoteroForm;
  const collectionKey = zoteroLocationSelect.value;
  pendingZoteroForm = null;
  zoteroLocationDialog.close();
  if (form) submitZoteroForm(form, collectionKey);
});

document.querySelectorAll('[data-job-id]').forEach((node) => {
  if (activeJobStatuses.includes(node.dataset.jobStatus)) pollJob(node.dataset.jobId);
});

const navToggle = document.querySelector('.nav-toggle');
const appSidebar = document.querySelector('#app-sidebar');
const sidebarBackdrop = document.querySelector('#app-sidebar-backdrop');
const sidebarCollapse = document.querySelector('#sidebar-collapse');
const profileSwitcher = document.querySelector('#sidebar-profile-switcher');

const setMobileDrawer = (open) => {
  if (!appSidebar) return;
  appSidebar.classList.toggle('open', open);
  if (sidebarBackdrop) sidebarBackdrop.hidden = !open;
  navToggle?.setAttribute('aria-expanded', String(open));
};

navToggle?.addEventListener('click', () => {
  if (appSidebar) {
    setMobileDrawer(!appSidebar.classList.contains('open'));
    return;
  }
  const nav = document.querySelector('.primary-nav');
  const open = nav?.classList.toggle('open') || false;
  navToggle.setAttribute('aria-expanded', String(open));
});

sidebarBackdrop?.addEventListener('click', () => setMobileDrawer(false));

const toggleSidebarCollapsed = () => {
  const collapsed = document.documentElement.dataset.sidebarCollapsed === 'true';
  const next = !collapsed;
  if (next) document.documentElement.dataset.sidebarCollapsed = 'true';
  else delete document.documentElement.dataset.sidebarCollapsed;
  sidebarCollapse?.setAttribute('aria-expanded', String(!next));
  try {
    if (next) window.localStorage.setItem('paperloom.ui.sidebar-collapsed', 'true');
    else window.localStorage.removeItem('paperloom.ui.sidebar-collapsed');
  } catch { /* Ignore storage failures. */ }
};

if (sidebarCollapse) {
  sidebarCollapse.setAttribute(
    'aria-expanded',
    String(document.documentElement.dataset.sidebarCollapsed !== 'true'),
  );
  sidebarCollapse.addEventListener('click', toggleSidebarCollapsed);
}

document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape') {
    if (appSidebar?.classList.contains('open')) setMobileDrawer(false);
    if (profileSwitcher?.open) profileSwitcher.open = false;
  }
  if (event.key === '[' && !event.ctrlKey && !event.metaKey && !event.altKey) {
    const target = event.target;
    const editable = target && (target.matches?.('input, textarea, select') || target.isContentEditable);
    if (!editable && sidebarCollapse && window.innerWidth > 1024) {
      event.preventDefault();
      toggleSidebarCollapsed();
    }
  }
});

document.addEventListener('click', (event) => {
  if (profileSwitcher?.open && !profileSwitcher.contains(event.target)) {
    profileSwitcher.open = false;
  }
});

document.querySelectorAll('.library-add-form').forEach((form) => {
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const button = form.querySelector('button[type="submit"]');
    const original = button?.innerHTML;
    if (button) {
      button.disabled = true;
      button.textContent = '正在加入…';
    }
    try {
      const payload = await requestJson(form.action, {method: 'POST', body: new FormData(form)}, '无法加入文献库');
      if (button) {
        button.innerHTML = '<i class="fas fa-thumbs-up" aria-hidden="true"></i>已加入文献库（相关）';
        button.classList.add('active');
        button.disabled = true;
      }
      toast(payload.message);
    } catch (error) {
      if (button) {
        button.disabled = false;
        button.innerHTML = original;
      }
      toast(error.message);
    }
  });
});

document.querySelectorAll('.feedback-undo-form').forEach((form) => {
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const button = form.querySelector('button');
    if (button.disabled) return;
    button.disabled = true;
    try {
      const payload = await requestJson(form.action, {method: 'POST', body: new FormData(form)}, '撤销失败');
      const row = form.closest('.feedback-rule');
      row.replaceChildren(document.createTextNode(payload.message));
      toast(payload.message);
    } catch (error) { toast(error.message); button.disabled = false; }
  });
});

// Page scripts share requests, disclosure menus, and job state through this small interface.
window.PaperLoom = {
  scopedFetch,
  readJson,
  requestJson,
  toast,
  renderSummaryMath,
  disclosure,
  installResizer,
  jobs: {
    activeStatuses: activeJobStatuses,
    render: renderJob,
    poll: pollJob,
    bindForm: bindJobForm,
    loadHistory(jobs) {
      jobs.slice().reverse().forEach((job) => {
        renderJob(job);
        jobWarningCounts.set(job.id, job.warnings?.length || 0);
        if (activeJobStatuses.includes(job.status)) pollJob(job.id);
      });
    },
  },
};
})();
