import { before, after, test } from 'node:test';
import assert from 'node:assert/strict';
import { spawn, execFile } from 'node:child_process';
import { once } from 'node:events';
import { createHash, randomUUID } from 'node:crypto';
import { copyFile, mkdtemp, readFile, readdir, rm, stat } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';
import { chromium } from 'playwright';

const here = path.dirname(fileURLToPath(import.meta.url));
const root = process.env.GOPRO_BROWSER_ROOT || path.resolve(here, '../..');
const python = process.env.GOPRO_TEST_PYTHON || 'python3';
const execute = promisify(execFile);
const batchKey = 'gopro-recovery-batch-v1', singleKey = 'gopro-recovery-web-v1';
let temporary, fixture, browser, tools;

async function eventually(check, timeout = 15000) {
  const deadline = Date.now() + timeout;
  let failure;
  while (Date.now() < deadline) {
    try { return await check(); } catch (error) { failure = error; }
    await new Promise(resolve => setTimeout(resolve, 30));
  }
  throw failure || new Error('Timed out waiting for recovery lifecycle');
}

before(async () => {
  temporary = await mkdtemp(path.join(tmpdir(), 'gopro-lifecycle-e2e-'));
  fixture = path.join(temporary, 'fixture');
  await execute(python, ['-B', path.join(root, 'tests/create_desktop_fixture.py'), fixture]);
  tools = JSON.parse((await execute(python, ['-c',
    'import json,shutil,sys; print(json.dumps([shutil.which(x) for x in sys.argv[1:]]))',
    process.env.GOPRO_TEST_FFMPEG || 'ffmpeg', process.env.GOPRO_TEST_FFPROBE || 'ffprobe'])).stdout);
  assert.ok(tools.every(Boolean), 'FFmpeg and ffprobe are required');
  browser = await chromium.launch({ headless: true, channel: process.env.GOPRO_BROWSER_CHANNEL || undefined });
});

after(async () => {
  await browser?.close();
  if (temporary) await rm(temporary, { recursive: true, force: true });
});

async function startServer(t, controlled = false) {
  const directory = await mkdtemp(path.join(temporary, 'store-'));
  const child = spawn(python, ['-B', path.join(here, 'server_runner.py'), '--root', root, '--data-dir', directory,
    '--ffmpeg', tools[0], '--ffprobe', tools[1], ...(controlled ? ['--controlled'] : [])],
  { stdio: ['ignore', 'pipe', 'pipe'], env: { ...process.env, PYTHONDONTWRITEBYTECODE: '1' } });
  let stderr = '', stdout = '';
  child.stderr.on('data', data => { stderr = (stderr + data).slice(-16384); });
  const exited = once(child, 'exit');
  t.after(async () => {
    if (child.exitCode !== null || child.signalCode !== null) return;
    child.kill('SIGTERM');
    let timer;
    try {
      await Promise.race([exited, new Promise((_, reject) => {
        timer = setTimeout(() => { child.kill('SIGKILL'); reject(new Error('Server shutdown timed out: ' + stderr)); }, 10000);
      })]);
    } finally { clearTimeout(timer); }
  });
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
  return { ...ready, directory };
}

async function session(t, server) {
  const context = await browser.newContext({ viewport: { width: 1000, height: 850 } });
  t.after(() => context.close());
  const page = await context.newPage();
  const errors = [], cleanups = [];
  page.on('pageerror', error => errors.push(error.message));
  page.on('request', request => {
    if (request.method() === 'POST' && new URL(request.url()).pathname.startsWith('/api/recoveries/')) {
      cleanups.push({ path: new URL(request.url()).pathname, body: request.postData() });
    }
  });
  await page.goto(server.url);
  // Enabled HTML controls do not prove async workspace initialization is finished.
  await page.locator('#batch-output-choice').waitFor({ state: 'hidden' });
  await eventually(async () => assert.equal(await page.locator('[data-role="damaged"]').isEnabled(), true));

  return { page, context, errors, cleanups };
}

