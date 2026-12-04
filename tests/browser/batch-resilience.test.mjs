import { before, after, test } from 'node:test';
import assert from 'node:assert/strict';
import { spawn, execFile } from 'node:child_process';
import { once } from 'node:events';
import { copyFile, mkdir, mkdtemp, rm, readdir } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';
import { chromium } from 'playwright';

const here = path.dirname(fileURLToPath(import.meta.url));
const root = process.env.GOPRO_BROWSER_ROOT || path.resolve(here, '../..');
const python = process.env.GOPRO_TEST_PYTHON || 'python3';
const execute = promisify(execFile);
const key = 'gopro-recovery-batch-v1';
let temporary, fixture, browser, tools;

async function eventually(check, timeout = 15000) {
  const deadline = Date.now() + timeout;
  let failure;
  while (Date.now() < deadline) {
    try { return await check(); } catch (error) { failure = error; }
    await new Promise(resolve => setTimeout(resolve, 30));
  }
  throw failure || new Error('Timed out waiting for batch state');
}

before(async () => {
  temporary = await mkdtemp(path.join(tmpdir(), 'gopro-batch-resilience-'));
  fixture = path.join(temporary, 'fixture');
  await execute(python, ['-B', path.join(root, 'tests/create_desktop_fixture.py'), fixture]);
  tools = JSON.parse((await execute(python, ['-c', 'import json,shutil,sys; print(json.dumps([shutil.which(x) for x in sys.argv[1:]]))',
    process.env.GOPRO_TEST_FFMPEG || 'ffmpeg', process.env.GOPRO_TEST_FFPROBE || 'ffprobe'])).stdout);
  assert.ok(tools.every(Boolean), 'FFmpeg/ffprobe are required');
  browser = await chromium.launch({ headless: true, channel: process.env.GOPRO_BROWSER_CHANNEL || undefined });
});

after(async () => {
  await browser?.close();
  if (temporary) await rm(temporary, { recursive: true, force: true });
});

async function startServer(t, { controlled = false, directory, port = 0 } = {}) {
  directory ||= await mkdtemp(path.join(temporary, 'store-'));
  const child = spawn(python, ['-B', path.join(here, 'server_runner.py'), '--root', root,
    '--data-dir', directory, '--ffmpeg', tools[0], '--ffprobe', tools[1], '--port', String(port),
    ...(controlled ? ['--controlled'] : [])],
  { stdio: ['ignore', 'pipe', 'pipe'], env: { ...process.env, PYTHONDONTWRITEBYTECODE: '1' } });
  let stderr = '', stdout = '';
  child.stderr.on('data', data => { stderr = (stderr + data).slice(-16384); });
  const exited = once(child, 'exit');
  const stop = async (signal = 'SIGTERM') => {
    if (child.exitCode !== null || child.signalCode !== null) return;
    child.kill(signal);
    let timer;
    try {
      await Promise.race([exited, new Promise((_, reject) => {
        timer = setTimeout(() => { child.kill('SIGKILL'); reject(new Error('Server shutdown timed out: ' + stderr)); }, 10000);
      })]);
    } finally { clearTimeout(timer); }
  };
  t.after(() => stop());
  const ready = await new Promise((resolve, reject) => {
    child.stdout.on('data', data => {
      stdout += data;
      if (stdout.includes('\n')) {
        try { resolve(JSON.parse(stdout.slice(0, stdout.indexOf('\n')))); } catch (error) { reject(error); }
      }
    });
    child.once('error', reject);
    child.once('exit', code => reject(new Error(`Server exited ${code}: ${stderr}`)));
  });
  return { ...ready, directory, stop };
}

async function session(t, server) {
  const context = await browser.newContext({ viewport: { width: 1000, height: 850 } });
  t.after(() => context.close());
  const page = await context.newPage();
  const errors = [], posts = [];
  page.on('pageerror', error => errors.push(error.message));
  page.on('request', request => {
    if (request.method() === 'POST' && new URL(request.url()).pathname === '/api/batches') posts.push(request.postDataJSON());
  });
  await page.goto(server.url);
  // Enabled HTML controls do not prove async workspace initialization is finished.
  await page.locator('#batch-output-choice').waitFor({ state: 'hidden' });
  await eventually(async () => assert.equal(await page.locator('[data-role="damaged"]').isEnabled(), true));

  return { page, context, errors, posts };
}

