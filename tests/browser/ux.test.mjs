import { before, after, test } from 'node:test';
import assert from 'node:assert/strict';
import { spawn, execFile } from 'node:child_process';
import { once } from 'node:events';
import { mkdtemp, mkdir, rm, writeFile, copyFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';
import { chromium } from 'playwright';

const here = path.dirname(fileURLToPath(import.meta.url));
const root = process.env.GOPRO_BROWSER_ROOT || path.resolve(here, '../..');
const python = process.env.GOPRO_TEST_PYTHON || 'python3';
const execute = promisify(execFile);
let temporary, fixture, browser;

async function eventually(check, timeout = 15000) {
  const deadline = Date.now() + timeout;
  let last;
  while (Date.now() < deadline) {
    try { return await check(); } catch (error) { last = error; }
    await new Promise(resolve => setTimeout(resolve, 30));
  }
  throw last || new Error('Timed out waiting for recovery interface');
}

before(async () => {
  temporary = await mkdtemp(path.join(tmpdir(), 'gopro-recovery-ux-'));
  fixture = path.join(temporary, 'fixture');
  await execute(python, ['-B', path.join(root, 'tests/create_desktop_fixture.py'), fixture]);
  browser = await chromium.launch({ headless: true, channel: process.env.GOPRO_BROWSER_CHANNEL || undefined });
});

after(async () => {
  await browser?.close();
  if (temporary) await rm(temporary, { recursive: true, force: true });
});

async function server(t, controlled = false) {
  const directory = await mkdtemp(path.join(temporary, 'store-'));
  const tools = JSON.parse((await execute(python, ['-c',
    'import json,shutil,sys; print(json.dumps([shutil.which(sys.argv[1]),shutil.which(sys.argv[2])]))',
    process.env.GOPRO_TEST_FFMPEG || 'ffmpeg', process.env.GOPRO_TEST_FFPROBE || 'ffprobe'])).stdout);
  assert.ok(tools.every(Boolean), 'Browser checks need FFmpeg and ffprobe');
  const child = spawn(python, ['-B', path.join(here, 'server_runner.py'), '--root', root,
    '--data-dir', directory, '--ffmpeg', tools[0], '--ffprobe', tools[1],
    ...(controlled ? ['--controlled'] : [])],
  { stdio: ['ignore', 'pipe', 'pipe'], env: { ...process.env, PYTHONDONTWRITEBYTECODE: '1' } });
  const exited = once(child, 'exit');
  let stderr = '', text = '';
  child.stderr.on('data', data => { stderr = (stderr + data).slice(-10000); });
  t.after(async () => {
    if (child.exitCode !== null || child.signalCode !== null) return;
    child.kill('SIGTERM');
    let timer;
    await Promise.race([exited, new Promise((_, reject) => {
      timer = setTimeout(() => { child.kill('SIGKILL'); reject(new Error('Test server failed to stop: ' + stderr)); }, 10000);
    })]).finally(() => clearTimeout(timer));
  });
  return new Promise((resolve, reject) => {
    child.stdout.on('data', data => {
      text += data;
      if (text.includes('\n')) {
        try { resolve({ ...JSON.parse(text.split('\n')[0]), directory }); }
        catch (error) { reject(error); }
      }
    });
    child.once('error', reject);
    child.once('exit', code => reject(new Error(`Test server exited ${code}: ${stderr}`)));
  });
}

async function session(t, service, compact = false) {
  const context = await browser.newContext({ acceptDownloads: true,
    viewport: compact ? { width: 560, height: 620 } : { width: 1000, height: 850 },
    colorScheme: compact ? 'dark' : 'light' });
  t.after(() => context.close());
  const page = await context.newPage(), errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.goto(service.url);
  // Enabled HTML controls do not prove async workspace initialization is finished.
  await page.locator('#batch-output-choice').waitFor({ state: 'hidden' });
  await eventually(async () => assert.equal(await page.locator('[data-role="damaged"]').isEnabled(), true));
  assert.equal(await page.locator('#appearance-select').inputValue(), 'system');
  return { page, context, errors };
}

async function choose(page, role, files) {
  if (role === 'lrv' && !await page.locator('.telemetry').evaluate(node => node.open)) await page.locator('.telemetry > summary').click();
  const chooser = page.waitForEvent('filechooser');
  await page.locator(`[data-role="${role}"]`).click();
  await (await chooser).setFiles(files);
}

async function prepareBatch(page, clips) {

  await choose(page, 'damaged', clips);
  await eventually(async () => assert.equal(await page.locator('[data-role="reference"]').isEnabled(), true));
  await choose(page, 'reference', path.join(fixture, 'good.MP4'));
  await eventually(async () => assert.equal(await page.locator('#batch-start').isEnabled(), true));
}

async function containedFooter(page) {
  const viewport = page.viewportSize(), bounds = await page.locator('footer').boundingBox();
  assert.ok(bounds && bounds.y >= 0 && bounds.y + bounds.height <= viewport.height + 1,
    'Recovery controls stay within the viewport');
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true,
    'Compact recovery has no horizontal document overflow');
  return bounds;
}

