import { test } from 'node:test';
import assert from 'node:assert/strict';
import { BatchWeb, BATCH_KEY, matchingProxy, downloadPath } from '../../apps/ui/batch-web.mjs';

const ids = ['1', '2', '3'].map(value => value.repeat(32));
const selected = (index, name) => ({ id: ids[index], name });
const store = () => { const values = new Map(); return { getItem: key => values.get(key), setItem: (key, value) => values.set(key, value), removeItem: key => values.delete(key) }; };

test('batch maps explicitly selected files to opaque IDs and targets current cancellation', async () => {
  const calls = [];
  const batch = new BatchWeb({ transfer: { _api: async (...args) => { calls.push(args); return {}; } }, storage: store() });
  await batch.startBatch({ request_id: 'stable', clips: [{ client_id: 'clip1', damaged: selected(0, 'GX000001.MP4'), reference: selected(1, 'good.MP4'), lrv: selected(2, 'GL000001.LRV') }] });
  assert.deepEqual(JSON.parse(calls[0][1].body), { request_id: 'stable', clips: [{ client_id: 'clip1', damaged_id: ids[0], reference_id: ids[1], lrv_id: ids[2] }] });
  await batch.cancelBatchCurrent(ids[0], ids[1]);
  assert.equal(calls[1][0], '/api/batches/' + ids[0] + '/cancel-current');
  assert.deepEqual(JSON.parse(calls[1][1].body), { job_id: ids[1] });
  await batch.stopBatch(ids[0]);
  assert.equal(calls[2][1].body, '', 'stop uses an empty body');
  assert.throws(() => batch.getBatch('../../other'), /Invalid/);
});

test('workspace reset releases owned uploads, retires old screen state and preserves appearance', async () => {
  const storage = store();
  storage.setItem('gopro-recovery-appearance-v1', 'dark'); storage.setItem('gopro-recovery-web-v1', 'single');
  const requests = [];
  const batch = new BatchWeb({ storage, transfer: { _api: async (...args) => { requests.push(args); return {}; } } });
  const value = { version: 1, clips: [{ client_id: 'clip', damaged: selected(0, 'GX000001.MP4'), reference: selected(1, 'good.MP4'), lrv: null }], references: [selected(1, 'good.MP4')], lrvs: [], requestId: 'pending', batchId: null };
  batch.save(value); assert.deepEqual(batch.restore().clips[0].damaged, value.clips[0].damaged);
  assert.equal(batch.restore().requestId, 'pending');
  batch.save({ ...value, polling: true, snapshot: {}, submitting: true, archive: [{ result: { output_name: {} } }] });
  assert.equal(batch.restore().polling, undefined); assert.equal(batch.restore().snapshot, undefined);
  assert.deepEqual(batch.restore().archive, []);
  await batch.reset(); assert.equal(batch.restore(), null);
  assert.equal(requests[0][0], '/api/uploads/discard');
  assert.deepEqual(new Set(JSON.parse(requests[0][1].body).ids), new Set(ids.slice(0, 2)));
  assert.equal(storage.getItem('gopro-recovery-appearance-v1'), 'dark');
  assert.equal(storage.getItem('gopro-recovery-web-v1'), undefined);
});

test('malformed or oversized saved batch never initiates submission', async () => {
  const storage = store(); const batch = new BatchWeb({ storage });
  for (const bad of ['{', 'x'.repeat(300001), JSON.stringify({ version: 1, clips: [{}], references: [], lrvs: [] }), JSON.stringify({ version: 1, clips: [], references: [], lrvs: [], batchId: '../../outside' })]) {
    storage.setItem(BATCH_KEY, bad); assert.equal(batch.restore(), null);
  }
  const blocked = new BatchWeb({ storage: { setItem() { throw new Error(); }, removeItem() { throw new Error(); } } });
  assert.throws(() => blocked.save({}), /Enable browser storage/);
  await assert.rejects(blocked.reset(), /Could not clear/);
});

