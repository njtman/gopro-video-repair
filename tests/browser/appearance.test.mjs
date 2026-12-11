import { before, after, test } from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { readFile } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { chromium } from 'playwright';

const here = path.dirname(fileURLToPath(import.meta.url));
const root = process.env.GOPRO_BROWSER_ROOT || path.resolve(here, '../..');
const key = 'gopro-recovery-appearance-v1';
const assets = new Set(['index.html', 'appearance.js', 'app.css', 'app.js', 'usage-ui.mjs', 'acknowledgments.mjs', 'adapter.mjs', 'local-adapter.js', 'web-adapter.mjs', 'diagnostics.mjs', 'drop-targets.mjs', 'workspace.mjs', 'workspace-model.mjs', 'legacy-workspace.mjs', 'batch-web.mjs', 'recovery-messages.mjs', 'upload-progress.mjs', 'recovery-progress.mjs', 'i18n.mjs', 'locales/en.mjs', 'locales/fr.mjs', 'locales/es.mjs', 'locales/de.mjs', 'sentry-frontend.mjs', 'sentry-sdk.js', 'sentry-sdk-entry.mjs']);
assets.add('project-links.mjs');
assets.add('project-links.json');
const contentTypes = { '.html': 'text/html', '.css': 'text/css', '.json': 'application/json' };
let server, browser, origin;

before(async () => {
  // These checks exercise actual DOM/CSS, persistence and CSP without encoding
  // footage or claiming to replace the separate recovery end-to-end suite.
  server = createServer(async (request, response) => {
    const name = new URL(request.url, 'http://localhost').pathname.slice(1) || 'index.html';
    if (!assets.has(name)) { response.writeHead(404); response.end(); return; }
    try {
      const data = await readFile(path.join(root, 'apps/ui', name));
      response.writeHead(200, {
        'Content-Type': contentTypes[path.extname(name)] || 'text/javascript',
        'Content-Security-Policy': "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'",
      });
      response.end(data);
    } catch { response.writeHead(500); response.end(); }
  });
  await new Promise((resolve, reject) => { server.once('error', reject); server.listen(0, '127.0.0.1', resolve); });
  origin = 'http://127.0.0.1:' + server.address().port;
  browser = await chromium.launch({ headless: true, channel: process.env.GOPRO_BROWSER_CHANNEL || undefined });
});

after(async () => {
  await browser?.close();
  if (server?.listening) await new Promise(resolve => server.close(resolve));
});

async function session(t, options = {}) {
  const context = await browser.newContext({ viewport: { width: 560, height: 620 }, colorScheme: 'light', ...options });
  t.after(() => context.close());
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  return { context, page, errors };
}

async function background(page) {
  return page.evaluate(() => getComputedStyle(document.documentElement).backgroundColor);
}

test('System follows live OS changes while explicit Light/Dark overrides persist across reload', async t => {
  const { page, errors } = await session(t);
  await page.goto(origin);
  await page.locator('#settings-open').click();
  const select = page.locator('#appearance-select');
  assert.equal(await select.inputValue(), 'system');
  assert.equal(await background(page), 'rgb(251, 251, 252)');
  await page.emulateMedia({ colorScheme: 'dark' });
  assert.equal(await background(page), 'rgb(36, 36, 38)');
  await select.selectOption('light');
  assert.equal(await background(page), 'rgb(251, 251, 252)');
  await select.selectOption('dark');
  await page.emulateMedia({ colorScheme: 'light' });
  assert.equal(await background(page), 'rgb(36, 36, 38)');
  await page.reload();
  assert.equal(await select.inputValue(), 'dark');
  assert.equal(await background(page), 'rgb(36, 36, 38)');
  await page.locator('#settings-open').click();
  await select.selectOption('system');
  assert.equal(await background(page), 'rgb(251, 251, 252)');
  await select.focus();
  assert.equal(await select.evaluate(element => document.activeElement === element), true);
  assert.deepEqual(errors, []);
});

test('Settings still opens when project link configuration cannot load', async t => {
  const { page, errors } = await session(t);
  await page.route('**/project-links.json', route => route.abort());
  await page.goto(origin);
  await page.getByRole('button', { name: 'Settings' }).click();
  assert.equal(await page.getByRole('dialog', { name: 'Settings' }).isVisible(), true);
  assert.equal(await page.locator('#feedback-link').isVisible(), false);
  assert.deepEqual(errors, []);
});

