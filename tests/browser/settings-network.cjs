// Use serve_settings_fixture.py. All provider checks are intercepted locally.
const {chromium} = require('playwright');
const assert = require('node:assert/strict');
(async () => {
  const browser = await chromium.launch({headless:true, channel:'msedge'});
  try {
    const page = await browser.newPage({viewport:{width:1360, height:940}});
    page.setDefaultTimeout(8000);
    const checks = [];
    const errors = [];
    let scenario = 'cached';
    page.on('pageerror', e => errors.push(e.message));
    await page.route('**/settings/network-check/*', async route => {
      const request = route.request();
      assert.equal(request.method(), 'POST');
      const key = request.url().split('/').pop();
      checks.push(key);
      if (key === 'arxiv-api' && scenario === 'cached') {
        return route.fulfill({json:{status:'cached', http_status:200, cache:'hit', age_seconds:1141,
          elapsed_ms:440, retry_in:0}});
      }
      if (key === 'arxiv-api' && scenario === 'slow') {
        return route.fulfill({json:{status:'slow', http_status:200, cache:'miss', age_seconds:0,
          elapsed_ms:11000, retry_in:0, last_success:Date.now()/1000}});
      }
      const limited = key === 'arxiv-api' && scenario === 'limited';
      await route.fulfill({json:{status:limited ? 'limited' : 'ok', http_status:limited ? 429 : 200,
        elapsed_ms:135, retry_in:limited ? 60 : 0, last_success:Date.now()/1000}});
    });
    await page.goto((process.env.SETTINGS_FIXTURE_URL || 'http://127.0.0.1:8774') + '/settings',
      {waitUntil:'domcontentloaded', timeout:30000});
    await page.clock.install();
    await page.locator('a[href="#network"]').click();
    assert.equal(checks.length, 0);
    const api = page.locator('[data-service="arxiv-api"]');
    const summary = api.locator(':scope > .network-result');
    await api.getByRole('button').click();
    await api.getByText(/HIT.*1141/).waitFor();
    assert.deepEqual(checks, ['arxiv-api']);
    await summary.getByText(/缓存响应/).waitFor();
    await page.getByText(/限流状态未确认/).waitFor();
    scenario = 'slow';
    await api.getByRole('button').click();
    await summary.getByText(/响应较慢/).waitFor();
    await api.getByText(/MISS.*0 秒/).waitFor();
    scenario = 'limited';
    await api.getByRole('button').click();
    await summary.getByText(/限流.*429/).waitFor();
    assert.equal(await api.getByRole('button').isDisabled(), true);
    await page.locator('#network-check-all').click();
    await page.locator('#network-summary').getByText(/4 项确认可用/).waitFor();
    assert.equal(checks.length, 7);
    assert.equal(new Set(checks).size, 5);
    assert.equal(await page.locator('#network .network-row[data-tone=good]').count(), 4);
    for (const width of [1360, 900, 390]) {
      await page.setViewportSize({width, height:940});
      const overflow = await page.locator('#network').evaluate(el => el.scrollWidth - el.clientWidth);
      assert(overflow <= 1, 'network diagnostic overflows at ' + width);
    }
    await page.clock.fastForward(61000);
    await summary.getByText(/可复测/).waitFor();
    assert.equal(await api.getByRole('button').isEnabled(), true);
    assert.equal(checks.length, 7);
    assert.deepEqual(errors, []);
    console.log('settings network checks passed');
  } finally {
    await browser.close();
  }
})().catch(e => { console.error(e); process.exitCode = 1; });
