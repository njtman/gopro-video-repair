import { test } from 'node:test';
import assert from 'node:assert/strict';
import { BatchWeb, BATCH_KEY } from '../../apps/ui/batch-web.mjs';
import { LEGACY_KEY, readLegacyWorkspace } from '../../apps/ui/legacy-workspace.mjs';
const id = value => value.repeat(32);
const setup = (serverId = id('a')) => {
  const values = new Map();
  const storage = { getItem: key => values.get(key), setItem: (key, value) => values.set(key, value), removeItem: key => values.delete(key) };
  const files = { damaged: { id: id('1'), name: 'GX000001.MP4' }, reference: { id: id('2'), name: 'good.MP4' } };
  const job = { localId: 'previous-request', serverId, payload: { request_id: 'previous-request', damaged_id: files.damaged.id, reference_id: files.reference.id, lrv_id: null } };
  storage.setItem(LEGACY_KEY, JSON.stringify({ version: 1, files, job }));
  return { storage, files, job };
};

test('legacy import validates identifiers and preserves prepared references and request identity', () => {
  const { storage, files } = setup();
  const state = readLegacyWorkspace(storage);
  assert.equal(state.clips[0].damaged.id, files.damaged.id);
  assert.equal(state.requestId, 'previous-request');
  assert.deepEqual(state.batchIds, [], 'A legacy job ID is never treated as a batch ID');
  const corrupt = JSON.parse(storage.getItem(LEGACY_KEY)); corrupt.job.payload.damaged_id = id('9');
  storage.setItem(LEGACY_KEY, JSON.stringify(corrupt));
  assert.equal(readLegacyWorkspace(storage), null);
});

for (const admitted of [true, false]) test(`legacy ${admitted ? 'admitted' : 'uncertain'} recovery uses the original job and scoped cleanup`, async () => {
  const { storage } = setup(admitted ? id('a') : null);
  const calls = [];
  const batch = new BatchWeb({ storage, transfer: { async _api(path, options) {
    calls.push([path, options]);
    if (path === '/api/jobs') return { job_id: id('a') };
    if (path === '/api/jobs/' + id('a')) return { version: 1, job_id: id('a'), status: 'completed', result: { download_url: `/api/jobs/${id('a')}/result` } };
    return {};
  } } });
  const restored = batch.restore(); batch.save(restored);
  const snapshot = admitted ? await batch.getBatch(restored.batchId) : await batch.startBatch({ request_id: restored.requestId });
  assert.equal(snapshot.clips[0].job_id, id('a'));
  assert.equal(snapshot.clips[0].client_id, 'previous-request');
  assert.equal(snapshot.status, 'completed');
  assert.equal(calls.filter(([path]) => path === '/api/jobs').length, admitted ? 0 : 1);
  if (!admitted) assert.equal(JSON.parse(calls[0][1].body).request_id, 'previous-request');
  batch.save({ ...restored, batchId: snapshot.id });
  const reopened = new BatchWeb({ storage });
  assert.deepEqual(reopened.restore().batchIds, []);
  assert.equal(reopened.isLegacy(snapshot.id), true);
  await batch.reset({ batchIds: [] });
  const scoped = calls.find(([path]) => path === '/api/recoveries/discard');
  assert.deepEqual(JSON.parse(scoped[1].body).job_ids, [id('a')]);
  assert.deepEqual(JSON.parse(scoped[1].body).batch_ids, []);
  assert.equal(storage.getItem(BATCH_KEY), undefined);
  assert.equal(storage.getItem(LEGACY_KEY), undefined);
});