async function choose(page, role, filenames) {
  if (role === 'lrv' && !await page.locator('.telemetry').evaluate(node => node.open)) await page.locator('.telemetry > summary').click();
  const chooser = page.waitForEvent('filechooser');
  await page.locator(`[data-role="${role}"]`).click();
  await (await chooser).setFiles(filenames);
  await eventually(async () => assert.equal(await page.locator('[data-role="damaged"]').isEnabled(), true));
}

async function inputs(page, count = 2) {
  const directory = await mkdtemp(path.join(temporary, 'clips-'));
  const files = [];
  for (let index = 1; index <= count; index++) {
    const filename = path.join(directory, `GX${String(index).padStart(6, '0')}.MP4`);
    await copyFile(path.join(fixture, 'GX000001.MP4'), filename); files.push(filename);
  }
  await choose(page, 'damaged', files);
  await choose(page, 'reference', [path.join(fixture, 'good.MP4')]);
  assert.equal(await page.locator('#batch-start').isEnabled(), true);
}

const saved = page => page.evaluate(key => JSON.parse(localStorage.getItem(key)), key);
async function snapshot(context, server, identifier) {
  const response = await context.request.get(new URL('/api/batches/' + identifier, server.url).href);
  assert.equal(response.status(), 200); return response.json();
}
async function databaseCounts(server) {
  return JSON.parse((await execute(python, ['-c',
    'import json,sqlite3,sys; db=sqlite3.connect("file:"+sys.argv[1]+"?mode=ro",uri=True); print(json.dumps([db.execute("SELECT count(*) FROM batches").fetchone()[0],db.execute("SELECT count(*) FROM jobs").fetchone()[0]]))',
    path.join(server.directory, 'state.sqlite3')])).stdout);
}

test('lost batch admission response replays the saved request after reload without creating another batch', async t => {
  const server = await startServer(t, { controlled: true });
  const { page, context, errors, posts } = await session(t, server);
  await inputs(page);
  let admit;
  const admitted = new Promise(resolve => { admit = resolve; });
  const routePattern = '**/api/batches';
  await page.route(routePattern, async route => {
    const response = await route.fetch();
    const body = await response.json();
    assert.equal(response.status(), 202);
    admit(body);
    // The server has committed admission; only the browser's response is lost.
    await route.abort('failed');
  });
  await page.locator('#batch-start').click();
  const first = await admitted;
  await eventually(async () => assert.match(await page.locator('#batch-message').textContent(), /Connection lost/));
  const uncertain = await saved(page);
  assert.equal(uncertain.batchId, null);
  assert.equal(uncertain.requestId, posts[0].request_id);
  await page.unroute(routePattern);
  await page.reload();
  await eventually(async () => {
    assert.match(await page.locator('#batch-queue > li').nth(0).textContent(), /Recovering/);
    assert.match(await page.locator('#batch-stage-detail').textContent(), /Step 4 of 7/);
  });
  const restored = await saved(page);
  assert.equal(restored.batchId, first.id);
  assert.equal(restored.requestId, uncertain.requestId);
  assert.ok(posts.length >= 2, 'reload retried the uncertain admission');
  assert.ok(posts.every(post => post.request_id === uncertain.requestId));
  assert.ok(posts.every(post => JSON.stringify(post.clips) === JSON.stringify(posts[0].clips)));
  const current = await snapshot(context, server, first.id);
  assert.deepEqual(current.clips.map(clip => clip.job_id), first.clips.map(clip => clip.job_id));
  assert.deepEqual(await databaseCounts(server), [1, 2]);
  await page.locator('#batch-stop').click();
  await eventually(async () => assert.match(await page.locator('#batch-status').textContent(), /2 of 2.*cancelled/));
  assert.deepEqual(errors, []);
});

