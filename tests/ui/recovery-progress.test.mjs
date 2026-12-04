import test from 'node:test';
import assert from 'node:assert/strict';
import { createRecoveryProgress } from '../../apps/ui/recovery-progress.mjs';

test('shared tracker resets completed stages for each video and never fabricates unknown progress', async () => {
  globalThis.document = { createElement: () => ({ children: [], attributes: {}, textContent: '',
    setAttribute(name, value) { this.attributes[name] = value; },
    removeAttribute(name) { delete this.attributes[name]; },
    append(...items) { this.children.push(...items); },
    replaceChildren(...items) { this.children = items; },
  }) };
  const root = document.createElement('section');
  const progress = createRecoveryProgress(root, 'batch-');
  const [summary, track] = root.children;
  const [context, heading, detail] = summary.children[0].children;
  progress.update({ stage: 'validating_output', index: 7, total: 7 }, { context: 'Video 1 of 2' });
  assert.equal(track.children.filter(item => item.className === 'done').length, 6);
  assert.equal(track.children[6].attributes['aria-current'], 'step');
  progress.update(null, { context: 'Video 2 of 2' });
  assert.equal(context.textContent, 'Video 2 of 2');
  assert.equal(heading.textContent, 'Preparing recovery…');
  assert.equal(detail.textContent, '');
  assert.ok(track.children.every(item => !item.className && !item.attributes['aria-current']));
  progress.update({ stage: 'checking_video', index: 7, total: 7 });
  assert.equal(detail.textContent, '', 'Mismatched stage/index cannot imply completion');
  progress.update(null, { heading: 'Batch stopped', context: '1 cancelled', terminal: true });
  assert.equal(track.hidden, true);
  assert.equal(heading.textContent, 'Batch stopped');
  progress.update({ stage: 'reading_reference', index: 1, total: 7 });
  assert.equal(track.hidden, false, 'A retry restores the tracker');
  assert.equal(context.hidden, true, 'Single mode needs no batch caption');
  assert.match(detail.textContent, /Step 1 of 7/);
});