async function screenshot(page, name) {
  if (!process.env.GOPRO_UX_ARTIFACTS) return;
  await mkdir(process.env.GOPRO_UX_ARTIFACTS, { recursive: true });
  await page.screenshot({ path: path.join(process.env.GOPRO_UX_ARTIFACTS, name + '.png') });
}

// Tests below exercise real DOM/CSS and HTTP workers. Controlled execution is
// only used to hold a stage long enough to inspect active/cancelled states.

test('single recovery gives a brief actionable failure with technical details confined to Advanced', async t => {
  const service = await server(t);
  const { page, context, errors } = await session(t, service);
  const damaged = path.join(temporary, 'unsupported-single.MP4');
  await writeFile(damaged, 'Synthetic unsupported GoPro video.');
  await choose(page, 'damaged', damaged);
  await eventually(async () => assert.equal(await page.locator('[data-role="reference"]').isEnabled(), true));
  await choose(page, 'reference', path.join(fixture, 'good.MP4'));
  await eventually(async () => assert.equal(await page.locator('#batch-start').isEnabled(), true));
  await page.locator('#batch-start').click();
  await eventually(async () => assert.equal(await page.locator('#batch-queue > li').getAttribute('data-status'), 'failed'));
  assert.equal(await page.locator('#donation-prompt').isVisible(), false);
  const friendly = await page.locator('#batch-queue .batch-error').innerText();
  assert.ok(friendly.length < 700);
  assert.match(friendly, /choose|try|reference|file|supported|recover/i);
  assert.doesNotMatch(friendly, /GP 00 01|hvcC|Traceback|ffmpeg|ffprobe|\[storage\]/i);
  const saved = await page.evaluate(() => JSON.parse(localStorage.getItem('gopro-recovery-batch-v1')));
  const snapshot = await (await context.request.get(service.url + 'api/batches/' + saved.batchId)).json();
  assert.equal(snapshot.clips[0].status, 'failed');
  assert.equal(friendly.includes(snapshot.clips[0].error.message), false);
  await page.locator('#batch-queue button', { hasText: 'View details' }).click();
  await eventually(async () => assert.ok((await page.locator('#batch-technical-list').innerText()).includes(snapshot.clips[0].error.message)));
  await containedFooter(page);
  assert.deepEqual(errors, []);
});