test('abrupt restart interrupts both the running clip and queued clips without silently advancing the batch', async t => {
  const server = await startServer(t, { controlled: true });
  const { page, context, errors, posts } = await session(t, server);
  await inputs(page, 3);
  await page.locator('#batch-start').click();
  await eventually(async () => {
    assert.match(await page.locator('#batch-queue > li').nth(0).textContent(), /Recovering/);
    assert.match(await page.locator('#batch-stage-detail').textContent(), /Step 4 of 7/);
  });
  const identifier = (await saved(page)).batchId;
  const before = await snapshot(context, server, identifier);
  assert.deepEqual(before.clips.map(clip => clip.status), ['running', 'queued', 'queued']);
  await server.stop('SIGKILL');
  await eventually(async () => assert.match(await page.locator('#batch-message').textContent(), /Connection lost/));
  const restarted = await startServer(t, { controlled: true, directory: server.directory, port: server.port });
  await eventually(async () => assert.match(await page.locator('#batch-status').textContent(), /3 of 3.*interrupted/));
  const restored = await snapshot(context, restarted, identifier);
  assert.deepEqual(restored.clips.map(clip => clip.status), ['interrupted', 'interrupted', 'interrupted']);
  assert.deepEqual(restored.clips.map(clip => clip.job_id), before.clips.map(clip => clip.job_id));
  for (const clip of restored.clips.slice(1)) {
    const response = await context.request.get(new URL('/api/jobs/' + clip.job_id + '/events', restarted.url).href);
    assert.equal(response.status(), 200);
    assert.ok(!(await response.json()).events.some(event => event.event === 'started'), 'queued clip never launched after restart');
  }
  assert.equal(await page.locator('#batch-retry').isEnabled(), true);
  assert.equal(await page.locator('[data-status="interrupted"] .processing-spinner').count(), 0);
  assert.equal(await page.locator('#batch-new').isEnabled(), true);
  assert.equal(await page.locator('#batch-stop').isVisible(), false);
  assert.equal(posts.length, 1);
  assert.deepEqual(await databaseCounts(restarted), [1, 3]);
  await page.reload();
  await eventually(async () => assert.match(await page.locator('#batch-status').textContent(), /3 of 3.*interrupted/));
  assert.equal(posts.length, 1, 'restoration did not create or restart work');
  assert.deepEqual(errors, []);
});

test('ambiguous proxy names require explicit choice and per-clip reference overrides reach real recovery', async t => {
  const server = await startServer(t);
  const { page, context, errors, posts } = await session(t, server);
  await inputs(page);
  const reference = path.join(temporary, 'another-working-reference.MP4');
  await copyFile(path.join(fixture, 'good.MP4'), reference);
  await choose(page, 'reference', [reference]);
  const duplicateDirectory = path.join(temporary, 'duplicate-proxy'); await mkdir(duplicateDirectory);
  const duplicate = path.join(duplicateDirectory, 'GL000001.LRV');
  await copyFile(path.join(fixture, 'GL000001.LRV'), duplicate);
  await choose(page, 'lrv', [path.join(fixture, 'GL000001.LRV'), duplicate]);
  const firstLRV = page.getByLabel('LRV for GX000001.MP4', { exact: true });
  const secondLRV = page.getByLabel('LRV for GX000002.MP4', { exact: true });
  assert.equal(await firstLRV.inputValue(), '__review', 'duplicate matching names must not choose a proxy arbitrarily');
  assert.match(await page.locator('#batch-queue > li').first().textContent(), /Multiple matching LRVs/);
  const proxyIds = await firstLRV.locator('option').evaluateAll(options => options.map(option => option.value).filter(value => value && value !== '__review'));
  assert.equal(proxyIds.length, 2); assert.notEqual(proxyIds[0], proxyIds[1]);
  await firstLRV.selectOption(proxyIds[1]);
  await secondLRV.selectOption(proxyIds[0]);
  const secondReference = page.getByLabel('Working reference for GX000002.MP4', { exact: true });
  const referenceIds = await secondReference.locator('option').evaluateAll(options => options.map(option => option.value).filter(value => value && value !== '__review'));
  await secondReference.selectOption(referenceIds[1]);
  assert.equal(await firstLRV.inputValue(), proxyIds[1]);
  assert.equal(await secondLRV.inputValue(), proxyIds[0]);
  await page.locator('#batch-start').click();
  await eventually(async () => assert.match(await page.locator('#batch-status').textContent(), /2 of 2.*completed/), 30000);
  assert.equal(posts.length, 1);
  assert.equal(posts[0].clips[0].lrv_id, proxyIds[1]);
  assert.equal(posts[0].clips[1].lrv_id, proxyIds[0]);
  assert.equal(posts[0].clips[0].reference_id, referenceIds[0]);
  assert.equal(posts[0].clips[1].reference_id, referenceIds[1]);
  const completed = await snapshot(context, server, (await saved(page)).batchId);
  assert.deepEqual(completed.clips.map(clip => clip.status), ['completed', 'completed']);
  assert.ok(completed.clips.every(clip => clip.result.telemetry_included));
  assert.equal(await page.locator('#batch-queue').getByRole('link').count(), 2);
  assert.deepEqual(errors, []);
});

