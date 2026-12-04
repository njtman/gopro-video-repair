import test from 'node:test';
import assert from 'node:assert/strict';
import { pathToFileURL } from 'node:url';

// The override supports isolated agent worktrees without copying owned source.
const source = process.env.GOPRO_WEB_ADAPTER_PATH
  ? pathToFileURL(process.env.GOPRO_WEB_ADAPTER_PATH)
  : new URL('../../apps/ui/web-adapter.mjs', import.meta.url);
const { WebAdapter } = await import(source.href);
const STORAGE_KEY = 'gopro-recovery-web-v1';
const SERVER_ID = 'a'.repeat(32);
const REFERENCE_ID = 'b'.repeat(32);
const DAMAGED_ID = 'c'.repeat(32);

class Storage {
  constructor() { this.values = new Map(); this.failWrites = false; }
  getItem(key) { return this.values.get(key) ?? null; }
  setItem(key, value) {
    if (this.failWrites) throw new Error('Storage quota exceeded');
    this.values.set(key, String(value));
  }
  removeItem(key) { this.values.delete(key); }
}

class Target {
  constructor() { this.listeners = new Map(); }
  addEventListener(type, callback) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(callback);
  }
  removeEventListener(type, callback) {
    this.listeners.set(type, (this.listeners.get(type) || []).filter(fn => fn !== callback));
  }
  fire(type, fields = {}) {
    const event = { type, target: this, ...fields };
    this['on' + type]?.(event);
    for (const callback of this.listeners.get(type) || []) callback(event);
  }
}

class XHR extends Target {
  constructor() {
    super(); this.upload = new Target(); this.headers = {}; this.aborted = false;
  }
  open(method, url) { Object.assign(this, { method, url }); }
  setRequestHeader(name, value) { this.headers[name] = value; }
  send(body) { this.body = body; }
  abort() { this.aborted = true; this.fire('abort'); }
  progress(loaded, total) { this.upload.fire('progress', { loaded, total, lengthComputable: true }); }
  complete(value, status = 201) {
    this.status = status;
    this.responseText = JSON.stringify(value);
    this.response = this.responseType === 'json' ? value : this.responseText;
    this.fire('load');
  }
}

class Timers {
  constructor() { this.pending = new Map(); this.history = []; this.next = 1; }
  schedule = (callback, delay) => {
    const id = this.next++;
    this.pending.set(id, { callback, delay });
    this.history.push(delay);
    return id;
  };
  cancel = id => { this.pending.delete(id); };
  async tick() {
    const first = this.pending.entries().next().value;
    assert.ok(first, 'an asynchronous retry/poll was scheduled');
    this.pending.delete(first[0]);
    await first[1].callback();
    await flush();
  }
}

function reply(value, status = 200) {
  return new Response(JSON.stringify(value), { status, headers: { 'Content-Type': 'application/json' } });
}

function snapshot(status = 'running', extra = {}) {
  return { version: 1, job_id: SERVER_ID, status, stage: null, result: null,
    error: null, created: 1, updated: 2, last_sequence: 0, ...extra };
}

function result(download = `/api/jobs/${SERVER_ID}/result`) {
  return { output_name: 'clip café-fixed.MP4', download_url: download, size_bytes: 100,
    duration_seconds: 2, container_duration_seconds: 2, skipped_seconds: 1,
    frame_rate: '30/1', width: 320, height: 180, telemetry_included: false,
    output: '/private/service/jobs/should-never-reach-the-browser.MP4' };
}

function workerEvent(sequence, event = 'diagnostic', fields = {}) {
  return { version: 1, job_id: SERVER_ID, sequence, event, text: `line ${sequence}\n`, ...fields };
}

async function flush() {
  for (let index = 0; index < 16; index++) await Promise.resolve();
  await new Promise(resolve => setImmediate(resolve));
}