test('multiple-file uploads prevalidate extension/count and preserve partial successes on abort', async () => {
  const calls = [];
  const batch = new BatchWeb({ storage: null, transfer: { _upload: async (role, file) => {
    calls.push(file.name); if (calls.length === 2) throw Object.assign(new Error('Cancelled'), { name: 'AbortError' });
    return selected(0, file.name);
  } } });
  await assert.rejects(batch.chooseBatchDropped('damaged', [{ name: 'good.MP4', size: 5 }, { name: 'bad.LRV', size: 5 }]), /nonempty/);
  assert.equal(calls.length, 0);
  await assert.rejects(batch.chooseBatchDropped('damaged', Array(33).fill({ name: 'x.MP4', size: 5 })), /32/);
  await assert.rejects(batch.chooseBatchDropped('damaged', [{ name: 'one.MP4', size: 5 }, { name: 'two.MP4', size: 5 }]), error => {
    assert.equal(error.name, 'AbortError'); assert.deepEqual(error.selected, [selected(0, 'one.MP4')]); return true;
  });
});

test('proxy mapping is exact and downloads are restricted to the corresponding job', () => {
  assert.equal(matchingProxy('GX013032.MP4'), 'gl013032.lrv');
  assert.equal(matchingProxy('gx000001.mp4'), 'gl000001.lrv');
  const clip = { job_id: ids[0], result: { download_url: '/api/jobs/' + ids[0] + '/result' } };
  assert.equal(downloadPath(clip), clip.result.download_url);
  for (const url of ['https://example.com/video', '/api/jobs/' + ids[1] + '/result', '/api/jobs/../result'])
    assert.equal(downloadPath({ ...clip, result: { download_url: url } }), null);
});

test('reset failure preserves upload ownership across reload for a safe retry', async () => {
  const storage = store();
  let fail = true;
  const transfer = { _upload: async () => selected(0, 'GX000001.MP4'), _api: async () => {
    if (fail) throw new Error('Unavailable'); return {};
  } };
  const batch = new BatchWeb({ storage, transfer });
  await batch.chooseBatchDropped('damaged', [{ name: 'GX000001.MP4', size: 3 }]);
  batch.save({ version: 1, clips: [], references: [], lrvs: [], archive: [], requestId: null, batchId: null });
  const restored = new BatchWeb({ storage, transfer });
  restored.restore();
  assert.deepEqual([...restored.uploadIds], [ids[0]], 'removed or unassigned selections remain owned');
  await assert.rejects(restored.reset(), /Unavailable/);
  assert.ok(storage.getItem(BATCH_KEY)); assert.equal(restored.uploadIds.size, 1);
  fail = false; await restored.reset();
  assert.equal(storage.getItem(BATCH_KEY), undefined); assert.equal(restored.uploadIds.size, 0);
});

test('operator cleanup uses the global idle-only endpoint with an empty body', async () => {
  const calls = [];
  const batch = new BatchWeb({ storage: store(), transfer: { _api: async (...args) => calls.push(args) } });
  await batch.storageStatus(); await batch.discardUnused(); await batch.discardFinished();
  assert.equal(calls[0][0], '/api/storage');
  assert.deepEqual(calls[1], ['/api/uploads/discard-unused', { method: 'POST', body: '' }]);
  assert.deepEqual(calls[2], ['/api/recoveries/discard-finished', { method: 'POST', body: '' }]);
});

test('confirmed batch reset scopes every attempt and archived result while keeping preferences', async () => {
  const storage = store(), calls = [];
  storage.setItem('gopro-recovery-appearance-v1', 'dark');
  const batch = new BatchWeb({ storage, transfer: { _api: async (...args) => calls.push(args) } });
  batch.uploadIds.add(ids[0]);
  batch.save({ version: 1, clips: [], references: [], lrvs: [], archive: [],
    batchId: ids[1], batchIds: [ids[2]], requestId: null });
  const restored = batch.restore();
  assert.deepEqual(new Set(restored.batchIds), new Set([ids[1], ids[2]]));
  await batch.reset({ batchIds: restored.batchIds, jobIds: [ids[0]] });
  assert.equal(calls[0][0], '/api/recoveries/discard');
  assert.deepEqual(JSON.parse(calls[0][1].body), {
    batch_ids: restored.batchIds, job_ids: [ids[0]], upload_ids: [ids[0]] });
  assert.equal(storage.getItem(BATCH_KEY), undefined);
  assert.equal(storage.getItem('gopro-recovery-appearance-v1'), 'dark');
});
