// Equation numbers (\tag) must sit beside a display formula, never on top of it.
const {chromium}=require('playwright');
const fs=require('node:fs'),assert=require('node:assert/strict'),{execFileSync}=require('node:child_process');
const python=process.env.PYTHON || '.venv/Scripts/python.exe';
const source=String.raw`# Fixture

## Tagged formulas

$$\rho(\tau) := \frac{1}{T-1}\sum_{t=1}^{T-1} \mathbf{1}[s_{t+1}\neq s_t], \qquad \kappa_a := \max_{s\in\mathcal{S}} \pi_a(s) \tag{2} [1](paper.pdf#page=1) [19](paper.pdf#page=19)$$

$$V^\star - V(\tau) = V^\star - V^\star(s_1) + V^\star(s_1) - V(\tau) \tag{1}$$

$$\sum_{i=1}^{n} a_i + b_i + c_i + d_i + e_i + f_i + g_i + h_i + i_i + j_i + k_i + l_i + m_i + n_i + o_i + p_i + q_i + r_i + s_i + t_i + u_i + v_i + w_i + x_i + y_i + z_i \tag{12}$$
`;
const html=execFileSync(python,['-c',`import sys
from paperloom.reports.render import report_document
sys.stdout.write(report_document(sys.stdin.read(), 'Fixture', '2609.29718v2', report_id='fixture'))`],{input:source,encoding:'utf8'});
(async()=>{const browser=await chromium.launch({headless:true,channel:process.env.PLAYWRIGHT_CHANNEL || 'msedge'});try {
  for(const width of [1200,520]) {
    const page=await browser.newPage({viewport:{width,height:900}}),errors=[];
    page.on('pageerror',e=>errors.push(e.message));
    await page.route('http://fixture/**',route=>{
      const path=new URL(route.request().url()).pathname;
      if(path.startsWith('/static/'))return route.fulfill({contentType:path.endsWith('.js')?'application/javascript':path.endsWith('.css')?'text/css':'application/octet-stream',body:fs.readFileSync('src/paperloom'+path)});
      if(path.startsWith('/api/'))return route.fulfill({json:{}});
      return route.fulfill({contentType:'text/html',body:html});
    });
    await page.goto('http://fixture/report');
    await page.waitForFunction(()=>document.querySelectorAll('.math-block .katex-display').length===3);
    await page.evaluate(()=>document.fonts.ready);
    const boxes=await page.$$eval('.math-block',blocks=>blocks.map(block=>{
      const rect=element=>{const r=element.getBoundingClientRect();return {left:r.left,right:r.right};};
      const bases=[...block.querySelectorAll('.katex-html .base')].filter(base=>!base.closest('.tag')).map(rect);
      return {block:rect(block),body:{left:Math.min(...bases.map(r=>r.left)),right:Math.max(...bases.map(r=>r.right))},tag:rect(block.querySelector('.tag')),
              text:block.querySelector('.tag').textContent,scroll:block.scrollWidth,client:block.clientWidth,
              citations:block.parentElement.matches('.math-with-citations')?rect(block.parentElement.querySelector('.math-citations')):null};
    }));
    assert.deepEqual(boxes.map(box=>box.text),['(2)','(1)','(12)']);
    for(const box of boxes) {
      assert.ok(box.tag.left>=box.body.right+8,`equation number ${box.text} overlaps its formula at ${width}px`);
      if(box.citations)assert.ok(box.citations.left>=box.tag.right,`citations overlap equation number ${box.text}`);
    }
    // A formula with room to spare stays centred, with its number at the right edge.
    const short=boxes[1];
    if(short.scroll<=short.client) {
      assert.ok(Math.abs((short.body.left+short.body.right)/2-(short.block.left+short.block.right)/2)<2,'short formula is not centred');
      assert.ok(short.block.right-short.tag.right<8,'short formula number is not at the right edge');
    }
    assert.ok(boxes[2].scroll>boxes[2].client,'wide formula should scroll');
    assert.deepEqual(errors,[]);
    console.log(`PASS ${width}px: equation numbers sit beside their formulas`);
    await page.close();
  }
}finally{await browser.close();}})().catch(e=>{console.error(e);process.exit(1)});
