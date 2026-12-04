import test from 'node:test';
import assert from 'node:assert/strict';
const source = new URL('../../apps/ui/usage-ui.mjs', import.meta.url);
test('usage is independently opt-in, best effort, bounded, and does not replay while disabled', async () => {
 const {configureUsage,trackUsage}=await import(source.href+'?bounded');
 const sent=[]; const pending=[];
 const adapter={trackUsage:event=>{sent.push(event);return new Promise(resolve=>pending.push(resolve));}};
 configureUsage(adapter,false);trackUsage('app_opened');assert.equal(sent.length,0);
 configureUsage(adapter,true);assert.deepEqual(sent,[{action:'app_opened'}]);
 for(let i=0;i<20;i++)trackUsage('files_selected',{role:'damaged'});
 assert.equal(sent.length,4);
 configureUsage(adapter,false);trackUsage('download_clicked');assert.equal(sent.length,4);
 pending.splice(0).forEach(resolve=>resolve());await new Promise(resolve=>setImmediate(resolve));
 configureUsage(adapter,true);assert.equal(sent.length,4,'re-enabling does not replay app-open or dropped events');
 trackUsage('retry_clicked');assert.equal(sent.length,5);
});
