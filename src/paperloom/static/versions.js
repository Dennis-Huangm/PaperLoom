/* Versions page controller: policy save, batch selection preview & submission dialog. */
(() => {
  const {requestJson, toast, jobs} = window.PaperLoom;

  const policyForm = document.querySelector('form[action="/versions/policy"]');
  policyForm?.addEventListener('submit', async (event) => {
    event.preventDefault();
    const button = policyForm.querySelector('button[type="submit"]');
    if (!button || button.disabled) return;
    const original = button.innerHTML;
    button.disabled = true;
    button.textContent = '正在保存…';
    try {
      const payload = await requestJson(policyForm.action, {method: 'POST', body: new FormData(policyForm)}, '保存自动同步策略失败');
      const details = policyForm.closest('.version-policy');
      const badge = details?.querySelector('.policy-state');
      if (badge) {
        badge.classList.toggle('is-enabled', Boolean(payload.enabled));
        badge.textContent = payload.enabled ? '已启用' : '未启用';
      }
      toast(payload.message || '自动同步策略已保存。');
    } catch (error) {
      toast(error.message);
    } finally {
      button.disabled = false;
      button.innerHTML = original;
    }
  });

  const batchForm = document.querySelector('#version-batch-form');
  const batchDialog = document.querySelector('#batch-preview-dialog');
  let pendingVersionBatch = null;
  // The "待核实" view lists papers for re-checking only and has no batch controls.
  if (!batchForm || !batchDialog || !batchForm.querySelector('button[type="submit"]')) return;

  const selectors = Array.from(batchForm.querySelectorAll('input[name="arxiv_ids"]:not(:disabled)'));
  const limit = Number(batchForm.dataset.limit);
  const selectAll = document.querySelector('#batch-select-all');
  const previewButton = batchForm.querySelector('button[type="submit"]');
  const startButton = document.querySelector('#batch-preview-start');
  const previewLabel = previewButton.textContent;

  const updateSelection = () => {
    const count = selectors.filter(input => input.checked).length;
    document.querySelector('#batch-selection-summary').textContent =
      `已选 ${count} 篇 · 预览逐篇确认更新目标${count > limit ? `（每批最多 ${limit} 篇）` : ''}`;
    previewButton.disabled = count === 0 || count > limit;
    selectAll.checked = count > 0 && selectors.slice(0, limit).every(input => input.checked);
    selectAll.indeterminate = count > 0 && !selectAll.checked;
  };

  selectAll.addEventListener('change', () => {
    selectors.forEach((input, index) => { input.checked = selectAll.checked && index < limit; });
    updateSelection();
  });
  batchForm.addEventListener('change', updateSelection);

  batchForm.addEventListener('submit', async (event) => {
    event.preventDefault();
    previewButton.disabled = true;
    previewButton.textContent = '正在准备预览…';
    try {
      const plan = await requestJson(batchForm.action, {method: 'POST', body: new FormData(batchForm)}, '无法创建同步预览');
      pendingVersionBatch = plan.id;
      document.querySelector('#batch-preview-summary').textContent =
        `${plan.profile_name} · ${plan.summary.total} 篇 · 下载/校验 ${plan.summary.downloads} 份 PDF（本地缺新版 ${plan.summary.missing_pdf} 篇） · 至多生成 ${plan.summary.reports} 份报告`;
      document.querySelector('#batch-preview-scope').textContent = plan.options.report
        ? `报告模型：${plan.model}` : '仅同步元数据、PDF 和已有收藏，不生成报告。';
      const list = document.querySelector('#batch-preview-items');
      list.replaceChildren();
      plan.items.forEach(item => {
        const row = document.createElement('li');
        row.textContent = `${item.title} · arXiv:${item.arxiv_id} · 目标 v${item.target_version} · ${item.options?.report ? '生成新版报告' : '元数据与 PDF'}`;
        list.append(row);
      });
      document.querySelector('#batch-preview-error').textContent = '';
      batchDialog.showModal();
    } catch (error) {
      toast(error.message);
    } finally {
      previewButton.textContent = previewLabel;
      updateSelection();
    }
  });

  document.querySelector('#batch-preview-cancel').addEventListener('click', () => batchDialog.close());
  startButton.addEventListener('click', async () => {
    if (!pendingVersionBatch) return;
    startButton.disabled = true;
    try {
      const job = await requestJson(`/api/jobs/version-batch/${pendingVersionBatch}`, {method: 'POST'}, '无法启动批次');
      jobs.render(job);
      jobs.poll(job.id);
      batchDialog.close();
      pendingVersionBatch = null;
      toast('批量同步已加入队列；可在后台任务中取消，完成后刷新查看逐篇结果');
    } catch (error) {
      document.querySelector('#batch-preview-error').textContent = error.message;
    } finally {
      startButton.disabled = false;
    }
  });
  updateSelection();
})();
