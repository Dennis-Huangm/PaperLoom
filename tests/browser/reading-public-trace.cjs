// Exercise the live tool trace and its independent reasoning disclosure in both reading surfaces.
const {chromium} = require('playwright');
const assert = require('node:assert/strict');
const fs = require('node:fs');

(async () => {
  const browser = await chromium.launch({channel:'msedge', headless:true});
  try {
    for (const mode of ['report','workspace']) {
      const page = await browser.newPage({viewport:{width:1100,height:880}});
      const paper = {title:'实验设置与评测协议',arxiv_id:'2609.12345',version:1};
      const url = 'https://example.org/dataset';
      const record = {kind:'external',title:'评测数据卡',quote:'The held-out split contains 24 examples.',
        url,accessed_at:'2026-12-04T02:20:00Z'};
      const answer = {id:'a',role:'assistant',status:'running',text:'',reasoning:'正在核对数据划分。',
        context:{messages:4,characters:1200,images:0,tools_limit:10,tools_used:1},
        steps:[{name:'search_web',label:'搜索网页 · 数据集评测协议',status:'completed',summary:'找到 1 条候选',
          candidates:[{title:'评测数据卡',url}]},
          {name:'open_source',label:'打开来源 · example.org/dataset',status:'running'},
          {name:'open_source',label:'读取项目页',status:'failed'},
          {name:'search_web',label:'搜索补充材料',status:'completed',empty:true},
          {name:'search',label:'检索原文',status:'completed',summary:'找到 0 处匹配'}]};
      const session = {id:'public-trace',mode,paper,references:[],messages:[answer]};
      await page.route('http://fixture/**', route => {
        const path = new URL(route.request().url()).pathname;
        if(path.startsWith('/static/'))return route.fulfill({contentType:path.endsWith('.js')?'application/javascript':'text/css',
          body:fs.readFileSync('src/paperloom'+path,'utf8')});
        if(path.includes('/api/reading/')) {
          if(path.endsWith('/settings'))return route.fulfill({json:{model:'fixture'}});
          return route.fulfill({json:path.endsWith('/sessions') && route.request().method()==='GET' ? [] : session});
        }
        const surface=mode==='workspace' ? '<div id="reading-panel" style="height:820px"></div>'
          : '<div class="report-actions"><button id="report-library-add" data-arxiv-id="2609.12345v1">收藏</button></div><article class="report-article">报告正文</article><aside id="report-papers" hidden></aside>';
        return route.fulfill({contentType:'text/html',body:'<meta charset="utf-8"><link rel="stylesheet" href="/static/reading-chat.css">'+surface+'<script src="/static/reading-chat.js"></script>'});
      });
      await page.goto('http://fixture/');
      if(mode==='report')await page.locator('.reading-open').click();
      const trace=page.locator('.reading-trace');
      await trace.waitFor();
      assert.equal(await trace.evaluate(n=>n.open),true);
      assert.equal(await page.locator('.reading-reasoning').evaluate(n=>n.open),true);
      const badges=await trace.locator('.reading-step-state').evaluateAll(nodes=>
        nodes.map(node=>[node.textContent,getComputedStyle(node).color]));
      assert.deepEqual(badges,[
        ['完成','rgb(33, 99, 56)'], ['进行中','rgb(133, 70, 0)'], ['失败','rgb(161, 40, 36)'],
        ['无结果','rgb(80, 89, 85)'], ['无结果','rgb(80, 89, 85)']
      ]);
      const assertAligned=async()=>{
        const columns=await trace.locator('.reading-step').evaluateAll(rows=>rows.map(row=>[
          row.querySelector('.reading-step-state').getBoundingClientRect().width,
          row.querySelector('.reading-step-content').getBoundingClientRect().left
        ]));
        for(const column of columns)assert.deepEqual(column,columns[0]);
      };
      await assertAligned();
      const toggle=page.locator('[data-action=web]');
      assert.equal(await toggle.getAttribute('aria-pressed'),'true');
      await toggle.click();
      assert.equal(await toggle.textContent(),'仅引用材料');
      await trace.locator(':scope > summary').click();
      Object.assign(answer.steps[1],{status:'completed',summary:'读取 1 段',source_title:record.title,
        fragments:[{text:record.quote}]});
      Object.assign(answer,{status:'completed',text:'测试集包含 24 个样本。',citations:[record]});
      await page.getByText(answer.text,{exact:true}).waitFor();
      assert.equal(await trace.evaluate(n=>n.open),false);
      await trace.locator(':scope > summary').click();
      await trace.locator('.reading-source-excerpts summary').click();
      assert.equal(await trace.locator('.reading-source-excerpts a').getAttribute('href'),url);
      assert.match(await trace.locator('.reading-source-excerpts').textContent(),/查阅于/);
      if(mode==='report') {
        await page.setViewportSize({width:390,height:844});
        await assertAligned();
        assert.equal(await trace.evaluate(n=>n.scrollWidth<=n.clientWidth),true);
        await page.locator('#report-reading').screenshot({path:'work/reading-public-trace.png'});
      }
      await page.close();
    }
    console.log('PASS live, completed, external excerpts, reasoning, fold state, network toggle and narrow dock');
  } finally {await browser.close();}
})().catch(error=>{console.error(error);process.exit(1);});