async function harness(t, options = {}) {
  const storage = options.storage || new Storage();
  const timers = new Timers();
  const requestTimers = new Timers();
  const xhrs = [];
  const calls = [];
  const events = [];
  const transfers = [];
  let handler = options.handler;
  const fetch = async (url, init = {}) => {
    calls.push({ url: String(url), ...init });
    if (handler) {
      const value = await handler(String(url), init);
      if (value !== undefined) return value;
    }
    if (String(url) === '/api/version') return reply({ version: 1, service: 'gopro-recovery-foundation', max_upload_bytes: 1024, concurrency: 1 });
    if (String(url) === '/api/jobs' && init.method === 'POST') return reply(snapshot(), 202);
    if (String(url) === `/api/jobs/${SERVER_ID}`) return reply(snapshot());
    if (String(url).startsWith(`/api/jobs/${SERVER_ID}/events?`)) {
      return reply({ version: 1, job_id: SERVER_ID, status: 'running', gap: false,
        first_sequence: null, last_sequence: 0, events: [] });
    }
    throw new Error(`Unexpected fake fetch: ${init.method || 'GET'} ${url}`);
  };
  const adapter = new WebAdapter({ fetch, storage, document: {},
    createXHR: () => { const xhr = new XHR(); xhrs.push(xhr); return xhr; },
    schedule: timers.schedule, cancelSchedule: timers.cancel,
    requestSchedule: requestTimers.schedule, cancelRequestSchedule: requestTimers.cancel,
    requestTimeoutMs: 50,
    pickFile: options.pickFile || (async () => null) });
  t.after(() => adapter.dispose());
  await adapter.subscribe(event => events.push(event));
  await adapter.subscribeTransfers(event => transfers.push(event));
  return { adapter, storage, timers, requestTimers, xhrs, calls, events, transfers,
    setHandler(value) { handler = value; },
    async upload(role, name = role + '.MP4', id = role === 'reference' ? REFERENCE_ID : DAMAGED_ID) {
      const file = new File(['video'], name, { type: 'video/mp4' });
      const pending = adapter.chooseDropped(role, [file]);
      await flush();
      const xhr = xhrs.at(-1);
      assert.equal(xhr?.body, file, 'send the File directly, without buffering/re-encoding it');
      xhr.complete({ id, role, name, size_bytes: file.size });
      return await pending;
    },
    async inputs() { await this.upload('reference'); await this.upload('damaged'); },
    async savedState() {
      const restored = new WebAdapter({ storage, document: {},
        fetch: async () => { throw new Error('restore must not fetch'); },
        schedule: () => { throw new Error('restore must not schedule'); }, cancelSchedule() {} });
      try { return await restored.restore(); }
      finally { restored.dispose(); }
    }
  };
}

test('uploads a single file as raw bytes and reports transfer progress separately', async t => {
  const h = await harness(t);
  const file = new File(['bytes'], 'clip café.MP4', { type: 'video/mp4' });
  const selected = h.adapter.chooseDropped('damaged', [file]);
  await flush();
  const xhr = h.xhrs[0];
  assert.equal(xhr.method, 'POST');
  const url = new URL(xhr.url, 'http://localhost');
  assert.equal(url.pathname, '/api/uploads');
  assert.equal(url.searchParams.get('name'), file.name);
  assert.equal(url.searchParams.get('role'), 'damaged');
  assert.equal(xhr.body, file);
  xhr.progress(2, file.size);
  assert.ok(h.transfers.some(e => e.role === 'damaged' && e.status === 'uploading' && e.loaded === 2));
  assert.equal(h.events.length, 0, 'upload progress is not a recovery stage');
  xhr.complete({ id: DAMAGED_ID, role: 'damaged', name: file.name, size_bytes: file.size });
  assert.equal((await selected).id, DAMAGED_ID);
  assert.ok(h.transfers.some(e => e.status === 'complete'));
});

test('cancelling during upload preflight never starts a later XHR', async t => {
  let resolveVersion;
  const h = await harness(t, { handler: url => url === '/api/version'
    ? new Promise(resolve => { resolveVersion = resolve; }) : undefined });
  const pending = h.adapter.chooseDropped('damaged', [new File(['video'], 'GX000001.MP4')]);
  const rejected = assert.rejects(pending, { name: 'AbortError' });
  await flush(); h.adapter.cancelTransfer();
  resolveVersion(reply({ version: 1, service: 'gopro-recovery-foundation', max_upload_bytes: 1024 }));
  await rejected;
  assert.equal(h.xhrs.length, 0); assert.equal(h.adapter.uploading, false);
});