test('a missing saved batch unlocks New batch and Retry unfinished without submitting more work', async t => {
  const server = await startServer(t, { controlled: true });
  const { page, context, errors, posts } = await session(t, server);
  await inputs(page);
  await page.locator('#batch-start').click();
  await eventually(async () => {
    assert.match(await page.locator('#batch-queue > li').nth(0).textContent(), /Recovering/);
    assert.match(await page.locator('#batch-stage-detail').textContent(), /Step 4 of 7/);
  });
  const identifier = (await saved(page)).batchId;
  await page.route('**/api/batches/' + identifier, route => route.fulfill({ status: 404,
    contentType: 'application/json', body: JSON.stringify({ error: 'Unknown identifier.' }) }));
  await page.reload();
  await eventually(async () => {
    assert.match(await page.locator('#batch-message').textContent(), /no longer available/);
    assert.equal(await page.locator('#batch-new').isEnabled(), true);
    assert.equal(await page.locator('#batch-retry').isEnabled(), true);
  assert.equal(await page.locator('[data-status="interrupted"] .processing-spinner').count(), 0);
  });
  assert.equal(await page.locator('[data-role="damaged"]').isEnabled(), false, 'Review or reset missing work before changing inputs');
  assert.equal(await page.locator('#batch-stop').isVisible(), false);
  assert.equal(posts.length, 1);
  // The route simulates a missing record only for the browser. Clean up the
  // real controlled queue through the API without submitting another job.
  const stopped = await context.request.post(new URL('/api/batches/' + identifier + '/stop', server.url).href);
  assert.equal(stopped.status(), 200);
  await eventually(async () => assert.equal((await (await context.request.get(server.url + 'api/storage')).json()).busy, false));
  await page.locator('#batch-new').click();
  await page.locator('#batch-cleanup-confirm').click();
  await eventually(async () => assert.equal(await page.locator('#batch-queue > li').count(), 0));
  assert.equal(posts.length, 1);
  assert.deepEqual(errors, []);
});

test('compact prepared queue constrains long reference options without horizontal scrolling or clipped controls', async t => {
  const server = await startServer(t);
  const { page, errors } = await session(t, server);
  await page.setViewportSize({ width: 560, height: 620 });
  await page.emulateMedia({ colorScheme: 'dark' });
  await inputs(page);
  const longReference = path.join(temporary, 'Working reference same recording mode 30fps with a longer descriptive filename.MP4');
  await copyFile(path.join(fixture, 'good.MP4'), longReference);
  await choose(page, 'reference', [longReference]);
  const layout = await page.evaluate(() => {
    const main = document.querySelector('main');
    const bounds = main.getBoundingClientRect();
    const appearance = document.querySelector('#appearance-select').getBoundingClientRect();
    return { width: innerWidth, height: innerHeight, left: bounds.left, right: bounds.right,
      scrollWidth: main.scrollWidth, clientWidth: main.clientWidth,
      appearance: { left: appearance.left, right: appearance.right, top: appearance.top },
      selects: [...document.querySelectorAll('#batch-queue select')].map(element => {
        const box = element.getBoundingClientRect(); return { left: box.left, right: box.right };
      }),
      controls: [...document.querySelectorAll('#batch-actions button')].filter(element => element.getClientRects().length).map(element => {
        const box = element.getBoundingClientRect();
        return { label: element.textContent, left: box.left, right: box.right, top: box.top, bottom: box.bottom };
      }) };
  });
  assert.ok(layout.scrollWidth <= layout.clientWidth + 1, 'long option labels must not expand the queue grid');
  assert.ok(layout.selects.every(box => box.left >= layout.left && box.right <= layout.right), 'select arrows stay within the main viewport');
  assert.ok(layout.appearance.left >= 0 && layout.appearance.right <= layout.width && layout.appearance.top >= 0);
  assert.ok(layout.controls.every(box => box.left >= 0 && box.right <= layout.width && box.top >= 0 && box.bottom <= layout.height),
    'prepared footer controls remain fully visible');
  await page.locator('#batch-queue > li').first().scrollIntoViewIfNeeded();
  assert.equal(await page.locator('main').evaluate(element => element.scrollLeft), 0,
    'bringing a queue row into view must not shift the workspace horizontally');
  assert.equal(await page.locator('#batch-start').isEnabled(), true);
  assert.deepEqual(errors, []);
});

