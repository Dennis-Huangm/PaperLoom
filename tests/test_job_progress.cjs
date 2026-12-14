const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

// Run the actual polling renderer with a fixed clock and the queue's minimal DOM.
const element = tag => ({
  tag, dataset: {}, children: [],
  append(...nodes) { this.children.push(...nodes); },
  replaceChildren() { this.children = []; },
  setAttribute() {}, addEventListener() {}, dispatchEvent() {}, closest() { return null; },
});
const list = element('section');
list.prepend = node => list.children.unshift(node);
list.querySelector = selector => selector.startsWith('[data-job-id') ? list.children[0] : null;
const nodes = root => [root, ...root.children.filter(n => typeof n === 'object').flatMap(nodes)];
const text = root => typeof root === 'string' ? root : (root.textContent || '') + root.children.map(text).join(' ');
const document = {
  createElement: element, addEventListener() {},
  querySelector: selector => selector === '#job-list' ? list : null,
  querySelectorAll: selector => selector.startsWith('time.') ? nodes(list).filter(n => n.tag === 'time') : [],
};
let now = Date.parse('2026-12-14T06:16:56Z'), tick;
const window = {setInterval(callback) { tick = callback; }};
vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../src/paperloom/static/app.js'), 'utf8'), {
  window, document, CustomEvent: class {}, Date: class extends Date { static now() { return now; } },
});
const render = window.PaperLoom.jobs.render;
const job = {
  id: 'abc', kind: 'report', status: 'running', progress: 82, detail: '精读改写',
  created_at: '2026-12-14T05:58:24Z', step_started_at: '2026-12-14T06:06:56Z',
};
const writing = {detail: '精读改写 · 已连接，等待正文', chars: 0, timeout: '3 分钟', started_at: job.step_started_at};
render({...job, model_requests: {writing}});
assert.match(text(list), /已连接，等待正文.*本次请求用时 10分0秒.*读取超时设置为 3 分钟.*总用时 18分32秒/);
assert.doesNotMatch(text(list), /已收|上次正文更新/);

const figure = {detail: '图示解读 · 正在重试（第 2 次请求，上次请求返回 HTTP 502）',
  chars: 0, timeout: '10 分钟', started_at: new Date(now).toISOString()};
render({...job, model_requests: {writing: {...writing, detail: '精读改写 · 正在接收正文',
  chars: 123, last_content_at: new Date(now).toISOString()}, figure}});
now += 3000;
tick();
assert.doesNotMatch(text(list), /首段正文等待上限/);
assert.match(text(list), /已收 123 字符.*距上次正文更新 3秒.*本次请求用时 10分3秒/);
assert.match(text(list), /第 2 次请求.*HTTP 502.*本次请求用时 3秒/);
render({...job, progress: 97, detail: '正在写入笔记', result_url: '/artifacts/report.html'});
assert.match(text(list), /查看本地报告/);
assert.doesNotMatch(text(list), /正在接收|HTTP 502/);
render({...job, status: 'succeeded', progress: 100, detail: '任务已完成',
  updated_at: new Date(now).toISOString(), model_requests: {writing}});
now += 3000;
tick();
assert.match(text(list), /总用时 18分35秒/);
assert.doesNotMatch(text(list), /等待正文|本次请求用时|本步用时/);

document.body = {dataset: {profileId: 'test'}};
render({...job, revision_stage: 'review', recoverable: false, profile_id: 'test',
  status: 'failed', updated_at: new Date(now).toISOString(), detail: '旧任务'});
assert.ok(!nodes(list).some(node => node.dataset.retryJob === job.id));