test('cancellation from the initial transfer event cannot send an unsent file', async t => {
  const h = await harness(t);
  await h.adapter.subscribeTransfers(event => { if (event.status === 'uploading') h.adapter.cancelTransfer(); });
  await assert.rejects(h.adapter.chooseDropped('damaged', [new File(['video'], 'GX000001.MP4')]), { name: 'AbortError' });
  assert.equal(h.xhrs[0].body, undefined); assert.equal(h.adapter.uploading, false);
});

test('invalid, multiple and oversized drops are rejected before upload', async t => {
  const h = await harness(t);
  const mp4 = new File(['bytes'], 'clip.MP4');
  const lrv = new File(['bytes'], 'clip.LRV');
  for (const [role, files] of [['damaged', []], ['damaged', [mp4, mp4]],
    ['damaged', [lrv]], ['lrv', [mp4]], ['output', [mp4]]]) {
    await assert.rejects(h.adapter.chooseDropped(role, files));
  }
  const large = new File(['x'.repeat(1025)], 'large.MP4');
  await assert.rejects(h.adapter.chooseDropped('damaged', [large]), /size|large|limit|exceed/i);
  assert.equal(h.xhrs.length, 0);
});

test('native browser chooser cancellation does not alter selected inputs', async t => {
  const h = await harness(t, { pickFile: async () => null });
  await h.upload('damaged');
  assert.equal(await h.adapter.choose('damaged'), null);
  assert.equal(h.xhrs.length, 1);
});

test('a pending server preflight locks out a second concurrent upload', async t => {
  let resolveVersion;
  const h = await harness(t, { handler: url => url === '/api/version'
    ? new Promise(resolve => { resolveVersion = resolve; }) : undefined });
  const file = new File(['bytes'], 'clip.MP4');
  const pending = h.adapter.chooseDropped('damaged', [file]);
  await assert.rejects(h.adapter.chooseDropped('reference', [file]), /wait|upload|finish/i);
  resolveVersion(reply({ version: 1, service: 'gopro-recovery-foundation', max_upload_bytes: 1024 }));
  await flush();
  assert.equal(h.xhrs.length, 1);
  h.xhrs[0].complete({ id: DAMAGED_ID, role: 'damaged', name: file.name, size_bytes: file.size });
  assert.equal((await pending).id, DAMAGED_ID);
});

test('cancelling an upload aborts XHR without starting a recovery', async t => {
  const h = await harness(t);
  const uploading = h.adapter.chooseDropped('damaged', [new File(['bytes'], 'clip.MP4')]);
  const outcome = uploading.then(value => ({ value }), error => ({ error }));
  await flush();
  await h.adapter.cancelTransfer();
  const completed = await outcome;
  assert.equal(h.xhrs[0].aborted, true);
  assert.ok(completed.error || completed.value == null);
  assert.ok(h.transfers.some(e => e.status === 'cancelled'));
  assert.equal(h.events.length, 0);
  assert.equal(h.calls.filter(c => c.url === '/api/jobs').length, 0);
});

test('uploads report HTTP failure without retaining an unusable selection', async t => {
  const h = await harness(t);
  const pending = h.adapter.chooseDropped('damaged', [new File(['bytes'], 'clip.MP4')]);
  const outcome = assert.rejects(pending, /storage|space|fail/i);
  await flush();
  h.xhrs[0].complete({ error: 'Insufficient storage space' }, 507);
  await outcome;
  assert.ok(h.transfers.some(e => e.status === 'failed'));
  assert.equal(h.events.length, 0);
});

test('malformed upload responses fail immediately rather than throwing outside the upload promise', async t => {
  for (const [body, status] of [[null, 201], [null, 500],
    [{ id: [DAMAGED_ID], role: 'damaged', name: 'clip.MP4' }, 201],
    [{ id: { toString: null }, role: 'damaged', name: 'clip.MP4' }, 201],
    [{ id: '../file', role: 'damaged', name: 'clip.MP4' }, 201]]) {
    const h = await harness(t);
    const pending = h.adapter.chooseDropped('damaged', [new File(['bytes'], 'clip.MP4')]);
    const outcome = pending.then(value => ({ value }), error => ({ error }));
    await flush();
    assert.doesNotThrow(() => h.xhrs[0].complete(body, status));
    const completed = await outcome;
    assert.ok(completed.error instanceof Error);
    assert.match(completed.error.message, /invalid|unreadable|response/i);
    assert.ok(h.transfers.some(e => e.status === 'failed'));
    assert.equal(h.requestTimers.pending.size, 0);
  }
});

