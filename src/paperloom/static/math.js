// Formula enhancement never gates navigation or the reading workspace.
(() => {
  if(window.PaperLoomMath)return;
  const selector='.math-inline,.math-block', pending=new Set();
  let scheduled=false;
  // KaTeX pins an equation number to the right edge of the formula box. Our
  // display boxes shrink to the formula so they can scroll or sit beside
  // citations, which puts the number on top of the formula's last symbols.
  // A three-column grid keeps the formula centred and gives the number its own
  // column; the empty first column mirrors the number's width.
  const tagStyle=document.createElement('style');
  tagStyle.textContent='.katex-display>.katex>.katex-html.math-tagged{display:grid;grid-template-columns:1fr auto 1fr;column-gap:1em;align-items:baseline}'+
    '.katex-html.math-tagged>.math-tagged-body{display:block;grid-column:2}'+
    '.katex-display>.katex>.katex-html.math-tagged>.tag{position:static;grid-column:3;justify-self:end}';
  document.head.append(tagStyle);
  function separateTag(node) {
    const formula=node.querySelector('.katex-display>.katex>.katex-html'), tag=formula?.querySelector(':scope>.tag');
    if(!tag)return;
    const body=document.createElement('span');
    body.className='math-tagged-body';
    body.append(...[...formula.childNodes].filter(child=>child!==tag));
    formula.prepend(body);
    formula.classList.add('math-tagged');
  }
  function schedule() {
    if(scheduled || !window.katex || !pending.size)return;
    scheduled=true;
    setTimeout(drain,0);
  }
  function render(root) {
    if(root.nodeType!==Node.ELEMENT_NODE && root.nodeType!==Node.DOCUMENT_NODE)return;
    const add=node=>{if(!node.querySelector('.katex,.katex-error'))pending.add(node);};
    if(root.matches?.(selector))add(root);
    root.querySelectorAll(selector).forEach(add);
    schedule();
  }
  function drain() {
    scheduled=false;
    const deadline=performance.now()+8;
    let count=0;
    for(const node of pending) {
      pending.delete(node);
      if(!node.isConnected || node.querySelector('.katex,.katex-error'))continue;
      try {
        window.katex.render(node.textContent,node,{
          displayMode:node.dataset.display==='true' || node.classList.contains('math-block'),
          throwOnError:false,strict:'ignore',trust:false,
        });
        separateTag(node);
      } catch (_) {node.classList.add('math-error');}
      // Yield even when many individually inexpensive formulas are queued.
      if(++count>=12 || performance.now()>=deadline)break;
    }
    schedule();
  }
  window.PaperLoomMath={render};
  new MutationObserver(records=>{
    for(const record of records) {
      const target=record.target.nodeType===Node.ELEMENT_NODE ? record.target : record.target.parentElement;
      if(target?.closest('.katex'))continue;
      const formula=target?.closest(selector);
      if(formula && !formula.querySelector('.katex,.katex-error'))render(formula);
      for(const node of record.addedNodes)if(node.nodeType===Node.ELEMENT_NODE && !node.closest('.katex'))render(node);
    }
  }).observe(document.documentElement,{childList:true,subtree:true,characterData:true});
  document.querySelectorAll('script[src*="katex.min.js"]').forEach(script=>script.addEventListener('load',schedule));
  render(document);
})();