test('batch outcomes use readable symbols, prominent downloads and collapsed read-only input details', async t => {
  const service = await server(t);
  const { page, context, errors } = await session(t, service);
  const damaged = path.join(temporary, 'unsupported-batch.MP4');
  await writeFile(damaged, 'Synthetic unsupported damaged clip.');
  await prepareBatch(page, [path.join(fixture, 'GX000001.MP4'), damaged]);
  const rows = page.locator('#batch-queue > li');
  assert.equal(await rows.nth(0).locator('select').count(), 2, 'Preparation still permits pairing correction');
  await page.locator('#batch-start').click();
  await eventually(async () => assert.match(await page.locator('#batch-status').textContent(), /2 of 2.*completed/), 30000);
  assert.deepEqual(await rows.locator('.batch-clip-status').allTextContents(), ['Recovered', 'Not recovered']);
  assert.equal(await page.locator('#app-brand').getAttribute('data-state'), 'idle');
  assert.equal(await rows.locator('.processing-spinner').count(), 0, 'Completed and failed clips no longer animate');
  assert.equal(await page.locator('#batch-stage-name').textContent(), 'Recovery finished with errors');
  assert.equal(await page.locator('#batch-stage-name').evaluate(node => node === document.activeElement), true);
  assert.match(await page.locator('#batch-progress-context').textContent(), /1 recovered · 1 not recovered/);
  assert.equal(await page.locator('#batch-stage-track').isVisible(), false);
  assert.equal(await rows.nth(0).locator('.batch-outcome').getAttribute('aria-hidden'), 'true');
  assert.match(await rows.nth(0).locator('.batch-outcome').textContent(), /✓|✔/);
  assert.match(await rows.nth(1).locator('.batch-outcome').textContent(), /×|✕|✖|✗/);
  assert.equal(await rows.locator('select').count(), 0, 'Execution cards do not show disabled form controls');
  const details = rows.nth(0).locator('.batch-pairing-details');
  assert.equal(await details.evaluate(node => node.open), false);
  await details.locator('summary').click();
  assert.match(await details.innerText(), /good\.MP4/);
  assert.match(await details.innerText(), /without|no .*LRV|no telemetry/i);
  const download = rows.nth(0).getByRole('link', { name: /Download recovered video.*GX000001/i });
  assert.equal(await download.isVisible(), true);
  assert.ok((await download.boundingBox()).height >= 32, 'Download is a substantial click target');
  const file = page.waitForEvent('download');
  await download.click();
  const received = await file;
  assert.equal(received.suggestedFilename(), 'GX000001-fixed.MP4');
  const output = path.join(temporary, 'ux-recovered.MP4');
  await received.saveAs(output);
  const ffmpeg = process.env.GOPRO_TEST_FFMPEG || 'ffmpeg';
  assert.equal((await execute(ffmpeg, ['-v', 'error', '-xerror', '-i', output, '-f', 'null', '-'])).stderr, '');
  const saved = await page.evaluate(() => JSON.parse(localStorage.getItem('gopro-recovery-batch-v1')));
  const canonical = await (await context.request.get(service.url + 'api/batches/' + saved.batchId)).json();
  const raw = canonical.clips[1].error.message;
  assert.equal((await rows.nth(1).innerText()).includes(raw), false);
  assert.doesNotMatch(await rows.nth(1).innerText(), /GP 00 01|ffmpeg|Traceback|\[storage\]/i);
  const advanced = page.locator('#batch-storage');
  assert.equal(await advanced.evaluate(node => node.open), false);
  await screenshot(page, 'mixed-outcomes-wide-light');
  await advanced.locator('summary').first().click();
  if (!await page.locator('#batch-technical').evaluate(node => node.open))
    await page.locator('#batch-technical > summary').click();
  await eventually(async () => assert.ok((await page.locator('#batch-technical-list').innerText()).includes(raw)));
  assert.equal(await page.locator('#batch-retry').isVisible(), true);
  await containedFooter(page);
  assert.deepEqual(errors, []);
});

test('donation reminders follow successful recoveries and a persistent opt-out', async t => {
  const service = await server(t);
  const context = await browser.newContext();
  t.after(() => context.close());
  const donation = 'https://buymeacoffee.com/tancer';
  const page = await context.newPage();
  await page.goto(service.url);
  await page.locator('#batch-panel[aria-busy="false"]').waitFor();
  const prompt = page.locator('#donation-prompt');
  const damaged = path.join(fixture, 'GX000001.MP4');
  const second = path.join(temporary, 'GX000002-donation.MP4');
  await copyFile(damaged, second);
  const recover = async clips => {
    await prepareBatch(page, clips);
    await page.locator('#batch-start').click();
    await eventually(async () => {
      assert.equal(await page.locator('#batch-queue [data-status="completed"]').count(), clips.length);
      assert.equal(await page.locator('#batch-new').isVisible(), true);
    });
  };
  const reset = async () => {
    await page.locator('#batch-new').click();
    await page.locator('#batch-cleanup-confirm').click();
    await eventually(async () => assert.equal(await page.locator('#batch-queue > li').count(), 0));
  };

  assert.equal(await prompt.isVisible(), false);
  await recover([damaged, second]);
  assert.equal(await prompt.isVisible(), true);
  assert.equal(await page.locator('#batch-queue .download-primary').count(), 2);
  assert.equal(await page.locator('#donation-prompt-link').getAttribute('href'), donation);
  await page.locator('#donation-dismiss').click();
  assert.equal(await prompt.isVisible(), false);
  await page.reload();
  await page.locator('#batch-new').waitFor();
  assert.equal(await prompt.isVisible(), false);

  await reset();
  await recover([damaged]);
  assert.equal(await prompt.isVisible(), true);
  await page.locator('#donation-opt-out').check();
  await page.reload();
  await page.locator('#batch-new').waitFor();
  await reset();
  await recover([damaged]);
  assert.equal(await prompt.isVisible(), false);
});