test('upload activity refreshes the inactivity deadline and a stalled upload is aborted once', async t => {
  const h = await harness(t);
  const pending = h.adapter.chooseDropped('damaged', [new File(['bytes'], 'clip.MP4')]);
  const outcome = pending.then(value => ({ value }), error => ({ error }));
  await flush();
  const firstDeadline = [...h.requestTimers.pending.keys()][0];
  h.xhrs[0].progress(1, 5);
  assert.equal(h.requestTimers.pending.has(firstDeadline), false);
  assert.equal(h.requestTimers.pending.size, 1);
  await h.requestTimers.tick();
  const completed = await outcome;
  assert.match(completed.error.message, /stall|timed out/i);
  assert.equal(h.xhrs[0].aborted, true);
  assert.equal(h.transfers.filter(e => e.status === 'failed').length, 1);
  assert.equal(h.transfers.filter(e => e.status === 'cancelled').length, 0);
});

test('submission persists upload IDs and retry key before sending any job request', async t => {
  const h = await harness(t);
  await h.inputs();
  let posted;
  h.setHandler((url, init) => {
    if (url === '/api/jobs') {
      posted = JSON.parse(init.body);
      const saved = h.storage.getItem(STORAGE_KEY);
      assert.ok(saved?.includes(posted.request_id), 'retry key must survive reload before POST');
      assert.ok(saved.includes('local-job'));
      return reply(snapshot(), 202);
    }
  });
  await h.adapter.start('local-job');
  assert.equal(posted.reference_id, REFERENCE_ID);
  assert.equal(posted.damaged_id, DAMAGED_ID);
  assert.equal(posted.lrv_id, null);
  assert.equal(typeof posted.request_id, 'string');
  assert.deepEqual(Object.keys(posted).sort(), ['reference_id', 'damaged_id', 'lrv_id', 'request_id'].sort());
});

test('failure to persist pending submission prevents sending it', async t => {
  const h = await harness(t);
  await h.inputs();
  h.storage.failWrites = true;
  await assert.rejects(h.adapter.start('local-job'), /storage|save|persist|quota/i);
  assert.equal(h.calls.filter(c => c.url === '/api/jobs').length, 0);
});

test('uncertain job submission remains busy and retries the identical payload', async t => {
  const h = await harness(t);
  await h.inputs();
  const posted = [];
  h.setHandler((url, init) => {
    if (url === '/api/jobs') {
      posted.push(JSON.parse(init.body));
      if (posted.length === 1) throw new TypeError('Connection lost after upload');
      return reply(snapshot(), 202);
    }
  });
  await h.adapter.start('local-job');
  assert.equal((await h.savedState()).busy, true);
  assert.ok(h.events.some(e => e.event === 'connection' && e.connected === false));
  assert.ok(!h.events.some(e => ['failed', 'settled'].includes(e.event)));
  await h.timers.tick();
  assert.equal(posted.length, 2);
  assert.deepEqual(posted[1], posted[0]);
});

test('a timed-out submission aborts its request but preserves busy state and the same retry key', async t => {
  const h = await harness(t);
  await h.inputs();
  const posted = [];
  let signal;
  h.setHandler((url, init) => {
    if (url === '/api/jobs') {
      posted.push(JSON.parse(init.body));
      if (posted.length === 1) {
        signal = init.signal;
        return new Promise(() => {});
      }
      return reply(snapshot(), 202);
    }
  });
  const starting = h.adapter.start('local-job');
  await flush();
  assert.equal(h.requestTimers.pending.size, 1);
  await h.requestTimers.tick();
  await starting;
  assert.equal(signal.aborted, true);
  assert.equal((await h.savedState()).busy, true);
  assert.ok(!h.events.some(e => ['failed','settled'].includes(e.event)));
  await h.timers.tick();
  assert.equal(posted.length, 2);
  assert.deepEqual(posted[1], posted[0]);
});

test('replacing an input after completion cannot restore an unrelated old result', async t => {
  const h = await harness(t);
  await h.inputs();
  h.setHandler(url => url === `/api/jobs/${SERVER_ID}` ? reply(snapshot('completed', { result: result() })) : undefined);
  await h.adapter.start('completed-job');
  assert.ok(h.events.some(event => event.event === 'completed'));
  await h.upload('damaged', 'replacement.MP4', 'd'.repeat(32));
  const restored = await h.savedState();
  assert.equal(restored.files.damaged.name, 'replacement.MP4');
  assert.equal(restored.jobId, null);
  assert.equal(restored.busy, false);
});

