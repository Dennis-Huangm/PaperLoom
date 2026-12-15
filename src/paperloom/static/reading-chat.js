(() => {
  'use strict';
  let host = document.querySelector('#reading-panel');
  const papers = document.querySelector('#report-papers');
  const papersToggle = document.querySelector('#report-papers-toggle');
  const papersToggleHome = document.createComment('paper catalog toggle');
  const reportButton = document.querySelector('#report-library-add');
  if (!host && !papers) return;
  if (!['http:', 'https:'].includes(location.protocol)) {
    const source=reportButton || papers;
    if (source?.dataset.arxivId) {
      const link = document.createElement('a');
      link.href = 'http://127.0.0.1:8000/reading?' + new URLSearchParams({arxiv_id: source.dataset.arxivId, report_id: source.dataset.reportId || ''});
      link.textContent = '在 PaperLoom 中继续对话（请先启动服务）';
      const existing=document.querySelector('.reading-open');
      if(existing)existing.replaceWith(link);else document.querySelector('.report-actions').append(link);
    }
    else document.querySelector('.reading-open')?.remove();
    return;
  }
  if (!host) {
    host = document.createElement('aside'); host.id = 'report-reading'; host.hidden = true;
    host.setAttribute('aria-label', '论文阅读助手');
    Object.assign(host.dataset, reportButton ? reportButton.dataset : papers.dataset);
    document.body.append(host);
    document.addEventListener('reading-dock-opening', () => {
      if(!papers.hidden)document.querySelector('#report-papers-close').click();
    });
    const open = document.querySelector('.reading-open') || document.createElement('button'); open.className = 'reading-open'; open.textContent = '阅读对话 / 提问选区';
    open.disabled=false;
    open.setAttribute('aria-controls',host.id);open.setAttribute('aria-expanded','false');
    document.querySelector('.report-actions').append(open);
    open.onclick = async () => {
      if(!host.hidden){closeDock();return;}
      const selectedRange = window.getSelection();
      const article = document.querySelector('.report-article');
      const text = selectedRange && article.contains(selectedRange.anchorNode) && article.contains(selectedRange.focusNode) ? selectedRange.toString() : '';
      openDock();
      try {
        // The report remains the source even after browsing another paper's history.
        if (currentReport !== host.dataset.reportId || session?.archived) {
          saveDraft(); generation++; session = null;
          currentAid = host.dataset.arxivId; currentReport = host.dataset.reportId;
          input.value = ''; selection = ''; pictures = []; showPictures(); showSelection();
          if(!await start())return;
        }
        if (text.trim()) setSelection(text.trim());
        input.focus();
      } catch(e) {error(e);}
    };
  }
  const reportHistory = host.id === 'report-reading';
  const view=createReadingView(host, reportHistory ? 'report' : 'workspace');
  const $ = selector => host.querySelector(selector);
  if(reportHistory)installSidebarFontSize();
  if(papers)installDock();
  else installWorkspaceResize();
  const input = $('textarea'), status = $('.reading-status'), messages = $('.reading-messages');
  const compose = $('.reading-compose'), settingsForm = $('.reading-settings');
  const selectionBox = $('.reading-selection'), history = $('.reading-history');
  let session = null, selection = '', pictures = [], requestToken = null, busy = false, generation = 0, lastRender = '';
  let currentAid = host.dataset.arxivId || '', currentReport = host.dataset.reportId || '';
  // The page owns its research direction; model settings are optional display data. An app
  // page is stale once another direction is active; a report page keeps its report's direction.
  const profile = host.dataset.profileId || document.body.dataset.profileId || '';
  const profileHeader = reportHistory ? 'x-paperloom-report-profile' : 'x-paperloom-profile';
  let starting = null, retryFresh = false;
  function updateElapsed() {
    for (const node of messages.querySelectorAll('[data-elapsed]')) {
      const seconds = Math.floor(Number(node.dataset.elapsed) + (node.dataset.running === 'true' ? (Date.now() - Number(node.dataset.received)) / 1000 : 0));
      const minutes = Math.floor(seconds / 60), hours = Math.floor(minutes / 60);
      const duration = hours ? `${hours}小时${minutes % 60}分${seconds % 60}秒` : minutes ? `${minutes}分${seconds % 60}秒` : `${seconds}秒`;
      node.textContent = ` · ${node.dataset.running === 'true' ? '已执行' : '用时'} ${duration}`;
    }
  }
  let elapsedTimer = setInterval(updateElapsed, 1000);
  window.addEventListener('pagehide', () => clearInterval(elapsedTimer));
  window.addEventListener('pageshow', event => {if(event.persisted)elapsedTimer=setInterval(updateElapsed, 1000);});
  const drafts = new Map();
  const rollbackDrafts = new Map();
  const draftHistory = new Map();
  const deletedSessions = new Set();
  function currentOperation() {
    const sid = session?.id, ticket = generation;
    return {sid, current: () => generation === ticket && session?.id === sid};
  }
  function forgetSession(id) {
    deletedSessions.add(id);
    drafts.delete(id); rollbackDrafts.delete(id); draftHistory.delete(id);
    if(session?.id===id) clearDeletedSession();
  }
  const historyController=createConversationHistory({host,view,reportHistory,api,
    getContext:()=>({session,currentAid,draftHistory}),
    async onOpen(row) {
      saveDraft();generation++;busy=false;session=row;requestToken=null;
      $('[data-action=retry-start]').hidden=true;
      currentAid=reportHistory ? row.paper.arxiv_id+'v'+row.paper.version : '';
      currentReport='';selection='';pictures=[];showPictures();input.value='';restoreDraft();
      const operation=currentOperation();
      lastRender='';try {await refresh();} catch(e){if(operation.current())error(e);}
      if(!operation.current())return;
      if(papers || innerWidth<850)setHistory(false);else await historyController.refresh();
    },
    onDeleted:forgetSession,
    async onRenamed(id){if(session?.id===id)await refresh();},error,
  });
  const labels = {queued:'等待开始',running:'正在回答',completed:'',failed:'回答未完成',stopped:'已停止',interrupted:'已中断'};
  const expanded = new Set();
  const webToggle=$('[data-action=web]');
  function setWeb(enabled) {
    webToggle.setAttribute('aria-pressed',String(enabled));
    webToggle.textContent=enabled ? '按需联网' : '仅引用材料';
  }
  try {setWeb(localStorage.getItem('paperloom.reading.web') !== 'off');} catch {setWeb(true);}
  webToggle.onclick=()=>{
    const enabled=webToggle.getAttribute('aria-pressed')!=='true';
    setWeb(enabled);
    try {localStorage.setItem('paperloom.reading.web',enabled ? 'on' : 'off');} catch {}
  };
  function setHistory(open) {history.hidden = !open; host.classList.toggle('history-open', open); $('[data-action=history]').setAttribute('aria-expanded', String(open)); if(open) historyController.refresh().catch(error);}
  const settingsDialog = $('.reading-settings-dialog');
  $('[data-action=settings]').onclick = $('[data-action=model]').onclick = () => settingsDialog.showModal();
  $('[data-action=close-settings]').onclick = () => settingsDialog.close();
  $('[data-action=close-history]').onclick = () => setHistory(false);
  $('[data-action=attach]').onclick = () => compose.querySelector('[type=file]').click();
  input.addEventListener('keydown', event => {if(event.key === 'Enter' && !event.shiftKey && !event.isComposing) {event.preventDefault(); if(!compose.querySelector('[type=submit]').disabled)compose.requestSubmit();}});
  host.querySelectorAll('[data-prompt]').forEach(button => {button.onclick = () => {input.value = button.dataset.prompt; input.oninput(); input.focus();};});
  const explainButton = $('[data-action=explain]');
  if (explainButton) explainButton.onclick = () => {if(!selection) {status.textContent='先在报告正文中选中文字，再点击“阅读对话 / 提问选区”。';return;} input.value='请结合原文解释这段选区，说明关键概念及其在论文中的作用。'; input.oninput(); input.focus();};
  const draftScope = report => reportHistory ? report : '';
  const draftKey = (owner=session?.id || currentAid, scope=session ? draftScope(currentReport) : currentReport) =>
    'paperloom.reading.draft:' + owner + ':' + scope;
  function writeDraft(key, draft) {
    try {sessionStorage.setItem(key,JSON.stringify({...draft, images:[]}));} catch { /* optional */ }
  }
  const composedDraft = () => ({text:input.value, selection, report:currentReport, images:[...pictures]});
  const restoreQuestion = textNode('button','恢复回退的问题');
  restoreQuestion.type='button'; restoreQuestion.hidden=true;
  const discardQuestion = textNode('button','丢弃回退草稿');
  discardQuestion.type='button'; discardQuestion.hidden=true;
  compose.prepend(restoreQuestion,discardQuestion);
  function saveDraft() {
    const draft=composedDraft();
    if(session) {
      const byReport=drafts.get(session.id) || new Map();
      const scope=draftScope(currentReport);
      byReport.delete(scope);
      byReport.set(scope,draft);
      drafts.set(session.id,byReport);
    }
    writeDraft(draftKey(),draft);
  }
  function clearSentDraft(sid, submitted) {
    const isSubmitted = draft => draft && draft.text===submitted.text && draft.report===submitted.report
      && draft.selection===submitted.selection && draft.images.length===submitted.images.length
      && draft.images.every((image, index)=>image===submitted.images[index]);
    const byReport=drafts.get(sid), scope=draftScope(submitted.report);
    if(isSubmitted(byReport?.get(scope))) {
      const empty={text:'',selection:'',report:submitted.report,images:[]};
      byReport.set(scope,empty);
      writeDraft(draftKey(sid,scope),empty);
    }
    if(session?.id===sid && isSubmitted(composedDraft())) {
      input.value='';selection='';pictures=[];requestToken=null;
      showSelection();showPictures();saveDraft();
    }
  }
  function fillDraft(draft) {
    if(typeof draft.web_enabled==='boolean')setWeb(draft.web_enabled);
    input.value=draft.text || ''; selection=draft.selection || '';
    currentReport=draft.report ?? currentReport; pictures=[...(draft.images || [])];
    requestToken=null; showSelection(); showPictures();
  }
  function updateDraftActions() {
    restoreQuestion.hidden=!rollbackDrafts.has(session?.id);
    discardQuestion.hidden=!draftHistory.has(session?.id) && restoreQuestion.hidden;
  }
  function useRollback(report=null) {
    const draft=rollbackDrafts.get(session?.id);
    if(!draft || (report!==null && draft.report!==report))return;
    fillDraft(draft); rollbackDrafts.delete(session.id); saveDraft(); updateDraftActions();
  }
  restoreQuestion.onclick=()=>{useRollback();input.focus();};
  discardQuestion.onclick=()=>{
    if(!rollbackDrafts.delete(session.id)) {
      input.value='';selection='';pictures=[];showSelection();showPictures();saveDraft();
    }
    draftHistory.delete(session.id); updateDraftActions();
    if(!history.hidden)historyController.refresh().catch(error);
  };
  function restoreDraft(report=null) {
    const byReport=drafts.get(session?.id);
    let draft=report===null ? Array.from(byReport?.values() || []).at(-1) : byReport?.get(report);
    if(!draft)try {
      const stored=sessionStorage.getItem(draftKey());
      draft=JSON.parse(stored ?? (session ? sessionStorage.getItem(draftKey(session.id,currentReport)) : null));
    } catch { /* optional */ }
    if(draft)fillDraft(draft);
    if(!input.value && !pictures.length && !selection)useRollback(report);
    updateDraftActions();
  }
  function updateReferenceScroll() {
    if(reportHistory)return;
    const rail=$('.reading-reference-rail'), chips=$('.reading-reference-chips');
    const contentWidth=[...chips.children].reduce((width,chip)=>width+chip.getBoundingClientRect().width,0)+Math.max(0,chips.children.length-1)*6;
    rail.classList.toggle('has-overflow',contentWidth>rail.clientWidth+1);
    $('[data-reference-step="-1"]').disabled=chips.scrollLeft<1;
    $('[data-reference-step="1"]').disabled=chips.scrollLeft+chips.clientWidth>=chips.scrollWidth-1;
    rail.classList.toggle('can-scroll-left',chips.scrollLeft>=1);
    rail.classList.toggle('can-scroll-right',chips.scrollLeft+chips.clientWidth<chips.scrollWidth-1);
  }
  if(!reportHistory) {
    const chips=$('.reading-reference-chips');
    chips.addEventListener('scroll',updateReferenceScroll,{passive:true});
    new ResizeObserver(updateReferenceScroll).observe($('.reading-reference-rail'));
    host.querySelectorAll('[data-reference-step]').forEach(button=>{button.onclick=()=>chips.scrollBy({left:Number(button.dataset.referenceStep)*Math.max(146,chips.clientWidth*.8),behavior:matchMedia('(prefers-reduced-motion: reduce)').matches?'instant':'smooth'});});
  }

  function renderReferences(value) {
    const refs = value.references || [];
    const active = value.messages.some(m=>['queued','running'].includes(m.status));
    $('.reading-reference-count').textContent = `引用 · ${refs.length}`;
    const chips = $('.reading-reference-chips'); chips.replaceChildren();
    for (const ref of refs) {
      const chip = textNode('div','','reading-reference-chip');
      const title = ref.paper.title + ' · v' + ref.paper.version;
      const label = textNode('span',title + (ref.missing ? ' · 报告缺失' : '')); label.title=title;
      chip.classList.toggle('missing',!!ref.missing);
      const remove = iconButton('移除引用：' + ref.paper.title, 'close');
      remove.disabled = active || busy || !!value.archived;
      remove.onclick = () => changeReferences(refs.filter(r=>r.report_id!==ref.report_id).map(r=>r.report_id)).catch(error);
      chip.append(label,remove); chips.append(chip);
    }
    requestAnimationFrame(updateReferenceScroll);
    $('[data-action=add-references]').disabled = active || busy || !!value.archived;
    $('.reading-reference-count').title = refs.length ? '本轮选定的本地报告和原文；外部查阅由联网开关控制。' : '可直接进行普通对话，也可以添加论文后查阅原文或交叉比较。';
    $('.reading-grounded').textContent=refs.length ? '原文查阅' : '普通对话';
    $('.reading-grounded').title=refs.length ? '按需查阅本轮引用论文原文' : '未引用论文，可直接聊天；添加论文后启用原文查阅';
    host.querySelectorAll('.reading-suggestions [data-prompt]').forEach(button=>{button.disabled=!refs.length || active || busy || !!value.archived;});
  }
  async function changeReferences(reportIds) {
    if(!session && !await start())return;
    const operation=currentOperation();
    busy=true;render(session);
    try {
      const value=await api('/sessions/'+operation.sid+'/references','PUT',{report_ids:reportIds, mode:'workspace'});
      if(operation.current()){render(value);if(!history.hidden)await historyController.refresh();}
    } catch(e) {
      if(operation.current())throw e;
    } finally {if(operation.current()){busy=false;render(session);}}
  }
  if(!reportHistory) {
    $('[data-action=new-workspace]').onclick=()=> $('[data-action=new]').click();
    const referenceEditor=createReferenceEditor({dialog:$('.reading-reference-dialog'),
      getContext:()=>({ticket:generation,references:session?.references || []}),
      loadCatalog:async()=>(await api('/reports')).reports,
      save:changeReferences,
    });
    $('[data-action=add-references]').onclick=()=>referenceEditor.open();
  }

  function showSelection() {selectionBox.hidden = !selection; selectionBox.querySelector('span').textContent = selection; if (explainButton) explainButton.disabled = !selection;}
  function setSelection(text) {selection = text.slice(0, 20000); requestToken = null; showSelection(); saveDraft();}
  // Selection survives focus moving to the composer; only a new report range replaces it.
  if(papers)document.addEventListener('selectionchange',()=>{
    const range=window.getSelection(),article=document.querySelector('.report-article');
    if(!range || range.isCollapsed || !article || !article.contains(range.anchorNode) || !article.contains(range.focusNode))return;
    if(currentReport!==host.dataset.reportId || session?.archived)return;
    const text=range.toString().trim();
    if(text && text!==selection)setSelection(text);
  });
  selectionBox.querySelector('button').onclick = () => setSelection('');
  input.oninput = () => {requestToken = null; saveDraft();};
  async function api(path, method = 'GET', data, signal) {
    const headers = {'Content-Type': 'application/json'};
    if (profile) headers[profileHeader] = profile;
    const response = await fetch('/api/reading' + path, {method, headers, body: data === undefined ? undefined : JSON.stringify(data), cache: 'no-store', signal});
    const fallback = `请求失败（HTTP ${response.status}），请稍后重试`;
    const value = window.PaperLoom?.readJson
      ? await window.PaperLoom.readJson(response, fallback)
      : await response.json().catch(() => ({detail: fallback}));
    if (!response.ok) throw Object.assign(new Error(typeof value.detail === 'string' ? value.detail : '请求未通过校验，请检查输入'), {status:response.status});
    return value;
  }
  function error(e) {status.textContent = e.message; status.classList.add('reading-error');}
  function textNode(tag, text, cls) {const node = document.createElement(tag); node.textContent = text; if(cls) node.className = cls; return node;}
  function iconButton(label, name) {
    const button=textNode('button','','reading-icon-button');button.type='button';button.title=label;button.setAttribute('aria-label',label);
    const paths={copy:'M9 9h11v11H9z M15 5V3H3v12h2',undo:'M9 5 4 10l5 5 M4 10h10a6 6 0 0 1 6 6v3',close:'m6 6 12 12 M6 18 18 6',edit:'m16 3 5 5 M4 16 17 3l4 4L8 20H4z',trash:'M3 6h18 M9 6V3h6v3 M5 6l1 15h12l1-15 M10 10v7 M14 10v7'};
    const svg=document.createElementNS('http://www.w3.org/2000/svg','svg');svg.setAttribute('viewBox','0 0 24 24');svg.setAttribute('aria-hidden','true');
    const path=document.createElementNS(svg.namespaceURI,'path');path.setAttribute('d',paths[name]);svg.append(path);button.append(svg);return button;
  }
  const highlightAsset = new URL('vendor/highlightjs/highlight.min.js', document.currentScript?.src || location.href);
  let highlightRequested = false;
  const recentHighlights = new Map();
  function highlightCode(card) {
    const code = card.querySelector('pre > code');
    const hint = card.dataset.language;
    const source = code.textContent;
    // Bound auto-detection and keep polling from tokenizing identical blocks repeatedly.
    if (!window.hljs || !source.trim() || source.length > 48000) return;
    const key = hint + '\u0000' + source;
    let result = recentHighlights.get(key);
    if (!result) {
      if (hint) {
        if (!hljs.getLanguage(hint)) return;
        result = hljs.highlight(source, {language:hint, ignoreIllegals:true});
      } else {
        if (source.length > 12000) return;
        result = hljs.highlightAuto(source, ['python','javascript','typescript','cpp','java','bash','sql','json','yaml','xml','rust','go','r']);
        if (result.relevance < 2) result = {language:null};
      }
      recentHighlights.set(key, {language:result.language, value:result.value});
      if (recentHighlights.size > 24) recentHighlights.delete(recentHighlights.keys().next().value);
    }
    if (!result.language) return;
    code.innerHTML = result.value; // highlight.js escapes the original source before adding token spans.
    const language = hljs.getLanguage(result.language);
    card.querySelector('.reading-code-language').textContent =
      hint === 'html' ? 'HTML' : language?.name || result.language;
  }

  function decorateCodeBlocks(body) {
    const blocks = body.querySelectorAll('pre > code:only-child');
    if (!blocks.length) return;
    for (const code of blocks) {
      const pre = code.parentElement;
      const hint = Array.from(code.classList).find(cls=>cls.startsWith('language-'))?.slice(9) || '';
      const card = textNode('div', '', 'reading-code-card');
      card.dataset.language = hint.toLowerCase();
      const bar = textNode('div', '', 'reading-code-toolbar');
      const copy = iconButton('复制代码', 'copy');
      copy.classList.add('reading-copy-code');
      bar.append(textNode('span',hint || '代码','reading-code-language'),copy);
      pre.replaceWith(card);
      card.append(bar, pre);
      highlightCode(card);
    }
    if (!window.hljs && !highlightRequested) {
      highlightRequested = true;
      const script = document.createElement('script');
      script.src = highlightAsset.href;
      script.onload = ()=>messages.querySelectorAll('.reading-code-card').forEach(highlightCode);
      document.head.append(script);
    }
  }

  messages.addEventListener('click', async event=>{
    const button = event.target.closest('.reading-copy-code');
    if (!button) return;
    try {
      const source = button.closest('.reading-code-card').querySelector('pre > code').textContent;
      await navigator.clipboard.writeText(source);
      button.title = '已复制';
      button.setAttribute('aria-label','已复制');
    } catch {
      error(new Error('无法访问剪贴板，请选择代码后复制'));
    }
  });

  function openDock() {
    document.dispatchEvent(new Event('reading-dock-opening'));host.hidden=false;document.body.classList.add('reading-dock-open');
    // Keep the catalog reachable even when the reading dock fills the viewport.
    if (papersToggle) $('.reading-header .reading-toolbar').prepend(papersToggle);
    document.querySelector('.reading-open')?.setAttribute('aria-expanded','true');
    watchSession(true);
  }
  function closeDock(restoreFocus=true) {
    if (papersToggle && papersToggleHome.parentNode) papersToggleHome.after(papersToggle);
    host.hidden=true;document.body.classList.remove('reading-dock-open');
    watchSession();
    const toggle=document.querySelector('.reading-open');toggle?.setAttribute('aria-expanded','false');
    if(restoreFocus)toggle?.focus();
  }
  function installDock() {
    host.classList.add('reading-dock');
    papersToggle?.before(papersToggleHome);
    const close=iconButton('收起阅读助手','close');close.onclick=()=>closeDock();
    $('.reading-header .reading-toolbar').append(close);
    const resize=document.createElement('div');resize.className='reading-dock-resize';resize.tabIndex=0;resize.setAttribute('role','separator');resize.setAttribute('aria-label','调整阅读助手宽度');resize.setAttribute('aria-orientation','vertical');
    document.body.append(resize);
    let width=480;try{width=Number(localStorage.getItem('paperloom.reading.width')) || width;}catch{}
    function size(value){width=Math.max(340,Math.min(Math.min(900,innerWidth),value));document.body.style.setProperty('--reading-width',width+'px');resize.setAttribute('aria-valuenow',Math.round(width));}
    function save(){try{localStorage.setItem('paperloom.reading.width',width);}catch{}}
    size(width);window.addEventListener('resize',()=>size(width));
    resize.onpointerdown=event=>{if(event.button!==0)return;event.preventDefault();resize.setPointerCapture(event.pointerId);const x=event.clientX,w=width;document.body.classList.add('reading-resizing');resize.onpointermove=e=>size(w+x-e.clientX);resize.onlostpointercapture=()=>{resize.onpointermove=null;document.body.classList.remove('reading-resizing');save();};};
    resize.onkeydown=event=>{if(!['ArrowLeft','ArrowRight','Home','End'].includes(event.key))return;event.preventDefault();size(event.key==='Home'?340:event.key==='End'?900:width+(event.key==='ArrowLeft'?20:-20));save();};
    document.addEventListener('keydown',e=>{if(e.key==='Escape' && !host.hidden && !host.querySelector('dialog[open]'))close.click();});
    document.querySelector('#report-papers-toggle')?.addEventListener('click',()=>closeDock(false));
  }
  function installSidebarFontSize() {
    const control=$('.reading-font-size'), key='paperloom.reading.sidebar-font-size';
    const defaultSize=13;
    function apply(value) {
      const size=Number(value);
      const valid=Number.isInteger(size) && size>=12 && size<=24 ? size : defaultSize;
      control.value=String(valid);
      host.style.setProperty('--reading-sidebar-font-size',valid+'px');
    }
    let saved;
    try{saved=localStorage.getItem(key);}catch{}
    apply(saved);
    control.onchange=()=>{
      apply(control.value);
      try{localStorage.setItem(key,control.value);}catch{}
    };
  }
  function installWorkspaceResize() {
    const historyPanel=$('.reading-history');
    const resize=document.createElement('div');
    resize.className='reading-workspace-resize';resize.tabIndex=0;
    resize.setAttribute('role','separator');resize.setAttribute('aria-label','调整对话区域宽度');
    historyPanel.id='reading-workspace-history';
    resize.setAttribute('aria-controls',historyPanel.id);resize.setAttribute('aria-orientation','vertical');
    resize.title='拖拽会话记录与对话之间的分隔线调整宽度，双击恢复默认；方向键微调';
    host.append(resize);
    const defaultWidth=320, minimum=220, key='paperloom.reading.history-width';
    let preferred=defaultWidth;
    try {const saved=Number(localStorage.getItem(key));if(Number.isFinite(saved) && saved>0)preferred=saved;}catch{}
    function maximum(){return Math.max(0,Math.min(host.clientWidth*.55,host.clientWidth-360));}
    function size(value,remember=false) {
      const max=maximum(), min=Math.min(minimum,max);
      const width=Math.max(min,Math.min(max,value));
      host.style.setProperty('--reading-history-width',width+'px');
      resize.setAttribute('aria-valuemin',Math.round(min));resize.setAttribute('aria-valuemax',Math.round(max));resize.setAttribute('aria-valuenow',Math.round(width));
      if(remember){preferred=width;try{localStorage.setItem(key,String(width));}catch{}}
    }
    size(preferred);
    new ResizeObserver(()=>size(preferred)).observe(host);
    resize.onpointerdown=event=>{
      if(event.button!==0)return;
      event.preventDefault();resize.setPointerCapture(event.pointerId);
      const x=event.clientX,width=historyPanel.offsetWidth,scale=host.getBoundingClientRect().width/host.offsetWidth;
      document.body.classList.add('reading-resizing');
      resize.onpointermove=e=>size(width+(e.clientX-x)/scale,true);
    };
    resize.onpointerup=event=>{if(resize.hasPointerCapture(event.pointerId))resize.releasePointerCapture(event.pointerId);};
    resize.onlostpointercapture=()=>{resize.onpointermove=null;document.body.classList.remove('reading-resizing');};
    resize.onkeydown=event=>{
      if(!['ArrowLeft','ArrowRight','Home','End'].includes(event.key))return;
      event.preventDefault();
      size(event.key==='Home'?minimum:event.key==='End'?maximum():historyPanel.offsetWidth+(event.key==='ArrowRight'?20:-20),true);
    };
    resize.ondblclick=()=>size(defaultWidth,true);
  }
  let sessionWatch=null, pageSuspended=false;
  function stopWatching() {
    if(!sessionWatch)return;
    clearTimeout(sessionWatch.timer);sessionWatch.controller?.abort();sessionWatch=null;
  }
  function watchSession(immediate=false) {
    // HTTP/1.1 tabs share six connections. A permanent SSE per report starves
    // navigation and API calls, even when its reading dock is never opened.
    if(pageSuspended || document.hidden || host.hidden || !session){stopWatching();return;}
    if(sessionWatch?.sid===session.id && sessionWatch.ticket===generation && !immediate)return;
    stopWatching();
    const watch={sid:session.id,ticket:generation,timer:null,controller:null};sessionWatch=watch;
    const current=()=>sessionWatch===watch && session?.id===watch.sid && generation===watch.ticket;
    const delay=()=>session?.messages.some(m=>['queued','running'].includes(m.status)) ? 1000 : 5000;
    async function poll() {
      if(!current())return;
      watch.controller=new AbortController();
      const timeout=setTimeout(()=>watch.controller.abort(),10000);
      try {
        const revision=session.view_revision;
        const query=revision ? '?view_revision='+encodeURIComponent(revision) : '';
        const value=await api('/sessions/'+watch.sid+query,'GET',undefined,watch.controller.signal);
        if(current()) {
          if(!value.answer_update)render(value);
          else if(session.view_revision===value.view_revision && session.messages.at(-1)?.id===value.answer_update.id){
            render({...session, updated_at:value.updated_at,
              messages:[...session.messages.slice(0,-1),value.answer_update]},true);
          }
        }
      } catch(e) {
        if(current()) {
          if(e.status===404){forgetSession(watch.sid);return;}
          status.textContent='连接暂时中断，正在恢复实时更新…';
        }
      } finally {
        clearTimeout(timeout);
        if(current())watch.timer=setTimeout(poll,delay());
      }
    }
    watch.timer=setTimeout(poll,immediate ? 0 : delay());
  }
  // Remember explicit choices; active traces open automatically until the reader folds them.
  const traceChoices = new Map();
  function disclosure(key, label, className, initial=false) {
    const details=document.createElement('details');
    details.className=className;
    details.open=traceChoices.get(key) ?? initial;
    const summary=textNode('summary',label);
    summary.onclick=()=>traceChoices.set(key,!details.open);
    details.append(summary);
    return details;
  }

  function sourceLink(title,url) {
    const link=textNode('a',title || url);
    try {
      const target=new URL(url);
      if(['https:','http:'].includes(target.protocol)) {
        link.href=target.href;link.target='_blank';link.rel='noopener noreferrer';
      }
    } catch {}
    return link;
  }

  function renderTrace(message) {
    const steps=message.steps || [];
    const live=['queued','running'].includes(message.status);
    const key=message.id+':trace';
    const trace=disclosure(key,'查阅过程','reading-trace',live);
    const heading=trace.firstElementChild;
    const pending=steps.findLast(step=>step.status==='running');
    const counts=[];
    if(steps.length)counts.push(steps.length+' 次调用');
    if(message.citations?.length)counts.push(message.citations.length+' 处引用');
    if(message.material?.total_pages) {
      const m=message.material;
      counts.push((m.paper_id ? m.paper_id+' · ' : '')+(m.read_pages?.length || 0)+'/'+m.total_pages+' 页');
    }
    if(live && pending)counts.unshift(pending.label);
    if(counts.length)heading.append(textNode('span',counts.join(' · '),'reading-trace-count'));
    const states={running:'进行中',completed:'完成',failed:'失败'};
    for(const [index,step] of steps.entries()) {
      const empty=step.status==='completed' && (step.empty || step.summary==='找到 0 处匹配');
      const row=textNode('div','','reading-step '+(empty ? 'empty' : step.status));
      const state=empty ? '无结果'
        : step.status==='running' && !live ? '未完成' : states[step.status] || '';
      row.append(textNode('span',state,'reading-step-state'));
      const content=textNode('div','','reading-step-content');
      const label=step.paper_id && step.label.startsWith(step.paper_id+' · ')
        ? step.label.slice(step.paper_id.length+3) : step.label;
      content.append(textNode('strong',label));
      const note=[step.paper_id,step.source_title,step.summary].filter(Boolean).join(' · ');
      if(note)content.append(textNode('small',note));
      if(step.candidates?.length) {
        const candidates=disclosure(key+':candidates:'+index,'候选来源 · '+step.candidates.length+' 条','reading-candidates');
        for(const item of step.candidates) {
          const link=sourceLink(item.title,item.url);
          candidates.append(link);
        }
        content.append(candidates);
      }
      if(step.fragments?.length) {
        const pieces=disclosure(key+':'+index,'查看片段 · '+step.fragments.length+' 段','reading-fragments');
        for(const f of step.fragments) {
          const excerpt=textNode('blockquote','');
          if(f.page || f.location)excerpt.append(textNode('small',f.page ? '第 '+f.page+' 页' : f.location));
          excerpt.append(document.createTextNode(f.text));
          pieces.append(excerpt);
        }
        content.append(pieces);
      }
      row.append(content);trace.append(row);
    }
    const external=(message.citations || []).filter(item=>item.kind==='external');
    if(external.length) {
      const sources=disclosure(key+':sources','本轮引用的外部来源 · '+external.length+' 处','reading-source-excerpts');
      for(const item of external) {
        const excerpt=textNode('blockquote','');
        const link=sourceLink(item.title,item.url);
        const when=new Date(item.accessed_at);
        const date=Number.isNaN(when.getTime()) ? '' : '查阅于 '+when.toLocaleString();
        excerpt.append(link,textNode('small',[item.location,date].filter(Boolean).join(' · ')),document.createTextNode(item.quote));
        sources.append(excerpt);
      }
      trace.append(sources);
    }
    if(message.context) {
      const c=message.context;
      const stats=disclosure(key+':stats','调用统计','reading-trace-stats');
      stats.append(textNode('small',[
        '上下文 '+c.messages+' 条', Number(c.characters).toLocaleString()+' 字符',
        '图片 '+c.images+' 张','工具 '+Math.max(steps.length,c.tools_used)+'/'+c.tools_limit,
        c.summarized ? '含历史摘要' : ''
      ].filter(Boolean).join(' · ')));
      trace.append(stats);
    }
    if (!live && !message.reasoning)
      trace.append(textNode('small','本轮接口未返回思考内容。可在阅读设置中检查思考强度。'));
    return trace;
  }

  function render(value, answerOnly=false) {
    if(session?.id===value.id && session.updated_at && value.updated_at && value.updated_at < session.updated_at)return;
    session = value;watchSession();
    view.renderPaper(value);
    if(!reportHistory)renderReferences(value);
    const active = value.messages.some(m => ['queued', 'running'].includes(m.status));
    compose.querySelector('[type=submit]').disabled = active || busy || !!value.archived || (!reportHistory && !!value.references?.some(r=>r.missing));
    input.disabled=!!value.archived;
    if(value.archived)status.textContent='回退前归档 · 只读，可从历史记录查看完整内容';
    $('[data-action=stop]').disabled = !active;
    $('[data-action=stop]').hidden = !active;
    compose.querySelector('[type=submit]').hidden = active;
    const last = value.messages.at(-1);
    $('[data-action=retry]').disabled = !last || !['failed', 'stopped', 'interrupted'].includes(last.status);
    $('[data-action=retry]').hidden = $('[data-action=retry]').disabled;
    view.setSessionActions(!!session);
    const stamp = answerOnly ? null : JSON.stringify([value.messages,value.references]);
    status.classList.remove('reading-error');
    status.textContent = value.archived ? '回退前归档 · 只读' : active ? (last?.detail || '正在准备回答…') : '';
    if (!reportHistory && value.references?.some(r=>r.missing)) status.textContent = '引用报告已缺失，请移除失效引用或恢复对应版本报告。';
    if (!answerOnly && stamp === lastRender) return;
    status.classList.toggle('is-active', active);
    lastRender = stamp;
    const nearEnd = messages.scrollHeight - messages.scrollTop - messages.clientHeight < 100;
    const oldNodes=new Map([...messages.querySelectorAll(':scope > .reading-message')].map(node=>[node.dataset.messageId,node]));
    messages.querySelector('.reading-welcome')?.remove();
    if(!answerOnly) {
      const valid=new Set(value.messages.map(m=>m.id));
      for(const [id,node] of oldNodes)if(!valid.has(id))node.remove();
    }
    if(!value.messages.length) showWelcome();
    for (const message of answerOnly ? [last] : value.messages) {
      const old=oldNodes.get(message.id),stamp=JSON.stringify(message);
      if(old?.dataset.stamp===stamp)continue;
      const box = textNode('div', '', 'reading-message ' + message.role);box.dataset.messageId=message.id;box.dataset.stamp=stamp;
      const meta = textNode('div', '', 'reading-message-meta');
      meta.append(textNode('span', message.role === 'user' ? 'YOU' : 'AI', 'reading-role'));
      if(message.role === 'assistant') meta.append(textNode('span', labels[message.status] || '', 'reading-message-state'));
      box.append(meta);
      if (!reportHistory && message.references?.length) box.append(textNode('small', '本轮引用：' + message.references.map(r=>r.paper.title + ' · v' + r.paper.version).join('；')));
      if(message.role === 'assistant' && (message.steps?.length || message.material || message.context)) {
        box.append(renderTrace(message));
      }
      if(message.role === 'assistant' && message.reasoning) {
        const thinking=document.createElement('details');thinking.className='reading-reasoning';
        thinking.open=['running','queued'].includes(message.status) || expanded.has(message.id+':reasoning');
        const content=document.createElement('div');
        for(const paragraph of message.reasoning.trim().split(/\n\s*\n/)) {
          if(paragraph.trim())content.append(textNode('p',paragraph.trim()));
        }
        thinking.append(textNode('summary','思考过程 · 最近一次模型返回'),content);
        thinking.ontoggle=()=>{if(thinking.open)expanded.add(message.id+':reasoning');else expanded.delete(message.id+':reasoning');};box.append(thinking);
      }
      if (message.selection) box.append(textNode('blockquote', message.selection + (message.report?.missing ? '（来源报告已删除）' : '')));
      const body = document.createElement('div');body.className='reading-message-content';
      if (message.role === 'assistant' && message.html) {
        body.innerHTML = message.html; // server-sanitized Markdown only
        decorateCodeBlocks(body);
      } else body.textContent = message.text;
      box.append(body);
      if(message.role === 'user') {
        const actions=textNode('div','','reading-answer-actions');
        const copy=iconButton('复制问题','copy');
        copy.onclick=()=>navigator.clipboard.writeText(message.text).then(()=>{copy.title='已复制';}).catch(()=>error(new Error('无法访问剪贴板，请手动选择文字复制')));
        actions.append(copy);box.append(actions);
      }
      if(message.role === 'assistant' && ['failed','stopped','interrupted'].includes(message.status))box.append(textNode('div',message.detail || labels[message.status],'reading-failure'));
      if(message.role === 'assistant' && !message.text && ['running','queued'].includes(message.status))box.append(textNode('div','正在查阅并整理回答…','reading-thinking'));
      if(message.role === 'assistant') {
        const actions=textNode('div','','reading-answer-actions'); const copy=iconButton('复制回答','copy');
        actions.style.flexWrap='wrap';
        copy.onclick=()=>navigator.clipboard.writeText(message.text).then(()=>{copy.title='已复制';}).catch(()=>error(new Error('无法访问剪贴板，请手动选择文字复制')));
        const back=iconButton('回退到本轮提问之前','undo');back.disabled=active || !!value.archived;
        back.onclick=async()=>{
          if(busy || !confirm('回退到本轮提问之前？当前完整对话将归档保留，原问题恢复到输入框。'))return;
          const operation=currentOperation();
          busy=true;render(session);
          try {
            const result=await api('/sessions/'+operation.sid+'/rollback','POST',{message_id:message.id});
            const draft=result.draft, row=result.session;
            if(deletedSessions.has(row.id))return;
            rollbackDrafts.set(row.id,{text:draft.text,selection:draft.selection,report:draft.report?.id || '',images:draft.images,web_enabled:draft.web_enabled ?? false});
            if(!row.messages.length)draftHistory.set(row.id,{...row,messages:[],message_count:0});
            const stayed=operation.current();
            if(stayed) {busy=false;generation++;lastRender='';render(row);}
            if(session?.id===row.id){
              if(!input.value && !selection && !pictures.length)useRollback();
              updateDraftActions();
              if(!stayed)await refresh();
            }
            if(!history.hidden)await historyController.refresh();
          }catch(e){
            if(operation.current()){busy=false;render(session);error(e);}
          }
        };
        copy.disabled = !message.text;
        actions.append(copy,back,textNode('span',message.model || ''));
        if(Number.isFinite(message.elapsed_seconds)) {
          const elapsed=textNode('span','','reading-elapsed');
          elapsed.style.whiteSpace='nowrap';
          elapsed.dataset.elapsed=message.elapsed_seconds;
          elapsed.dataset.received=Date.now();
          elapsed.dataset.running=String(message.status === 'running');
          elapsed.title='从开始执行到结束的时间（不含排队）';
          actions.append(elapsed);
        }
        box.append(actions);
      }
      for (const data of message.images || []) {const img = document.createElement('img'); img.src = data; img.alt = '本条问题图片'; box.append(img);}
      if(old){
        const before=old.querySelector('.reading-message-content'),after=box.querySelector('.reading-message-content');
        if(before && after){patchContent(before,after);after.replaceWith(before);}
        old.dataset.stamp=stamp;old.replaceChildren(...box.childNodes);
      }else messages.append(box);
    }
    updateElapsed();
    if (nearEnd) messages.scrollTop = messages.scrollHeight;
  }
  // Keep existing paragraphs and text nodes while appending streamed text.
  function patchContent(target, source) {
    if(target.isEqualNode(source))return;
    if(target.nodeType!==Node.ELEMENT_NODE){target.nodeValue=source.nodeValue;return;}
    // KaTeX retains the original TeX in its MathML annotation. Keep the rendered
    // subtree across streaming updates when the underlying formula is unchanged.
    if(source.matches('.math-inline,.math-block') && target.className===source.className &&
       target.querySelector('annotation[encoding="application/x-tex"]')?.textContent===source.textContent)return;
    for(const attr of [...target.attributes])if(!source.hasAttribute(attr.name))target.removeAttribute(attr.name);
    for(const attr of source.attributes)if(target.getAttribute(attr.name)!==attr.value)target.setAttribute(attr.name,attr.value);
    [...source.childNodes].forEach((node,index)=>{
      const old=target.childNodes[index];
      if(!old)target.append(node.cloneNode(true));
      else if(old.nodeType!==node.nodeType || old.nodeName!==node.nodeName)old.replaceWith(node.cloneNode(true));
      else patchContent(old,node);
    });
    while(target.childNodes.length>source.childNodes.length)target.lastChild.remove();
  }
  function showWelcome() {
    view.showWelcome(prompt=>{input.value=prompt;input.oninput();input.focus();},!!session?.references?.length);
  }
  async function refresh() {
    if (!session) return;
    const operation=currentOperation();
    try {
      const value=await api('/sessions/'+operation.sid);
      if(operation.current())render(value);
    } catch(e) {
      if(operation.current())throw e;
    }
  }
  function start(fresh = false) {
    if(!fresh && starting?.ticket===generation)return starting.promise;
    const promise=prepareSession(fresh);
    const operation={ticket:generation,promise};starting=operation;
    promise.finally(()=>{if(starting===operation)starting=null;}).catch(()=>{});
    return promise;
  }
  async function prepareSession(fresh) {
    if (reportHistory && !currentAid) {historyController.showAll(); setHistory(true); messages.replaceChildren();showWelcome();return;}
    busy = true;
    retryFresh=fresh;
    const ticket = ++generation;
    $('[data-action=retry-start]').hidden=true;
    compose.querySelector('[type=submit]').disabled=true;
    if(!reportHistory)$('[data-action=add-references]').disabled=true;
    status.textContent = currentAid || currentReport ? '正在确认论文版本…' : '正在准备阅读会话…';
    try {
      const value = await api('/sessions', 'POST', {arxiv_id: currentAid, report_id: currentReport, new: fresh,
        origin: host.dataset.origin || '', source_date: host.dataset.sourceDate || '', mode: reportHistory ? 'report' : 'workspace'});
      if (ticket !== generation) return;
      // Creation returns stored data; presentation adds validated references and HTML.
      const presented = await api('/sessions/' + value.id);
      if(ticket !== generation)return;
      render(presented);
      if(!history.hidden)historyController.refresh().catch(error);
      // Keep a question drafted before version resolution.
      if (!input.value && !selection && !pictures.length) restoreDraft(reportHistory ? currentReport : null);
      return presented;
    } catch(e) {
      if(ticket !== generation)return;
      $('[data-action=retry-start]').hidden=false;
      throw e;
    } finally {
      if(ticket === generation){busy=false;if(session)render(session);else if(!reportHistory)$('[data-action=add-references]').disabled=false;}
    }
  }
  $('[data-action=retry-start]').onclick=()=>start(retryFresh).catch(error);
  $('[data-action=history]').onclick = () => setHistory(history.hidden);
  $('[data-action=new]').onclick = () => {
    saveDraft();if(!reportHistory){currentAid='';currentReport='';}
    session=null;updateDraftActions();lastRender='';watchSession();view.setSessionActions(false);
    messages.replaceChildren();showWelcome();input.value='';input.disabled=false;
    selection='';pictures=[];requestToken=null;showSelection();showPictures();start(true).catch(error);
  };
  function clearDeletedSession() {
    generation++;busy=false;session=null;updateDraftActions();watchSession();input.value='';input.disabled=false;selection='';pictures=[];requestToken=null;
    showSelection();showPictures();messages.replaceChildren();showWelcome();lastRender='';status.textContent='会话已删除';
    if(!reportHistory){currentAid='';currentReport='';renderReferences({references:[],messages:[]});compose.querySelector('[type=submit]').disabled=true;}
    view.setSessionActions(false);
    setHistory(true);
  }
  view.bindSessionActions(()=>session && historyController.rename(session),()=>session && historyController.remove(session));
  $('[data-action=stop]').onclick = async () => {
    if(!session)return;
    const operation=currentOperation();
    try {await api('/sessions/'+operation.sid+'/stop','POST',{});}
    catch(e){
      if(session?.id===operation.sid){
        try {await refresh();} catch { /* polling will retry */ }
        if(operation.current())error(new Error('未能确认是否停止：'+e.message));
      }
      return;
    }
    if(session?.id===operation.sid)refresh().catch(e=>{if(operation.current())error(e);});
  };
  async function send(payload, preserveDraft = false) {
    if(busy)return;
    const operation=currentOperation();
    const submitted=composedDraft();
    busy=true; compose.querySelector('[type=submit]').disabled=true;
    try {
      await api('/sessions/'+operation.sid+'/messages','POST',payload);
      draftHistory.delete(operation.sid);
      if(!preserveDraft)clearSentDraft(operation.sid,submitted);
      if(!operation.current()){
        if(session?.id===operation.sid){updateDraftActions();await refresh();}
        return;
      }
      updateDraftActions();
      requestToken=null; await refresh();
      if(!history.hidden)await historyController.refresh();
    } catch(e) {
      if(operation.current())throw e;
    } finally {if(operation.current()){busy=false;render(session);}}
  }
  compose.onsubmit = async event => {
    event.preventDefault(); if(!input.value.trim())return;
    try {if(!session && !await start())return; requestToken ||= crypto.randomUUID();
      await send({text:input.value,web_enabled:webToggle.getAttribute('aria-pressed')==='true',request_id:requestToken,selection,report_id:currentReport,images:pictures});}catch(e){error(e);}
  };
  $('[data-action=retry]').onclick = () => {
    const user = session?.messages.filter(m=>m.role==='user').at(-1); if(!user)return;
    send({text:user.text, selection:user.selection, report_id:user.report?.id || '', images:user.images || [],
      request_id:crypto.randomUUID(),retry_of:user.id}, true).catch(error);
  };
  function showPictures() {
    const area=$('.reading-previews'); area.replaceChildren();
    pictures.forEach((data,index)=>{const wrap=document.createElement('div'); const img=document.createElement('img'); img.src=data; img.alt='待发送图片'; const remove=textNode('button','移除图片'); remove.type='button'; remove.onclick=()=>{pictures.splice(index,1); requestToken = null; showPictures(); saveDraft();}; wrap.append(img,remove); area.append(wrap);});
  }
  async function addFiles(files) {
    const ticket = generation, sid = session?.id;
    let added = false;
    for(const file of files){
      if(!file)continue;
      if(!['image/png','image/jpeg','image/webp'].includes(file.type))throw new Error('只支持 PNG、JPEG、WebP');
      if(file.size>5*1024*1024 || pictures.length>=4)throw new Error('最多四张图片，每张不超过 5 MiB');
      const data=await new Promise((resolve,reject)=>{const reader=new FileReader();reader.onload=()=>resolve(reader.result);reader.onerror=reject;reader.readAsDataURL(file);});
      if(ticket !== generation || session?.id !== sid)return;
      pictures=[...pictures,data];
      added = true;
    } if (added) { requestToken = null; saveDraft(); } showPictures();
  }
  compose.querySelector('[type=file]').onchange=event=>{const inputEl=event.target; addFiles(inputEl.files).catch(error).finally(()=>{inputEl.value='';});};
  input.addEventListener('paste',event=>{const files=[...(event.clipboardData?.items || [])].filter(i=>i.kind==='file').map(i=>i.getAsFile()).filter(Boolean); if(files.length){event.preventDefault();addFiles(files).catch(error);}});
  let modelLabelRevision=0;
  function showModelLabel(value) {
    $('.reading-model-label').textContent=value.effective_model ?? value.model;
    $('.reading-model-label').title='阅读模型设置';
  }
  settingsForm.onsubmit=async event=>{
    event.preventDefault();const form=new FormData(settingsForm);const body=Object.fromEntries(form);
    for(const key of ['independent','images','clear_key'])body[key]=form.has(key);
    for(const key of ['max_tools','max_tokens'])body[key]=Number(body[key]);
    ++modelLabelRevision;
    try{const saved=await api('/settings','PUT',body);++modelLabelRevision;settingsForm.elements.api_key.value='';showModelLabel(saved);settingsDialog.close();status.textContent='阅读设置已保存，应用于下一轮回答';}catch(e){error(e);}
  };
  restoreDraft();
  showWelcome();
  compose.querySelector('[type=submit]').disabled=true;
  if(!papers && innerWidth >= 850)setHistory(true);
  start().catch(error);
  let settingsLoaded=false, settingsLoading=false;
  async function loadSettings() {
    if(settingsLoading)return;
    settingsLoading=true;
    for(const field of settingsForm.elements)field.disabled=true;
    try {
      const value=await api('/settings');
      showModelLabel(value);
      for(const [key,item] of Object.entries(value)){const field=settingsForm.elements.namedItem(key);if(field){if(field.type==='checkbox')field.checked=item;else field.value=item;}}
      settingsLoaded=true;
      for(const field of settingsForm.elements)field.disabled=false;
    } catch(e) {
      $('.reading-model-label').textContent='模型设置暂不可用 · 点击重试';
      $('.reading-model-label').title=e.message;
      for(const field of settingsForm.elements)field.disabled=false;
    } finally {settingsLoading=false;}
  }
  async function refreshModelLabel() {
    if(!settingsLoaded || document.hidden || pageSuspended)return;
    const revision=++modelLabelRevision;
    try {
      const value=await api('/settings');
      if(revision===modelLabelRevision)showModelLabel(value);
    } catch(e) { /* Keep the last label if a background refresh is unavailable. */ }
  }
  $('[data-action=settings]').onclick = $('[data-action=model]').onclick = () => {settingsDialog.showModal();if(!settingsLoaded)loadSettings();else refreshModelLabel();};
  loadSettings();
  window.addEventListener('focus',refreshModelLabel);
  document.addEventListener('visibilitychange',()=>{watchSession(true);refreshModelLabel();});
  window.addEventListener('pagehide',()=>{pageSuspended=true;stopWatching();});
  window.addEventListener('pageshow',e=>{if(e.persisted){pageSuspended=false;watchSession(true);refreshModelLabel();}});
  // An editor opening is a transaction: draft selection is committed only on Save.
  function createReferenceEditor({dialog, getContext, loadCatalog, save}) {
    const find=selector=>dialog.querySelector(selector);
    const search=find('input[type=search]'), list=find('.reading-reference-options');
    const all=find('[data-action=select-all-references]'), submit=find('[type=submit]');
    let draft=null, revision=0;
    function visibleChoices() {
      const query=search.value.trim().toLocaleLowerCase();
      return draft.catalog.filter(ref=>(ref.paper.title+' '+ref.paper.arxiv_id).toLocaleLowerCase().includes(query));
    }
    function selectable(ref) {return !ref.missing || draft.initial.has(ref.report_id);}
    function current(token) {return draft && token===revision && dialog.open;}
    function update() {
      if(!draft)return;
      const choices=visibleChoices().filter(selectable);
      const checked=choices.filter(ref=>draft.selected.has(ref.report_id)).length;
      const locked=draft.loading || draft.saving || !!draft.loadError;
      all.disabled=locked || !choices.length;
      all.checked=choices.length>0 && checked===choices.length;
      all.indeterminate=checked>0 && checked<choices.length;
      search.disabled=draft.saving;
      list.querySelectorAll('input').forEach(check=>{check.disabled=locked || check.dataset.selectable!=='true';check.checked=draft.selected.has(check.value);});
      find('.reading-reference-selection-count').textContent=`已选 ${draft.selected.size} 篇`;
      const changed=draft.initial.size!==draft.selected.size || [...draft.initial].some(id=>!draft.selected.has(id));
      submit.textContent=draft.initial.size ? '保存引用' : '加入所选';submit.disabled=locked || !changed;
    }
    function draw() {
      list.replaceChildren();
      if(draft.loading){list.textContent='正在加载报告库…';update();return;}
      for(const ref of visibleChoices()) {
        const row=textNode('label','','reading-reference-option');
        const check=document.createElement('input');check.type='checkbox';check.value=ref.report_id;
        check.dataset.selectable=String(selectable(ref));
        check.onchange=()=>{if(check.checked)draft.selected.add(ref.report_id);else draft.selected.delete(ref.report_id);update();};
        const body=textNode('span','');body.append(textNode('strong',ref.paper.title),textNode('small',`${ref.paper.arxiv_id} · v${ref.paper.version}${draft.initial.has(ref.report_id) ? ' · 已引用' : ref.missing ? ' · 报告不可读' : ''}`));
        row.append(check,body);list.append(row);
      }
      if(!list.childElementCount && !draft.loadError)list.append(textNode('p',search.value.trim() ? '没有匹配的报告论文' : '报告库中暂无可引用论文，请先生成报告。'));
      update();
    }
    find('[data-action=close-references]').onclick=()=>dialog.close();
    dialog.addEventListener('close',()=>{if(!dialog.open){revision++;draft=null;}});
    all.onchange=()=>{
      if(!draft || all.disabled)return;
      for(const ref of visibleChoices().filter(selectable)) {
        if(all.checked)draft.selected.add(ref.report_id);else draft.selected.delete(ref.report_id);
      }
      update();
    };
    search.oninput=()=>{if(draft)draw();};
    find('form').onsubmit=async event=>{
      event.preventDefault();
      if(!draft || submit.disabled)return;
      if(draft.ticket!==getContext().ticket){dialog.close();return;}
      const token=revision, selected=[...draft.selected];draft.saving=true;update();
      find('.reading-reference-error').textContent='';
      try {await save(selected);if(current(token))dialog.close();}
      catch(e){if(current(token))find('.reading-reference-error').textContent=e.message;}
      finally {if(current(token)){draft.saving=false;update();}}
    };
    return {
      async open() {
        const token=++revision, context=getContext();
        const references=context.references.slice();
        draft={ticket:context.ticket,catalog:[],initial:new Set(references.map(ref=>ref.report_id)),
          selected:new Set(references.map(ref=>ref.report_id)),loading:true,saving:false,loadError:false};
        search.value='';find('.reading-reference-error').textContent='';
        draw();dialog.showModal();
        try {
          const reports=await loadCatalog();
          if(!current(token))return;
          if(draft.ticket!==getContext().ticket){dialog.close();return;}
          const pinned=new Set(references.map(ref=>ref.paper.arxiv_id));
          draft.catalog=[...references,...reports.filter(ref=>!pinned.has(ref.paper.arxiv_id))];
        }catch(e){if(current(token)){draft.loadError=true;find('.reading-reference-error').textContent=e.message;}}
        finally {if(current(token)){draft.loading=false;draw();}}
      },
    };
  }

  // History owns result ordering and selection, and reports conversation actions outward.
  function createConversationHistory({host, view, reportHistory, api, getContext, onOpen, onDeleted, onRenamed, error}) {
    const $=selector=>host.querySelector(selector), history=$('.reading-history');
    let historyRequest = 0, historyScope = 'current', historyLoading = false;
    let batchMode = false, deletingHistory = false, visibleHistory = [];
    const selectedHistory = new Set();
    history.querySelector('.reading-history-filters').insertAdjacentHTML('afterend', '<div class="reading-history-batch"><button type="button" data-action="batch-history">批量删除</button><div class="reading-history-selection" hidden><label><input type="checkbox" data-action="select-history">全选</label><span class="reading-history-selected-count"></span><button type="button" data-action="delete-history">删除所选</button></div><p class="reading-history-batch-status" role="status"></p></div>');
    function updateHistorySelection() {
      const {currentAid}=getContext();
      history.classList.toggle('is-selecting', batchMode);
      $('[data-action=batch-history]').textContent = batchMode ? '取消' : '批量删除';
      $('[data-action=batch-history]').disabled = deletingHistory;
      $('.reading-history-selection').hidden = !batchMode;
      $('.reading-history-selected-count').textContent = `已选 ${selectedHistory.size} 项`;
      const all = $('[data-action=select-history]');
      all.checked = visibleHistory.length > 0 && visibleHistory.every(row=>selectedHistory.has(row.id));
      all.indeterminate = selectedHistory.size > 0 && !all.checked;
      all.disabled = deletingHistory || historyLoading || !visibleHistory.length;
      $('[data-action=delete-history]').disabled = deletingHistory || historyLoading || !selectedHistory.size;
      history.querySelectorAll('.reading-history-check').forEach(check=>{check.checked=selectedHistory.has(check.value);check.disabled=deletingHistory || historyLoading;});
      history.querySelectorAll('input[type=search],[data-scope]').forEach(el=>{el.disabled=deletingHistory || (el.dataset.scope==='current' && !currentAid);});
      history.querySelectorAll('.reading-history-actions button,.reading-history-open').forEach(el=>{el.disabled=deletingHistory || historyLoading;});
    }
    $('[data-action=batch-history]').onclick = () => {batchMode=!batchMode;selectedHistory.clear();$('.reading-history-batch-status').textContent='';updateHistorySelection();};
    $('[data-action=select-history]').onchange = event => {selectedHistory.clear();if(event.target.checked)visibleHistory.forEach(row=>selectedHistory.add(row.id));updateHistorySelection();};
    $('[data-action=delete-history]').onclick = async () => {
      const ids = [...selectedHistory];
      if(deletingHistory || historyLoading || !ids.length || !confirm(`确定删除所选 ${ids.length} 个会话及其专属图片？正在生成的回答会停止，此操作无法撤销。`))return;
      deletingHistory=true;updateHistorySelection();
      let deleted=0, failure='';
      $('.reading-history-batch-status').textContent='正在删除…';
      for(const id of ids) {
        try {await api('/sessions/'+id,'DELETE');selectedHistory.delete(id);deleted++;onDeleted(id);}
        catch(e){failure=e.message;}
      }
      deletingHistory=false;
      if(!selectedHistory.size)batchMode=false;
      try {await listHistory();}catch(e){failure=e.message;}
      updateHistorySelection();
      $('.reading-history-batch-status').textContent=`已删除 ${deleted} 个会话。`+(failure ? `部分操作失败：${failure}。可重试未删除的会话。` : '');
    };

    async function listHistory() {
      const {session,currentAid}=getContext();
      const request = ++historyRequest;
      historyLoading=true;updateHistorySelection();
      const list=$('.reading-history-list');
      list.setAttribute('aria-busy','true');
      if(!visibleHistory.length)list.replaceChildren(textNode('p','正在加载会话记录…','reading-history-empty'));
      const aid = reportHistory && historyScope === 'current' ? currentAid : '';
      const q = history.querySelector('input[type=search]').value;
      history.querySelectorAll('[data-scope]').forEach(button => {
        button.setAttribute('aria-pressed', String(button.dataset.scope === historyScope));
        button.disabled = button.dataset.scope === 'current' && !currentAid;
      });
      const context = $('.reading-history-context');
      if (context) {context.textContent = session?.paper?.title || currentAid; context.title = context.textContent;}

      let rows;
      try {rows=await api('/sessions?' + new URLSearchParams({arxiv_id: aid, q, mode:reportHistory ? 'report' : ''}));}
      catch(e){
        if(request===historyRequest){
          historyLoading=false;visibleHistory=[];selectedHistory.clear();updateHistorySelection();
          const retry=textNode('button','重试加载历史');retry.type='button';retry.onclick=()=>listHistory().catch(error);
          list.replaceChildren(textNode('p',e.message,'reading-history-empty'),retry);
          list.setAttribute('aria-busy','false');
        }
        return;
      }
      if(request !== historyRequest)return;
      historyLoading=false;
      list.setAttribute('aria-busy','false');
      for(const row of getContext().draftHistory.values()){
        if(rows.some(item=>item.id===row.id) || (reportHistory && row.mode!=='report'))continue;
        if(aid && !(row.references || []).some(ref=>ref.paper.arxiv_id===aid.replace(/v\d+$/i,'')))continue;
        if(q && !row.title.toLowerCase().includes(q.toLowerCase()))continue;
        rows.unshift(row);
      }
      const activeId=getContext().session?.id;
      view.renderHistorySummary(historyScope, rows.length, q);
      visibleHistory = rows;
      const available = new Set(rows.map(row=>row.id));
      for(const id of selectedHistory)if(!available.has(id))selectedHistory.delete(id);
      list.replaceChildren();
      for (const row of rows) {
        const item = textNode('div', '', 'reading-history-row');
        item.classList.toggle('selected', row.id === activeId);
        const {button,rename,remove}=view.historyCard(row);
        if(row.id===activeId)button.setAttribute('aria-current','true');
        button.onclick=()=>onOpen(row).catch(error);
        const actions = textNode('div', '', 'reading-history-actions');
        rename.onclick = () => renameSession(row); remove.onclick = () => deleteSession(row);
        const check = document.createElement('input');check.type='checkbox';check.className='reading-history-check';check.value=row.id;
        check.setAttribute('aria-label','选择会话：'+row.title);
        check.onchange=()=>{if(check.checked)selectedHistory.add(row.id);else selectedHistory.delete(row.id);updateHistorySelection();};
        actions.append(rename, remove); item.append(check, button, actions); list.append(item);
      }
      updateHistorySelection();
      if(!rows.length) list.append(textNode('p', q.trim() ? '没有找到匹配的会话，试试其他关键词。' : '还没有会话，返回对话开始提问吧。', 'reading-history-empty'));
    }
    history.querySelectorAll('[data-scope]').forEach(button => {
      button.onclick = () => {selectedHistory.clear(); historyScope = button.dataset.scope; listHistory().catch(error);};
    });
    history.querySelector('input[type=search]').oninput = () => {selectedHistory.clear();listHistory().catch(error);};
    async function renameSession(row) {
      const title=prompt('会话标题',row.title);
      if(!title?.trim())return;
      try {await api('/sessions/'+row.id,'PATCH',{title:title.trim()});await onRenamed(row.id);await listHistory();}catch(e){error(e);}
    }
    async function deleteSession(row) {
      if(!confirm('删除会话“'+row.title+'”及其专属图片？正在生成的回答也会停止。'))return;
      try {
        await api('/sessions/'+row.id,'DELETE');
        onDeleted(row.id);
        await listHistory();
      }catch(e){error(e);}
    }
    return {refresh:listHistory, rename:renameSession, remove:deleteSession,
      showAll(){historyScope='all';selectedHistory.clear();}};
  }

  // Reading view module: presentation varies here; session execution stays in the caller.
  // Fixed application markup only. Paper titles and message text use textContent.
  function createReadingView(host, mode) {
    const adapters = {
      report: {
        menu: `<details class="reading-menu"><summary aria-label="会话操作" title="会话操作">•••</summary><div><button type="button" data-action="rename">重命名会话</button><button type="button" data-action="delete">删除会话</button></div></details>`,
        paper: `<div class="reading-paper" title="当前论文">选择一篇论文，开始阅读</div>`,
        scope: `<div class="reading-history-scope" role="group" aria-label="历史范围"><button type="button" data-scope="all" aria-pressed="false">全部</button><button type="button" data-scope="current" aria-pressed="true">当前论文</button><span class="reading-history-context"></span></div>`,
        summary: `<div class="reading-history-summary" aria-live="polite"></div>`,
        historyHeading: `<strong>历史记录</strong><button type="button" data-action="close-history">返回对话</button>`,
        historyFooter: ``,
        composeTools: `<div class="reading-suggestions"><button type="button" data-prompt="请查阅原文，按研究问题、核心方法、实验结果和局限总结这篇论文，并给出原文依据。">总结论文</button><button type="button" data-prompt="请查阅论文的方法与实验部分，梳理最值得关注的内容，并解释关键概念，提供原文依据。">论文重点</button><button type="button" data-action="explain">解释选区</button></div>`,
        groundedTitle: `按需查阅当前论文原文`,
        dialog: ``,
        welcomeTitle: `从一个问题，读懂这篇论文`,
      },
      workspace: {
        menu: ``,
        paper: ``,
        scope: ``,
        summary: ``,
        historyHeading: `<strong>会话记录</strong><button type="button" data-action="close-history" aria-label="收起历史记录">×</button>`,
        historyFooter: `<button type="button" data-action="new-workspace" class="reading-new-workspace">＋ 新阅读对话</button>`,
        composeTools: `<div class="reading-compose-tools"><div class="reading-suggestions"><button type="button" data-prompt="请分别总结本轮引用论文的研究问题、方法和结论，注明各篇来源。">总结所选论文</button><button type="button" data-prompt="请比较所选论文的研究问题、方法、实验设置和局限，区分可比与不可直接比较的结果，并注明各篇证据。">交叉对比</button></div><section class="reading-reference-bar" aria-label="引用论文"><strong class="reading-reference-count">引用 · 0</strong><div class="reading-reference-rail"><button type="button" class="reading-reference-nav" data-reference-step="-1" aria-label="查看前面的论文" title="查看前面的论文">‹</button><div class="reading-reference-chips" tabindex="0" aria-label="已引用论文，可横向滚动查看"></div><button type="button" class="reading-reference-nav" data-reference-step="1" aria-label="查看后面的论文" title="查看后面的论文">›</button></div><button type="button" data-action="add-references" title="从报告库添加论文">添加论文</button></section></div>`,
        groundedTitle: `按需查阅本轮引用论文原文`,
        dialog: `<dialog class="reading-reference-dialog"><form><div class="reading-history-heading"><strong>从报告库引用论文</strong><button type="button" data-action="close-references" aria-label="关闭论文选择">×</button></div><input type="search" aria-label="搜索报告论文" placeholder="搜索标题或 arXiv ID"><label class="reading-reference-select-all"><input type="checkbox" data-action="select-all-references" disabled><span>全选当前结果</span></label><div class="reading-reference-options"></div><p class="reading-reference-error" role="status"></p><footer><span class="reading-reference-selection-count"></span><button type="submit" class="reading-primary">加入所选</button></footer></form></dialog>`,
        welcomeTitle: `直接聊聊，或添加论文深入读`,
      },
    };
    const adapter=adapters[mode], isReport=mode==='report';
    host.classList.add('reading-chat');
    host.innerHTML = `<header class="reading-header"><div class="reading-brand"><span class="reading-brand-icon" aria-hidden="true">✦</span><strong>论文助手</strong><span class="reading-header-note">和论文深入聊聊</span></div>
    <div class="reading-toolbar"><button type="button" data-action="retry-start" hidden>重试加载会话</button><button type="button" data-action="history" title="查看会话历史">历史记录</button><button type="button" data-action="settings">设置</button>${adapter.menu}</div></header>
    ${adapter.paper}
    <section class="reading-history" hidden aria-label="历史记录"><div class="reading-history-heading">${adapter.historyHeading}</div><div class="reading-history-filters">${adapter.scope}<input type="search" placeholder="搜索会话、论文或对话内容…" aria-label="搜索会话标题" title="支持会话标题、论文标题、arXiv ID、提问与回答；空格分隔多个关键词"></div>${adapter.summary}<div class="reading-history-list"></div>${adapter.historyFooter}</section>
    <dialog class="reading-settings-dialog"><div class="reading-history-heading"><strong>${isReport ? '阅读助手设置' : '阅读模型设置'}</strong><button type="button" data-action="close-settings" aria-label="关闭设置">×</button></div>
    ${isReport ? `<div class="reading-display-settings"><label>侧栏字号<select class="reading-font-size" aria-label="侧栏字号" aria-describedby="reading-font-size-hint">${Array.from({length:13},(_,index)=>index+12).map(size=>`<option value="${size}">${size} px${size===13 ? '（默认）' : ''}</option>`).join('')}</select></label><p id="reading-font-size-hint">仅调整侧栏对话和输入文字，修改后自动保存。</p></div>` : ''}
    <form class="reading-settings">
    <label><input type="checkbox" name="independent">独立配置阅读模型</label>
    <label>模型<input name="model" maxlength="200"></label><label>服务地址<input name="base_url" placeholder="默认官方接口"></label>
    <label>API Key<input type="password" name="api_key" autocomplete="new-password" placeholder="留空保留已有密钥"></label>
    <label><input type="checkbox" name="clear_key">清除独立密钥</label><label><input type="checkbox" name="images">模型支持图片</label>
    <label>思考强度<select name="reasoning_effort"><option value="high">High · 高</option><option value="medium">Medium · 中</option><option value="low">Low · 低</option><option value="">接口默认（不发送参数）</option></select></label><label>每轮工具调用上限<input type="number" name="max_tools" min="1" max="30"></label><label>输出上限<input type="number" name="max_tokens" min="256" max="32000"></label><button class="reading-primary">保存设置</button></form></dialog>
    <p class="reading-status" role="status"></p><div class="reading-messages" aria-live="polite"></div>
    <form class="reading-compose">${adapter.composeTools}<div class="reading-input-box"><div class="reading-selection" hidden><span></span><button type="button" title="移除选区" aria-label="移除选区">×</button></div>
    <div class="reading-previews"></div><textarea aria-label="向论文提问" placeholder="向论文提问，也可以粘贴图表截图…" maxlength="16000" rows="2"></textarea>
    <div class="reading-input-actions"><span>Enter 发送 · Shift + Enter 换行</span><button type="button" data-action="retry" hidden>重试回答</button><button type="button" data-action="stop" hidden>■ 停止</button><button type="submit" class="reading-send" title="发送问题" aria-label="发送问题">↑</button></div></div>
    <div class="reading-footer"><button type="button" data-action="web" aria-pressed="true" title="切换按需联网与仅查阅本轮引用材料">按需联网</button><button type="button" data-action="new">＋ 新对话</button><button type="button" data-action="attach" title="附加图片，也可直接粘贴截图">＋ 图片</button><input type="file" accept="image/png,image/jpeg,image/webp" multiple hidden><button type="button" class="reading-model-label" data-action="model" title="阅读模型设置">加载模型…</button><span class="reading-grounded" title="${adapter.groundedTitle}">原文查阅</span></div></form>${adapter.dialog}`;
    const find=selector=>host.querySelector(selector);
    return {
      renderPaper(value) {
        if(!isReport)return;
        const title=value.paper.title+' · v'+value.paper.version;
        find('.reading-paper').textContent=title;find('.reading-paper').title=title;
      },
      setSessionActions(enabled) {
        if(!isReport)return;
        find('[data-action=rename]').disabled=find('[data-action=delete]').disabled=!enabled;
      },
      bindSessionActions(rename, remove) {
        if(!isReport)return;
        find('[data-action=rename]').onclick=rename;find('[data-action=delete]').onclick=remove;
      },
      showWelcome(onPrompt, hasReferences) {
        const empty=textNode('div','','reading-welcome');
        const paperChat=isReport || hasReferences;
        empty.append(textNode('div','✦','reading-welcome-icon'),textNode('h2',!isReport && hasReferences ? '选几篇论文，一起深入读' : adapter.welcomeTitle),textNode('p',paperChat ? '解释概念、拆解方法、核实实验结论。\n回答会按需查阅原文，并保留可追溯的依据。' : '无需添加论文，也可以直接提问。\n添加论文后，可查阅原文、核实结论或交叉比较。'));
        const tips=textNode('div','','reading-welcome-tips');
        const prompts=isReport ? ['这篇论文解决了什么问题？','核心方法为什么有效？','实验结论有哪些局限？'] : hasReferences ? ['这些论文分别解决了什么问题？','比较它们的方法与实验设置','哪些结论一致，哪些存在分歧？'] : ['帮我解释一个概念','一起梳理我的研究思路','帮我改写一段文字'];
        for(const prompt of prompts){const button=textNode('button',prompt+' ↗');button.type='button';button.onclick=()=>onPrompt(prompt);tips.append(button);}
        empty.append(tips);find('.reading-messages').append(empty);
      },
      renderHistorySummary(scope, count, query) {
        if(isReport)find('.reading-history-summary').textContent=`${scope==='current' ? '当前论文' : '全部论文'} · ${count} 个会话${query.trim() ? ' · 搜索结果' : ''}`;
      },
      historyCard(row) {
        const button=textNode('button','','reading-history-open');button.type='button';
        button.append(textNode('strong',row.title===row.paper.title ? '论文对话' : row.title));
        const refs=row.references || (row.paper?.arxiv_id ? [{paper:row.paper}] : []);
        const paperTitles=refs.map(r=>r.paper.title || r.paper.arxiv_id).join('、');
        const subtitle=isReport ? row.paper.title || row.paper.arxiv_id : refs.length===1 ? paperTitles : refs.length ? `引用 ${refs.length} 篇论文 · ${paperTitles}` : '未引用论文';
        button.append(textNode('span',subtitle,'reading-history-paper-title'));
        const date=isReport ? new Date(row.updated_at).toLocaleString('zh-CN',{year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false}) : new Date(row.updated_at).toLocaleString([],{month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit'});
        button.append(textNode('span',`${isReport ? 'v'+row.paper.version+' · ' : ''}${date}${isReport && Number.isInteger(row.message_count) ? ` · ${row.message_count} 条消息` : ''}`,'reading-history-meta'));
        if(row.search_match)button.append(textNode('span',row.search_match.label+'：'+row.search_match.snippet,'reading-history-match'));
        button.title=row.title+(isReport ? ' · '+row.paper.title : '');
        if(row.archived)button.append(textNode('em','归档 · 只读','reading-history-archive'));
        const rename=isReport ? textNode('button','重命名') : iconButton('重命名会话','edit');
        const remove=isReport ? textNode('button','删除') : iconButton('删除会话','trash');
        rename.type=remove.type='button';remove.classList.add('reading-history-delete');
        rename.setAttribute('aria-label','重命名会话：'+row.title);remove.setAttribute('aria-label','删除会话：'+row.title);
        return {button,rename,remove};
      },
    };
  }
})();
