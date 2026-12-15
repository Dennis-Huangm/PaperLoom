// Start tests/browser/serve_report_direction_fixture.py before each run: the run saves to its library.
// A report of an inactive direction opens its reading chat and saves to its own direction's library.
const {chromium} = require('playwright');
const assert = require('node:assert/strict');

(async () => {
  const browser = await chromium.launch({headless: true, channel: process.env.PLAYWRIGHT_CHANNEL || 'msedge'});
  try {
    const page = await browser.newPage();
    const base = process.env.REPORT_DIRECTION_URL || 'http://127.0.0.1:8772';
    const failures = [], staleHeaders = [];
    page.on('request', request => {
      if (request.url().includes('/api/') && 'x-paperloom-profile' in request.headers()) staleHeaders.push(request.url());
    });
    page.on('response', response => {
      if (response.url().includes('/api/') && response.status() >= 400) failures.push(`${response.status()} ${response.url()}`);
    });
    const started = page.waitForResponse(response => response.url().endsWith('/api/reading/sessions')
      && response.request().method() === 'POST', {timeout: 10000});
    await page.goto(base + '/artifacts/2026-10-05/reports/2401.12345v1/report.html');
    await page.click('.reading-open:not([disabled])');
    const session = await started;
    assert.equal(session.request().headers()['x-paperloom-report-profile'], 'beta');
    assert.equal(session.status(), 200);
    assert.equal((await page.locator('#report-reading .reading-status').textContent()).trim(), '');
    await page.click('#report-library-add');
    await page.waitForSelector('#report-library-add.saved');
    // Saved in the report's direction (beta), not in the active one (alpha).
    const library = async header => page.evaluate(async header => (await fetch('/api/library/status?arxiv_id=2401.12345',
      {headers: header})).json(), header);
    assert.deepEqual(await library({'X-PaperLoom-Report-Profile': 'beta'}), {saved: true});
    assert.deepEqual(await library({}), {saved: false});
    assert.deepEqual(failures, []);
    assert.deepEqual(staleHeaders, []);
    console.log('report-other-direction: ok');
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