test('telemetry cannot change during a job and removing it afterwards clears the saved result', async t => {
  const h = await harness(t);
  await h.inputs();
  await h.upload('lrv', 'matching.LRV', 'd'.repeat(32));
  await h.adapter.start('active-job');
  await assert.rejects(h.adapter.clearTelemetry(), /wait|finish|active/i);
  h.setHandler(url => url === `/api/jobs/${SERVER_ID}` ? reply(snapshot('completed', { result: result() })) : undefined);
  await h.timers.tick();
  await h.adapter.clearTelemetry();
  const restored = await h.savedState();
  assert.equal(restored.files.lrv, undefined);
  assert.equal(restored.jobId, null);
});

test('next video clears completed state and persistence without deleting server copies', async t => {
  const h = await harness(t);
  await h.inputs();
  h.setHandler(url => url === `/api/jobs/${SERVER_ID}` ? reply(snapshot('completed', { result: result() })) : undefined);
  await h.adapter.start('completed-job');
  const requests = h.calls.length;
  await h.adapter.reset();
  assert.deepEqual(h.adapter.files, {});
  assert.equal(h.adapter.job, null);
  assert.equal(h.storage.getItem(STORAGE_KEY), null);
  assert.equal(await h.savedState(), null);
  assert.equal(h.timers.pending.size, 0);
  assert.equal(h.calls.length, requests, 'reset does not delete uploads or result files');
  await assert.rejects(h.adapter.start('next-job'), /upload.*reference.*damaged/i);
});

test('next video cannot clear a running job or an in-flight upload', async t => {
  const active = await harness(t);
  await active.inputs();
  await active.adapter.start('active-job');
  await assert.rejects(active.adapter.reset(), /wait.*finish/i);
  assert.equal((await active.savedState()).jobId, 'active-job');
  const uploading = await harness(t);
  const pending = uploading.adapter.chooseDropped('damaged', [new File(['bytes'], 'clip.MP4')]);
  const outcome = pending.catch(error => error);
  await assert.rejects(uploading.adapter.reset(), /wait.*finish/i);
  await flush();
  uploading.adapter.cancelTransfer();
  await outcome;
});

test('a failed persistence reset keeps the prior recovery available', async t => {
  const h = await harness(t);
  await h.inputs();
  h.setHandler(url => url === `/api/jobs/${SERVER_ID}` ? reply(snapshot('completed', { result: result() })) : undefined);
  await h.adapter.start('completed-job');
  const saved = h.storage.getItem(STORAGE_KEY);
  h.storage.removeItem = () => { throw new Error('Storage access denied'); };
  await assert.rejects(h.adapter.reset(), /saved recovery|storage/i);
  assert.equal(h.storage.getItem(STORAGE_KEY), saved);
  assert.equal(h.adapter.job.localId, 'completed-job');
  assert.equal(h.adapter.files.damaged.id, DAMAGED_ID);
});

test('cancelled, failed and interrupted recoveries can start a fresh workspace', async t => {
  for (const status of ['cancelled', 'failed', 'interrupted']) {
    const h = await harness(t);
    await h.inputs();
    h.setHandler(url => url === `/api/jobs/${SERVER_ID}` ? reply(snapshot(status)) : undefined);
    await h.adapter.start('terminal-job');
    assert.ok(h.events.some(event => event.event === 'settled'));
    await h.adapter.reset();
    assert.equal(await h.savedState(), null);
  }
});

test('definitive validation failure rejects initial submission', async t => {
  const h = await harness(t);
  await h.inputs();
  h.setHandler(url => url === '/api/jobs' ? reply({ error: 'Upload role mismatch' }, 400) : undefined);
  await assert.rejects(h.adapter.start('local-job'), /role mismatch/i);
  assert.equal((await h.savedState())?.busy ?? false, false);
});