test('Settings keeps localized support buttons visible with one-line labels', async t => {
  const service = await server(t);
  const { page } = await session(t, service);
  await page.setViewportSize({ width: 510, height: 470 });
  await page.locator('#settings-open').click();
  assert.equal(await page.locator('#feedback-link').getAttribute('href'), 'https://github.com/njtman/gopro-video-repair/issues');
  assert.equal(await page.locator('#donation-settings-link').getAttribute('href'), 'https://buymeacoffee.com/tancer');
  assert.equal(await page.locator('#donation-settings-link').isVisible(), true);
  const actions = page.locator('.settings-actions .project-action');
  const actionSizes = await actions.evaluateAll(nodes => nodes.map(node => [node.offsetWidth, node.offsetHeight]));
  assert.equal(actionSizes.length, 3);
  const footer = page.locator('.settings-footer');
  const y = (await footer.boundingBox()).y;
  const positions = await actions.evaluateAll(nodes => nodes.map(node => node.getBoundingClientRect().top));
  const scrolled = await page.locator('.settings-content').evaluate(content => {
    content.scrollTop = content.scrollHeight;
    return content.scrollTop;
  });
  assert.ok(scrolled > 0, 'The preferences overflow at the short viewport height');
  assert.deepEqual(await actions.evaluateAll(nodes => nodes.map(node => node.getBoundingClientRect().top)), positions);
  assert.ok(positions.every((top, index) => top >= 0 && top + actionSizes[index][1] <= y));
  const licenses = page.locator('#acknowledgments-open');
  await licenses.click();
  await page.locator('#acknowledgments-dialog').waitFor({ state: 'visible' });
  await page.locator('#acknowledgments-close').click();
  assert.equal((await footer.boundingBox()).y, y);
  assert.equal(await licenses.evaluate(node => node === document.activeElement), true);

  const translatedLabels = {
    en: ['Report a bug', 'Licenses', 'Buy me a coffee'],
    fr: ['Signaler un bug', 'Licences', 'Offrez-moi un café'],
    de: ['Fehler melden', 'Lizenzen', 'Spendiere mir einen Kaffee'],
    es: ['Informar de un error', 'Licencias', 'Invítame a un café'],
  };
  for (const [locale, labels] of Object.entries(translatedLabels)) {
    await page.locator('#language-select').selectOption(locale);
    await eventually(async () => assert.deepEqual(await actions.allTextContents(), labels));
    for (const width of [560, 320]) {
      await page.setViewportSize({ width, height: 470 });
      const layout = await actions.evaluateAll(nodes => nodes.map(node => {
        const label = document.createRange();
        label.selectNode(node.lastChild);
        const box = node.getBoundingClientRect();
        const textBox = label.getBoundingClientRect();
        return {
          row: box.top,
          fits: label.getClientRects().length === 1 && textBox.left >= box.left &&
            textBox.right <= box.right && box.left >= 0 && box.right <= innerWidth,
        };
      }));
      assert.ok(layout.every(action => action.fits), `${locale} at ${width}px keeps each full label on one line`);
      const rows = new Set(layout.map(action => action.row)).size;
      if (locale === 'en' && width === 560) assert.equal(rows, 1, 'The shorter English labels fit in one row');
      if (width === 320) assert.ok(rows > 1, `${locale} moves whole buttons to new rows on narrow screens`);
    }
  }
});

test('keyboard scrolling reaches file selection in a short browser window', async t => {
  const service = await server(t);
  const { page, errors } = await session(t, service);
  await page.setViewportSize({ width: 480, height: 340 });
  const add = page.getByRole('button', { name: 'Add videos…' });
  const footer = page.locator('footer');
  // Font metrics and viewport wrapping differ across runner platforms.
  const buttonTop = await add.evaluate(node => node.getBoundingClientRect().top + window.scrollY);
  const height = Math.floor(buttonTop) - 8;
  await page.setViewportSize({ width: 480, height });
  assert.ok((await add.boundingBox()).y >= height, 'Upload button starts below the viewport');
  await page.keyboard.press('PageDown');
  await eventually(async () => {
    assert.ok(await page.evaluate(() => window.scrollY > 0));
    const upload = await add.boundingBox();
    assert.ok(upload.y >= 0 && upload.y + upload.height <= (await footer.boundingBox()).y);
  });
  await page.keyboard.press('Tab');
  await page.keyboard.press('Tab');
  assert.equal(await add.evaluate(button => document.activeElement === button), true);
  await containedFooter(page);
  assert.deepEqual(errors, []);
});

