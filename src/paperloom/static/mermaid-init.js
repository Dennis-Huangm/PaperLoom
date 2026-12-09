// Offline Mermaid enhancement: strict security, basic diagrams only, graceful text fallback.
(() => {
  if (window.PaperLoomMermaid) return;
  const ALLOWED = /^(?:flowchart|graph|sequenceDiagram|stateDiagram(?:-v2)?)\b/;
  const UNSAFE = /^\s*%%\{|\bclick\s+/im;
  let initialized = false;
  let seq = 0;

  function ensureInit() {
    if (initialized || !window.mermaid) return false;
    window.mermaid.initialize({
      startOnLoad: false,
      securityLevel: 'strict',
      theme: 'neutral',
      flowchart: {htmlLabels: false, useMaxWidth: true},
    });
    initialized = true;
    return true;
  }

  async function renderOne(container) {
    if (!container || container.dataset.mermaidState) return;
    const code = container.querySelector('pre > code.language-mermaid');
    if (!code) return;
    const source = (code.textContent || '').trim();
    if (!source || !ALLOWED.test(source) || UNSAFE.test(source)) {
      container.dataset.mermaidState = 'fallback';
      container.classList.add('report-mermaid-fallback');
      return;
    }
    container.dataset.mermaidState = 'rendering';
    try {
      const id = `paperloom-mermaid-${++seq}`;
      const result = await window.mermaid.render(id, source);
      if (!result || !result.svg || !container.isConnected) {
        throw new Error('empty mermaid svg');
      }
      const frame = document.createElement('div');
      frame.className = 'report-mermaid-svg';
      frame.innerHTML = result.svg;
      const pre = container.querySelector('pre');
      if (pre) pre.hidden = true;
      container.appendChild(frame);
      container.dataset.mermaidState = 'rendered';
    } catch (_) {
      container.dataset.mermaidState = 'fallback';
      container.classList.add('report-mermaid-fallback');
      const pre = container.querySelector('pre');
      if (pre) pre.hidden = false;
    }
  }

  function render(root) {
    if (!ensureInit()) return;
    const scope = root && root.querySelectorAll ? root : document;
    scope.querySelectorAll('.report-mermaid').forEach(node => {
      renderOne(node);
    });
  }

  window.PaperLoomMermaid = {render};
  document.querySelectorAll('script[src*="mermaid.min.js"]').forEach(script => {
    script.addEventListener('load', () => render(document));
  });
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => render(document));
  } else {
    render(document);
  }
})();