test('first submission after server storage reset clears stale upload selections', async t => {
  const h = await harness(t);
  await h.inputs();
  h.setHandler(url => url === '/api/jobs' ? reply({ error: 'Unknown identifier.' }, 404) : undefined);
  await h.adapter.start('stale-inputs');
  assert.deepEqual(h.adapter.files, {});
  assert.equal((await h.savedState()).jobId, null);
  assert.ok(h.events.some(event => event.event === 'failed' && event.code === 'missing_job' && /choose.*again/i.test(event.message)));
  assert.ok(h.events.some(event => event.event === 'settled'));
  assert.equal(h.timers.pending.size, 0);
});

test('storage admission refusal is actionable rather than an uncertain submission retry', async t => {
  const h = await harness(t);
  await h.inputs();
  h.setHandler(url => url === '/api/jobs' ? reply({ error: 'Insufficient storage for recovery.' }, 507) : undefined);
  await assert.rejects(h.adapter.start('full-storage'), /Insufficient storage/);
  assert.equal((await h.savedState()).busy, false);
  assert.equal(h.timers.pending.size, 0);
});

test('definitive failure after uncertain submission emits failed and settled', async t => {
  const h = await harness(t);
  await h.inputs();
  let attempts = 0;
  h.setHandler(url => {
    if (url === '/api/jobs') {
      if (++attempts === 1) throw new TypeError('offline');
      return reply({ error: 'Retained upload is missing' }, 404);
    }
  });
  await h.adapter.start('local-job');
  await h.timers.tick();
  assert.ok(h.events.some(e => e.event === 'failed' && /missing|available|retain/i.test(e.message)));
  assert.ok(h.events.some(e => e.event === 'settled'));
});

test('restore hydrates local state without polling until resume is called', async t => {
  const first = await harness(t);
  await first.inputs();
  await first.adapter.start('local-job');
  first.adapter.dispose();
  const second = await harness(t, { storage: first.storage });
  const restored = await second.adapter.restore();
  assert.equal(restored.jobId, 'local-job');
  assert.equal(restored.busy, true);
  assert.equal(restored.files.damaged.id, DAMAGED_ID);
  assert.equal(second.calls.length, 0);
  assert.equal(second.events.length, 0);
  await second.adapter.resume();
  await flush();
  if (!second.calls.length) await second.timers.tick();
  assert.ok(second.calls.some(c => c.url === `/api/jobs/${SERVER_ID}`));
});

test('polling drains every page using processed sequence rather than response last_sequence', async t => {
  const h = await harness(t);
  await h.inputs();
  const cursors = [];
  h.setHandler(url => {
    if (url.includes('/events?')) {
      const after = Number(new URL(url, 'http://localhost').searchParams.get('after'));
      cursors.push(after);
      const events = Array.from({ length: Math.min(64, 130 - after) }, (_, index) => workerEvent(after + index + 1));
      return reply({ version: 1, job_id: SERVER_ID, status: 'running', gap: false,
        first_sequence: 1, last_sequence: 130, events });
    }
  });
  await h.adapter.start('local-job');
  await flush();
  if (!cursors.length) await h.timers.tick();
  assert.deepEqual(cursors.slice(0, 3), [0, 64, 128]);
  const logs = h.events.filter(e => e.event === 'diagnostic');
  assert.equal(logs.length, 130);
  assert.ok(logs.every(e => e.job_id === 'local-job'));
});

test('a retention gap refreshes canonical stage and communicates missing diagnostics', async t => {
  const h = await harness(t);
  await h.inputs();
  h.setHandler(url => {
    if (url === `/api/jobs/${SERVER_ID}`) return reply(snapshot('running', {
      stage: { event: 'stage', stage: 'checking_video', index: 4, total: 7 }, last_sequence: 100
    }));
    if (url.includes('/events?')) return reply({ version: 1, job_id: SERVER_ID, status: 'running',
      gap: true, first_sequence: 100, last_sequence: 100, events: [workerEvent(100)] });
  });
  await h.adapter.start('local-job');
  await flush();
  if (!h.events.some(e => e.event === 'stage')) await h.timers.tick();
  assert.ok(h.events.some(e => e.event === 'stage' && e.index === 4));
  assert.ok(h.events.some(e => e.event === 'history_gap' && /trim|missing|earlier|expir|gap/i.test(e.message)));
});