async function choose(page, role, filenames) {
  if (role === 'lrv' && !await page.locator('.telemetry').evaluate(node => node.open)) await page.locator('.telemetry > summary').click();
  const chooser = page.waitForEvent('filechooser');
  await page.locator(`[data-role="${role}"]`).click();
  await (await chooser).setFiles(filenames);
  await eventually(async () => assert.equal(await page.locator('[data-role="damaged"]').isEnabled(), true));
}

async function prepareBatch(page, count = 2) {
  const directory = await mkdtemp(path.join(temporary, 'clips-'));
  const files = [];
  for (let index = 1; index <= count; index++) {
    const filename = path.join(directory, `GX${String(index).padStart(6, '0')}.MP4`);
    await copyFile(path.join(fixture, 'GX000001.MP4'), filename); files.push(filename);
  }
  await choose(page, 'damaged', files);
  await choose(page, 'reference', [path.join(fixture, 'good.MP4')]);
  await choose(page, 'lrv', [path.join(fixture, 'GL000001.LRV')]);
}

async function completeBatch(page) {
  await prepareBatch(page);
  await page.locator('#batch-start').click();
  await eventually(async () => assert.match(await page.locator('#batch-status').textContent(), /2 of 2.*completed/), 30000);
  return page.evaluate(key => JSON.parse(localStorage.getItem(key)), batchKey);
}

async function get(context, server, endpoint) {
  const response = await context.request.get(new URL(endpoint, server.url).href);
  assert.equal(response.status(), 200, endpoint); return response.json();
}

async function separateCompletedJob(context, server, sharedReference = null) {
  const files = sharedReference ? { reference:sharedReference } : {};
  for (const [role, name] of [['damaged','GX000001.MP4'],['reference','good.MP4']]) {
    if (files[role]) continue;
    const response = await context.request.post(new URL('/api/uploads?role='+role+'&name='+encodeURIComponent(name), server.url).href,
      { data: await readFile(path.join(fixture, name)), headers: { 'Content-Type': 'application/octet-stream' } });
    assert.equal(response.status(), 201); files[role] = await response.json();
  }
  const request_id = randomUUID();
  const payload = { request_id, damaged_id: files.damaged.id, reference_id: files.reference.id, lrv_id: null };
  const response = await context.request.post(new URL('/api/jobs', server.url).href, { data: payload });
  assert.equal(response.status(), 202);
  const { job_id } = await response.json();
  const result = await eventually(async () => {
    const job = await get(context, server, '/api/jobs/'+job_id);
    assert.equal(job.status, 'completed'); return job;
  });
  return { job_id, files, payload, result };
}

async function originalHashes() {
  return Promise.all(['GX000001.MP4','good.MP4','GL000001.LRV'].map(async name =>
    createHash('sha256').update(await readFile(path.join(fixture,name))).digest('hex')));
}

async function mediaBytes(server) {
  async function sum(directory) {
    let total = 0;
    for (const entry of await readdir(directory, { withFileTypes: true })) {
      const filename = path.join(directory, entry.name);
      total += entry.isDirectory() ? await sum(filename) : (await stat(filename)).size;
    }
    return total;
  }
  return await sum(path.join(server.directory,'uploads')) + await sum(path.join(server.directory,'jobs'));
}