test('New batch releases unprocessed inputs including removed clips after reload and retries cleanup failure safely', async t => {
  const server = await startServer(t);
  const { page, context, errors, posts } = await session(t, server);
  await inputs(page);
  await page.locator('#settings-open').click();
  await page.locator('#appearance-select').selectOption('dark');
  await page.locator('#settings-close').click();
  const storage = async () => (await context.request.get(server.url + 'api/storage')).json();
  const before = await storage();
  assert.equal(before.upload_count, 3); assert.equal(before.unused_upload_count, 3);
  let rejectCleanup = true;
  await page.route('**/api/recoveries/discard', route => rejectCleanup
    ? route.fulfill({ status: 503, contentType: 'application/json', body: JSON.stringify({ error: 'Synthetic cleanup unavailable.' }) })
    : route.continue());
  await page.locator('#batch-new').click();
  await page.locator('#batch-cleanup-confirm').click();
  await eventually(async () => assert.match(await page.locator('#batch-message').textContent(), /selections are kept/));
  assert.equal(await page.locator('#batch-queue > li').count(), 2);
  assert.equal((await storage()).unused_upload_count, 3);
  await page.locator('#batch-queue > li').first().getByRole('button', { name: /Remove/ }).click();
  await page.reload();
  await eventually(async () => assert.equal(await page.locator('#batch-queue > li').count(), 1));
  rejectCleanup = false;
  await page.locator('#batch-new').click();
  await page.locator('#batch-cleanup-confirm').click();
  await eventually(async () => assert.equal(await page.locator('#batch-queue > li').count(), 0));
  const after = await storage();
  assert.equal(after.upload_count, 0); assert.equal(after.unused_upload_count, 0);
  assert.ok(after.used_bytes < before.used_bytes);
  assert.equal((await readdir(path.join(server.directory, 'uploads'))).length, 0);
  await page.reload();
  assert.equal(await page.locator('#appearance-select').inputValue(), 'dark');
  assert.equal(posts.length, 0); assert.deepEqual(errors, []);
});

test('operator cleanup reclaims legacy abandoned uploads while protecting completed jobs inputs and results', async t => {
  const server = await startServer(t);
  const { page, context, errors } = await session(t, server);
  await inputs(page);
  await page.locator('#batch-start').click();
  await eventually(async () => assert.match(await page.locator('#batch-status').textContent(), /2 of 2.*completed/));
  const saved = await page.evaluate(key => JSON.parse(localStorage.getItem(key)), key);
  const completed = await (await context.request.get(server.url + 'api/batches/' + saved.batchId)).json();
  // Keep this completed batch on the server, then simulate an older client
  // forgetting it so the unused-only operator action can be tested separately.
  await page.evaluate(key => localStorage.removeItem(key), key);
  await page.reload();
  await eventually(async () => assert.equal(await page.locator('[data-role="damaged"]').isEnabled(), true));

  await inputs(page);
  // Simulate the older browser-only reset that forgot server upload IDs.
  await page.evaluate(key => localStorage.removeItem(key), key);
  await page.reload();
  await eventually(async () => assert.equal(await page.locator('[data-role="damaged"]').isEnabled(), true));

  await page.locator('#settings-open').click();
  await page.locator('#appearance-select').selectOption('dark');
  await page.locator('#settings-close').click();
  await page.locator('#settings-open').click();
  await eventually(async () => assert.match(await page.locator('#batch-storage-summary').textContent(), /3 unused upload/));
  const navigation = page.waitForEvent('load');
  await page.locator('#batch-clear-unused').click();
  await navigation;
  await eventually(async () => assert.equal(await page.locator('[data-role="damaged"]').isEnabled(), true));
  assert.equal(await page.locator('#appearance-select').inputValue(), 'dark');
  const after = await (await context.request.get(server.url + 'api/storage')).json();
  assert.equal(after.unused_upload_count, 0); assert.equal(after.upload_count, 3);
  for (const clip of completed.clips) {
    assert.equal((await context.request.get(server.url + clip.result.download_url)).status(), 200);
    const job = await (await context.request.get(server.url + 'api/jobs/' + clip.job_id)).json();
    assert.equal(job.status, 'completed');
  }
  assert.equal(await page.locator('#recovery-mode').count(), 0);
  assert.deepEqual(errors, []);
});
