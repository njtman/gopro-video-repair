import test from 'node:test';
import assert from 'node:assert/strict';
import { UploadQueue } from '../../apps/ui/upload-progress.mjs';

const file = (name = 'GX000001.MP4', size = 100) => ({ name, size, privateContents: 'must not persist' });
const model = () => { let next = 0; return new UploadQueue({ makeId: () => 'row-' + ++next }); };

test('per-file bytes and completion count remain truthful across consecutive uploads', () => {
  const queue = model(); const [first, second] = queue.add('damaged', [file(), file('GX000002.MP4', 200)]);
  assert.deepEqual(queue.snapshot().rows.map(row => row.status), ['waiting','waiting']);
  queue.begin([first,second]); queue.start(first); queue.progress(first,25); queue.progress(first,10);
  assert.equal(queue.snapshot().rows[0].loaded,25, 'progress cannot move backwards within one attempt');
  queue.uploaded(first); queue.start(second); queue.progress(second,30);
  const snapshot = queue.snapshot();
  assert.equal(snapshot.completed,1); assert.equal(snapshot.total,2);
  assert.equal(snapshot.loadedBytes,130); assert.equal(snapshot.totalBytes,300);
  assert.equal(snapshot.rows[0].loaded,100); assert.equal(snapshot.rows[1].loaded,30);
  queue.progress(second,9999); assert.equal(queue.snapshot().rows[1].loaded,200);
  assert.equal(queue.files.has(first),false, 'completed File references are released');
});

test('cancellation preserves successes and marks current plus waiting rows without losing retry files', () => {
  const queue=model(); const ids=queue.add('damaged',[file(),file('two.MP4'),file('three.MP4')]);
  queue.begin(ids); queue.start(ids[0]); queue.uploaded(ids[0]); queue.start(ids[1]); queue.progress(ids[1],40);
  queue.cancel(); queue.finish();
  assert.deepEqual(queue.snapshot().rows.map(row=>row.status),['uploaded','cancelled','cancelled']);
  assert.deepEqual(queue.snapshot().rows.map(row=>row.canRetry),[false,true,true]);
  assert.equal(queue.snapshot().rows[1].loaded,40);
  assert.equal(queue.snapshot().completed,1);
});

test('metadata restoration never retains File objects or claims resumable in-progress bytes', () => {
  const queue=model(); const ids=queue.add('damaged',[file(),file('two.MP4')]);
  queue.begin(ids); queue.start(ids[0]); queue.progress(ids[0],70);
  const serialized=JSON.stringify(queue.serialize());
  assert.doesNotMatch(serialized,/privateContents|must not persist/);
  const restored=model(); restored.restore(JSON.parse(serialized));
  assert.equal(restored.files.size,0);
  assert.equal(restored.snapshot().active,false);
  assert.ok(restored.snapshot().rows.every(row=>!row.canRetry&&row.needsReselection));
  assert.ok(restored.snapshot().rows.every(row=>row.status==='cancelled'&&row.loaded===0));
  assert.ok(restored.snapshot().rows.every(row=>/Select this file again.*beginning/.test(row.error)));
  assert.throws(()=>restored.begin(ids),/Select this file again/);
});

test('reselecting an unfinished file after reload reuses its row and keeps the overall count truthful', () => {
  const queue = model(); const [id] = queue.add('damaged', [file()]);
  queue.begin([id]); queue.start(id); queue.progress(id, 70);
  const restored = model(); restored.restore(queue.serialize());
  const selected = file();
  assert.deepEqual(restored.add('damaged', [selected]), [id]);
  assert.equal(restored.snapshot().total, 1);
  assert.equal(restored.snapshot().rows[0].needsReselection, false);
  assert.equal(restored.snapshot().rows[0].status, 'waiting');
  assert.equal(restored.snapshot().rows[0].loaded, 0);
  restored.begin([id]); restored.start(id); restored.uploaded(id, 'a'.repeat(32)); restored.finish();
  assert.equal(restored.snapshot().completed, 1); assert.equal(restored.snapshot().total, 1);
});

test('queue count, persisted fields, error text and restored metadata are bounded', () => {
  const queue=model(); queue.add('damaged',Array.from({length:128},(_,index)=>file(index+'.MP4')));
  assert.throws(()=>queue.add('damaged',[file()]),/128/);
  const row=queue.rows[0]; queue.fail(row.id,new Error('x'.repeat(1000)));
  assert.equal(queue.snapshot().rows[0].error.length,240);
  const restored=model(); restored.restore([...queue.serialize(),queue.serialize()[0]]);
  assert.equal(restored.snapshot().rows.length,0);
  restored.restore([{...queue.serialize()[0],role:'output'},{...queue.serialize()[1],name:'x'.repeat(241)+'.MP4'},queue.serialize()[2]]);
  assert.equal(restored.snapshot().rows.length,1);
  const snapshot=queue.snapshot(); snapshot.rows[0].name='changed';
  assert.notEqual(queue.rows[0].name,'changed', 'snapshot mutations cannot change the model');
});

test('progress snapshots do not request repeated persistence writes', () => {
  const notifications=[];
  const queue=new UploadQueue({makeId:()=> 'row',onChange:(_,persist)=>notifications.push(persist)});
  const [id]=queue.add('damaged',[file()]); queue.begin([id]); queue.start(id);
  queue.progress(id,10);queue.progress(id,20);
  assert.deepEqual(notifications,[true,true,true,false,false]);
});
