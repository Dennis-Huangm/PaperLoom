// Run serve_settings_fixture.py first: this fixture never calls a real provider.
const {chromium} = require('playwright');
const assert = require('node:assert/strict');
(async () => {
  const browser = await chromium.launch({headless: true, channel: 'msedge'});
  try {
    const page = await browser.newPage({viewport: {width: 1440, height: 1000}});
    const navigateByClick = async (locator) => Promise.all([page.waitForEvent('load'), locator.click()]);
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    let zoteroChecks = 0;
    await page.route('**/api/zotero/status', route => {
      zoteroChecks++;
      return route.fulfill({json: {ready: true, authorized: true}});
    });
    await page.goto((process.env.SETTINGS_FIXTURE_URL || 'http://127.0.0.1:8774') + '/settings');
    assert.equal(zoteroChecks, 0);
    const zoteroLink = page.locator('.settings-section-nav a[href="#zotero"]');
    await zoteroLink.click();
    await page.getByRole('button', {name: '重新授权'}).waitFor();
    await page.locator('.settings-section-nav a[href="#credentials"]').click();
    await zoteroLink.click();
    assert.equal(zoteroChecks, 1);
    await page.locator('.settings-section-nav a[href="#credentials"]').click();
    await page.locator('[name=llm_model]').fill('fixture-model');
    await page.locator('#credential-llm_api_key').fill('fixture-key');
    await page.locator('#credential-llm_base_url').fill('https://example.test/v1');
    await page.locator('#test-model-connection').click();
    await page.waitForFunction(() => document.querySelector('#connection-test-result').textContent.includes('连接成功'));
    await page.locator('[name=llm_model]').fill('changed-model');
    assert.match(await page.locator('#connection-test-result').textContent(), /重新测试/);
    await page.locator('button[formaction="/settings/model-presets"]').click();
    await page.locator('#model-connection-form button[type=submit]:not([formaction])').first().click();
    await page.getByText('模型与凭据已保存，新创建的任务立即生效。', {exact: true}).waitFor();
    assert.equal(await page.locator('[name=llm_model]').inputValue(), 'changed-model');
    assert.equal(await page.locator('#credential-llm_api_key').inputValue(), '');
    await page.locator('#model-preset-name').fill('常用服务');
    const savePreset = page.locator('button[formaction="/settings/model-presets"]');
    await navigateByClick(savePreset);
    await page.waitForURL('**/settings?saved=model-preset#credentials');
    const firstPreset = await page.locator('#model-preset-select').inputValue();
    assert(firstPreset);
    await page.locator('[name=llm_model]').fill('local-model');
    await page.locator('[name=clear_llm_api_key]').check();
    await page.locator('#credential-llm_base_url').fill('http://localhost:11434/v1');
    await page.locator('#model-preset-name').fill('本地模型');
    await navigateByClick(savePreset);
    await page.waitForURL('**/settings?saved=model-preset#credentials');
    assert.equal(await page.locator('[name=llm_model]').inputValue(), 'local-model');
    const localPreset = await page.locator('#model-preset-select').inputValue();
    await page.locator('[aria-controls=credential-llm_base_url]').click();
    const baseUrl = page.locator('#credential-llm_base_url');
    await page.waitForFunction(() => document.querySelector('#credential-llm_base_url').value === 'http://localhost:11434/v1');
    await baseUrl.fill('http://localhost:11435/v1');
    await Promise.all([
      page.waitForResponse(resp => resp.url().endsWith('/settings/credentials') && resp.status() === 200),
      page.locator('#model-connection-form .button.primary').click(),
    ]);
    assert.equal(await page.locator('#model-preset-select').inputValue(), localPreset);
    assert.equal(await page.locator('#model-preset-select option').count(), 3);
    // Only the same name and model together count as a duplicate.
    await page.locator('#model-preset-name').fill('本地模型');
    await savePreset.click();
    await page.getByText('此模型已有同名配置，请使用其他名称。', {exact: true}).waitFor();
    assert.equal(await page.locator('[name=llm_model]').inputValue(), 'local-model');
    // A cancelled or failed automatic switch restores the active selection.
    page.once('dialog', dialog => dialog.dismiss());
    await page.locator('#model-preset-select').selectOption(firstPreset);
    assert.equal(await page.locator('#model-preset-select').inputValue(), localPreset);
    assert.equal(await page.locator('#model-preset-name').inputValue(), '本地模型');
    page.on('dialog', dialog => dialog.accept());
    await page.route('**/settings/model-presets/activate', route => route.fulfill({
      status: 400, contentType: 'application/json', body: JSON.stringify({detail: '切换失败'}),
    }), {times: 1});
    await page.locator('#model-preset-select').selectOption(firstPreset);
    await page.getByText('切换失败', {exact: true}).waitFor();
    assert.equal(await page.locator('#model-preset-select').inputValue(), localPreset);
    await page.locator('#rename-model-preset').click();
    const renameName = page.getByLabel('新配置名称');
    assert.equal(await renameName.inputValue(), '本地模型');
    await renameName.fill('常用服务');
    await renameName.press('Enter');
    await page.getByText('配置名称已保存。', {exact: true}).waitFor();
    assert.match(await page.locator('#model-preset-select option:checked').textContent(), /常用服务 · local-model.*当前使用/);
    assert.equal(await page.locator('#model-preset-name').inputValue(), '本地模型');
    const switchPreset = id => Promise.all([page.waitForEvent('load'), page.locator('#model-preset-select').selectOption(id)]);
    await switchPreset(firstPreset);
    await page.waitForURL('**/settings?saved=model-switched#credentials');
    assert.equal(await page.locator('[name=llm_model]').inputValue(), 'changed-model');
    await page.locator('[aria-controls=credential-llm_api_key]').click();
    await page.waitForFunction(() => document.querySelector('#credential-llm_api_key').value === 'fixture-key');
    assert.equal(await page.locator('#credential-llm_api_key').inputValue(), 'fixture-key');
    await page.locator('[aria-controls=credential-llm_api_key]').click();
    await page.evaluate(() => history.replaceState(null, '', '#settings'));
    await switchPreset(localPreset);
    await page.waitForURL('**/settings?saved=model-switched#credentials');
    assert.equal(await page.locator('[name=llm_model]').inputValue(), 'local-model');
    assert.equal(await page.locator('#credential-llm_api_key').getAttribute('data-configured'), 'false');
    await page.locator('[aria-controls=credential-llm_base_url]').click();
    await page.waitForFunction(() => document.querySelector('#credential-llm_base_url').value === 'http://localhost:11435/v1');
    await navigateByClick(page.locator('button[formaction="/settings/model-presets/delete"]'));
    await page.waitForURL('**/settings?saved=model-deleted#credentials');
    assert.equal(await page.locator('#model-preset-select option').count(), 2);
    assert.equal(await page.locator('[name=llm_model]').inputValue(), 'local-model');
    if (process.env.SETTINGS_SCREENSHOT)
      await page.screenshot({path: process.env.SETTINGS_SCREENSHOT, fullPage: false});
    await page.setViewportSize({width: 390, height: 844});
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    const discovery = page.locator('#discovery');
    await discovery.evaluate(section => section.scrollIntoView({behavior: 'instant'}));
    await page.waitForFunction(() => document.querySelector('.settings-section-nav a.active').hash === '#discovery');
    await page.locator('#discovery-mode').selectOption('mixed');
    assert(await page.locator('#conference-options').evaluate(section => section.open));
    await page.locator('#discovery-mode').selectOption('latest');
    assert(!await page.locator('#conference-options').evaluate(section => section.open));
    await page.getByText('alphaXiv 服务与检索参数', {exact: true}).click();
    await page.locator('[name=alphaxiv_fallback_enabled]').uncheck();
    await page.locator('#discovery-provider').selectOption('hybrid');
    assert.match(await page.locator('#provider-help').textContent(), /已关闭/);
    await page.locator('[name=alphaxiv_fallback_enabled]').check();
    assert.match(await page.locator('#provider-help').textContent(), /助手额度/);
    await page.locator('#discovery-provider').selectOption('arxiv');
    assert.match(await page.locator('#provider-help').textContent(), /仅查询 arXiv/);
    const toggle = page.locator('.interest-toggle');
    const checkbox = toggle.locator('input');
    const checked = await checkbox.isChecked();
    await toggle.locator('strong').click();
    assert.equal(await checkbox.isChecked(), !checked);
    const label = await toggle.locator('strong').boundingBox();
    const box = await checkbox.boundingBox();
    assert(Math.abs(label.y - box.y) < 10 && label.x - box.x < 42);
    await page.getByText('关键词、概念组与种子论文', {exact: true}).click();
    await page.locator('[name=positive_keywords]').fill('test keyword');
    await page.getByText('关键词、概念组与种子论文', {exact: true}).click();
    const scrollBeforeSave = await page.evaluate(() => window.scrollY);
    await Promise.all([
      page.waitForResponse(resp => resp.url().endsWith('/settings/config') && resp.status() === 200),
      page.locator('.settings-save').click(),
    ]);
    await page.getByText('全局设置已写入 config.yaml，检索与排序参数已写入当前研究方向档案。', {exact: true}).waitFor();
    assert(Math.abs(await page.evaluate(() => window.scrollY) - scrollBeforeSave) < 5);
    await page.reload();
    assert.equal(await page.locator('[name=positive_keywords]').inputValue(), 'test keyword');
    assert.equal(await page.locator('#discovery-provider').inputValue(), 'arxiv');
    assert.deepEqual(errors, []);
    console.log('Settings desktop/mobile and test/edit/save/preset/switch/rename/delete flows passed.');
  } finally {await browser.close();}
})().catch(error => {console.error(error); process.exitCode = 1;});