test('terminal snapshot after reload restores completion and emits settlement once', async t => {
  const h = await harness(t);
  await h.inputs();
  h.setHandler(url => url === `/api/jobs/${SERVER_ID}` ? reply(snapshot('completed', { result: result() })) : undefined);
  await h.adapter.start('local-job');
  await flush();
  if (!h.events.some(e => e.event === 'completed')) await h.timers.tick();
  const completed = h.events.filter(e => e.event === 'completed');
  assert.equal(completed.length, 1);
  assert.equal(completed[0].job_id, 'local-job');
  assert.equal(completed[0].result.output, 'clip café-fixed.MP4');
  assert.equal(completed[0].result.download_url, `/api/jobs/${SERVER_ID}/result`);
  assert.ok(!JSON.stringify(completed).includes('/private/service'));
  assert.equal(h.events.filter(e => e.event === 'settled').length, 1);
});

test('polling network errors back off without pretending the active job ended', async t => {
  const h = await harness(t);
  await h.inputs();
  h.setHandler(url => {
    if (url === `/api/jobs/${SERVER_ID}`) throw new TypeError('network offline');
  });
  await h.adapter.start('local-job');
  await flush();
  await h.timers.tick();
  await h.timers.tick();
  const positiveDelays = h.timers.history.filter(delay => delay > 0);
  assert.ok(positiveDelays.length >= 2);
  assert.ok(positiveDelays[1] >= positiveDelays[0]);
  assert.ok(!h.events.some(e => ['failed','settled'].includes(e.event)));
  assert.equal((await h.savedState()).busy, true);
});

test('a missing retained job produces an actionable failure and releases controls', async t => {
  const h = await harness(t);
  await h.inputs();
  h.setHandler(url => url === `/api/jobs/${SERVER_ID}` ? reply({ error: 'Unknown identifier.' }, 404) : undefined);
  await h.adapter.start('local-job');
  await flush();
  if (!h.events.some(e => e.event === 'failed')) await h.timers.tick();
  assert.ok(h.events.some(e => e.event === 'failed' && /missing|unknown|retain|found|available/i.test(e.message)));
  assert.equal(h.events.filter(e => e.event === 'settled').length, 1);
});

test('cancellation requested during uncertain start follows the recovered server ID', async t => {
  const h = await harness(t);
  await h.inputs();
  let attempts = 0;
  let cancelled = false;
  h.setHandler((url, init) => {
    if (url === '/api/jobs') {
      if (++attempts === 1) throw new TypeError('Lost POST response');
      return reply(snapshot(), 202);
    }
    if (url === `/api/jobs/${SERVER_ID}/cancel`) {
      assert.equal(init.method, 'POST');
      cancelled = true;
      return reply(snapshot('cancelling'));
    }
    if (url === `/api/jobs/${SERVER_ID}` && cancelled) return reply(snapshot('cancelled'));
  });
  await h.adapter.start('local-job');
  await h.adapter.cancel();
  assert.equal((await h.savedState()).cancelling, true);
  await flush();
  for (let tries = 0; tries < 5 && !h.events.some(e => e.event === 'settled'); tries++) await h.timers.tick();
  assert.equal(cancelled, true);
  assert.ok(h.events.some(e => e.event === 'cancelled' && e.job_id === 'local-job'));
  assert.equal(h.events.filter(e => e.event === 'settled').length, 1);
});

test('foreign, malformed and wrong-job download URLs never become clickable results', async t => {
  for (const url of ['https://evil.example/result', '//evil.example/result', 'javascript:alert(1)',
    `/api/jobs/${'d'.repeat(32)}/result`, `/api/jobs/${SERVER_ID}/result?token=secret`]) {
    const h = await harness(t);
    await h.inputs();
    h.setHandler(path => path === `/api/jobs/${SERVER_ID}` ? reply(snapshot('completed', { result: result(url) })) : undefined);
    await h.adapter.start('local-job');
    await flush();
    if (!h.events.some(e => e.event === 'settled')) await h.timers.tick();
    assert.ok(!h.events.some(e => e.event === 'completed'), url);
    assert.ok(h.events.some(e => e.event === 'failed'), url);
    assert.equal(h.events.filter(e => e.event === 'settled').length, 1, url);
  }
});

test('malformed retained storage does not start network work or crash restore', async t => {
  const storage = new Storage();
  storage.setItem(STORAGE_KEY, '{bad json');
  const h = await harness(t, { storage });
  assert.equal(await h.adapter.restore(), null);
  assert.equal(h.calls.length, 0);
  assert.equal(h.events.length, 0);
});