test('New batch requires download-first confirmation, then removes only its server copies and results', async t => {
  const server = await startServer(t);
  const { page, context, errors, cleanups } = await session(t, server);
  const originals = await originalHashes();
  const unrelated = await separateCompletedJob(context, server);
  const saved = await completeBatch(page);
  const snapshot = await get(context, server, '/api/batches/'+saved.batchId);
  const sharingReference = await separateCompletedJob(context,server,saved.references[0]);
  const firstResult = snapshot.clips[0].result.download_url;
  const before = await mediaBytes(server);
  assert.equal((await context.request.get(new URL(firstResult,server.url).href)).status(), 200);
  await page.locator('#batch-new').click();
  await page.locator('#batch-cleanup-dialog').waitFor({ state: 'visible' });
  assert.match(await page.locator('#batch-cleanup-detail').textContent(), /download/i);
  assert.match(await page.locator('#batch-cleanup-detail').textContent(), /delet|remov|permanent/i);
  assert.deepEqual(cleanups, [], 'opening the confirmation must not erase server data');
  await page.locator('#batch-cleanup-cancel').click();
  await page.locator('#batch-cleanup-dialog').waitFor({ state: 'hidden' });
  assert.equal(await page.locator('#batch-queue > li').count(), 2);
  assert.equal(await mediaBytes(server), before);
  assert.equal((await context.request.get(new URL(firstResult,server.url).href)).status(), 200);
  assert.equal(await page.evaluate(key => JSON.parse(localStorage.getItem(key)).batchId,batchKey), saved.batchId);
  await page.locator('#batch-new').click(); await page.keyboard.press('Escape');
  await page.locator('#batch-cleanup-dialog').waitFor({ state: 'hidden' });
  await page.waitForFunction(() => document.activeElement.id === 'batch-new');
  assert.deepEqual(cleanups, [], 'Escape also preserves state and all server files');
  await page.locator('#batch-new').click(); await page.locator('#batch-cleanup-confirm').click();
  await eventually(async () => assert.equal(await page.locator('#batch-queue > li').count(), 0));
  assert.equal(cleanups.length, 1);
  assert.equal(cleanups[0].path, '/api/recoveries/discard');
  const request = JSON.parse(cleanups[0].body);
  assert.ok(request.batch_ids.includes(saved.batchId));
  assert.equal((await context.request.get(new URL('/api/batches/'+saved.batchId,server.url).href)).status(), 410);
  for (const clip of snapshot.clips) {
    assert.equal((await context.request.get(new URL(clip.result.download_url,server.url).href)).status(), 410);
  }
  const uploads = await readdir(path.join(server.directory,'uploads'));
  for (const file of [...saved.references,...saved.lrvs,...saved.clips.map(clip => clip.damaged)]) {
    if (file.id === sharingReference.files.reference.id) continue;
    assert.ok(!uploads.some(name => name.startsWith(file.id)), 'unshared selected batch upload was reclaimed');
  }
  assert.equal((await context.request.get(new URL(unrelated.result.result.download_url,server.url).href)).status(), 200,
    'a separate completed recovery remains downloadable');
  assert.ok(uploads.includes(unrelated.files.reference.id+'.MP4'));
  assert.ok(uploads.includes(unrelated.files.damaged.id+'.MP4'));
  assert.ok(uploads.includes(sharingReference.files.reference.id+'.MP4'), 'a reference shared by another recovery is retained');
  assert.equal((await context.request.get(new URL(sharingReference.result.result.download_url,server.url).href)).status(),200);
  assert.ok(await mediaBytes(server) < before);
  assert.deepEqual(await originalHashes(), originals);
  assert.deepEqual(errors, []);
});