test('stored preference is applied before the stylesheet loads, under script-src self', async t => {
  const { context, page, errors } = await session(t);
  await context.addInitScript(key => localStorage.setItem(key, 'dark'), key);
  let release;
  await page.route('**/app.css', route => new Promise(resolve => {
    release = () => { route.continue().finally(resolve); };
  }));
  const navigation = page.goto(origin);
  try {
    await page.waitForFunction(() => document.documentElement.dataset.appearance === 'dark');
    assert.equal(await page.evaluate(() => document.styleSheets.length), 0);
  } finally {
    release?.(); await navigation;
  }
  assert.equal(await background(page), 'rgb(36, 36, 38)');
  assert.deepEqual(errors, []);
});

test('blocked storage leaves appearance selectable without JavaScript errors', async t => {
  const { context, page, errors } = await session(t);
  await context.addInitScript(() => Object.defineProperty(window, 'localStorage', {
    get() { throw new DOMException('Storage blocked', 'SecurityError'); },
  }));
  await page.goto(origin);
  await page.locator('#settings-open').click();
  await page.getByRole('combobox', { name: 'Appearance' }).selectOption('dark');
  assert.equal(await background(page), 'rgb(36, 36, 38)');
  assert.match(await page.locator('#appearance-status').textContent(), /storage is unavailable/);
  await page.reload();
  assert.equal(await page.locator('#appearance-select').inputValue(), 'system');
  assert.deepEqual(errors, []);
});

test('preferences synchronize across tabs and survive the Next video adapter reset', async t => {
  const { context, page, errors } = await session(t);
  await page.goto(origin);
  const other = await context.newPage(); await other.goto(origin);
  await page.locator('#settings-open').click();
  await page.getByRole('combobox', { name: 'Appearance' }).selectOption('dark');
  await other.waitForFunction(() => document.documentElement.dataset.appearance === 'dark');
  assert.equal(await other.locator('#appearance-select').inputValue(), 'dark');
  const stored = await page.evaluate(async key => {
    localStorage.setItem('gopro-recovery-web-v1', 'test workspace');
    const { BatchWeb } = await import('/batch-web.mjs');
    await new BatchWeb().reset();
    return { appearance: localStorage.getItem(key), workspace: localStorage.getItem('gopro-recovery-web-v1') };
  }, key);
  assert.deepEqual(stored, { appearance: 'dark', workspace: null });
  await page.reload();
  assert.equal(await page.locator('#appearance-select').inputValue(), 'dark');
  assert.equal(await background(page), 'rgb(36, 36, 38)');
  assert.deepEqual(errors, []);
});

test('web workspace localizes, opens the file chooser and hides the output-folder picker', async t => {
  const { page, errors } = await session(t);
  await page.goto(origin);
  await page.waitForFunction(() => document.querySelector('#batch-output-choice')?.hidden === true);
  await page.locator('#settings-open').click();
  await page.getByRole('combobox', { name: 'Language' }).selectOption('fr');
  await page.locator('#settings-close').click();
  await page.waitForFunction(() => document.querySelector('#batch-status')?.textContent === 'Choisissez vos fichiers pour continuer');
  assert.equal(await page.getByRole('heading', { level: 1 }).textContent(), 'GoPro Video Repair');
  assert.equal(await page.title(), 'GoPro Video Repair');
  assert.match(await page.locator('#reporting-consent-heading').textContent(), /GoPro Video Repair/);

  const chooserPromise = page.waitForEvent('filechooser');
  await page.getByRole('button', { name: 'Ajouter des vidéos…' }).click();
  const chooser = await chooserPromise;
  assert.equal(await chooser.isMultiple(), true);
  assert.deepEqual(errors, []);
});

async function reportingHarness(page) {
  const state = { configured:true, usageConfigured:true, webConfigured:false, backendConfigured:true,
    enabled:false, usageEnabled:false, consentDecided:false, metadata:{environment:'development',release:'test'} };
  const events=[];
  await page.route('**/api/reporting', async route => {
    if(route.request().method()==='POST') {
      const value=route.request().postDataJSON();
      if('enabled' in value)state.enabled=value.enabled;
      if('usage_enabled' in value)state.usageEnabled=value.usage_enabled;
      if('consent' in value) {
        state.enabled=value.consent;
        state.usageEnabled=value.consent;
      }
      state.consentDecided=true;
    }
    await route.fulfill({json:state});
  });
  await page.route('**/api/usage',async route=>{events.push(route.request().postDataJSON());await route.fulfill({json:{accepted:true}});});
  return {state,events};
}

