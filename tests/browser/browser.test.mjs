import { before, after, test } from 'node:test';
import assert from 'node:assert/strict';
import { spawn, execFile } from 'node:child_process';
import { once } from 'node:events';
import { copyFile, mkdtemp, readFile, readdir, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';
import { chromium } from 'playwright';

const here = path.dirname(fileURLToPath(import.meta.url));
const root = process.env.GOPRO_BROWSER_ROOT || path.resolve(here, '../..');
const python = process.env.GOPRO_TEST_PYTHON || 'python3';
const ffmpeg = process.env.GOPRO_TEST_FFMPEG || 'ffmpeg';
const ffprobe = process.env.GOPRO_TEST_FFPROBE || 'ffprobe';
const execute = promisify(execFile);
const STORAGE_KEY = 'gopro-recovery-batch-v1';
let temporary, fixture, browser;

async function eventually(check, timeout = 15000) {
  const until = Date.now() + timeout;
  let failure;
  while (Date.now() < until) {
    try { return await check(); } catch (error) { failure = error; }
    await new Promise(resolve => setTimeout(resolve, 30));
  }
  throw failure || new Error('Timed out waiting for browser state');
}

before(async () => {
  temporary = await mkdtemp(path.join(tmpdir(), 'gopro-browser-e2e-'));
  fixture = path.join(temporary, 'fixture');
  await execute(python, ['-B', path.join(root, 'tests/create_desktop_fixture.py'), fixture]);
  browser = await chromium.launch({ headless: true, channel: process.env.GOPRO_BROWSER_CHANNEL || undefined });
});

after(async () => {
  await browser?.close();
  if (temporary) await rm(temporary, { recursive: true, force: true });
});

async function startServer(t, { controlled = false, directory, port = 0 } = {}) {
  directory ||= await mkdtemp(path.join(temporary, 'store-'));
  // Config validates absolute executable paths. Resolve these with the selected
  // interpreter's PATH, so the same commands work locally and on hosted CI.
  const { stdout: tools } = await execute(python, ['-c',
    'import json,shutil,sys; print(json.dumps([shutil.which(sys.argv[1]),shutil.which(sys.argv[2])]))', ffmpeg, ffprobe]);
  const [ffmpegPath, ffprobePath] = JSON.parse(tools);
  assert.ok(ffmpegPath && ffprobePath, 'FFmpeg and ffprobe must be installed for browser checks');
  const child = spawn(python, ['-B', path.join(here, 'server_runner.py'), '--root', root,
    '--data-dir', directory, '--ffmpeg', ffmpegPath, '--ffprobe', ffprobePath,
    '--port', String(port), ...(controlled ? ['--controlled'] : [])],
    { stdio: ['ignore', 'pipe', 'pipe'], env: { ...process.env, PYTHONDONTWRITEBYTECODE: '1' } });
  let stderr = '', readyText = '';
  child.stderr.on('data', data => { stderr = (stderr + data).slice(-16384); });
  const exited = once(child, 'exit');
  async function stop(signal = 'SIGTERM') {
    if (child.exitCode !== null || child.signalCode !== null) return;
    child.kill(signal);
    let timeout;
    await Promise.race([exited, new Promise((_, reject) => {
      timeout = setTimeout(() => { child.kill('SIGKILL'); reject(new Error('Test server did not stop: ' + stderr)); }, 10000);
    })]).finally(() => clearTimeout(timeout));
  }
  t.after(() => stop());
  const ready = await new Promise((resolve, reject) => {
    child.stdout.on('data', data => {
      readyText += data;
      const newline = readyText.indexOf('\n');
      if (newline >= 0) {
        try { resolve(JSON.parse(readyText.slice(0, newline))); } catch (error) { reject(error); }
      }
    });
    child.once('error', reject);
    child.once('exit', code => reject(new Error(`Test server exited ${code}: ${stderr}`)));
  });
  return { ...ready, child, directory, stop };
}

async function session(t, server) {
  const context = await browser.newContext({ acceptDownloads: true, viewport: { width: 1000, height: 850 } });
  t.after(() => context.close());
  const page = await context.newPage();
  const errors = [], jobs = [];
  page.on('pageerror', error => errors.push(error.message));
  context.on('request', request => {
    if (request.method() === 'POST' && new URL(request.url()).pathname === '/api/batches') jobs.push(request.postDataJSON());
  });
  await page.goto(server.url);
  // Enabled HTML controls do not prove async workspace initialization is finished.
  await page.locator('#batch-output-choice').waitFor({ state: 'hidden' });
  await eventually(async () => assert.equal(await page.locator('[data-role="damaged"]').isEnabled(), true));
  assert.equal(await page.title(), 'GoPro Video Repair');
  assert.equal(await page.locator('#privacy').count(), 0);
  assert.equal(await page.locator('#batch-output-choice').isVisible(), false);
  return { page, context, errors, jobs };
}

async function choose(page, role, name) {
  if (role === 'lrv' && !await page.locator('.telemetry').evaluate(node => node.open)) await page.locator('.telemetry > summary').click();
  const chooser = page.waitForEvent('filechooser');
  await page.locator(`[data-role="${role}"]`).click();
  await (await chooser).setFiles(name);
  await eventually(async () => assert.equal(await page.locator('[data-role="damaged"]').isEnabled(), true));
}

async function inputs(page, telemetry = false) {
  await choose(page, 'damaged', path.join(fixture, 'GX000001.MP4'));
  await choose(page, 'reference', path.join(fixture, 'good.MP4'));
  if (telemetry) {
    await page.locator('.telemetry summary').click();
    await choose(page, 'lrv', path.join(fixture, 'GL000001.LRV'));
  }
  assert.equal(await page.locator('#batch-start').isEnabled(), true);
}

async function verifyVideo(filename, telemetry) {
  const { stdout } = await execute(ffprobe, ['-v', 'error', '-show_streams', '-of', 'json', filename]);
  const streams = JSON.parse(stdout).streams;
  const video = streams.find(s => s.codec_type === 'video');
  const audio = streams.find(s => s.codec_type === 'audio');
  assert.deepEqual([video.codec_name, video.codec_tag_string, video.r_frame_rate, Number(video.nb_frames)], ['hevc', 'hvc1', '30/1', 60]);
  assert.deepEqual([audio.codec_name, audio.sample_rate, audio.channels], ['aac', '48000', 2]);
  const decoded = await execute(ffmpeg, ['-v', 'error', '-xerror', '-i', filename, '-f', 'null', '-']);
  assert.equal(decoded.stderr, '');
  assert.equal(streams.some(s => s.codec_tag_string === 'gpmd'), telemetry);
  if (telemetry) {
    const packets = async name => JSON.parse((await execute(ffprobe, ['-v', 'error', '-select_streams', 'd',
      '-show_packets', '-show_data_hash', 'sha256', '-of', 'json', name])).stdout).packets;
    const source = (await packets(path.join(fixture, 'GL000001.LRV')))
      .filter(p => Number(p.pts_time) >= 1 && Number(p.pts_time) < 3);
    const retained = await packets(filename);
    assert.deepEqual(retained.map(p => p.data_hash), source.map(p => p.data_hash));
    for (let index = 0; index < retained.length; index++) {
      assert.ok(Math.abs(Number(retained[index].pts_time) - (Number(source[index].pts_time) - 1)) <= 0.002);
      assert.ok(Math.abs(Number(retained[index].dts_time) - (Number(source[index].dts_time) - 1)) <= 0.002);
    }
  }
}

const saved = page => page.evaluate(key => JSON.parse(localStorage.getItem(key)), STORAGE_KEY);
async function completed(page) {
  await eventually(async () => assert.equal(await page.locator('#batch-queue > li[data-status="completed"]').count(), 1), 30000);
}

for (const telemetry of [false, true]) {
  test(`one-video workspace recovers ${telemetry ? 'with' : 'without'} LRV and downloads validated footage`, async t => {
    const server = await startServer(t);
    const { page, errors, jobs } = await session(t, server);
    if (telemetry) { await page.setViewportSize({ width: 560, height: 620 }); await page.emulateMedia({ colorScheme: 'dark' }); }
    await inputs(page, telemetry);
    assert.equal(await page.locator('#recovery-mode').count(), 0);
    assert.equal(await page.locator('#batch-start').textContent(), 'Recover video');
    const announcement = page.locator('#batch-outcome-announcement');
    assert.equal(await announcement.getAttribute('role'), 'status');
    assert.equal(await announcement.textContent(), '');
    await page.locator('#batch-start').click();
    if (telemetry) await page.locator('#settings-open').click();
    await completed(page);
    if (telemetry) {
      assert.match(await announcement.textContent(), /Your video is ready.*1 recovered/);
      assert.equal(await page.evaluate(() => document.activeElement.id), 'settings-heading');
      await page.locator('#settings-close').click();
    } else {
      const heading = page.getByRole('heading', { name: 'Your video is ready.' });
      assert.equal(await heading.evaluate(node => node === document.activeElement), true);
      assert.equal(await heading.getAttribute('aria-describedby'), 'batch-progress-context');
    }
    await eventually(async () => assert.equal(await page.locator('#app-brand').getAttribute('data-state'), 'repaired'));
    assert.equal(await page.locator('.brand-repaired').evaluate(img => img.complete && img.naturalWidth > 0), true);
    const result = page.waitForEvent('download'); await page.locator('.download-primary').click();
    const download = await result, output = path.join(temporary, `single-${telemetry}.MP4`);
    await download.saveAs(output); await verifyVideo(output, telemetry);
    assert.equal(jobs.length, 1); assert.equal(jobs[0].clips.length, 1);
    await page.reload();
    await eventually(async () => assert.equal(await page.locator('.download-primary').isVisible(), true));
    assert.equal(jobs.length, 1, 'Refresh restores the common queue without a new submission');
    assert.deepEqual(errors, []);
  });
}

test('New recovery confirms download-first cleanup, stays empty on reload and can recover another video', async t => {
  const server = await startServer(t);
  const { page, context, errors } = await session(t, server);
  await inputs(page); await page.locator('#batch-start').click(); await completed(page);
  const previous = await saved(page);
  const snapshot = await (await context.request.get(server.url + 'api/batches/' + previous.batchId)).json();
  await page.locator('#batch-new').click(); await page.locator('#batch-cleanup-cancel').click();
  assert.equal(await page.locator('.download-primary').isVisible(), true);
  await page.locator('#batch-new').click(); await page.locator('#batch-cleanup-confirm').click();
  await eventually(async () => assert.equal(await page.locator('#batch-queue > li').count(), 0));
  await page.reload();
  assert.equal(await page.locator('#batch-queue > li').count(), 0);
  assert.equal((await context.request.get(server.url + snapshot.clips[0].result.download_url)).status(), 410);
  await inputs(page); await page.locator('#batch-start').click(); await completed(page);
  assert.notEqual((await saved(page)).batchId, previous.batchId);
  assert.deepEqual(errors, []);
});

test('a throttled upload can be cancelled while retaining acknowledged selections', async t => {
  const server = await startServer(t);
  const { page, errors } = await session(t, server);
  await choose(page, 'damaged', path.join(fixture, 'GX000001.MP4'));
  await page.route('**/api/uploads?role=reference*', async route => { await new Promise(resolve => setTimeout(resolve, 800)); await route.abort().catch(() => {}); });
  const chooser = page.waitForEvent('filechooser'); await page.locator('[data-role="reference"]').click();
  await (await chooser).setFiles(path.join(fixture, 'good.MP4'));
  await page.locator('#batch-cancel-upload').waitFor({ state: 'visible' });
  await page.locator('#batch-cancel-upload').click();
  await eventually(async () => assert.equal(await page.locator('[data-role="damaged"]').isEnabled(), true));
  assert.equal(await page.locator('#batch-queue > li').count(), 1);
  assert.equal(await page.locator('#batch-damaged-summary').textContent(), 'GX000001.MP4');
  assert.equal(await page.locator('#batch-start').isEnabled(), false);
  assert.deepEqual(errors, []);
});

test('one-video recovery restores across reload/offline and cancels with temporary-file cleanup', async t => {
  const server = await startServer(t, { controlled: true });
  const { page, context, errors, jobs } = await session(t, server);
  await inputs(page); await page.locator('#batch-start').click();
  await eventually(async () => assert.match(await page.locator('#batch-stage-name').textContent(), /Checking video/));
  assert.equal(await page.locator('#batch-stop').isVisible(), false);
  await page.reload();
  await eventually(async () => assert.match(await page.locator('#batch-stage-detail').textContent(), /Step 4 of 7/));
  await context.setOffline(true);
  await eventually(async () => assert.match(await page.locator('#batch-message').textContent(), /Connection lost/));
  await context.setOffline(false);
  await eventually(async () => assert.equal(await page.locator('#batch-message').isVisible(), false));
  await page.locator('#batch-cancel-current').click();
  await eventually(async () => assert.equal(await page.locator('#batch-queue .batch-clip-status').textContent(), 'Cancelled'));
  assert.equal(jobs.length, 1);
  const work = await readdir(path.join(server.directory, 'jobs'), { recursive: true });
  assert.ok(!work.some(name => name.includes('.recover-gopro-browser-')));
  assert.deepEqual(errors, []);
});

test('a restarted server restores a single interrupted clip without silently restarting it', async t => {
  const server = await startServer(t, { controlled: true });
  const { page, errors, jobs } = await session(t, server);
  await inputs(page); await page.locator('#batch-start').click();
  await eventually(async () => assert.match(await page.locator('#batch-stage-name').textContent(), /Checking video/));
  await server.stop('SIGKILL');
  await eventually(async () => assert.match(await page.locator('#batch-message').textContent(), /Connection lost/));
  await startServer(t, { controlled: true, directory: server.directory, port: server.port });
  await page.reload();
  await eventually(async () => assert.equal(await page.locator('#batch-queue .batch-clip-status').textContent(), 'Interrupted'));
  assert.equal(jobs.length, 1); assert.equal(await page.locator('#batch-retry').isEnabled(), true);
  assert.deepEqual(errors, []);
});

async function chooseBatch(page, role, filenames) {
  if (role === 'lrv' && !await page.locator('.telemetry').evaluate(node => node.open)) await page.locator('.telemetry > summary').click();
  const chooser = page.waitForEvent('filechooser');
  await page.locator(`[data-role="${role}"]`).click();
  await (await chooser).setFiles(filenames);
  await eventually(async () => assert.equal(await page.locator('[data-role="damaged"]').isEnabled(), true));
}

async function batchInputs(page, filenames) {
  await eventually(async () => assert.equal(await page.locator('[data-role="damaged"]').isEnabled(), true));

  await chooseBatch(page, 'damaged', filenames);
  await chooseBatch(page, 'reference', [path.join(fixture, 'good.MP4')]);
  assert.equal(await page.locator('#batch-start').isEnabled(), true);
}

test('mixed batch recovers with/without LRV, continues after failure, restores results, and prepares a retry', async t => {
  const server = await startServer(t);
  const { page, context, errors } = await session(t, server);
  const second = path.join(temporary, 'GX000002.MP4');
  const broken = path.join(temporary, 'GX000003.MP4');
  await copyFile(path.join(fixture, 'GX000001.MP4'), second);
  await writeFile(broken, 'Synthetic unsupported damaged file.');
  await batchInputs(page, [path.join(fixture, 'GX000001.MP4'), broken, second]);
  await chooseBatch(page, 'lrv', [path.join(fixture, 'GL000001.LRV')]);
  const rows = page.locator('#batch-queue > li');
  assert.equal(await rows.count(), 3);
  assert.notEqual(await rows.nth(0).locator('select').nth(1).inputValue(), '');
  assert.equal(await rows.nth(2).locator('select').nth(1).inputValue(), '');
  const posts = [];
  context.on('request', request => {
    if (request.method() === 'POST' && new URL(request.url()).pathname === '/api/batches') posts.push(request.postDataJSON());
  });
  await page.locator('#batch-start').click();
  await eventually(async () => assert.match(await page.locator('#batch-status').textContent(), /3 of 3.*completed/), 30000);
  assert.deepEqual(await rows.locator('.batch-clip-status').allTextContents(), [
    'Recovered', 'Not recovered', 'Recovered']);
  assert.equal(posts.length, 1);
  const saved = await page.evaluate(() => JSON.parse(localStorage.getItem('gopro-recovery-batch-v1')));
  const snapshot = await (await context.request.get(server.url + 'api/batches/' + saved.batchId)).json();
  assert.deepEqual(snapshot.clips.map(clip => clip.status), ['completed', 'failed', 'completed']);
  assert.equal(snapshot.clips[0].result.telemetry_included, true);
  assert.equal(snapshot.clips[2].result.telemetry_included, false);
  for (const index of [0, 2]) {
    const downloadPromise = page.waitForEvent('download');
    await rows.nth(index).getByRole('link').click();
    const download = await downloadPromise;
    const filename = path.join(temporary, `batch-result-${index}.MP4`);
    await download.saveAs(filename); await verifyVideo(filename, index === 0);
    const files = await readdir(path.join(server.directory, 'jobs', snapshot.clips[index].job_id));
    assert.ok(!files.some(name => name.startsWith('.recover-gopro-')));
  }
  await page.reload();
  await eventually(async () => assert.match(await page.locator('#batch-status').textContent(), /3 of 3.*completed/));
  assert.equal(await page.locator('#batch-panel').isVisible(), true);
  assert.equal(await rows.getByRole('link').count(), 2);
  assert.equal(posts.length, 1);
  await page.locator('#batch-retry').click();
  assert.equal(await rows.count(), 1);
  assert.equal(await rows.getByRole('heading').textContent(), 'GX000003.MP4');
  assert.equal(await page.locator('#batch-previous').getByRole('link').count(), 2);
  assert.equal(await page.locator('#batch-start').isEnabled(), true);
  assert.equal(posts.length, 1, 'retry prepares a queue but needs explicit Start batch');
  await page.locator('#batch-new').click();
  await page.locator('#batch-cleanup-confirm').click();
  await eventually(async () => assert.equal(await rows.count(), 0));
  await page.reload();
  await eventually(async () => assert.equal(await page.locator('[data-role="damaged"]').isEnabled(), true));
  assert.equal(await page.locator('#recovery-mode').count(), 0);
  assert.equal((await context.request.get(server.url + snapshot.clips[0].result.download_url)).status(), 410);
  assert.deepEqual(errors, []);
});

test('batch stays server-owned across reconnect; cancel current advances and stop prevents later starts', async t => {
  const server = await startServer(t, { controlled: true });
  const { page, context, errors } = await session(t, server);
  const second = path.join(temporary, 'controlled-second.MP4');
  const third = path.join(temporary, 'controlled-third.MP4');
  await copyFile(path.join(fixture, 'GX000001.MP4'), second);
  await copyFile(second, third);
  await batchInputs(page, [path.join(fixture, 'GX000001.MP4'), second, third]);
  await page.locator('#batch-start').click();
  await eventually(async () => {
    assert.match(await page.locator('#batch-queue > li').nth(0).textContent(), /Recovering/);
    assert.match(await page.locator('#batch-stage-detail').textContent(), /Step 4 of 7/);
  });
  await page.locator('#batch-storage > summary').click();
  await page.locator('#batch-diagnostics').waitFor({ state: 'visible' });
  await page.locator('#batch-diagnostics summary').click();
  await eventually(async () => assert.match(await page.locator('#batch-log').textContent(), /Synthetic browser test/));
  const footer = await page.locator('footer').boundingBox();
  const previousLog = await page.locator('#batch-log').textContent();
  await eventually(async () => assert.notEqual(await page.locator('#batch-log').textContent(), previousLog));
  assert.equal((await page.locator('footer').boundingBox()).y, footer.y);
  assert.ok((await page.locator('#batch-log').boundingBox()).height <= 300);
  assert.equal(await page.locator('[data-role="damaged"]').isEnabled(), false);
  await context.setOffline(true);
  await eventually(async () => assert.match(await page.locator('#batch-message').textContent(), /Connection lost/));
  await context.setOffline(false);
  await page.reload();
  await eventually(async () => {
    assert.match(await page.locator('#batch-queue > li').nth(0).textContent(), /Recovering/);
    assert.match(await page.locator('#batch-stage-detail').textContent(), /Step 4 of 7/);
  });
  await page.locator('#batch-cancel-current').click();
  await eventually(async () => {
    assert.match(await page.locator('#batch-queue > li').nth(1).textContent(), /Recovering/);
    assert.match(await page.locator('#batch-stage-detail').textContent(), /Step 4 of 7/);
  });
  assert.match(await page.locator('#batch-queue > li').nth(0).textContent(), /Cancelled/);
  await page.locator('#batch-stop').click();
  await eventually(async () => assert.match(await page.locator('#batch-status').textContent(), /3 of 3.*cancelled/));
  const saved = await page.evaluate(() => JSON.parse(localStorage.getItem('gopro-recovery-batch-v1')));
  const snapshot = await (await context.request.get(server.url + 'api/batches/' + saved.batchId)).json();
  assert.deepEqual(snapshot.clips.map(clip => clip.status), ['cancelled', 'cancelled', 'cancelled']);
  const neverStarted = await context.request.get(server.url + 'api/jobs/' + snapshot.clips[2].job_id + '/events');
  assert.ok(!(await neverStarted.json()).events.some(event => event.event === 'started'));
  assert.deepEqual(errors, []);
});

for (const source of ['picker', 'drop']) for (const count of [1, 2]) test(`native workspace ${source} recovers ${count} clip(s) through authorized handles without browser uploads`, async t => {
  const server = await startServer(t);
  const context = await browser.newContext({ viewport: { width: 560, height: 620 }, colorScheme: 'dark', deviceScaleFactor: 2 });
  t.after(() => context.close());
  await context.addInitScript(({ count, source }) => {
    const listeners = new Map();
    globalThis.__nativeDropReady = () => listeners.has('recovery-drop');
    globalThis.__nativeDrop = payload => {
      if (!listeners.has('recovery-drop')) throw new Error('Native drop listener is not ready');
      listeners.get('recovery-drop')({ payload });
    };
    const batchId = 'a'.repeat(32);
    const handle = (id, name) => ({ id: id.repeat(32), name, path: '/synthetic/native/' + name });
    let batch;
    globalThis.__batchNativeCalls = [];
    globalThis.__TAURI__ = { event: { listen: async (name, callback) => {
      if (source === 'drop' && name === 'recovery-drop') {
        await new Promise(resolve => { globalThis.__releaseNativeDrops = resolve; });
      }
      listeners.set(name, callback); return () => listeners.delete(name);
    } }, core: { invoke: async (command, args) => {
      globalThis.__batchNativeCalls.push({ command, args });
      if (command === 'set_appearance' || command === 'open_project_link') return;
      if (command === 'project_links') return { feedback: 'https://github.com/njtman/gopro-video-repair/issues',
        donation: 'https://buymeacoffee.com/tancer' };
      if (command === 'choose_batch_files' || command === 'choose_batch_dropped') return args.role === 'damaged'
        ? [handle('1', 'GX000001.MP4'), handle('2', 'GX000002.MP4')].slice(0, count)
        : args.role === 'reference' ? [handle('3', 'good.MP4')]
        : args.role === 'lrv' ? [handle('4', 'GL000001.LRV')] : [handle('5', 'output')];
      if (command === 'start_batch') {
        batch = { version: 1, id: batchId, status: 'running', created: 1, updated: 1,
          clips: args.request.clips.map((clip, index) => ({ client_id: clip.client_id,
            job_id: String(index + 6).repeat(32), status: 'queued', stage: null, result: null, error: null })) };
        return batch;
      }
      if (command === 'get_batch') return { ...batch, status: 'completed', updated: 2,
        clips: batch.clips.map((clip, index) => ({ ...clip, status: 'completed', result: {
          output: `/synthetic/native/output/GX00000${index + 1}-fixed.MP4`, duration_seconds: 2,
          telemetry_included: index === 0 } })) };
      throw new Error('Unexpected native batch command: ' + command);
    } } };
  }, { count, source });
  const page = await context.newPage(), errors = [], apiCalls = [];
  page.on('pageerror', error => errors.push(error.message));
  page.on('request', request => { if (new URL(request.url()).pathname.startsWith('/api/')) apiCalls.push(request.url()); });
  await page.goto(server.url);
  if (source === 'drop') {
    await page.waitForFunction(() => typeof globalThis.__releaseNativeDrops === 'function');
    assert.equal(await page.locator('[data-role="damaged"]').isEnabled(), false,
      'File controls must wait for the native drop subscription');
    assert.equal(await page.locator('#batch-panel').getAttribute('aria-busy'), 'true');
    await page.evaluate(() => globalThis.__releaseNativeDrops());
    await page.waitForFunction(() => globalThis.__nativeDropReady());
  }
  await page.locator('#batch-panel[aria-busy="false"]').waitFor();
  await eventually(async () => assert.equal(await page.locator('[data-role="damaged"]').isEnabled(), true));
  if (source === 'picker' && count === 1) {
    await page.locator('#settings-open').click();
    await page.getByRole('link', { name: 'Report a bug or share feedback' }).click();
    const calls = await page.evaluate(() => globalThis.__batchNativeCalls);
    assert.deepEqual(calls.filter(call => call.command === 'open_project_link'),
      [{ command: 'open_project_link', args: { kind: 'feedback' } }]);
    await page.locator('#settings-close').click();
  }

  await page.locator('.telemetry > summary').click();
  for (const role of ['damaged', 'reference', 'lrv']) {
    if (source === 'picker') await page.locator(`[data-role="${role}"]`).click();
    else {
      const paths = role === 'damaged' ? ['/synthetic/native/GX000001.MP4', '/synthetic/native/GX000002.MP4'].slice(0, count)
        : [role === 'reference' ? '/synthetic/native/good.MP4' : '/synthetic/native/GL000001.LRV'];
      const button = page.locator(`[data-role="${role}"]`);
      // Trial performs actionability/scroll checks without opening a picker.
      await button.click({ trial: true });
      await button.evaluate((button, { paths, role }) => {
        const bounds = button.getBoundingClientRect();
        const x = bounds.x + bounds.width / 2, y = bounds.y + bounds.height / 2;
        const hit = document.elementFromPoint(x, y)?.closest('[data-drop-role]')?.dataset.dropRole;
        if (hit !== role) throw new Error('Native drop hit test: ' + JSON.stringify({
          role, hit, bounds: bounds.toJSON(), viewport: [innerWidth, innerHeight],
          scroll: document.querySelector('main').scrollTop, listener: globalThis.__nativeDropReady(),
        }));
        // Compute the point and dispatch in the same browser task so a layout
        // change cannot invalidate coordinates between two Playwright calls.
        globalThis.__nativeDrop({ type: 'drop', paths,
          position: { x: x * devicePixelRatio, y: y * devicePixelRatio } });
      }, { paths, role });
      await eventually(async () => {
        if (role === 'damaged') assert.equal(await page.locator('#batch-queue > li').count(), count);
        else if (role === 'reference') assert.match(await page.locator('#batch-reference-summary').textContent(), /good.MP4/);
        else assert.match(await page.locator('#batch-lrv-summary').textContent(), /1 LRV/);
      });
    }
  }
  assert.equal(await page.locator('#batch-start').isEnabled(), false);
  assert.equal(await page.locator('#batch-output-choice').isVisible(), true);
  await page.locator('[data-role="output"]').click();
  assert.equal(await page.locator('#batch-start').isEnabled(), true);
  await page.locator('#settings-open').click();
  await page.locator('#appearance-select').selectOption('light');
  await page.locator('#settings-close').click();
  await page.locator('#batch-start').click();
  await eventually(async () => assert.match(await page.locator('#batch-status').textContent(), new RegExp(`${count} of ${count}.*completed`)));
  assert.deepEqual(await page.locator('#batch-queue .path').allTextContents(), [
    '/synthetic/native/output/GX000001-fixed.MP4', '/synthetic/native/output/GX000002-fixed.MP4'].slice(0, count));
  assert.equal(await page.locator('#batch-queue a').count(), 0);
  const calls = await page.evaluate(() => globalThis.__batchNativeCalls);
  const start = calls.find(call => call.command === 'start_batch').args.request;
  if (source === 'drop') {
    const drops = calls.filter(call => call.command === 'choose_batch_dropped');
    assert.deepEqual(drops.map(call => call.args.role), ['damaged', 'reference', 'lrv']);
    assert.deepEqual(drops[0].args.paths, ['/synthetic/native/GX000001.MP4', '/synthetic/native/GX000002.MP4'].slice(0, count),
      'Native path strings reach the grant-checking command unchanged');
    assert.equal(calls.filter(call => call.command === 'choose_batch_files').length, 1, 'Only output uses the picker');
  }
  assert.equal(start.output.id, '5'.repeat(32));
  assert.equal(start.clips[0].lrv.id, '4'.repeat(32)); if (count > 1) assert.equal(start.clips[1].lrv, null);
  assert.ok(calls.some(call => call.command === 'set_appearance' && call.args.appearance === 'light'));
  assert.deepEqual(apiCalls, []); assert.deepEqual(errors, []);
});

for (const pending of [false, true]) test(`previous single-screen ${pending ? 'uncertain active' : 'completed'} recovery imports without duplicate execution`, async t => {
  const server = await startServer(t, { controlled: pending });
  const { page, context, errors, jobs } = await session(t, server);
  const files = {};
  for (const [role, name] of [['damaged', 'GX000001.MP4'], ['reference', 'good.MP4']]) {
    const response = await context.request.post(server.url + 'api/uploads?role=' + role + '&name=' + name,
      { data: await readFile(path.join(fixture, name)), headers: { 'Content-Type': 'application/octet-stream' } });
    assert.equal(response.status(), 201); files[role] = await response.json();
  }
  const request_id = crypto.randomUUID();
  const payload = { request_id, damaged_id: files.damaged.id, reference_id: files.reference.id, lrv_id: null };
  const response = await context.request.post(server.url + 'api/jobs', { data: payload });
  assert.equal(response.status(), 202);
  const { job_id } = await response.json();
  if (!pending) await eventually(async () => assert.equal((await (await context.request.get(server.url + 'api/jobs/' + job_id)).json()).status, 'completed'));
  await page.evaluate(({ files, request_id, payload, serverId }) => {
    localStorage.removeItem('gopro-recovery-batch-v1');
    localStorage.setItem('gopro-recovery-web-v1', JSON.stringify({ version: 1, files,
      job: { localId: request_id, serverId, payload, cancelRequested: false } }));
  }, { files, request_id, payload, serverId: pending ? null : job_id });
  await page.reload();
  if (pending) {
    await eventually(async () => assert.match(await page.locator('#batch-stage-detail').textContent(), /Step 4 of 7/));
    await page.reload();
    await eventually(async () => assert.match(await page.locator('#batch-stage-detail').textContent(), /Step 4 of 7/));
    await page.locator('#batch-cancel-current').click();
    await eventually(async () => assert.equal(await page.locator('#batch-queue .batch-clip-status').textContent(), 'Cancelled'));
  } else {
    await page.locator('.download-primary').waitFor({ state: 'visible' });
    assert.equal(await page.locator('.download-primary').getAttribute('href'), `/api/jobs/${job_id}/result`);
  }
  assert.equal((await saved(page)).batchId, job_id);
  assert.deepEqual((await saved(page)).batchIds, []);
  assert.equal(jobs.length, 0, 'Import never creates a new queue');
  await page.locator('#batch-new').click(); await page.locator('#batch-cleanup-confirm').click();
  await eventually(async () => assert.equal(await page.locator('#batch-queue > li').count(), 0));
  await page.reload();
  assert.equal(await page.locator('#batch-queue > li').count(), 0, 'Old single-screen state cannot resurrect after reset');
  assert.equal((await context.request.get(server.url + 'api/jobs/' + job_id)).status(), 410);
  assert.deepEqual(errors, []);
});

test('native acknowledgments work offline as plain text and close with Escape', async t => {
  const server = await startServer(t);
  const context = await browser.newContext({ viewport: { width: 560, height: 620 } });
  t.after(() => context.close());
  const license = 'FFmpeg LGPL 2.1 or later\n' + 'Copyright notice\n'.repeat(1000) + '<script>window.injected = true</script>';
  await context.addInitScript(text => {
    globalThis.__licenseCalls = [];
    globalThis.__TAURI__ = {
      event: { listen: async () => () => {} },
      core: { invoke: async command => {
        globalThis.__licenseCalls.push(command);
        if (command === 'acknowledgments') return text;
        if (command === 'set_appearance') return;
        throw new Error(command);
      } },
    };
  }, license);
  const page = await context.newPage();
  await page.goto(server.url);
  await page.locator('#settings-open').click();
  await context.setOffline(true);
  await page.getByRole('button', { name: 'Licenses & acknowledgments' }).click();
  await eventually(async () => assert.equal(await page.locator('#acknowledgments-content').textContent(), license));
  assert.equal(await page.evaluate(() => window.injected), undefined);
  assert.equal(await page.locator('#acknowledgments-content').evaluate(el => el.scrollHeight > el.clientHeight), true);
  await page.keyboard.press('Escape');
  assert.equal(await page.locator('#acknowledgments-dialog').evaluate(el => el.open), false);
  assert.equal(await page.getByRole('button', { name: 'Licenses & acknowledgments' }).evaluate(el => el === document.activeElement), true);
  assert.equal((await page.evaluate(() => window.__licenseCalls)).filter(c => c === 'acknowledgments').length, 1);
});

test('web acknowledgments use the canonical license and leave active recovery running', async t => {
  const server = await startServer(t, { controlled: true });
  const { page, context, errors, jobs } = await session(t, server);
  const license = await readFile(path.join(root, 'LICENSE'), 'utf8');
  await inputs(page); await page.locator('#batch-start').click();
  await eventually(async () => assert.match(await page.locator('#batch-stage-name').textContent(), /Checking video/));
  const requests = [];
  context.on('request', request => requests.push(request.url()));
  await page.locator('#settings-open').click();
  const button = page.getByRole('button', { name: 'Licenses & acknowledgments' });
  await button.focus(); await page.keyboard.press('Enter');
  const content = page.locator('#acknowledgments-content');
  await eventually(async () => assert.ok((await content.textContent()).includes(license)));
  assert.match(await content.textContent(), /Runtime dependencies/);
  assert.doesNotMatch(await content.textContent(), /Rust standard library copyright and licenses/);
  assert.equal(await content.evaluate(el => el.scrollHeight > el.clientHeight), true);
  await content.focus(); await page.keyboard.press('End');
  await eventually(async () => assert.ok(await content.evaluate(el => el.scrollTop > 0)));
  await page.keyboard.press('Escape');
  assert.equal(await page.locator('#acknowledgments-dialog').evaluate(el => el.open), false);
  assert.equal(await button.evaluate(el => el === document.activeElement), true);
  const saved = await page.evaluate(() => JSON.parse(localStorage.getItem('gopro-recovery-batch-v1')));
  assert.equal((await (await context.request.get(server.url + 'api/batches/' + saved.batchId)).json()).status, 'running');
  assert.ok(requests.some(url => new URL(url).pathname === '/acknowledgments.txt'));
  assert.ok(requests.every(url => new URL(url).origin === new URL(server.url).origin));
  await button.click();
  await eventually(async () => assert.ok((await content.textContent()).includes(license)));
  await page.locator('#acknowledgments-close').click();
  await page.locator('#settings-close').click();
  await page.locator('#batch-cancel-current').click();
  await eventually(async () => assert.equal(await page.locator('#batch-queue .batch-clip-status').textContent(), 'Cancelled'));
  assert.equal(jobs.length, 1);
  assert.deepEqual(errors, []);
});

test('web acknowledgments failures are recoverable without disabling the workspace', async t => {
  const server = await startServer(t);
  const { page, errors } = await session(t, server);
  await page.route('**/acknowledgments.txt', route => route.fulfill({ status: 500, body: 'unavailable' }));
  await page.locator('#settings-open').click();
  const button = page.getByRole('button', { name: 'Licenses & acknowledgments' });
  await button.click();
  await eventually(async () => assert.match(await page.locator('#acknowledgments-content').textContent(), /local recovery server/));
  assert.doesNotMatch(await page.locator('#acknowledgments-content').textContent(), /Contents\/Resources/);
  await page.keyboard.press('Escape');
  assert.equal(await page.locator('[data-role="damaged"]').isEnabled(), true);
  assert.equal(await page.locator('#app-failure').isVisible(), false);
  await page.unroute('**/acknowledgments.txt');
  await button.click();
  await eventually(async () => assert.match(await page.locator('#acknowledgments-content').textContent(), /===== Application license =====/));
  await page.keyboard.press('Escape');
  assert.deepEqual(errors, []);
});
