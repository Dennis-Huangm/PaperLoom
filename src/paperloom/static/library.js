/* Library page controller: reading notes/progress and overflow menus. */
(() => {
  const {requestJson, toast, disclosure} = window.PaperLoom;

  document.querySelector('.saved-library')?.addEventListener('click', (event) => {
    const button = event.target.closest('[data-library-expand]');
    if (!button) return;
    const expanded = button.getAttribute('aria-expanded') !== 'true';
    document.getElementById(button.getAttribute('aria-controls')).classList.toggle('is-expanded', expanded);
    button.setAttribute('aria-expanded', String(expanded));
    button.firstChild.textContent = expanded ? '收起摘要与保存理由' : '展开摘要与保存理由';
  });

  disclosure.install('.library-more');

  document.querySelectorAll('.library-remove-form').forEach((form) => {
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      if (!window.confirm('从当前研究方向的文献库移出这篇论文？个人阅读记录和已生成报告会保留。')) return;
      const button = form.querySelector('button[type="submit"]');
      if (button?.disabled) return;
      if (button) button.disabled = true;
      try {
        const payload = await requestJson(form.action, {method: 'POST', body: new FormData(form)}, '移出文献库失败');
        const card = form.closest('.saved-paper-card');
        const statusValue = card?.dataset.readingStatus;
        card?.remove();
        ['all', statusValue].filter(Boolean).forEach((key) => {
          const counter = document.querySelector(`[data-library-count="${key}"]`);
          if (counter) counter.textContent = String(Math.max(0, Number(counter.textContent) - 1));
        });
        const headingCount = document.querySelector('.library-list-heading strong');
        if (headingCount) headingCount.textContent = String(Math.max(0, Number(headingCount.textContent) - 1));
        if (!document.querySelector('.saved-library .saved-paper-card')) {
          window.location.reload();
          return;
        }
        toast(payload.message || '已从当前研究方向的文献库移出');
      } catch (error) {
        if (button) button.disabled = false;
        toast(error.message);
      }
    });
  });

  // Explicit saves keep notes intact when a request fails or another editor wins.
  document.querySelectorAll('.reading-form').forEach((form) => {
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      const button = form.querySelector('button[type="submit"]');
      const status = form.querySelector('.reading-save-status');
      button.disabled = true;
      status.textContent = '正在保存…';
      try {
        const payload = await requestJson(form.action, {method: 'POST', body: new FormData(form)}, '保存失败，输入内容已保留');
        form.elements.expected_updated_at.value = payload.reading.updated_at;
        form.elements.read_version.value = payload.reading.read_version || '';
        form.closest('.reading-editor').querySelector('.reading-summary').textContent =
          payload.label + (payload.reading.read_version ? ` v${payload.reading.read_version}` : '');
        const card = form.closest('.saved-paper-card');
        if (card) {
          const previous = card.dataset.readingStatus;
          const next = payload.reading.status;
          const badge = card.querySelector('.library-reading-badge');
          if (badge) {
            badge.textContent = payload.label;
            badge.className = `library-reading-badge status-${next}`;
          }
          const hint = card.querySelector('.library-reading-hint');
          if (hint) hint.textContent = payload.reading.notes ? '已记录笔记' : '添加笔记与标签';
          if (previous !== next) {
            [previous, next].forEach((value) => {
              const counter = document.querySelector(`[data-library-count="${value}"]`);
              if (counter) counter.textContent = String(Number(counter.textContent) + (value === next ? 1 : -1));
            });
          }
          card.dataset.readingStatus = next;
        }
        status.textContent = payload.message;
      } catch (error) {
        status.textContent = error.message;
      } finally {
        button.disabled = false;
      }
    });
  });
})();