test('compact System-dark recovery shows the active step and keeps logs, footer and keyboard focus contained', async t => {
  const service = await server(t, true);
  const { page, errors } = await session(t, service, true);
  await prepareBatch(page, [path.join(fixture, 'GX000001.MP4')]);
  await page.locator('#batch-start').click();
  const row = page.locator('#batch-queue > li').first();
  await eventually(async () => assert.equal(await row.locator('.batch-clip-status').textContent(), 'Recovering'));
  await eventually(async () => assert.match(await page.locator('#batch-stage-detail').textContent(), /Step 4 of 7/));
  assert.match(await page.locator('#batch-progress-context').textContent(), /GX000001.MP4/);
  assert.equal(await page.locator('#batch-stage-track li').count(), 7);
  assert.equal(await page.locator('#batch-stage-track li.current').textContent(), 'Decode');
  assert.equal(await row.locator('.stage-track, progress').count(), 0, 'Cards do not duplicate the shared tracker');
  const inputDetails = row.locator('.batch-pairing-details');
  await screenshot(page, 'active-card-compact-system-dark');
  await inputDetails.locator('summary').click();
  await inputDetails.locator('summary').focus();
  await page.locator('#batch-storage > summary').click();
  await page.locator('#batch-diagnostics').waitFor({ state: 'visible' });
  await page.locator('#batch-diagnostics > summary').click();
  await eventually(async () => assert.match(await page.locator('#batch-log').textContent(), /Synthetic browser test/));
  const footer = await containedFooter(page);
  await inputDetails.locator('summary').focus();
  const previousLog = await page.locator('#batch-log').textContent();
  await eventually(async () => assert.notEqual(await page.locator('#batch-log').textContent(), previousLog));
  assert.equal(await inputDetails.evaluate(node => node.open), true, 'Input details remain open across polling');
  assert.equal(await inputDetails.locator('summary').evaluate(node => document.activeElement === node), true,
    'Keyboard focus survives card updates');
  assert.ok((await page.locator('#batch-log').boundingBox()).height <= 300, 'Live diagnostics remain capped');
  assert.equal((await containedFooter(page)).y, footer.y, 'New logs do not push recovery controls down');
  const dark = await page.evaluate(() => getComputedStyle(document.documentElement).backgroundColor);
  await page.emulateMedia({ colorScheme: 'light' });
  const light = await page.evaluate(() => getComputedStyle(document.documentElement).backgroundColor);
  assert.notEqual(dark, light, 'System preference follows appearance changes during recovery');
  await page.emulateMedia({ colorScheme: 'dark' });
  await screenshot(page, 'active-compact-system-dark');
  await page.locator('#batch-log').scrollIntoViewIfNeeded();
  await screenshot(page, 'advanced-logs-compact-system-dark');
  await page.locator('#batch-cancel-current').click();
  await eventually(async () => assert.equal(await row.locator('.batch-clip-status').textContent(), 'Cancelled'));
  assert.equal(await page.locator('#batch-retry').isVisible(), true);
  assert.deepEqual(errors, []);
});

test('multi-file upload shows each waiting/uploading/uploaded state and retries after cancellation without duplicating acknowledged files', async t => {
  const service = await server(t);
  const { page, context, errors } = await session(t, service);
  const files = [path.join(fixture, 'GX000001.MP4'), path.join(temporary, 'GX000002.MP4'), path.join(temporary, 'GX000003.MP4')];
  await Promise.all(files.slice(1).map(filename => copyFile(files[0], filename)));
  const uploads = [];
  let release, heldRoute;
  await page.route('**/api/uploads?**', async route => {
    if (new URL(route.request().url()).searchParams.get('role') !== 'damaged') return route.continue();
    uploads.push(new URL(route.request().url()).searchParams.get('name'));
    if (uploads.length !== 2) return route.continue();
    heldRoute = route;
    await new Promise(resolve => { release = resolve; });
    await route.continue().catch(() => {});
  });
  t.after(() => release?.());

  await choose(page, 'damaged', files);
  const rows = page.locator('#batch-upload-list li[data-upload-id]');
  await eventually(async () => {
    assert.equal(await rows.count(), 3);
    assert.match(await rows.nth(0).innerText(), /GX000001\.MP4[\s\S]*Uploaded/);
    assert.match(await rows.nth(1).innerText(), /GX000002\.MP4[\s\S]*Uploading/);
    assert.match(await rows.nth(2).innerText(), /GX000003\.MP4[\s\S]*Waiting/);
  });
  assert.match(await page.locator('#batch-upload-overall').textContent(), /1.*3/);
  assert.equal(await rows.nth(1).getByRole('progressbar', { name: /Upload progress for GX000002\.MP4/i }).isVisible(), true);
  await eventually(() => assert.ok(heldRoute, 'The second request is held before testing cancellation'));
  await containedFooter(page);
  await screenshot(page, 'per-file-upload-progress');
  await page.locator('#batch-cancel-upload').click();
  await heldRoute.abort('aborted').catch(() => {});
  release();
  await eventually(async () => assert.equal(await page.locator('#batch-upload-retry').isEnabled(), true));
  assert.match(await rows.nth(0).innerText(), /Uploaded/);
  assert.match(await rows.nth(1).innerText(), /Cancelled/);
  assert.match(await rows.nth(2).innerText(), /Waiting|Cancelled/);
  await page.locator('#batch-upload-retry').click();
  await eventually(async () => {
    assert.equal(await page.locator('[data-role="reference"]').isEnabled(), true);
    assert.ok((await rows.allTextContents()).every(text => text.includes('Uploaded')));
  });
  assert.equal(uploads.filter(name => name === 'GX000001.MP4').length, 1,
    'An acknowledged upload is never sent again during retry');
  assert.equal((await (await context.request.get(service.url + 'api/storage')).json()).upload_count, 3);
  assert.equal(await page.locator('#batch-queue > li').count(), 3);
  assert.deepEqual(errors, []);
});