test('first-run consent waits for a decision and Settings keeps crash and usage choices independent across refresh', async t => {
  const {page,errors}=await session(t);
  const {state,events}=await reportingHarness(page);
  await page.goto(origin);
  await page.locator('#reporting-consent-dialog').waitFor({state:'visible'});
  assert.deepEqual(events,[]);
  await page.locator('#reporting-consent-yes').click();
  await page.locator('#reporting-consent-dialog').waitFor({state:'hidden'});
  assert.equal(state.enabled,true);assert.equal(state.usageEnabled,true);
  await page.waitForFunction(()=>!document.querySelector('#usage-analytics-enabled').disabled);
  await page.locator('#settings-open').click();
  assert.equal(await page.locator('#settings-dialog').isVisible(),true);
  assert.equal(await page.locator('.settings-content').evaluate(content => content.scrollTop),0);
  for (const id of ['language-select','appearance-select','acknowledgments-open']) {
    assert.equal(await page.locator('#'+id).evaluate(element => Boolean(element.closest('#settings-dialog'))),true);
    assert.equal(await page.locator('#'+id).isVisible(),true);
  }
  await page.locator('#crash-reporting-enabled').uncheck();
  await page.waitForFunction(()=>!document.querySelector('#crash-reporting-enabled').disabled);
  assert.equal(state.enabled,false);assert.equal(state.usageEnabled,true);
  assert.equal(await page.locator('#crash-reporting-status').isHidden(),true);
  await page.locator('#usage-analytics-enabled').uncheck();
  await page.waitForFunction(()=>!document.querySelector('#usage-analytics-enabled').disabled);
  assert.equal(state.usageEnabled,false);
  await page.reload();
  await page.waitForFunction(()=>document.querySelector('#batch-output-choice').hidden);
  assert.equal(await page.locator('#reporting-consent-dialog').isVisible(),false);
  await page.locator('#settings-open').click();
  assert.equal(await page.locator('#crash-reporting-enabled').isChecked(),false);
  assert.equal(await page.locator('#usage-analytics-enabled').isChecked(),false);
  assert.ok(events.some(event=>event.action==='app_opened'));
  assert.deepEqual(errors,[]);
});

test('No thanks and Escape persist a first-run opt-out without sending usage', async t => {
  for(const escape of [false,true]) {
    const {page,errors}=await session(t);const {state,events}=await reportingHarness(page);
    await page.goto(origin);await page.locator('#reporting-consent-dialog').waitFor({state:'visible'});
    if(escape)await page.keyboard.press('Escape');else await page.locator('#reporting-consent-no').click();
    await page.locator('#reporting-consent-dialog').waitFor({state:'hidden'});
    assert.equal(state.consentDecided,true);assert.equal(state.enabled,false);assert.equal(state.usageEnabled,false);
    await page.reload();await page.waitForFunction(()=>document.querySelector('#batch-output-choice').hidden);
    assert.equal(await page.locator('#reporting-consent-dialog').isVisible(),false);
    assert.deepEqual(events,[]);assert.deepEqual(errors,[]);
  }
});


test('upgrading asks once for both crash reports and usage after a prior crash decision', async t => {
  for(const previous of [false,true])for(const answer of [false,true]) {
    const {page,errors}=await session(t);const {state,events}=await reportingHarness(page);
    state.enabled=previous;
    await page.goto(origin);await page.locator('#reporting-consent-dialog').waitFor({state:'visible'});
    assert.match(await page.locator('#reporting-consent-heading').textContent(),/Help improve/);
    assert.match(await page.locator('#reporting-consent-detail').textContent(),/Share crash reports and usage counts/);
    assert.deepEqual(events,[]);
    await page.locator(answer?'#reporting-consent-yes':'#reporting-consent-no').click();
    await page.locator('#reporting-consent-dialog').waitFor({state:'hidden'});
    assert.equal(state.enabled,answer);assert.equal(state.usageEnabled,answer);
    await page.reload();await page.waitForFunction(()=>document.querySelector('#batch-output-choice').hidden);
    assert.equal(await page.locator('#reporting-consent-dialog').isVisible(),false);
    assert.deepEqual(errors,[]);
  }
});
