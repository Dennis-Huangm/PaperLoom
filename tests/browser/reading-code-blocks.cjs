// Exercise language fences, legacy answers and streamed code through the shared reading UI.
const {chromium} = require('playwright');
const fs = require('node:fs');
const assert = require('node:assert/strict');

(async () => {
  const browser = await chromium.launch({channel:'msedge',headless:true});
  try {
    const page = await browser.newPage({viewport:{width:1100,height:850}});
    await page.addInitScript(()=>Object.defineProperty(navigator,'clipboard',{
      value:{writeText:async text=>{window.copiedCode=text;}}
    }));
    const code = 'def select_candidate(scores, limit=10):\n    # 只考虑预算内的候选项\n    return max(scores[:limit], key=lambda item: item["score"])\n';
    const answer = {id:'a',role:'assistant',status:'running',text:'下面是实现。'};
    const session = {id:'syntax',mode:'workspace',references:[],messages:[answer]};
    const html = source => '<p>下面是 <code>select_candidate</code> 的实现。</p><pre><code class="language-py">'+
      source+'</code></pre><pre><code>'+code+'</code></pre><pre><code class="language-custom">&lt;img onerror=alert(1)&gt;</code></pre>';
    answer.html=html(code.slice(0,40));
    await page.route('http://localhost/**', route=>{
      const path=new URL(route.request().url()).pathname;
      if(path.startsWith('/static/'))return route.fulfill({contentType:path.endsWith('.js')?'application/javascript':'text/css',
        body:fs.readFileSync('src/paperloom'+path,'utf8')});
      if(path.includes('/api/reading/'))return route.fulfill({json:path.endsWith('/settings') ? {model:'fixture'}
        : path.endsWith('/sessions') && route.request().method()==='GET' ? [] : session});
      return route.fulfill({contentType:'text/html',body:'<meta charset="utf-8"><link rel="stylesheet" href="/static/reading-chat.css"><div id="reading-panel" style="height:820px"></div><script src="/static/reading-chat.js"></script>'});
    });
    await page.goto('http://localhost/');
    const cards=page.locator('.reading-code-card');
    await cards.first().locator('.hljs-keyword').first().waitFor();
    const first=await cards.first().elementHandle();
    Object.assign(answer,{status:'completed',html:html(code)});
    await page.waitForFunction(()=>document.querySelector('.reading-code-card code')?.textContent.includes('return max'));
    assert.equal(await first.evaluate(n=>n.isConnected),true);
    assert.deepEqual(await cards.locator('.reading-code-language').allTextContents(),['Python','Python','custom']);
    assert.equal(await cards.first().locator('code').textContent(),code);
    assert.equal(await cards.nth(2).locator('img').count(),0);
    assert.equal(await page.locator('p > code').textContent(),'select_candidate');
    await cards.first().locator('.reading-copy-code').click();
    assert.equal(await page.evaluate(()=>window.copiedCode),code);
    await cards.first().screenshot({path:'work/reading-code-highlight.png'});
    await page.setViewportSize({width:390,height:844});
    if(await page.locator('[data-action=close-history]').isVisible())await page.locator('[data-action=close-history]').click();
    assert.ok(await cards.first().locator('pre').evaluate(n=>n.scrollWidth>n.clientWidth));
    assert.ok(await page.locator('.reading-messages').evaluate(n=>n.scrollWidth<=n.clientWidth));
    console.log('PASS labeled and unlabelled Python, unknown language, streaming update, literal copy and narrow layout');
  } finally {await browser.close();}
})().catch(error=>{console.error(error);process.exit(1);});