test('single and serial batch recovery share the same tracker and advance to the next filename', async t => {
  const service = await server(t, true);
  const { page, errors } = await session(t, service);
  await choose(page, 'damaged', path.join(fixture, 'GX000001.MP4'));
  await eventually(async () => assert.equal(await page.locator('[data-role="reference"]').isEnabled(), true));
  await choose(page, 'reference', path.join(fixture, 'good.MP4'));
  await eventually(async () => assert.equal(await page.locator('#batch-start').isEnabled(), true));
  await page.locator('#batch-start').click();
  await eventually(async () => assert.match(await page.locator('#batch-stage-detail').textContent(), /Step 4 of 7/));
  const appearance = async selector => page.locator(selector).evaluate(track => ({
    labels: [...track.children].map(item => item.textContent),
    classes: [...track.children].map(item => item.className),
    styles: ['display', 'gap', 'fontSize', 'color'].map(key => getComputedStyle(track)[key]),
    bar: ['height', 'backgroundColor', 'borderRadius'].map(key => getComputedStyle(track.children[3], '::before')[key]),
  }));
  const single = await appearance('#batch-stage-track');
  await page.locator('#batch-cancel-current').click();
  await eventually(async () => assert.equal(await page.locator('#batch-cancel-current').isVisible(), false));
  await page.locator('#batch-new').click(); await page.locator('#batch-cleanup-confirm').click();
  await eventually(async () => assert.equal(await page.locator('#batch-queue > li').count(), 0));
  const second = path.join(temporary, 'GX000002.MP4');
  await copyFile(path.join(fixture, 'GX000001.MP4'), second);
  await prepareBatch(page, [path.join(fixture, 'GX000001.MP4'), second]);
  await page.locator('#batch-start').click();
  await eventually(async () => assert.match(await page.locator('#batch-stage-detail').textContent(), /Step 4 of 7/));
  assert.deepEqual(await appearance('#batch-stage-track'), single, 'Labels, stages and bar styling match exactly');
  assert.match(await page.locator('#batch-progress-context').textContent(), /video 1 of 2 · GX000001.MP4/);
  await page.locator('#batch-cancel-current').click();
  await eventually(async () => assert.match(await page.locator('#batch-progress-context').textContent(), /video 2 of 2 · GX000002.MP4/));
  await eventually(async () => assert.match(await page.locator('#batch-stage-detail').textContent(), /Step 4 of 7/));
  assert.equal(await page.locator('#batch-panel .stage-track').count(), 1, 'Only one batch tracker exists');
  assert.deepEqual(await page.locator('#batch-queue .batch-clip-status').allTextContents(), ['Cancelled', 'Recovering']);
  await page.reload();
  await eventually(async () => assert.match(await page.locator('#batch-progress-context').textContent(), /video 2 of 2 · GX000002.MP4/));
  await eventually(async () => assert.match(await page.locator('#batch-stage-detail').textContent(), /Step 4 of 7/));
  await page.locator('#batch-stop').click();
  await eventually(async () => assert.equal(await page.locator('#batch-stage-name').textContent(), 'Recovery stopped'));
  assert.equal(await page.locator('#donation-prompt').isVisible(), false);
  assert.equal(await page.locator('#batch-stage-track').isVisible(), false, 'Stopped clips do not show completed stages');
  assert.match(await page.locator('#batch-progress-context').textContent(), /2 cancelled/);
  await containedFooter(page);
  assert.deepEqual(errors, []);
});

