import { test } from 'node:test';
import assert from 'node:assert/strict';
import { addSelections, validateSelections, pairSelections, readyToRecover } from '../../apps/ui/workspace-model.mjs';
const file = name => ({ id: name, name });
const prepared = () => ({ clips: [], references: [], lrvs: [], output: null });

test('zero, one, many and one again preserve per-clip pairings and output settings', () => {
  const state = prepared();
  assert.equal(readyToRecover(state, true), false);
  addSelections(state, 'reference', [file('working.MP4'), file('other.MP4')]);
  addSelections(state, 'lrv', [file('GL000001.LRV')]);
  addSelections(state, 'output', [file('output')]);
  assert.equal(state.clips.length, 0, 'Only damaged videos determine the presentation');
  addSelections(state, 'damaged', [file('GX000001.MP4')]);
  const original = state.clips[0];
  original.reference = state.references[1];
  addSelections(state, 'damaged', [file('GX000002.MP4')]);
  assert.equal(state.clips[0], original);
  assert.equal(state.clips[0].reference.name, 'other.MP4');
  assert.equal(state.clips[0].lrv.name, 'GL000001.LRV');
  assert.equal(state.clips[1].lrv, null);
  state.clips.pop(); pairSelections(state);
  assert.equal(state.clips[0], original);
  assert.equal(state.output.name, 'output');
  assert.equal(readyToRecover(state, false), true);
});

test('duplicate damaged names and oversize selections fail atomically before transfer', () => {
  const state = prepared(); addSelections(state, 'damaged', [file('GX000001.MP4')]);
  assert.throws(() => validateSelections(state, 'damaged', [file('gx000001.mp4')]), /already selected/);
  assert.throws(() => addSelections(state, 'damaged', [file('new.MP4'), file('NEW.mp4')]), /already selected/);
  assert.equal(state.clips.length, 1);
  assert.throws(() => addSelections(state, 'damaged', Array.from({ length: 32 }, (_, i) => file(i + '.MP4'))), /32/);
  assert.equal(state.clips.length, 1);
});

test('optional telemetry remains optional but ambiguous matches need an explicit choice', () => {
  const state = prepared();
  addSelections(state, 'damaged', [file('GX000001.MP4')]);
  addSelections(state, 'reference', [file('good.MP4')]);
  assert.equal(readyToRecover(state, true), true);
  assert.equal(readyToRecover(state, false), false, 'Native recovery requires an output folder');
  addSelections(state, 'lrv', [file('GL000001.LRV'), { id: 'another', name: 'GL000001.LRV' }]);
  assert.equal(state.clips[0].lrv, null);
  assert.equal(readyToRecover(state, true), false);
  state.clips[0].proxyReviewed = true;
  assert.equal(readyToRecover(state, true), true, 'Explicitly recovering without telemetry is allowed');
  addSelections(state, 'lrv', [file('GL000002.LRV')]);
  assert.equal(state.clips[0].lrv, null, 'New selections do not override reviewed pairings');
});
