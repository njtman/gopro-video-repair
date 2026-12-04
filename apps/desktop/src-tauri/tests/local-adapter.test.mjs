import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';

const source = await readFile(new URL('../../../ui/local-adapter.js', import.meta.url), 'utf8');
let nextModule = 0;
async function loadAdapter(scale, tauri) {
  globalThis.window = { devicePixelRatio: scale, __TAURI__: tauri };
  return (await import('data:text/javascript;base64,' + Buffer.from(source).toString('base64') + '#' + nextModule++)).adapter;
}

test('native drop subscription converts physical coordinates into CSS viewport pixels', async () => {
  let listener;
  const unlisten = () => {};
  const adapter = await loadAdapter(2, { event: { listen: async (name, callback) => {
    assert.equal(name, 'recovery-drop'); listener = callback; return unlisten;
  } } });
  let received;
  assert.equal(await adapter.subscribeDrops(event => { received = event; }), unlisten);
  listener({ payload: { type: 'drop', position: { x: 240, y: 480 }, paths: ['/tmp/vidéo input.MP4'] } });
  assert.deepEqual(received, { type: 'drop', position: { x: 120, y: 240 }, paths: ['/tmp/vidéo input.MP4'] });
  window.devicePixelRatio = 3; // A webview zoom also changes CSS pixel size.
  listener({ payload: { type: 'over', position: { x: 240, y: 480 } } });
  assert.deepEqual(received.position, { x: 80, y: 160 });
  listener({ payload: { type: 'leave' } });
  assert.equal(received.type, 'leave'); assert.equal(received.position, undefined);
});

test('dropped selections use the native grant-checking command without changing paths', async () => {
  const calls = [];
  const selected = { name: 'vidéo.MP4', path: '/tmp/vidéo.MP4' };
  const adapter = await loadAdapter(1, { core: { invoke: async (...args) => { calls.push(args); return selected; } } });
  const paths = ['/tmp/vidéo.MP4'];
  assert.equal(await adapter.chooseDropped('damaged', paths), selected);
  assert.deepEqual(calls, [['choose_dropped_file', { role: 'damaged', paths }]]);
});

test('the local adapter remains unavailable outside the native application', async () => {
  assert.equal((await loadAdapter(1, undefined)).available, false);
});

test('batch operations forward token handles and expected current job without substituting paths', async () => {
  const calls = [];
  const adapter = await loadAdapter(1, { core: { invoke: async (...args) => { calls.push(args); return { version: 1 }; } } });
  const paths = ['/tmp/clip-1.MP4', '/tmp/clip-2.MP4'];
  const request = { request_id: 'batch-request', clips: [{ client_id: 'clip', damaged: { id: 'selected-token' }, reference: { id: 'reference-token' }, lrv: null }], output: { id: 'folder-token' } };
  await adapter.chooseBatch('damaged');
  await adapter.chooseBatchDropped('damaged', paths);
  await adapter.startBatch(request); await adapter.getBatch('batch-id');
  await adapter.cancelBatchCurrent('batch-id', 'expected-job'); await adapter.stopBatch('batch-id');
  assert.deepEqual(calls, [
    ['choose_batch_files', { role: 'damaged' }],
    ['choose_batch_dropped', { role: 'damaged', paths }],
    ['start_batch', { request }], ['get_batch', { id: 'batch-id' }],
    ['cancel_batch_current', { id: 'batch-id', jobId: 'expected-job' }], ['stop_batch', { id: 'batch-id' }],
  ]);
});