test('one workspace adapts zero/one/many/one without re-uploading or losing reviewed pairings', async t => {
  const service = await server(t);
  const { page, errors } = await session(t, service, true);
  const uploads = [];
  page.on('request', request => { if (request.method() === 'POST' && new URL(request.url()).pathname === '/api/uploads') uploads.push(request.url()); });
  assert.equal(await page.locator('#recovery-mode').count(), 0);
  assert.equal(await page.locator('#batch-start').isEnabled(), false);
  await choose(page, 'reference', path.join(fixture, 'good.MP4'));
  await eventually(async () => assert.equal(await page.locator('[data-role="damaged"]').isEnabled(), true));
  const telemetry = page.locator('.telemetry');
  assert.equal(await telemetry.evaluate(node => {
    const step = node.closest('.step'), reference = document.querySelector('[data-drop-role="reference"]');
    return step.querySelector('[data-drop-role="damaged"]') !== null &&
      Boolean(node.compareDocumentPosition(reference) & Node.DOCUMENT_POSITION_FOLLOWING);
  }), true, 'Optional LRVs belong to Step 1, before the reference and output steps');
  await page.locator('[data-role="damaged"]').focus();
  await page.keyboard.press('Tab');
  assert.equal(await page.locator('.telemetry > summary').evaluate(node => node === document.activeElement), true);
  await page.keyboard.press('Enter');
  await page.keyboard.press('Tab');
  assert.equal(await page.locator('[data-role="lrv"]').evaluate(node => node === document.activeElement), true);
  const proxyBytes = [...await (await import('node:fs/promises')).readFile(path.join(fixture, 'GL000001.LRV'))];
  await page.locator('#batch-lrv-summary').evaluate((target, bytes) => {
    const data = new DataTransfer();
    data.items.add(new File([new Uint8Array(bytes)], 'GL000001.LRV'));
    target.dispatchEvent(new DragEvent('drop', { bubbles: true, cancelable: true, dataTransfer: data }));
  }, proxyBytes);
  await eventually(async () => assert.equal(await page.locator('[data-role="damaged"]').isEnabled(), true));
  assert.equal(await page.locator('#batch-queue > li').count(), 0, 'Reference and telemetry selections never create damaged clips');
  await choose(page, 'damaged', path.join(fixture, 'GX000001.MP4'));
  await eventually(async () => assert.equal(await page.locator('#batch-start').isEnabled(), true));
  assert.equal(await page.locator('#batch-start').textContent(), 'Recover video');
  await screenshot(page, 'prepared-one-compact-dark');
  const original = await page.locator('#batch-queue > li').getAttribute('data-client-id');
  const reference = await page.getByLabel('Working reference for GX000001.MP4', { exact: true }).inputValue();
  const proxy = await page.getByLabel('LRV for GX000001.MP4', { exact: true }).inputValue();
  const second = path.join(temporary, 'transition-second.MP4'); await copyFile(path.join(fixture, 'GX000001.MP4'), second);
  const third = path.join(temporary, 'transition-third.MP4'); await copyFile(second, third);
  const transfer = await Promise.all([second, third].map(async filename => ({ name: path.basename(filename), bytes: [...await (await import('node:fs/promises')).readFile(filename)] })));
  await page.locator('[data-drop-role="damaged"]').evaluate((target, files) => {
    const data = new DataTransfer();
    for (const file of files) data.items.add(new File([new Uint8Array(file.bytes)], file.name));
    target.dispatchEvent(new DragEvent('drop', { bubbles: true, cancelable: true, dataTransfer: data }));
  }, transfer);
  await eventually(async () => assert.equal(await page.locator('#batch-queue > li').count(), 3));
  assert.equal(await page.locator('#batch-start').textContent(), 'Recover 3 videos');
  await screenshot(page, 'prepared-many-compact-dark');
  assert.equal(await page.locator('#batch-queue > li').first().getAttribute('data-client-id'), original);
  assert.equal(await page.getByLabel('Working reference for GX000001.MP4', { exact: true }).inputValue(), reference);
  assert.equal(await page.getByLabel('LRV for GX000001.MP4', { exact: true }).inputValue(), proxy);
  await page.getByRole('button', { name: 'Remove transition-second.MP4', exact: true }).click();
  await page.getByRole('button', { name: 'Remove transition-third.MP4', exact: true }).click();
  assert.equal(await page.locator('#batch-start').textContent(), 'Recover video');
  const before = uploads.length;
  await choose(page, 'damaged', path.join(fixture, 'GX000001.MP4'));
  await eventually(async () => assert.match(await page.locator('#batch-message').textContent(), /already selected/));
  assert.equal(uploads.length, before, 'Duplicate rejection happens before uploading bytes');
  await page.reload();
  await eventually(async () => assert.equal(await page.locator('#batch-start').isEnabled(), true));
  assert.equal(await page.locator('#batch-queue > li').count(), 1);
  assert.equal(uploads.length, before, 'Refresh does not reupload acknowledged files');
  await page.getByRole('button', { name: 'Remove GX000001.MP4', exact: true }).click();
  assert.equal(await page.locator('#batch-start').isEnabled(), false);
  await page.reload();
  assert.equal(await page.locator('#batch-queue > li').count(), 0, 'Removed clips stay removed');
  await containedFooter(page); assert.deepEqual(errors, []);
});

