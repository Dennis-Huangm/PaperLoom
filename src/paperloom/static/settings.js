(() => {
const {scopedFetch, requestJson, readJson, toast} = window.PaperLoom;

const networkAll = document.querySelector('#network-check-all');
const networkRows = [...document.querySelectorAll('#network [data-service]')];
const networkSummary = document.querySelector('#network-summary');
const networkLabels = {
  ok: '正常', limited: '限流', denied: '访问被拒绝', http_error: '服务异常',
  unconfigured: '未配置 API Key', busy: '占用中，请稍后重试', invalid: '响应格式异常',
  timeout: '请求超时', tls: 'TLS 连接失败', network: '网络连接失败',
  cached: '缓存响应', slow: '响应较慢',
  state_error: '无法读写限速记录', cooldown: '冷却中', pending: '检测中…',
  local_error: '检测中断，请刷新重试', idle: '未检测'
};
const networkTimers = new Map();
function networkTone(status) {
  if (status === 'ok') return 'good';
  if (['idle','pending','unconfigured'].includes(status)) return '';
  return ['limited','cooldown','busy','slow','cached'].includes(status) ? 'warn' : 'bad';
}

function showNetworkResult(row, result) {
  clearInterval(networkTimers.get(row));
  const status = result.status;
  const code = result.http_status ? ' · ' + result.http_status : '';
  const label = networkLabels[status] + code;
  const output = row.querySelector('.network-result');
  const button = row.querySelector('button');
  row.dataset.tone = networkTone(status);
  const cacheNote = row.querySelector('[data-cache]');
  if (cacheNote) {
    const cache = {hit:'缓存命中 HIT', miss:'未命中 MISS', unknown:'缓存未知'};
    const age = result.age_seconds == null ? '' : ' · Age ' + result.age_seconds + ' 秒';
    cacheNote.textContent = result.cache ? cache[result.cache] + age : '';
  }
  row.querySelector('[data-elapsed]').textContent = result.elapsed_ms == null ? '—' : result.elapsed_ms + ' ms';
  if (result.last_success) {
    const date = new Date(result.last_success * 1000);
    const time = row.querySelector('time');
    time.dateTime = date.toISOString();
    time.title = date.toLocaleString('zh-CN');
    time.textContent = date.toLocaleString('zh-CN', {month:'2-digit', day:'2-digit', hour:'2-digit', minute:'2-digit', second:'2-digit', hour12:false});
  }
  output.textContent = label;
  button.disabled = networkAll.disabled || status === 'pending';
  row.dataset.cooling = String(result.retry_in > 0);
  if (result.retry_in > 0) {
    const until = Date.now() + result.retry_in * 1000;
    const tick = () => {
      const left = Math.max(0, Math.ceil((until - Date.now()) / 1000));
      row.dataset.cooling = String(left > 0);
      button.disabled = networkAll.disabled || left > 0;
      output.textContent = left ? label + ' · ' + left + ' 秒' :
        (status === 'limited' ? label + ' · 可复测' : '可重新检测');
      if (!left) clearInterval(networkTimers.get(row));
    };
    networkTimers.set(row, setInterval(tick, 1000));
    tick();
  }
}
async function runNetworkChecks(rows) {
  if (networkAll.disabled) return;
  const ready = rows.filter(row => !row.querySelector('button').disabled);
  if (!ready.length) {
    networkSummary.textContent = '服务仍在冷却中，请等待倒计时结束。';
    return;
  }
  networkAll.disabled = true;
  networkRows.forEach(row => row.querySelector('button').disabled = true);
  networkSummary.textContent = '正在检测 ' + ready.length + ' 项服务…';
  try {
    const results = await Promise.all(ready.map(async row => {
      showNetworkResult(row, {status:'pending'});
      let result;
      try {
        const timeout = row.dataset.service === 'arxiv-api' ? 55000 : 35000;
        result = await requestJson('/settings/network-check/' + row.dataset.service,
          {method:'POST', signal:AbortSignal.timeout(timeout)});
      } catch {
        result = {status:'local_error'};
      }
      showNetworkResult(row, result);
      return result;
    }));
    const passed = results.filter(item => item.status === 'ok' || item.status === 'slow').length;
    const api = results[ready.findIndex(row => row.dataset.service === 'arxiv-api')];
    const guidance = {
      cached:'arXiv 返回了缓存结果，限流状态未确认。',
      slow:'动态检索已成功，响应超过 10 秒。',
      limited:'arXiv 返回 429，请在冷却结束后再试。',
      timeout:'arXiv 请求超时，尚无法确认是否限流。'
    };
    networkSummary.textContent = '本次检测 ' + results.length + ' 项，' + passed + ' 项确认可用。' +
      (guidance[api?.status] || '') +
      (rows.length > ready.length ? '已跳过冷却中的服务。' : '') +
      (results.some(item => item.retry_in) ? '倒计时仅表示本机等待时间。' : '');
  } finally {
    networkAll.disabled = false;
    networkRows.forEach(row => row.querySelector('button').disabled = row.dataset.cooling === 'true');
  }
}
networkRows.forEach(row => {
  const retry = Number(row.dataset.retry);
  showNetworkResult(row, {status: retry ? 'cooldown' : 'idle', retry_in:retry, last_success:Number(row.dataset.success)});
  row.querySelector('button').addEventListener('click', () => runNetworkChecks([row]));
});
networkAll?.addEventListener('click', () => runNetworkChecks(networkRows));

// Load `target` afresh: assigning a URL that differs only in its #fragment would merely scroll.
const loadFresh = (target) => {
  const url = new URL(target, window.location.href);
  if (url.pathname === window.location.pathname && url.search === window.location.search) {
    window.history.replaceState(null, '', url.href);
    window.location.reload();
  } else {
    window.location.replace(url.href);
  }
};

// Request a restart, then load `target` (or reload) once a new service instance answers.
const restartService = async (button, status, instance, request, waiting, target = '') => {
  button.disabled = true;
  status.hidden = false;
  status.textContent = '正在请求重启…';
  try {
    const response = await request();
    if (!response.ok) {
      const payload = await readJson(response, '服务未接受重启请求。');
      status.textContent = payload.detail || '服务未接受重启请求。';
      button.disabled = false;
      return;
    }
  } catch {
    // Shutdown can interrupt the acknowledgement. Check the instance before retrying.
  }
  status.textContent = waiting;
  const slowAfter = Date.now() + 120000;
  while (true) {
    const slow = Date.now() >= slowAfter;
    if (slow) status.textContent = '仍在等待新服务，后台任务可能正在结束。服务恢复后会自动刷新。';
    await new Promise(resolve=>setTimeout(resolve, slow ? 5000 : 850));
    try {
      const response = await fetch('/api/service/instance', {cache:'no-store',signal:AbortSignal.timeout(2500)});
      if (response.ok) {
        const result = await readJson(response, '');
        if (result.instance && result.instance !== instance) {
          if (target) loadFresh(target);
          else window.location.reload();
          return;
        }
      }
    } catch { /* The listener is temporarily offline during restart. */ }
  }
};

const restartButton = document.querySelector('#restart-service');
restartButton?.addEventListener('click', () => {
  if (!window.confirm('重启 PaperLoom 服务？运行中的任务会中断，页面恢复后会刷新。请先保存需要保留的设置。')) return;
  const instance = restartButton.dataset.instance;
  restartService(restartButton, document.querySelector('#restart-service-status'), instance,
    () => scopedFetch('/api/service/restart', {
      method:'POST', headers:{'x-paperloom-instance':instance}, signal:AbortSignal.timeout(6000)
    }), '正在等待 PaperLoom 服务重新启动…');
});

document.querySelectorAll('.credential-visibility').forEach((button) => {
  const card = button.closest('.credential-card');
  const input = card.querySelector('.credential-input-control input:not([type="hidden"])');
  const stored = card.querySelector('.credential-value');
  const clear = card.querySelector('.clear-option input');
  const setVisible = (visible) => {
    input.value = visible ? stored.value : '';
    input.placeholder = stored.value || (input.dataset.configured === 'true' && input.dataset.edited !== 'true')
      ? '********' : '输入新值';
    input.type = visible ? 'text' : 'password';
    button.setAttribute('aria-pressed', String(visible));
    button.setAttribute('aria-label', `${visible ? '隐藏' : '显示'} ${button.dataset.label}`);
    button.innerHTML = `<i class="far fa-eye${visible ? '-slash' : ''}" aria-hidden="true"></i><span>${visible ? '隐藏' : '显示'}</span>`;
  };
  input.addEventListener('input', () => {
    input.dataset.edited = 'true';
    stored.value = input.value;
  });
  clear.addEventListener('change', () => {
    if (clear.checked) setVisible(false);
    input.disabled = clear.checked;
    button.disabled = clear.checked;
  });
  button.addEventListener('click', async () => {
    if (input.type === 'text') {
      setVisible(false);
      return;
    }
    button.disabled = true;
    try {
      if (!stored.value && input.dataset.configured === 'true'
          && input.dataset.loaded !== 'true' && input.dataset.edited !== 'true') {
        const body = new FormData();
        body.set('field', stored.name);
        const response = await scopedFetch('/settings/credentials/reveal', {method: 'POST', body});
        const payload = await readJson(response, '无法读取当前配置');
        if (!response.ok) throw new Error(typeof payload.detail === 'string' ? payload.detail : '无法读取当前配置');
        // Keep edits made while the request was in flight.
        if (input.dataset.edited !== 'true') stored.value = payload.value;
        input.dataset.loaded = 'true';
      }
      if (!clear.checked) setVisible(true);
    } catch (error) {
      toast(error.message);
    } finally {
      button.disabled = clear.checked;
    }
  });
});

const connectionForm = document.querySelector('#model-connection-form');
const connectionTest = document.querySelector('#test-model-connection');
const presetSwitcher = document.querySelector('#model-preset-switcher');
const presetSelect = document.querySelector('#model-preset-select');
const renameButton = document.querySelector('#rename-model-preset');
const renameForm = document.querySelector('#model-preset-rename');
const renameName = document.querySelector('#rename-preset-name');
const activePresetId = presetSelect?.value;
const presetName = document.querySelector('#model-preset-name');
let connectionEdited = false;
let presetPending = false;
connectionForm?.addEventListener('input', () => {
  connectionEdited = true;
  presetName.setCustomValidity('');
});

const updatePresetButtons = () => {
  if (!presetSwitcher) return;
  presetSelect.disabled = presetPending || presetSelect.options.length === 1;
  presetSwitcher.querySelectorAll('button').forEach((button) => {
    button.disabled = presetPending || !presetSelect.value;
  });
};
presetSelect?.addEventListener('change', () => {
  updatePresetButtons();
  if (presetSelect.selectedOptions[0].dataset.available !== 'true') {
    toast('此配置的凭据缺失，当前连接仍在使用。');
    return;
  }
  if (presetSelect.value !== activePresetId) presetSwitcher.requestSubmit();
});
updatePresetButtons();

renameButton?.addEventListener('click', () => {
  renameForm.elements.model_preset_id.value = presetSelect.value;
  renameName.value = presetSelect.selectedOptions[0].dataset.name;
  presetSwitcher.hidden = true;
  renameForm.hidden = false;
  renameName.focus();
  renameName.select();
});
function closeRename() {
  renameForm.hidden = true;
  presetSwitcher.hidden = false;
  renameButton.focus();
}
renameForm?.querySelector('button[type=button]').addEventListener('click', closeRename);
renameForm?.addEventListener('keydown', (event) => {
  if (event.key === 'Escape' && !presetPending) closeRename();
});

// Save credentials in place without reloading or scrolling back to the top.
async function saveCredentials(event) {
  const form = event.currentTarget;
  const button = event.submitter;
  const action = button?.getAttribute('formaction') || form.getAttribute('action');
  if (action.startsWith('/settings/model-presets')) return;
  event.preventDefault();
  if (presetPending || form.getAttribute('aria-busy') === 'true') return;
  form.setAttribute('aria-busy', 'true');
  const submits = [...form.querySelectorAll('button[type="submit"]')];
  const original = button?.innerHTML;
  submits.forEach((btn) => { btn.disabled = true; });
  if (button) button.textContent = '正在保存…';
  try {
    const payload = await requestJson(action, {method: 'POST', body: new FormData(form)}, '无法保存模型与凭据，请稍后重试。');
    (payload.credentials || []).forEach(({field, configured}) => {
      const stored = form.querySelector(`.credential-value[name="${field}"]`);
      const card = stored?.closest('.credential-card');
      if (!card) return;
      const badge = card.querySelector('.credential-title em');
      if (badge) {
        badge.classList.toggle('configured', Boolean(configured));
        badge.innerHTML = configured
          ? '<i class="fas fa-check-circle" aria-hidden="true"></i>已配置'
          : '未配置';
      }
      const input = card.querySelector('.credential-input-control input:not([type="hidden"])');
      const visButton = card.querySelector('.credential-visibility');
      const clear = card.querySelector('.clear-option input');
      stored.value = '';
      if (clear) clear.checked = false;
      if (input) {
        input.disabled = false;
        input.type = 'password';
        input.value = '';
        input.placeholder = configured ? '********' : '输入新值';
        input.dataset.configured = configured ? 'true' : 'false';
        delete input.dataset.edited;
        delete input.dataset.loaded;
      }
      if (visButton) {
        visButton.disabled = false;
        visButton.setAttribute('aria-pressed', 'false');
        visButton.setAttribute('aria-label', `显示 ${visButton.dataset.label}`);
        visButton.innerHTML = '<i class="far fa-eye" aria-hidden="true"></i><span>显示</span>';
      }
    });
    if (payload.model && presetSelect && activePresetId) {
      const activeOption = [...presetSelect.options].find((opt) => opt.value === activePresetId);
      if (activeOption && activeOption.dataset.name) {
        activeOption.textContent = `${activeOption.dataset.name} · ${payload.model}（当前使用）`;
      }
    }
    connectionEdited = false;
    toast(payload.message || '模型与凭据已保存，新创建的任务立即生效。');
  } catch (error) {
    toast(error.message);
  } finally {
    form.removeAttribute('aria-busy');
    submits.forEach((btn) => { btn.disabled = false; });
    if (button && original !== undefined) button.innerHTML = original;
  }
}

// Keep drafts visible when a preset request fails validation or the service
// cannot be reached. Normal credential saves retain their existing form flow.
async function submitPreset(event) {
  const form = event.currentTarget;
  const button = event.submitter;
  const action = button?.getAttribute('formaction') || form.getAttribute('action');
  if (presetPending) {
    event.preventDefault();
    return;
  }
  if (!action.startsWith('/settings/model-presets')) return;
  event.preventDefault();
  if (form === connectionForm && !presetName.value.trim()) {
    presetName.setCustomValidity('请填写配置名称。');
    presetName.reportValidity();
    presetName.setCustomValidity('');
    return;
  }
  if (action.endsWith('/delete')) {
    const selected = presetSwitcher.querySelector('select').selectedOptions[0];
    if (!window.confirm(`删除已保存的配置“${selected.textContent}”？当前连接仍可使用。`)) return;
  }
  if (form === presetSwitcher && connectionEdited
      && !window.confirm('当前表单有未保存的修改，继续后将丢弃这些修改。是否继续？')) {
    if (action.endsWith('/activate')) presetSelect.value = activePresetId;
    updatePresetButtons();
    return;
  }
  const body = new FormData(form);
  presetPending = true;
  if (button) button.disabled = true;
  updatePresetButtons();
  renameForm.querySelectorAll('input, button').forEach(control => { control.disabled = true; });
  try {
    const response = await scopedFetch(action, {method: 'POST', body});
    if (!response.ok) {
      const payload = await readJson(response, '无法保存模型配置，请稍后重试。');
      throw new Error(typeof payload.detail === 'string' ? payload.detail : '无法保存模型配置，请稍后重试。');
    }
    if (form === renameForm) {
      const {name} = await readJson(response, '无法读取新的配置名称。');
      const option = presetSelect.selectedOptions[0];
      option.textContent = name + option.textContent.slice(option.dataset.name.length);
      option.dataset.name = name;
      toast('配置名称已保存。');
      closeRename();
    } else {
      const destination = response.url + '#credentials';
      if (window.location.href.split('#')[0] === response.url) {
        window.history.replaceState(window.history.state, '', destination);
        window.location.reload();
      } else {
        window.location.assign(destination);
      }
      return;
    }
  } catch (error) {
    toast(error.message);
    if (action.endsWith('/activate')) presetSelect.value = activePresetId;
  }
  presetPending = false;
  if (button) button.disabled = false;
  renameForm.querySelectorAll('input, button').forEach(control => { control.disabled = false; });
  updatePresetButtons();
  if (form === renameForm) (renameForm.hidden ? renameButton : renameName).focus();
}
connectionForm?.addEventListener('submit', saveCredentials);
connectionForm?.addEventListener('submit', submitPreset);
presetSwitcher?.addEventListener('submit', submitPreset);
renameForm?.addEventListener('submit', submitPreset);
if (connectionForm && connectionTest) {
  const result = document.querySelector('#connection-test-result');
  const idleTestLabel = connectionTest.innerHTML;
  let generation = 0;
  connectionForm.addEventListener('input', () => {
    generation += 1;
    if (!result.hidden) result.textContent = '配置已修改，请重新测试连接。';
  });
  connectionTest.addEventListener('click', async () => {
    if (!connectionForm.reportValidity()) return;
    const version = generation;
    connectionTest.disabled = true;
    connectionTest.textContent = '正在测试…';
    result.hidden = false;
    result.className = 'notice';
    result.textContent = '正在请求模型，请稍候…';
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 20000);
    try {
      const response = await scopedFetch('/settings/connection-test', {
        method: 'POST', body: new FormData(connectionForm), signal: controller.signal,
      });
      const payload = await readJson(response, '测试失败，请稍后重试。');
      if (version !== generation) return;
      result.className = `notice ${payload.ok ? 'success' : ''}`;
      result.textContent = (payload.message || '测试失败，请稍后重试。')
        + (payload.ok ? ` 耗时 ${payload.elapsed_ms} ms。保存后生效。` : '');
    } catch (error) {
      if (version === generation) result.textContent = error.name === 'AbortError'
        ? '测试超时，请检查网络后重试。' : '无法完成测试，请检查本地服务是否正常运行。';
    } finally {
      clearTimeout(timeout);
      connectionTest.disabled = false;
      connectionTest.innerHTML = idleTestLabel;
    }
  });
}

const provider = document.querySelector('#discovery-provider');
const providerHelp = document.querySelector('#provider-help');
const alphaEnabled = document.querySelector('[name="alphaxiv_fallback_enabled"]');
const updateProviderHelp = () => {
  if (!provider || !providerHelp) return;
  providerHelp.textContent = provider.value !== 'arxiv' && alphaEnabled && !alphaEnabled.checked
    ? providerHelp.dataset.offHelp : provider.selectedOptions[0].dataset.help;
};
provider?.addEventListener('change', updateProviderHelp);
alphaEnabled?.addEventListener('change', updateProviderHelp);
window.addEventListener('pageshow', updateProviderHelp);
document.querySelector('#discovery-mode')?.addEventListener('change', (event) => {
  document.querySelector('#conference-options').open = event.target.value !== 'latest';
});
// Reveal a folded group before native form validation focuses its invalid field.
const runtimeForm = document.querySelector('#runtime-settings-form');
runtimeForm?.addEventListener('invalid', (event) => {
  let details = event.target.closest('details');
  while (details) {
    details.open = true;
    details = details.parentElement.closest('details');
  }
}, true);

// The switch only edits the form; the route pill changes once the setting is saved.
const proxySection = document.querySelector('#proxy');
const proxySwitch = proxySection?.querySelector('#proxy-enabled');
const proxyUrl = proxySection?.querySelector('#proxy-url');
const syncProxyField = () => {
  proxySection.dataset.enabled = String(proxySwitch.checked);
  proxyUrl.required = proxySwitch.checked;
};
proxySwitch?.addEventListener('change', syncProxyField);
const showProxyRoute = (network) => {
  const route = proxySection?.querySelector('.proxy-route');
  if (!route) return;
  const kind = network.proxy_enabled ? 'proxy' : (proxySection.dataset.inherited === 'true' ? 'environment' : 'direct');
  route.dataset.route = kind;
  route.querySelector('[data-route-label]').textContent =
    kind === 'proxy' ? `经代理 · ${network.proxy_url}` : kind === 'environment' ? '沿用环境变量代理' : '直连';
  proxyUrl.value = network.proxy_url;
};

runtimeForm?.addEventListener('submit', async (event) => {
  event.preventDefault();
  if (runtimeForm.getAttribute('aria-busy') === 'true') return;
  const saveButton = event.submitter || document.querySelector('.settings-save[form="runtime-settings-form"]');
  const original = saveButton?.innerHTML;
  runtimeForm.setAttribute('aria-busy', 'true');
  if (saveButton) {
    saveButton.disabled = true;
    saveButton.textContent = '正在保存…';
  }
  try {
    const payload = await requestJson(runtimeForm.action, {method: 'POST', body: new FormData(runtimeForm)}, '保存运行配置失败，请检查输入。');
    if (payload.network) showProxyRoute(payload.network);
    toast(payload.message || '运行配置已保存。');
  } catch (error) {
    toast(error.message);
  } finally {
    runtimeForm.removeAttribute('aria-busy');
    if (saveButton) {
      saveButton.disabled = false;
      saveButton.innerHTML = original;
    }
  }
});

const settingsLinks = [...document.querySelectorAll('.settings-section-nav a')];
if (settingsLinks.length) {
  const nav = document.querySelector('.settings-section-nav');
  const activateLink = (activeLink) => {
    settingsLinks.forEach((link) => {
      link.classList.toggle('active', link === activeLink);
      if (link === activeLink) link.setAttribute('aria-current', 'location');
      else link.removeAttribute('aria-current');
    });
    // Reveal the active section within the horizontal navigation without
    // changing the document's vertical scroll position.
    const item = activeLink.getBoundingClientRect();
    const frame = nav.getBoundingClientRect();
    if (item.left < frame.left || item.right > frame.right) {
      const delta = item.left < frame.left ? item.left - frame.left - 6 : item.right - frame.right + 6;
      const scale = (nav.offsetWidth ? frame.width / nav.offsetWidth : 1) || 1;
      nav.scrollLeft += delta / scale;
    }
  };
  settingsLinks.forEach((link) => link.addEventListener('click', () => {
    activateLink(link);
  }));
  const sections = settingsLinks.map((link) => document.querySelector(link.getAttribute('href'))).filter(Boolean);
  const toolbar = nav.closest('.settings-toolbar');
  let scheduled = false;
  const updateSection = () => {
    scheduled = false;
    const boundary = toolbar.getBoundingClientRect().bottom + 28;
    const current = sections.filter((section) => section.getBoundingClientRect().top <= boundary).pop() || sections[0];
    const link = settingsLinks.find((item) => item.hash === '#' + current.id);
    if (link && !link.hasAttribute('aria-current')) activateLink(link);
  };
  const scheduleUpdate = () => {
    if (!scheduled) {
      scheduled = true;
      requestAnimationFrame(updateSection);
    }
  };
  window.addEventListener('scroll', scheduleUpdate, {passive: true});
  window.addEventListener('resize', scheduleUpdate);
  window.addEventListener('pageshow', scheduleUpdate);
  document.querySelector('.settings-content').addEventListener('toggle', scheduleUpdate, true);

}


// Cloud backup: follow a running backup or import, confirm imports, restart to apply one.
const cloudSection = document.querySelector('#cloud[data-cloud-running]');
if (cloudSection) {
  const detail = cloudSection.querySelector('[data-cloud-detail]');
  const bar = cloudSection.querySelector('[data-cloud-progress]');
  const follow = async () => {
    try {
      const response = await scopedFetch('/backups/cloud/status', {cache:'no-store'});
      const state = await readJson(response, '');
      if (response.ok && !state.running) {
        loadFresh('/backups#cloud');
        return;
      }
      if (state.running) {
        detail.textContent = state.running.detail;
        bar.value = state.running.percent ?? bar.value;
      }
    } catch { /* Keep following through brief network errors. */ }
    setTimeout(follow, 2000);
  };
  setTimeout(follow, 2000);
}

document.querySelectorAll('#cloud form[data-confirm]').forEach((form) => {
  form.addEventListener('submit', (event) => {
    if (!window.confirm(form.dataset.confirm)) event.preventDefault();
  });
});

const cloudApply = document.querySelector('#cloud-apply');
cloudApply?.addEventListener('click', async () => {
  if (!window.confirm('现在重启 PaperLoom 并换成导入的数据？当前数据会移到 backups/ 中保留。')) return;
  let instance = '';
  try {
    const current = await fetch('/api/service/instance', {cache:'no-store'});
    instance = (await readJson(current, '')).instance || '';
  } catch { /* The restart request below reports an unreachable service. */ }
  restartService(cloudApply, document.querySelector('#cloud-apply-status'), instance,
    () => scopedFetch('/backups/cloud/apply', {method:'POST', signal:AbortSignal.timeout(6000)}),
    '正在重启并替换数据，完成后页面会自动刷新…', '/backups#cloud');
});

})();