test('Settings can reclaim finished recovery bytes with no unused uploads; cancelling preserves all results', async t => {
  const server = await startServer(t);
  const { page, context, errors, cleanups } = await session(t, server);
  const originals = await originalHashes();
  const saved = await completeBatch(page);
  const batch = await get(context, server, '/api/batches/'+saved.batchId);
  const separate = await separateCompletedJob(context, server);
  const results = [...batch.clips.map(clip => clip.result.download_url), separate.result.result.download_url];
  // Represent an older single-video workspace in this browser as well as the
  // currently visible batch. Cleanup must not resurrect either on reload.
  await page.evaluate(({ key, separate }) => localStorage.setItem(key,JSON.stringify({ version:1,
    files:separate.files, job:{ localId:separate.payload.request_id, serverId:separate.job_id,
      payload:separate.payload, cancelRequested:false } })), { key:singleKey,separate });
  await page.locator('#settings-open').click();
  await page.getByRole('combobox', { name:'Appearance',exact:true }).selectOption('dark');
  await page.locator('#settings-close').click();
  await page.locator('#settings-open').click();
  assert.equal(await page.locator('#settings-dialog').isVisible(), true);
  const before = await get(context,server,'/api/storage');
  assert.equal(before.finished_job_count,3);
  assert.equal(before.unused_upload_count,0);
  assert.ok(before.finished_result_bytes>0);
  assert.ok(before.finished_recovery_bytes>=before.finished_result_bytes);
  await eventually(async () => {
    assert.equal(await page.locator('#batch-clear-finished').isEnabled(),true);
    const summary=await page.locator('#batch-storage-summary').textContent();
    assert.match(summary,/3 finished recoveries/);
    assert.match(summary,/0 unused upload/);
    assert.equal(await page.locator('#batch-clear-unused').isEnabled(),false);
  });
  assert.equal(await page.locator('#batch-clear-unused').isEnabled(),false,
    'unused-only cleanup cannot explain or reclaim completed footage');
  const bytes = await mediaBytes(server);
  await page.locator('#batch-clear-finished').click();
  await page.locator('#batch-cleanup-dialog').waitFor({ state:'visible' });
  assert.match(await page.locator('#batch-cleanup-detail').textContent(),/download/i);
  assert.match(await page.locator('#batch-cleanup-detail').textContent(),/all|finished/i);
  await page.locator('#batch-cleanup-cancel').click();
  await page.locator('#batch-cleanup-dialog').waitFor({ state:'hidden' });
  assert.deepEqual(cleanups,[]);
  assert.equal(await mediaBytes(server),bytes);
  for(const result of results) assert.equal((await context.request.get(new URL(result,server.url).href)).status(),200);
  await page.locator('#batch-clear-finished').click();
  const reloaded=page.waitForEvent('load');
  await page.locator('#batch-cleanup-confirm').click(); await reloaded;
  await eventually(async()=>assert.equal(await page.locator('[data-role="damaged"]').isEnabled(),true));
  assert.equal(cleanups.length,1);
  assert.equal(cleanups[0].path,'/api/recoveries/discard-finished');
  const after=await get(context,server,'/api/storage');
  assert.equal(after.finished_job_count,0);
  assert.equal(after.finished_result_bytes,0);
  assert.equal(after.finished_recovery_bytes,0);
  assert.equal(after.upload_count,0);
  assert.equal(await mediaBytes(server),0);
  assert.ok(bytes>0);
  for(const result of results) assert.equal((await context.request.get(new URL(result,server.url).href)).status(),410);
  const remembered=await page.evaluate(({batchKey,singleKey})=>({batch:localStorage.getItem(batchKey),single:localStorage.getItem(singleKey)}),{batchKey,singleKey});
  assert.deepEqual(remembered,{batch:null,single:null});
  assert.equal(await page.locator('#recovery-mode').count(),0);
  assert.equal(await page.locator('#appearance-select').inputValue(),'dark');
  assert.deepEqual(await originalHashes(),originals);
  assert.deepEqual(errors,[]);
});

test('active work blocks scoped and bulk cleanup without erasing queued recovery inputs', async t => {
  const server=await startServer(t,true);
  const {page,context,errors,cleanups}=await session(t,server);
  await prepareBatch(page); await page.locator('#batch-start').click();
  await eventually(async () => {
    assert.match(await page.locator('#batch-queue > li').nth(0).textContent(), /Recovering/);
    assert.match(await page.locator('#batch-stage-detail').textContent(), /Step 4 of 7/);
  });
  const saved=await page.evaluate(key=>JSON.parse(localStorage.getItem(key)),batchKey);
  const before=await readdir(path.join(server.directory,'uploads'));
  await page.locator('#settings-open').click();
  assert.equal(await page.locator('#batch-new').isEnabled(),false);
  assert.equal(await page.locator('#batch-clear-finished').isEnabled(),false);
  const scoped=await context.request.post(new URL('/api/recoveries/discard',server.url).href,
    {data:{batch_ids:[saved.batchId],job_ids:[],upload_ids:[]}});
  const bulk=await context.request.post(new URL('/api/recoveries/discard-finished',server.url).href,{data:''});
  assert.equal(scoped.status(),409);
  assert.equal(bulk.status(),409);
  assert.deepEqual(await readdir(path.join(server.directory,'uploads')),before);
  const snapshot=await get(context,server,'/api/batches/'+saved.batchId);
  assert.equal(snapshot.status,'running');
  assert.equal(snapshot.clips[1].status,'queued');
  assert.deepEqual(cleanups,[],'disabled UI controls sent no cleanup requests');
  await page.locator('#settings-close').click();
  await page.locator('#batch-stop').click();
  await eventually(async()=>assert.match(await page.locator('#batch-status').textContent(),/2 of 2.*cancelled/));
  assert.deepEqual(errors,[]);
});