for (const count of [1, 2]) test(`processing animation respects motion preferences and lifecycle for ${count} clip(s)`, async t => {
  const service = await server(t, true);
  const { page, errors } = await session(t, service, true);
  const files = [path.join(fixture, 'GX000001.MP4')];
  if (count === 2) {
    const second = path.join(temporary, 'spinner-second.MP4');
    await copyFile(files[0], second); files.push(second);
  }
  await prepareBatch(page, files); await page.locator('#batch-start').click();
  const active = page.locator('#batch-queue > li[data-status="running"]');
  await eventually(async () => assert.equal(await active.count(), 1));
  const spinner = active.locator('.processing-spinner');
  const brand = page.locator('#batch-progress #app-brand');
  const brandAnimation = () => brand.evaluate(node => getComputedStyle(node, '::after').animationName);
  assert.equal(await brandAnimation(), 'brand-recording');
  assert.equal(await spinner.isVisible(), true);
  assert.equal(await spinner.locator('..').getAttribute('aria-hidden'), 'true');
  assert.equal(await page.locator('[data-status="queued"] .processing-spinner').count(), 0);
  assert.equal(await spinner.evaluate(node => getComputedStyle(node).animationName), 'processing-spin');
  const firstTime = await spinner.evaluate(node => node.getAnimations()[0].currentTime);
  await eventually(async () => assert.ok(await spinner.evaluate(node => node.getAnimations()[0].currentTime) > firstTime + 100));
  await page.emulateMedia({ reducedMotion: 'reduce' });
  assert.equal(await brandAnimation(), 'none');
  assert.equal(await spinner.evaluate(node => getComputedStyle(node).animationName), 'none');
  assert.match(await active.locator('.batch-clip-status').textContent(), /Recovering/);
  await page.emulateMedia({ reducedMotion: 'no-preference' });
  assert.equal(await spinner.evaluate(node => getComputedStyle(node).animationName), 'processing-spin');
  await screenshot(page, `spinner-${count}-active`);
  if (count === 2) {
    await page.locator('#batch-cancel-current').click();
    await eventually(async () => assert.equal(await page.locator('#batch-queue > li').first().getAttribute('data-status'), 'cancelled'));
    await eventually(async () => assert.equal(await page.locator('#batch-queue > li').nth(1).getAttribute('data-status'), 'running'));
    assert.equal(await page.locator('[data-status="cancelled"] .processing-spinner').count(), 0);
  }
  await page.locator(count === 2 ? '#batch-stop' : '#batch-cancel-current').click();
  await eventually(async () => assert.equal(await page.locator('.processing-spinner').count(), 0));
  await eventually(async () => assert.equal(await brand.getAttribute('data-state'), 'idle'));
  await page.locator('#batch-retry').click();
  assert.equal(await page.locator('.processing-spinner').count(), 0, 'Prepared retries do not imply active work');
  await page.locator('#batch-start').click();
  await eventually(async () => assert.equal(await page.locator('.processing-spinner').count(), 1));
  await page.locator(count === 2 ? '#batch-stop' : '#batch-cancel-current').click();
  await eventually(async () => assert.equal(await page.locator('.processing-spinner').count(), 0));
  await containedFooter(page); assert.deepEqual(errors, []);
});
