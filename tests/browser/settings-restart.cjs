// Point this at an isolated PaperLoom CLI or managed test instance.
const assert = require('node:assert/strict');
const {chromium} = require('playwright');

(async () => {
  const url = process.env.SETTINGS_RESTART_FIXTURE_URL;
  assert.ok(url, 'Pass an isolated fixture URL to exercise a real service restart');
  const browser = await chromium.launch({channel:'msedge', headless:true});
  try {
    const page = await browser.newPage();
    await page.goto(url + '/settings#general');
    const button = page.getByRole('button',{name:'重启服务'});
    const original = await button.getAttribute('data-instance');
    assert.ok(original && await button.isEnabled());
    page.once('dialog', dialog=>dialog.dismiss());
    await button.click();
    assert.equal(await button.isEnabled(),true);
    page.once('dialog', dialog=>dialog.accept());
    await button.click();
    await page.waitForFunction(old=>{
      const btn=document.querySelector('#restart-service');
      return btn && !btn.disabled && btn.dataset.instance !== old;
    }, original, {timeout:90000});
    assert.equal(page.url(),url+'/settings#general');
    const stale = await page.request.post(url+'/api/service/restart', {headers:{'x-paperloom-instance':original}});
    assert.equal(stale.status(),409);
    console.log('PASS cancel, restart, new instance, same settings section, stale request rejection');
  } finally {await browser.close();}
})().catch(error=>{console.error(error);process.exit(1)});
