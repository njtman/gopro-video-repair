import test from 'node:test';
import assert from 'node:assert/strict';
import { BatchWeb, BATCH_KEY } from '../../apps/ui/batch-web.mjs';

const file=(name)=>({name,size:100,privateContents:'never serialize'});
const storage=()=>{const map=new Map();return {getItem:key=>map.get(key),setItem:(key,value)=>map.set(key,value),removeItem:key=>map.delete(key)};};
const meta=(index,name)=>({id:String(index).padStart(32,'0'),name});
const tick=()=>new Promise(resolve=>setImmediate(resolve));

test('failed selection keeps per-file rows, partial successes and owned IDs; retry never reuploads successes',async()=>{
  let progress, attempts=0, fail=true;
  const calls=[], snapshots=[];
  const batch=new BatchWeb({storage:storage(),transfer:{subscribeTransfers:callback=>{progress=callback;},
    async _upload(role,file){calls.push(file.name);attempts++;progress({role,status:'uploading',loaded:40,total:100});
      if(file.name==='two.MP4'&&fail)throw new Error('Connection lost.');return meta(attempts,file.name);}}});
  batch.subscribeUploadQueue(value=>snapshots.push(value));
  await assert.rejects(batch.chooseBatchDropped('damaged',[file('one.MP4'),file('two.MP4'),file('three.MP4')]),error=>{
    assert.deepEqual(error.selected,[meta(1,'one.MP4')]);return true;});
  const rows=snapshots.at(-1).rows;
  assert.deepEqual(rows.map(row=>row.status),['uploaded','failed','waiting']);
  assert.deepEqual([...batch.uploadIds],[meta(1,'one.MP4').id]);
  fail=false;
  const second=await batch.retryUpload(rows[1].id);
  assert.equal(second.role,'damaged');assert.deepEqual(second.selected,[meta(3,'two.MP4')]);
  const pending=await batch.retryPendingUploads();
  assert.deepEqual(pending.groups,[{role:'damaged',selected:[meta(4,'three.MP4')]}]);
  assert.deepEqual(calls,['one.MP4','two.MP4','two.MP4','three.MP4']);
  assert.equal(snapshots.at(-1).completed,3);
  await assert.rejects(batch.retryUpload(rows[0].id),/Select this file again/);
});

test('retry all returns role groups and partial groups on a later failure for exactly-once view integration',async()=>{
  let successful=false, failReference=true, attempts=0;
  const calls=[];
  const batch=new BatchWeb({storage:null,transfer:{async _upload(role,file){attempts++;calls.push(role);
    if(!successful||(role==='reference'&&failReference))throw new Error('Offline');return meta(attempts,file.name);}}});
  await assert.rejects(batch.chooseBatchDropped('damaged',[file('broken.MP4')]),/Offline/);
  await assert.rejects(batch.chooseBatchDropped('reference',[file('good.MP4')]),/Offline/);
  successful=true;
  await assert.rejects(batch.retryPendingUploads(),error=>{
    assert.deepEqual(error.groups,[{role:'damaged',selected:[meta(3,'broken.MP4')]}]);return true;});
  failReference=false;
  assert.deepEqual((await batch.retryPendingUploads()).groups,[{role:'reference',selected:[meta(5,'good.MP4')]}]);
  assert.deepEqual(calls,['damaged','reference','damaged','reference','reference']);
});

test('cancel stops the active and remaining uploads while keeping successful selections retryable only where needed',async()=>{
  const calls=[];let abort;
  const transfer={async _upload(role,file){calls.push(file.name);if(file.name==='two.MP4')return new Promise((_,reject)=>{abort=()=>reject(Object.assign(new Error('Cancelled'),{name:'AbortError'}));});return meta(calls.length,file.name);},cancelTransfer(){abort?.();}};
  const batch=new BatchWeb({storage:storage(),transfer});
  const operation=batch.chooseBatchDropped('damaged',[file('one.MP4'),file('two.MP4'),file('three.MP4')]);
  await tick();batch.cancelTransfer();
  await assert.rejects(operation,error=>{assert.equal(error.name,'AbortError');assert.deepEqual(error.selected,[meta(1,'one.MP4')]);return true;});
  assert.deepEqual(calls,['one.MP4','two.MP4']);
  assert.deepEqual(batch.uploadQueue.snapshot().rows.map(row=>row.status),['uploaded','cancelled','cancelled']);
  transfer._upload=async(role,file)=>{calls.push(file.name);return meta(calls.length,file.name);};
  assert.equal((await batch.retryPendingUploads()).groups[0].selected.length,2);
  assert.equal(batch.uploadQueue.snapshot().completed,3);
});

