/* Dashboard page controller: recommendations filter, inspector, calendar, batch actions, split resizer. */
(() => {
  const {scopedFetch, requestJson, readJson, toast, renderSummaryMath, installResizer} = window.PaperLoom;

  document.querySelector('.recommendations-clear-form')?.addEventListener('submit', (event) => {
    const day = event.currentTarget.dataset.date;
    if (!window.confirm(`清除当前研究方向 ${day} 的推荐记录？此操作不可撤销。当日论文的历史去重记录会一并撤销，允许重新推荐；其他日期仍有推荐记录的论文继续去重。收藏、阅读报告与阅读进度会保留。已导出的 Obsidian/Zotero 内容不会删除。`)) {
      event.preventDefault();
    }
  });

  const literatureWorkspace = document.querySelector('#literature-workspace');
  const workspaceResizer = document.querySelector('#literature-workspace-resizer');
  if (literatureWorkspace && workspaceResizer) {
    const splitStorageKey = 'paperloom.ui.dashboard-split';
    const defaultSplit = 50;
    const minSplit = 32;
    const maxSplit = 72;
    const minPanePx = 320;
    let currentSplit = defaultSplit;

    const clampSplit = (pct) => {
      const rect = literatureWorkspace.getBoundingClientRect();
      let lower = minSplit;
      let upper = maxSplit;
      if (rect.width > minPanePx * 2 + 16) {
        const pxPct = (minPanePx / rect.width) * 100;
        lower = Math.max(minSplit, pxPct);
        upper = Math.min(maxSplit, 100 - pxPct);
      }
      return Math.min(upper, Math.max(lower, pct));
    };

    const applySplit = (pct, persist = false) => {
      currentSplit = Math.round(clampSplit(pct) * 100) / 100;
      document.documentElement.style.setProperty('--dashboard-split', `${currentSplit}%`);
      workspaceResizer.setAttribute('aria-valuenow', String(Math.round(currentSplit)));
      if (persist) {
        try {
          window.localStorage.setItem(splitStorageKey, String(currentSplit));
        } catch { /* Ignore storage failures. */ }
      }
    };

    const resetSplit = () => {
      currentSplit = defaultSplit;
      document.documentElement.style.removeProperty('--dashboard-split');
      workspaceResizer.setAttribute('aria-valuenow', String(defaultSplit));
      try {
        window.localStorage.removeItem(splitStorageKey);
      } catch { /* Ignore storage failures. */ }
    };

    try {
      const saved = Number(window.localStorage.getItem(splitStorageKey));
      if (Number.isFinite(saved) && saved >= minSplit && saved <= maxSplit) {
        currentSplit = saved;
        workspaceResizer.setAttribute('aria-valuenow', String(Math.round(saved)));
      }
    } catch { /* Ignore storage failures. */ }

    installResizer(workspaceResizer, {
      canDrag: () => window.innerWidth > 940,
      bodyClass: 'is-resizing-split',
      activeClass: 'is-dragging',
      onMove(event) {
        const rect = literatureWorkspace.getBoundingClientRect();
        if (rect.width <= 0) return;
        applySplit(((event.clientX - rect.left) / rect.width) * 100, false);
      },
      onEnd() {
        try {
          window.localStorage.setItem(splitStorageKey, String(currentSplit));
        } catch { /* Ignore storage failures. */ }
      },
      onReset: resetSplit,
      onKey(event) {
        if (event.key === 'ArrowLeft') {
          event.preventDefault();
          applySplit(currentSplit - 2, true);
        } else if (event.key === 'ArrowRight') {
          event.preventDefault();
          applySplit(currentSplit + 2, true);
        } else if (event.key === 'Home' || event.key === '0') {
          event.preventDefault();
          resetSplit();
        }
      },
    });
  }

  const historyDataNode = document.querySelector('#recommendation-history-data');
  if (historyDataNode) {
    const history = JSON.parse(historyDataNode.textContent || '[]');
    const dialog = document.querySelector('#recommendation-calendar-dialog');
    const trigger = document.querySelector('#recommendation-calendar-trigger');
    const grid = document.querySelector('#recommendation-calendar-grid');
    const monthTitle = document.querySelector('#calendar-month-title');
    const previousMonth = document.querySelector('#calendar-previous-month');
    const nextMonth = document.querySelector('#calendar-next-month');
    const summary = document.querySelector('#calendar-result-summary');
    const selectedDate = dialog?.dataset.selectedDate || history[0]?.date || '';
    const available = new Map(history.map((item) => [item.date, Number(item.count) || 0]));
    const pad = (value) => String(value).padStart(2, '0');
    const monthKey = (date) => `${date.getUTCFullYear()}-${pad(date.getUTCMonth() + 1)}`;
    const parseMonth = (value) => {
      const [year, month] = value.slice(0, 7).split('-').map(Number);
      return new Date(Date.UTC(year, month - 1, 1));
    };
    let visibleMonth = parseMonth(selectedDate || history[0]?.date || new Date().toISOString().slice(0, 10));
    const minimumMonth = history.length ? history[history.length - 1].date.slice(0, 7) : '';
    const maximumMonth = history.length ? history[0].date.slice(0, 7) : '';

    const renderCalendar = () => {
      if (!grid || !monthTitle) return;
      const year = visibleMonth.getUTCFullYear();
      const month = visibleMonth.getUTCMonth();
      monthTitle.textContent = `${year} 年 ${month + 1} 月`;
      grid.replaceChildren();
      const mondayOffset = (new Date(Date.UTC(year, month, 1)).getUTCDay() + 6) % 7;
      const daysInMonth = new Date(Date.UTC(year, month + 1, 0)).getUTCDate();
      for (let index = 0; index < mondayOffset; index += 1) {
        const blank = document.createElement('span');
        blank.className = 'calendar-day-empty';
        blank.setAttribute('aria-hidden', 'true');
        grid.append(blank);
      }
      let resultDays = 0;
      let resultPapers = 0;
      for (let day = 1; day <= daysInMonth; day += 1) {
        const date = `${year}-${pad(month + 1)}-${pad(day)}`;
        const count = available.get(date) || 0;
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'calendar-day';
        button.disabled = count === 0;
        button.setAttribute('role', 'gridcell');
        button.setAttribute('aria-label', count ? `${date}，${count} 篇推荐` : `${date}，没有推荐结果`);
        if (date === selectedDate) {
          button.classList.add('selected');
          button.setAttribute('aria-current', 'date');
        }
        const number = document.createElement('span');
        number.textContent = String(day);
        button.append(number);
        if (count) {
          resultDays += 1;
          resultPapers += count;
          button.classList.add('has-results');
          const badge = document.createElement('small');
          badge.textContent = String(count);
          button.append(badge);
          button.addEventListener('click', () => window.location.assign(`/?date=${date}`));
        }
        grid.append(button);
      }
      if (summary) summary.textContent = resultDays
        ? `本月 ${resultDays} 天有结果，共 ${resultPapers} 篇`
        : '本月没有推荐结果';
      if (previousMonth) {
        const candidate = new Date(Date.UTC(year, month - 1, 1));
        previousMonth.disabled = Boolean(minimumMonth) && monthKey(candidate) < minimumMonth;
      }
      if (nextMonth) {
        const candidate = new Date(Date.UTC(year, month + 1, 1));
        nextMonth.disabled = Boolean(maximumMonth) && monthKey(candidate) > maximumMonth;
      }
    };

    trigger?.addEventListener('click', () => {
      renderCalendar();
      dialog?.showModal();
    });
    document.querySelector('#recommendation-calendar-close')?.addEventListener('click', () => dialog?.close());
    previousMonth?.addEventListener('click', () => {
      visibleMonth = new Date(Date.UTC(visibleMonth.getUTCFullYear(), visibleMonth.getUTCMonth() - 1, 1));
      renderCalendar();
    });
    nextMonth?.addEventListener('click', () => {
      visibleMonth = new Date(Date.UTC(visibleMonth.getUTCFullYear(), visibleMonth.getUTCMonth() + 1, 1));
      renderCalendar();
    });
    document.querySelector('#calendar-latest-date')?.addEventListener('click', () => {
      if (history[0]?.date) window.location.assign(`/?date=${history[0].date}`);
    });
    dialog?.addEventListener('click', (event) => {
      if (event.target === dialog) dialog.close();
    });
  }

  const dataNode = document.querySelector('#recommendations-data');
  if (dataNode) {
    const papers = JSON.parse(dataNode.textContent);
    const rows = [...document.querySelectorAll('.paper-row')];
    let activeFilter = 'all';
    let selectedPaperIndex = 0;

    const humanVenueStatus = (status) => {
      if (status === 'verified_metadata') return ['外部元数据已核实', 'verified'];
      if (status === 'declared_in_arxiv') return ['作者在 arXiv 声明', 'declared'];
      return ['待核实', ''];
    };

    const setText = (selector, value) => {
      const node = document.querySelector(selector);
      if (node) node.textContent = value ?? '';
    };

    const setFeedbackUI = (feedback) => {
      const verdict = feedback?.verdict || '';
      document.querySelectorAll('[data-feedback]').forEach((button) => {
        button.classList.toggle('active', button.dataset.feedback === verdict && button.dataset.scope === feedback?.scope);
      });
      const undo = document.querySelector('#inspector-undo-feedback');
      if (undo) undo.hidden = !feedback;
    };

    const showRanking = (paper) => {
      const container = document.querySelector('#inspector-ranking');
      if (!container) return;
      container.replaceChildren();
      const info = paper.ranking_explanation;
      const line = (value) => { const p = document.createElement('p'); p.textContent = value; container.append(p); };
      if (!info?.components) { line('历史推荐未记录分数构成；下一次推荐会保存当时的匹配依据。'); return; }
      line(`命中关键词：${(info.positive_keywords || []).join('、') || '无'}；负向关键词：${(info.negative_keywords || []).join('、') || '无'}`);
      line(`类别：${(info.categories || []).join('、') || '无'}；概念组：${(info.concept_groups || []).map((g, i) => `${i + 1}：${g.join('、') || '未命中'}`).join(' / ') || '未设置'}`);
      line(Object.entries(info.components).map(([key, value]) => `${key} ${Number(value).toFixed(2)}`).join(' · '));
      line(`模型分：${info.llm_score ?? '未评分'}；反馈分：${info.feedback_score ?? 0}；综合分：${Number(info.final_score).toFixed(2)}`);
      line(`计算方式：${info.formula}。分数用于排序，不是相关性概率。`);
      if (info.feedback_matches?.length) line(`偏好命中：${info.feedback_matches.map(m => `${m.term} (${m.weight > 0 ? '+' : ''}${m.weight})`).join('、')}；累加后 × 0.28，限 −3 至 +3。`);
    };

    const showRecentInterest = (paper) => {
      const container = document.querySelector('#inspector-interest');
      if (!container) return;
      container.replaceChildren();
      const line = (value) => { const p = document.createElement('p'); p.textContent = value; container.append(p); };
      const interest = paper.ranking_explanation?.recent_interest;
      if (!interest) { line('历史推荐未记录收藏引导依据。'); return; }
      const statuses = {ready: '已使用近期收藏关注点', disabled: '本次未启用收藏引导', no_samples: '当前方向暂无收藏，使用基础检索', no_focus: '未归纳出方向内的具体关注点，使用基础检索', model_unavailable: '模型未配置，使用基础检索和本地偏好排序', failed: '关注点归纳失败，已回退到基础检索和本地偏好排序'};
      line(statuses[interest.status] || '使用基础检索');
      if (interest.focus) line(`关注点：${interest.focus}`);
      if (interest.query_terms?.length) line(`补充检索词：${interest.query_terms.join('、')}`);
      if (interest.cached) line('本次复用了相同方向与收藏样本的归纳结果。');
      for (const sample of interest.samples || []) line(`参考收藏：${sample.title || sample.arxiv_id} · ${sample.arxiv_id}`);
      if (paper.discovery_routes?.length) {
        const routeLabels = [...new Set(paper.discovery_routes.map(route => {
          if (route === 'recent') return '近期收藏定向搜索';
          if (route === 'active') return '主动补查';
          if (route === 'conference') return '会议回溯';
          return '基础搜索';
        }))];
        line(`发现路径：${routeLabels.join('、')}`);
      }
      line('以上记录属于本次推荐；之后新增或移除收藏不会改写历史依据。');
    };

    const setLibraryUI = (saved) => {
      const button = document.querySelector('#inspector-library-button');
      const label = document.querySelector('#inspector-library-label');
      if (button) {
        button.dataset.saved = String(Boolean(saved));
        button.classList.toggle('active', Boolean(saved));
      }
      if (label) label.textContent = saved ? '已加入文献库' : '加入文献库';
    };

    const selectPaper = (index) => {
      const item = papers[index];
      if (!item) return;
      selectedPaperIndex = index;
      rows.forEach((row, rowIndex) => {
        const selected = rowIndex === index;
        row.classList.toggle('selected', selected);
        row.querySelector('.row-main').setAttribute('aria-pressed', String(selected));
      });
      const paper = item.paper;
      showRanking(paper);
      showRecentInterest(paper);
      document.querySelector('#feedback-terms').value = (item.feedback?.scope === 'topic' ? item.feedback.terms : []).join(', ');
      const verified = item.verified || {};
      setText('#inspector-position', `${index + 1} / ${papers.length}`);
      setText('#inspector-title', paper.title);
      setText('#inspector-reason', paper.recommendation_detail || paper.recommendation_reason || '依据研究主题、关键词与发布时间完成自动筛选。');
      setText('#inspector-source', paper.source_label || '历史记录，来源待核实');
      setText('#inspector-abstract', paper.abstract_zh || paper.abstract);
      const summary = document.querySelector(`#paper-summary-${index}`);
      if (summary) {
        for (const kind of ['reason', 'abstract']) {
          const target = document.querySelector(`#inspector-${kind}`);
          const source = summary.content.querySelector(`[data-summary="${kind}"]`);
          if (target && source) {
            target.replaceChildren(...source.cloneNode(true).childNodes);
            renderSummaryMath(target);
          }
        }
      }
      setText('#inspector-venue', verified.venue || '出版信息待核实');
      const [statusText, statusClass] = humanVenueStatus(verified.venue_status);
      const statusNode = document.querySelector('#inspector-venue-status');
      if (statusNode) {
        statusNode.textContent = statusText;
        statusNode.className = `status-text ${statusClass}`;
      }
      setText('#inspector-id', paper.arxiv_id);
      setText('#inspector-published', (paper.published || '').slice(0, 10) || '待核实');
      setText('#inspector-updated', (paper.updated || '').slice(0, 10) || '待核实');
      setText('#inspector-category', paper.primary_category);
      setText('#inspector-score', Number(paper.final_score).toFixed(1));
      const arxiv = document.querySelector('#inspector-arxiv');
      const pdf = document.querySelector('#inspector-pdf');
      const reportId = document.querySelector('#inspector-report-id');
      const reportForm = document.querySelector('#inspector-report-form');
      const reportOpen = document.querySelector('#inspector-report-open');
      const selectedId = paper.arxiv_id + (paper.version ? `v${paper.version}` : '');
      const readingLink = document.querySelector('#inspector-reading');
      if (readingLink) {
        if (item.has_report) {
          const query = new URLSearchParams({arxiv_id: selectedId, origin: 'recommendation'});
          const sourceDate = document.querySelector('#inspector-report-form [name=source_date]')?.value;
          if (sourceDate) query.set('source_date', sourceDate);
          readingLink.href = '/reading?' + query.toString();
          readingLink.removeAttribute('aria-disabled');
          readingLink.removeAttribute('title');
        } else {
          readingLink.removeAttribute('href');
          readingLink.setAttribute('aria-disabled', 'true');
          readingLink.title = '生成报告后可阅读对话';
        }
      }
      if (arxiv) arxiv.href = paper.abs_url;
      const arxivDetailLink = document.querySelector('#inspector-arxiv-link');
      if (arxivDetailLink) arxivDetailLink.href = paper.abs_url;
      if (pdf) pdf.href = paper.pdf_url;
      if (reportId) reportId.value = selectedId;
      if (reportForm) reportForm.hidden = Boolean(item.has_report);
      if (reportOpen) {
        reportOpen.hidden = !item.report_url;
        reportOpen.href = item.report_url || '#';
      }
      const collectionLink = document.querySelector('#inspector-collection');
      if (collectionLink) {
        const query = new URLSearchParams(new URL(collectionLink.href).search);
        query.set('arxiv_id', selectedId);
        collectionLink.href = '/collection?' + query.toString();
        const links = document.querySelector('#inspector-collection-links');
        links?.replaceChildren();
        scopedFetch('/api/collection?' + new URLSearchParams({arxiv_id: selectedId}))
          .then((response) => readJson(response))
          .then((state) => {
            if (!links || new URL(collectionLink.href).searchParams.get('arxiv_id') !== selectedId) return;
            for (const [target, url] of Object.entries(state.links || {})) {
              if (target === 'obsidian' && !item.has_report) continue;
              const link = document.createElement('a');
              link.className = 'button secondary';
              link.href = url;
              const icon = document.createElement('i');
              icon.className = target === 'obsidian' ? 'fas fa-gem' : 'fas fa-book';
              icon.setAttribute('aria-hidden', 'true');
              link.append(icon, document.createTextNode(`打开 ${target === 'obsidian' ? 'Obsidian' : 'Zotero'}`));
              links.append(link);
            }
          }).catch(() => {});
      }
      setFeedbackUI(item.feedback);
      setLibraryUI(item.in_library);
      const tags = document.querySelector('#inspector-tags');
      if (tags) {
        tags.replaceChildren();
        [...new Set([paper.primary_category, ...(paper.categories || [])])].forEach((tag) => {
          const node = document.createElement('span');
          node.textContent = tag;
          tags.append(node);
        });
      }
    };

    rows.forEach((row) => {
      row.addEventListener('click', (event) => {
        if (!event.target.closest('.row-select-target')) selectPaper(Number(row.dataset.paperIndex));
      });
    });

    const selectAll = document.querySelector('#recommendation-select-all');
    const clearSelection = document.querySelector('#recommendation-selection-clear');
    const batchButtons = [...document.querySelectorAll('[data-recommendation-action]')];
    const batchStatus = document.querySelector('#recommendation-batch-status');
    let batchBusy = false;
    const checkedRows = () => rows.filter(row => row.querySelector('.row-select').checked);
    const updateSelection = () => {
      const visible = rows.filter(row => !row.hidden);
      const count = checkedRows().length;
      const visibleCount = visible.filter(row => row.querySelector('.row-select').checked).length;
      setText('#recommendation-selection-count', `已选 ${count} 篇`);
      const hiddenCount = count - visibleCount;
      document.querySelector('#recommendation-selection-hint').hidden = hiddenCount === 0;
      setText('#recommendation-selection-hint', count
        ? (hiddenCount ? `其中 ${hiddenCount} 篇不在当前筛选结果中；批量操作将处理全部 ${count} 篇。` : `将对所选 ${count} 篇论文执行批量操作。`)
        : '勾选左侧论文，可批量收藏、生成报告或删除推荐。');
      document.querySelector('.recommendation-batch-bar').classList.toggle('has-selection', count > 0);
      selectAll.checked = visible.length > 0 && visibleCount === visible.length;
      selectAll.indeterminate = visibleCount > 0 && visibleCount < visible.length;
      selectAll.disabled = batchBusy || !visible.length;
      clearSelection.disabled = batchBusy || !count;
      batchButtons.forEach(button => { button.disabled = batchBusy || !count; });
      rows.forEach(row => {
        const checkbox = row.querySelector('.row-select');
        checkbox.disabled = batchBusy;
        row.classList.toggle('is-checked', checkbox.checked);
      });
    };
    rows.forEach(row => row.querySelector('.row-select').addEventListener('change', updateSelection));
    selectAll.addEventListener('change', () => {
      rows.filter(row => !row.hidden).forEach(row => { row.querySelector('.row-select').checked = selectAll.checked; });
      updateSelection();
    });
    clearSelection.addEventListener('click', () => {
      rows.forEach(row => { row.querySelector('.row-select').checked = false; });
      updateSelection();
    });
    batchButtons.forEach(button => button.addEventListener('click', async () => {
      if (batchBusy) return;
      const selectedRows = checkedRows();
      const action = button.dataset.recommendationAction;
      if (!selectedRows.length) return;
      if (action === 'delete') {
        const dialog = document.querySelector('#recommendation-delete-dialog');
        document.querySelector('#recommendation-delete-description').textContent =
          `将从当日推荐中移除所选的 ${selectedRows.length} 篇论文。`;
        const confirmed = await new Promise(resolve => {
          dialog.returnValue = '';
          dialog.addEventListener('close', () => resolve(dialog.returnValue === 'delete'), {once: true});
          dialog.showModal();
        });
        if (!confirmed) return;
      }
      batchBusy = true;
      updateSelection();
      const date = document.querySelector('#inspector-report-form [name="source_date"]').value;
      const failures = [];
      let completed = 0;
      const post = (url, body) => requestJson(url, {method: 'POST', body}, '操作失败');
      try {
        if (action === 'delete') {
          const body = new FormData();
          body.set('date_label', date);
          body.set('profile_id', document.body.dataset.profileId || '');
          selectedRows.forEach(row => body.append('arxiv_ids', papers[Number(row.dataset.paperIndex)].paper.arxiv_id));
          batchStatus.textContent = '正在删除…';
          await post('/api/recommendations/delete', body);
          window.location.reload();
          return;
        }
        for (const row of selectedRows) {
          const item = papers[Number(row.dataset.paperIndex)];
          batchStatus.textContent = `正在处理 ${completed + failures.length + 1} / ${selectedRows.length}…`;
          try {
            const body = new FormData();
            body.set('arxiv_id', item.paper.arxiv_id + (item.paper.version ? `v${item.paper.version}` : ''));
            body.set('origin', 'recommendation');
            body.set('source_date', date);
            await post(action === 'library' ? '/api/library/add' : '/api/jobs/report', body);
            if (action === 'library') {
              item.in_library = true;
              item.feedback = null;
              if (papers[selectedPaperIndex] === item) { setLibraryUI(true); setFeedbackUI(null); }
            }
            row.querySelector('.row-select').checked = false;
            completed += 1;
          } catch (error) { failures.push(`${item.paper.title}：${error.message}`); }
        }
        batchStatus.textContent = `${action === 'library' ? '已加入文献库' : '已提交报告任务'} ${completed} 篇。${action === 'report' && completed ? '可在任务页面查看生成进度。' : ''}`
          + (failures.length ? `失败 ${failures.length} 篇，已保留勾选，可重试。\n${failures.join('\n')}` : '');
      } catch (error) { batchStatus.textContent = error.message; }
      finally { batchBusy = false; updateSelection(); }
    }));
    updateSelection();

    document.querySelector('#inspector-library-button')?.addEventListener('click', async (event) => {
      const button = event.currentTarget;
      const item = papers[selectedPaperIndex];
      if (!item || button.disabled) return;
      button.disabled = true;
      try {
        const formData = new FormData();
        formData.set('arxiv_id', item.paper.arxiv_id + (item.paper.version ? `v${item.paper.version}` : ''));
        formData.set('origin', 'recommendation');
        formData.set('source_date', document.querySelector('#inspector-report-form [name="source_date"]').value);
        const payload = await requestJson('/api/library/toggle', {method: 'POST', body: formData}, '无法更新文献库');
        item.in_library = payload.saved;
        item.feedback = payload.feedback || null;
        if (papers[selectedPaperIndex] === item) {
          setLibraryUI(payload.saved);
          setFeedbackUI(item.feedback);
        }
        toast(payload.message);
      } catch (error) {
        toast(error.message);
      } finally {
        button.disabled = false;
      }
    });

    document.querySelectorAll('[data-feedback]').forEach((button) => {
      button.addEventListener('click', async () => {
        const item = papers[selectedPaperIndex];
        if (!item) return;
        const original = button.innerHTML;
        button.disabled = true;
        button.textContent = '记录中…';
        try {
          const formData = new FormData();
          formData.set('arxiv_id', item.paper.arxiv_id + (item.paper.version ? `v${item.paper.version}` : ''));
          formData.set('origin', 'recommendation');
          formData.set('source_date', document.querySelector('#inspector-report-form [name="source_date"]').value);
          formData.set('verdict', button.dataset.feedback);
          formData.set('scope', button.dataset.scope);
          formData.set('terms', document.querySelector('#feedback-terms').value);
          const payload = await requestJson('/api/feedback', {method: 'POST', body: formData}, '反馈保存失败');
          item.feedback = payload.feedback;
          item.in_library = Boolean(payload.in_library);
          if (papers[selectedPaperIndex] === item) {
            setFeedbackUI(payload.feedback);
            setLibraryUI(item.in_library);
          }
          toast(payload.message);
        } catch (error) {
          toast(error.message);
        } finally {
          button.disabled = false;
          button.innerHTML = original;
        }
      });
    });

    document.querySelector('#inspector-undo-feedback')?.addEventListener('click', async (event) => {
      const button = event.currentTarget;
      const item = papers[selectedPaperIndex];
      if (!item?.feedback || button.disabled) return;
      button.disabled = true;
      try {
        const data = new FormData();
        data.set('arxiv_id', item.paper.arxiv_id);
        data.set('expected_updated_at', item.feedback.updated_at || '');
        const payload = await requestJson('/api/feedback/undo', {method: 'POST', body: data}, '撤销失败');
        item.feedback = null;
        item.in_library = payload.in_library;
        if (papers[selectedPaperIndex] === item) { setFeedbackUI(null); setLibraryUI(item.in_library); }
        toast(payload.message);
      } catch (error) { toast(error.message); }
      finally { button.disabled = false; }
    });
    selectPaper(0);

    const applyFilters = () => {
      const query = (document.querySelector('#paper-search')?.value || '').trim().toLowerCase();
      const category = document.querySelector('#category-filter')?.value || 'all';
      let visible = 0;
      rows.forEach((row) => {
        const index = Number(row.dataset.paperIndex);
        const item = papers[index];
        const haystack = `${item.paper.title} ${item.paper.arxiv_id} ${(item.paper.authors || []).map((a) => a.name).join(' ')}`.toLowerCase();
        const filterMatches = activeFilter === 'all'
          || (activeFilter === 'high' && Number(row.dataset.score) >= 9)
          || (activeFilter === 'verified' && row.dataset.verified === 'true');
        const show = filterMatches && (category === 'all' || row.dataset.category === category) && (!query || haystack.includes(query));
        row.hidden = !show;
        if (show) visible += 1;
      });
      const empty = document.querySelector('#paper-list-empty');
      if (empty) empty.hidden = visible > 0;
      updateSelection();
    };

    document.querySelectorAll('[data-paper-filter]').forEach((button) => {
      button.addEventListener('click', () => {
        activeFilter = button.dataset.paperFilter;
        document.querySelectorAll('[data-paper-filter]').forEach((item) => {
          item.classList.toggle('active', item === button);
          item.setAttribute('aria-pressed', String(item === button));
        });
        applyFilters();
      });
    });
    document.querySelector('#paper-search')?.addEventListener('input', applyFilters);
    document.querySelector('#paper-search-button')?.addEventListener('click', applyFilters);
    document.querySelector('#category-filter')?.addEventListener('change', applyFilters);
    document.querySelector('#clear-paper-filters')?.addEventListener('click', () => {
      activeFilter = 'all';
      document.querySelectorAll('[data-paper-filter]').forEach((item) => {
        const selected = item.dataset.paperFilter === 'all';
        item.classList.toggle('active', selected);
        item.setAttribute('aria-pressed', String(selected));
      });
      const search = document.querySelector('#paper-search');
      const category = document.querySelector('#category-filter');
      if (search) search.value = '';
      if (category) category.value = 'all';
      applyFilters();
    });
    document.addEventListener('keydown', (event) => {
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
        event.preventDefault();
        document.querySelector('#paper-search')?.focus();
      }
    });
  }
})();
