// The backups page reloads once a cloud backup or import finishes, whatever its address.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

const source = fs.readFileSync(path.join(__dirname, '../src/paperloom/static/settings.js'), 'utf8');

async function finish(address) {
  const timers = [];
  const navigations = [];
  const page = new URL(address);
  const location = {
    get href() { return page.href; }, get pathname() { return page.pathname; },
    get search() { return page.search; }, get hash() { return page.hash; },
    reload() { navigations.push(['reload', page.pathname + page.search + page.hash]); },
    replace(target) { navigations.push(['replace', target]); },
  };
  const progress = {value: 40, textContent: ''};
  const section = {querySelector: selector => progress};
  vm.runInNewContext(source, {
    URL,
    setTimeout: callback => timers.push(callback),
    document: {
      querySelector: selector => selector === '#cloud[data-cloud-running]' ? section : null,
      querySelectorAll: () => [],
    },
    window: {
      location,
      history: {replaceState(state, title, target) { const next = new URL(target); page.hash = next.hash; }},
      addEventListener() {},
      PaperLoom: {
        scopedFetch: async () => ({ok: true, json: async () => ({running: null})}),
        readJson: response => response.json(),
        toast() {},
      },
    },
  });
  assert.equal(timers.length, 1, 'The page starts following the running operation');
  await timers.shift()();
  return navigations;
}

(async () => {
  // Same page: only the fragment differs, so the page must reload instead of scrolling.
  assert.deepEqual(await finish('https://example.test/backups'), [['reload', '/backups#cloud']]);
  assert.deepEqual(await finish('https://example.test/backups#cloud'), [['reload', '/backups#cloud']]);
  // After a submission the notice query goes away with a full navigation.
  assert.deepEqual(await finish('https://example.test/backups?cloud_notice=started#cloud'),
                   [['replace', 'https://example.test/backups#cloud']]);
  console.log('Backups page reloads after a finished cloud operation');
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
