(() => {
const {scopedFetch, requestJson, readJson, toast, renderSummaryMath, jobs} = window.PaperLoom;

const activeJobIds = new Set();
let pendingSubmission = false;
let refreshingResults = false;
let queuedRefreshOptions = null;

const hydrateWorkspace = (root) => {
  if (!root) return;
  root.querySelectorAll('.conference-local-time').forEach((node) => {
    const date = new Date(node.dateTime);
    if (Number.isFinite(date.getTime())) node.textContent = date.toLocaleString('zh-CN', {hour12: false});
  });

  root.querySelectorAll('.conference-delete-form').forEach((form) => {
    if (form.dataset.boundDelete === 'true') return;
    form.dataset.boundDelete = 'true';
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      if (!window.confirm('删除这次检索的历史记录和结果？已收藏论文、阅读报告和来源缓存会保留。此操作不可撤销。')) return;
      const button = form.querySelector('button');
      button.disabled = true;
      try {
        const response = await scopedFetch(form.action, {method: 'POST', body: new FormData(form)});
        if (!response.ok) {
          const payload = await readJson(response, '无法删除检索记录');
          throw new Error(payload.detail || '无法删除检索记录');
        }
        window.location.assign(response.url);
      } catch (error) {
        button.disabled = false;
        toast(error.message);
      }
    });
  });

  root.querySelectorAll('.conference-save-form').forEach((form) => {
    if (form.dataset.boundSave === 'true') return;
    form.dataset.boundSave = 'true';
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      const button = form.querySelector('button[type="submit"]');
      if (!button || button.disabled) return;
      const original = button.innerHTML;
      button.disabled = true;
      button.textContent = '正在收藏…';
      try {
        const payload = await requestJson(form.action, {method: 'POST', body: new FormData(form)}, '收藏失败，请重试');
        const link = document.createElement('a');
        link.className = 'button secondary';
        link.href = payload.library_url || `/library?q=${encodeURIComponent(form.elements.arxiv_id?.value || '')}`;
        link.textContent = '已收藏 · 前往阅读';
        form.replaceWith(link);
        toast(payload.message || '已收藏到当前研究方向');
      } catch (error) {
        button.disabled = false;
        button.innerHTML = original;
        toast(error.message);
      }
    });
  });
};

const refreshResults = async ({scroll = false, notify = false} = {}) => {
  if (refreshingResults) {
    queuedRefreshOptions = {
      scroll: Boolean(queuedRefreshOptions?.scroll || scroll),
      notify: Boolean(queuedRefreshOptions?.notify || notify),
    };
    return;
  }
  const profileId = document.body.dataset.profileId || '';
  const query = profileId ? `?profile_id=${encodeURIComponent(profileId)}` : '';
  const fetchUrl = `/conferences${query}`;
  const refreshLink = document.querySelector('[data-refresh-results]');
  const icon = refreshLink?.querySelector('i');
  refreshingResults = true;
  refreshLink?.setAttribute('aria-busy', 'true');
  icon?.classList.add('fa-spin');
  try {
    const response = await scopedFetch(fetchUrl, {cache: 'no-store'});
    if (response.status === 409) {
      window.location.assign('/conferences');
      return;
    }
    if (!response.ok) {
      throw new Error(`刷新检索结果失败（HTTP ${response.status}）`);
    }
    const html = await response.text();
    const doc = new window.DOMParser().parseFromString(html, 'text/html');
    const nextWorkspace = doc.querySelector('#conference-results');
    const currentWorkspace = document.querySelector('#conference-results');
    if (!nextWorkspace || !currentWorkspace) {
      window.location.reload();
      return;
    }
    currentWorkspace.replaceChildren(...nextWorkspace.childNodes);
    hydrateWorkspace(currentWorkspace);
    renderSummaryMath?.(currentWorkspace);
    window.history.replaceState(null, '', `${fetchUrl}#conference-results`);
    if (scroll) currentWorkspace.scrollIntoView({behavior: 'smooth', block: 'start'});
    if (notify) toast('已刷新检索结果');
  } catch (error) {
    if (notify) toast(error.message || '刷新检索结果失败，请手动刷新页面');
  } finally {
    refreshingResults = false;
    refreshLink?.removeAttribute('aria-busy');
    icon?.classList.remove('fa-spin');
    if (queuedRefreshOptions) {
      const next = queuedRefreshOptions;
      queuedRefreshOptions = null;
      refreshResults(next);
    }
  }
};

const list = document.querySelector('#job-list');
list?.addEventListener('paperloom:job-rendered', ({detail: {job, node}}) => {
  const conferenceTasks = list.closest('.conference-task-history');
  const active = ['queued', 'running', 'cancelling'].includes(job.status);
  if (conferenceTasks && active) conferenceTasks.open = true;
  const copy = node.querySelector('.job-copy');
  const title = node.querySelector('.job-title');
  const detail = node.querySelector('.job-detail');
  const warnings = node.querySelector('.job-warnings');
  const actions = node.querySelector('.job-actions');
    const status = document.createElement('span');
    status.className = `conference-status status-${job.status}`;
    status.textContent = {queued: '排队中', running: '检索中', cancelling: '取消中',
      succeeded: '已完成', succeeded_with_warnings: '部分来源未完成', failed: '失败',
      cancelled: '已取消', interrupted: '已中断'}[job.status] || job.status;
    title.append(' ', status);
  if (['failed', 'interrupted'].includes(job.status)) {
    const hint = document.createElement('p');
    hint.textContent = '检索未完成，可调整条件后重新提交，或删除这条记录。';
    const details = document.createElement('details');
    details.className = 'conference-error-details';
    const summary = document.createElement('summary');
    summary.textContent = '查看任务错误详情';
    details.append(summary, detail);
    copy.append(hint, details);
  }
  if (warnings) {
      const details = document.createElement('details');
      details.className = 'conference-error-details';
      const summary = document.createElement('summary');
      summary.textContent = `查看 ${job.warnings.length} 条来源提示`;
      details.append(summary, warnings);
      copy.append(details);
    }
  if (conferenceTasks && !active && job.profile_id === document.body.dataset.profileId) {
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.className = 'job-cancel job-delete';
    remove.dataset.deleteJob = job.id;
    remove.textContent = '删除记录';
    remove.setAttribute('aria-label', `删除任务记录：${job.label}`);
    actions.append(remove);
  }
  if (active) {
    activeJobIds.add(job.id);
    pendingSubmission = false;
  } else {
    const wasActive = activeJobIds.delete(job.id) || pendingSubmission;
    pendingSubmission = false;
    if (
      wasActive &&
      ['succeeded', 'succeeded_with_warnings'].includes(job.status) &&
      job.profile_id === (document.body.dataset.profileId || '')
    ) {
      refreshResults({scroll: true});
    }
  }
});

const conferenceJobs = document.querySelector('#conference-jobs-data');
if (conferenceJobs) {
  jobs.loadHistory(JSON.parse(conferenceJobs.textContent || '[]'));
}

hydrateWorkspace(document);

document.querySelector('[data-refresh-results]')?.addEventListener('click', (event) => {
  event.preventDefault();
  refreshResults({scroll: true, notify: true});
});

document.querySelectorAll('.conference-search-form').forEach((form) => {
  form.addEventListener('job-queued', () => { pendingSubmission = true; });
  jobs.bindForm(form);
});
})();