test('cancel before transfer initialization does not start an HTTP upload later',async()=>{
  let initialize, uploads=0;
  const batch=new BatchWeb({storage:null,transfer:{subscribeTransfers(){return new Promise(resolve=>{initialize=resolve;});},async _upload(){uploads++;},cancelTransfer(){}}});
  const operation=batch.chooseBatchDropped('damaged',[file('one.MP4')]);
  batch.cancelTransfer();initialize();
  assert.deepEqual(await operation,[]);
  assert.equal(uploads,0);
  assert.equal(batch.uploadQueue.snapshot().rows[0].status,'cancelled');
});

test('metadata survives reload without retryable File contents and reset failure preserves it',async()=>{
  const store=storage();let failReset=true;
  const transfer={async _upload(){throw new Error('Network interrupted.');},async _api(){if(failReset)throw new Error('Server unavailable');return {};}};
  const batch=new BatchWeb({storage:store,transfer});
  await assert.rejects(batch.chooseBatchDropped('damaged',[file('one.MP4')]),/interrupted/);
  assert.ok(store.getItem(BATCH_KEY),'failed operation persists metadata before any view save');
  assert.doesNotMatch(store.getItem(BATCH_KEY),/privateContents|never serialize/);
  const restored=new BatchWeb({storage:store,transfer});
  assert.ok(restored.restore());
  const row=restored.uploadQueue.snapshot().rows[0];
  assert.equal(row.status,'failed');assert.equal(row.canRetry,false);assert.equal(row.needsReselection,true);
  assert.match(row.error,/Select this file again/);
  await assert.rejects(restored.retryUpload(row.id),/Select this file again/);
  await assert.rejects(restored.reset({batchIds:[],jobIds:[]}),/unavailable/);
  assert.equal(restored.uploadQueue.snapshot().total,1);assert.ok(store.getItem(BATCH_KEY));
  failReset=false;await restored.reset();
  assert.equal(store.getItem(BATCH_KEY),undefined);assert.equal(restored.uploadQueue.snapshot().total,0);
});

test('legacy transfer subscription still receives progress without replacing the queue listener',async()=>{
  let progress;const received=[];
  const batch=new BatchWeb({storage:null,transfer:{subscribeTransfers(callback){progress=callback;},async _upload(role,file){progress({role,status:'uploading',loaded:50,total:100});return meta(1,file.name);}}});
  await batch.subscribeTransfers(event=>received.push(event));
  await batch.chooseBatchDropped('damaged',[file('one.MP4')]);
  assert.equal(received[0].loaded,50);assert.equal(batch.uploadQueue.snapshot().completed,1);
});

test('reload recovers confirmed partial successes once without resurrecting deliberately removed selections',async()=>{
  const store=storage();let rejectCurrent;
  const batch=new BatchWeb({storage:store,transfer:{async _upload(role,file){
    if(file.name==='two.MP4')return new Promise((_,reject)=>{rejectCurrent=reject;});
    return meta(1,file.name);}}});
  const operation=batch.chooseBatchDropped('damaged',[file('one.MP4'),file('two.MP4')]);
  await tick();
  const restored=new BatchWeb({storage:store});
  const value=restored.restore();
  assert.deepEqual(value.recoveredUploads,[{role:'damaged',selected:[meta(1,'one.MP4')]}]);
  assert.equal(restored.uploadQueue.snapshot().rows[1].needsReselection,true);
  const base={version:1,clips:[{client_id:'clip1',damaged:meta(1,'one.MP4'),reference:null,lrv:null}],references:[],lrvs:[],archive:[],requestId:null,batchId:null};
  restored.save(base);
  assert.deepEqual(new BatchWeb({storage:store}).restore().recoveredUploads,[]);
  restored.save({...base,clips:[]});
  assert.deepEqual(new BatchWeb({storage:store}).restore().recoveredUploads,[], 'an explicitly removed clip stays removed');
  rejectCurrent(new Error('Test transfer stopped.'));await assert.rejects(operation,/stopped/);
});
