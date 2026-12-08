/* Profiles & Drafts page controller: direction creation, deletion, and draft preview polling. */
(() => {
  const {scopedFetch, requestJson, readJson, toast, jobs} = window.PaperLoom;

  const profileCreateDialog = document.querySelector('#profile-create-dialog');
  if (profileCreateDialog) {
    document.querySelectorAll('[data-open-profile-create]').forEach((button) => {
      button.addEventListener('click', () => {
        profileCreateDialog.showModal();
        profileCreateDialog.querySelector('[name="name"]').focus({preventScroll: true});
      });
    });
    profileCreateDialog.querySelector('[data-close-profile-create]').addEventListener('click', () => {
      profileCreateDialog.close();
    });
    profileCreateDialog.addEventListener('cancel', (event) => {
      if (profileCreateDialog.querySelector('button[type="submit"]').disabled) event.preventDefault();
    });
    // Preserve existing links to the former inline creation form.
    const openProfileCreateFromHash = () => {
      if (window.location.hash === '#profile-create' && !profileCreateDialog.open) {
        profileCreateDialog.showModal();
        profileCreateDialog.querySelector('[name="name"]').focus({preventScroll: true});
      }
    };
    window.addEventListener('hashchange', openProfileCreateFromHash);
    openProfileCreateFromHash();
  }

  document.querySelector('.profile-section-nav a[href="#deleted-drafts"]')?.addEventListener('click', () => {
    const node = document.querySelector('#deleted-drafts');
    if (node) node.open = true;
  });

  const profileForm = document.querySelector('.profile-form');
  if (profileForm) {
    const button = profileForm.querySelector('button[type="submit"]');
    const status = profileForm.querySelector('.profile-submit-status');
    const icon = status.querySelector('i');
    const message = status.querySelector('.profile-submit-message');
    const detail = status.querySelector('.profile-submit-detail');
    const elapsed = status.querySelector('.profile-submit-elapsed');
    const originalButton = button.innerHTML;

    profileForm.addEventListener('submit', async (event) => {
      event.preventDefault();
      if (button.disabled) return;

      const body = new URLSearchParams(new FormData(profileForm));
      const fields = [...profileForm.elements].filter((field) => field !== button);
      const close = profileCreateDialog?.querySelector('[data-close-profile-create]');
      const hasReferences = profileForm.elements.reference_ids.value.trim() !== '';
      const started = Date.now();
      const updateElapsed = () => {
        const seconds = Math.floor((Date.now() - started) / 1000);
        elapsed.textContent = `${String(Math.floor(seconds / 60)).padStart(2, '0')}:${String(seconds % 60).padStart(2, '0')}`;
        if (seconds >= 30) detail.textContent = '仍在等待服务器响应，表单内容已保留';
      };

      status.hidden = false;
      status.classList.remove('is-error');
      icon.className = 'fas fa-circle-notch fa-spin';
      message.textContent = '正在生成草稿';
      detail.textContent = hasReferences ? '正在处理参考论文并生成检索方案' : '正在整理主题线索并生成检索方案';
      updateElapsed();
      status.scrollIntoView({block: 'nearest'});
      const timer = window.setInterval(updateElapsed, 1000);
      button.disabled = true;
      if (close) close.disabled = true;
      button.innerHTML = '<i class="fas fa-circle-notch fa-spin" aria-hidden="true"></i>生成中';
      fields.forEach((field) => { field.disabled = true; });

      try {
        const response = await scopedFetch(profileForm.action, {method: 'POST', body});
        if (!response.ok) {
          const payload = await readJson(response, '服务器处理失败，请稍后重试');
          throw new Error(typeof payload.detail === 'string' ? payload.detail : '服务器处理失败，请稍后重试');
        }
        const destination = new URL(response.url);
        if (!response.redirected || destination.origin !== window.location.origin || !destination.pathname.startsWith('/profiles/drafts/')) {
          throw new Error('草稿已提交，但未收到草稿页面，请查看待检查的草稿');
        }
        icon.className = 'fas fa-check';
        message.textContent = '草稿已生成';
        detail.textContent = '正在打开草稿';
        window.location.assign(destination.href);
      } catch (error) {
        status.classList.add('is-error');
        icon.className = 'fas fa-exclamation-circle';
        message.textContent = '生成失败';
        detail.textContent = error instanceof TypeError ? '连接中断，请检查待检查的草稿后重试' : error.message;
      } finally {
        window.clearInterval(timer);
        fields.forEach((field) => { field.disabled = false; });
        button.disabled = false;
        if (close) close.disabled = false;
        button.innerHTML = originalButton;
      }
    });
  }

  const draftEditor = document.querySelector('#draft-editor');
  if (draftEditor) {
    const savedFields = new URLSearchParams(new FormData(draftEditor)).toString();
    const isDraftDirty = () => new URLSearchParams(new FormData(draftEditor)).toString() !== savedFields;
    const dirtyStatus = document.querySelector('#draft-dirty-status');
    const savedLabel = dirtyStatus.textContent;
    const taskStatus = document.querySelector('#draft-task-status');
    const previewForms = [...document.querySelectorAll('.draft-preview-form')];
    let previewBusy = false;
    const formatDraftTimes = () => document.querySelectorAll('.draft-result-time').forEach((node) => {
      const date = new Date(node.dateTime);
      if (!Number.isNaN(date.getTime())) node.textContent = date.toLocaleString('zh-CN', {hour12: false});
    });
    formatDraftTimes();
    draftEditor.addEventListener('input', () => {
      dirtyStatus.textContent = isDraftDirty() ? '有未保存的修改，请先保存再试搜或启用' : savedLabel;
    });
    document.querySelectorAll('[data-draft-action]').forEach((form) => {
      form.addEventListener('submit', (event) => {
        if (isDraftDirty()) {
          event.preventDefault();
          event.stopImmediatePropagation();
          dirtyStatus.textContent = '请先保存修改；此操作会使用已保存的草稿';
          dirtyStatus.scrollIntoView({block: 'center', behavior: 'smooth'});
          toast('请先保存草稿修改');
        }
      });
    });
    const setDraftBusy = (busy) => {
      previewBusy = busy;
      previewForms.forEach((form) => {
        const button = form.querySelector('button');
        if (busy) button.dataset.wasDisabled = String(button.disabled);
        button.disabled = busy || button.dataset.wasDisabled === 'true';
      });
    };
    const watchDraftJob = async (jobId) => {
      try {
        const job = await requestJson(`/api/jobs/${jobId}`, {}, '无法读取试搜进度');
        if (jobs.activeStatuses.includes(job.status)) {
          taskStatus.textContent = job.status === 'queued' ? '已排队，正在等待执行…' : '正在检索和筛选论文，完成后自动显示结果…';
          window.setTimeout(() => watchDraftJob(jobId), 1500);
          return;
        }
        if (!['succeeded', 'succeeded_with_warnings'].includes(job.status)) throw new Error(job.detail || '任务未完成，请重试');
        const page = await scopedFetch(window.location.pathname, {cache: 'no-store'});
        if (!page.ok) throw new Error('任务已完成，请刷新查看结果');
        const html = new DOMParser().parseFromString(await page.text(), 'text/html');
        const results = html.querySelector('#draft-results');
        if (!results) throw new Error('任务已完成，请刷新查看结果');
        document.querySelector('#draft-results').replaceWith(results);
        formatDraftTimes();
        taskStatus.textContent = '本次检查已结束，结果已更新。';
        if (!isDraftDirty()) results.scrollIntoView({block: 'start', behavior: 'smooth'});
      } catch (error) {
        taskStatus.textContent = error.message;
      }
      setDraftBusy(false);
    };
    previewForms.forEach((form) => form.addEventListener('submit', async (event) => {
      event.preventDefault();
      if (previewBusy) return;
      const body = new FormData(form);
      setDraftBusy(true);
      taskStatus.textContent = '正在提交检查…';
      try {
        const job = await requestJson(form.action, {method: 'POST', body}, '提交失败');
        watchDraftJob(job.id);
      } catch (error) {
        taskStatus.textContent = error.message;
        setDraftBusy(false);
      }
    }));
    document.querySelector('[data-draft-action][action$="/regenerate"]')?.addEventListener('submit', (event) => {
      const button = event.currentTarget.querySelector('button');
      button.disabled = true;
      button.textContent = '正在读取参考论文并生成建议…';
    });
  }

  document.querySelector('.draft-clear-form')?.addEventListener('submit', async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const button = form.querySelector('button[type="submit"]');
    if (button.disabled) return;
    if (!window.confirm(`永久清空已删除草稿（当前 ${form.dataset.count} 份）？清空后无法恢复。已保存方向、未删除草稿、阅读记录和报告会保留。`)) return;
    const original = button.innerHTML;
    button.disabled = true;
    button.textContent = '正在清空…';
    try {
      const response = await scopedFetch(form.action, {method: 'POST', body: new FormData(form)});
      if (!response.ok) {
        const payload = await readJson(response, '清空失败，请重试');
        throw new Error(payload.detail || '清空失败，请重试');
      }
      window.location.hash = 'deleted-drafts';
      window.location.reload();
    } catch (error) {
      toast(error.message);
      button.disabled = false;
      button.innerHTML = original;
    }
  });

  const draftDeleteDialog = document.querySelector('#draft-delete-dialog');
  if (draftDeleteDialog) {
    let draftToDelete = null;
    let deleteRequestActive = false;
    const confirmDelete = draftDeleteDialog.querySelector('#draft-delete-confirm');
    document.querySelectorAll('.draft-delete-form').forEach((form) => form.addEventListener('submit', (event) => {
      event.preventDefault();
      if (deleteRequestActive) return;
      draftToDelete = form;
      draftDeleteDialog.querySelector('#draft-delete-name').textContent = form.dataset.draftName;
      draftDeleteDialog.showModal();
      draftDeleteDialog.querySelector('#draft-delete-cancel').focus();
    }));
    draftDeleteDialog.querySelector('#draft-delete-cancel').addEventListener('click', () => draftDeleteDialog.close());
    draftDeleteDialog.addEventListener('close', () => { if (!deleteRequestActive) draftToDelete = null; });
    confirmDelete.addEventListener('click', async () => {
      if (!draftToDelete || deleteRequestActive) return;
      deleteRequestActive = true;
      confirmDelete.disabled = true;
      confirmDelete.textContent = '正在删除…';
      try {
        await requestJson(
          draftToDelete.action.replace('/profiles/drafts/', '/api/profile-drafts/'),
          {method: 'POST', body: new FormData(draftToDelete)},
          '删除失败，请重试',
        );
        window.location.hash = 'deleted-drafts';
        window.location.reload();
      } catch (error) {
        toast(error.message);
        deleteRequestActive = false;
        confirmDelete.disabled = false;
        confirmDelete.textContent = '删除草稿';
        draftDeleteDialog.close();
      }
    });
  }
  if (window.location.hash === '#deleted-drafts') {
    const deletedDrafts = document.querySelector('#deleted-drafts');
    if (deletedDrafts) deletedDrafts.open = true;
  }

  const profileDeleteDialog = document.querySelector('#profile-delete-dialog');
  if (profileDeleteDialog) {
    let selectedForm;
    const confirmDelete = profileDeleteDialog.querySelector('#profile-delete-confirm');
    const cancelDelete = profileDeleteDialog.querySelector('form[method="dialog"] button');
    const name = profileDeleteDialog.querySelector('#profile-delete-name');
    document.querySelectorAll('.profile-delete-form').forEach((form) => {
      form.addEventListener('submit', (event) => {
        event.preventDefault();
        if (confirmDelete.disabled || form.querySelector('button').disabled) return;
        selectedForm = form;
        name.textContent = form.dataset.profileName;
        profileDeleteDialog.showModal();
      });
    });
    profileDeleteDialog.addEventListener('cancel', (event) => {
      if (confirmDelete.disabled) event.preventDefault();
    });
    confirmDelete.addEventListener('click', async () => {
      if (!selectedForm || confirmDelete.disabled) return;
      confirmDelete.disabled = true;
      cancelDelete.disabled = true;
      confirmDelete.textContent = '正在删除…';
      try {
        const response = await scopedFetch(selectedForm.action, {method: 'POST', body: new FormData(selectedForm)});
        if (!response.ok) {
          const payload = await readJson(response, '删除失败，请重试');
          throw new Error(payload.detail || '删除失败，请重试');
        }
        window.location.assign('/profiles?deleted=1#deleted-profiles');
      } catch (error) {
        toast(error.message);
        confirmDelete.disabled = false;
        cancelDelete.disabled = false;
        confirmDelete.textContent = '删除方向';
        profileDeleteDialog.close();
      }
    });
    document.querySelector('a[href="#deleted-profiles"]')?.addEventListener('click', () => {
      const node = document.querySelector('#deleted-profiles');
      if (node) node.open = true;
    });
    if (window.location.hash === '#deleted-profiles') {
      const node = document.querySelector('#deleted-profiles');
      if (node) node.open = true;
    }
  }

  document.querySelector('.schedule-toggle-form')?.addEventListener('submit', async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const button = form.querySelector('button');
    if (!button || button.disabled) return;
    const original = button.innerHTML;
    button.disabled = true;
    button.textContent = '正在保存…';
    try {
      const payload = await requestJson(form.action, {method: 'POST', body: new FormData(form)}, '无法更新调度开关');
      const panel = form.closest('[data-schedule-master]');
      const state = panel?.querySelector('[data-schedule-master-state]');
      if (state) state.textContent = payload.enabled ? '已启用' : '已暂停';
      if (payload.enabled) panel?.querySelector('[data-schedule-restored-note]')?.remove();
      if (form.elements.enabled) form.elements.enabled.value = payload.enabled ? 'false' : 'true';
      button.textContent = payload.enabled ? '暂停后续调度' : '启用自动调度';
      if (payload.next_runs && typeof payload.next_runs === 'object') {
        document.querySelectorAll('[data-schedule-meta]').forEach((meta) => {
          const pid = meta.dataset.profileId || '';
          if (!(pid in payload.next_runs)) return;
          const nextRun = payload.next_runs[pid];
          meta.textContent = nextRun ? `${pid} · 下次时段：${nextRun}` : `${pid} · 暂无待运行时段`;
        });
      }
      toast(payload.message || '调度开关已更新');
    } catch (error) {
      button.innerHTML = original;
      toast(error.message);
    } finally {
      button.disabled = false;
    }
  });

  document.querySelectorAll('.schedule-profile-form').forEach((form) => {
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      const button = form.querySelector('button');
      if (!button || button.disabled) return;
      const original = button.innerHTML;
      button.disabled = true;
      button.textContent = '正在保存…';
      try {
        const payload = await requestJson(form.action, {method: 'POST', body: new FormData(form)}, '保存计划失败');
        const meta = form.closest('section')?.querySelector('[data-schedule-meta]');
        if (meta) {
          const pid = meta.dataset.profileId || payload.profile_id || '';
          meta.textContent = payload.next_run ? `${pid} · 下次时段：${payload.next_run}` : `${pid} · 暂无待运行时段`;
        }
        toast(payload.message || '计划已保存');
      } catch (error) {
        toast(error.message);
      } finally {
        button.disabled = false;
        button.innerHTML = original;
      }
    });
  });
})();
