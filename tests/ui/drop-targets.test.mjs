import test from 'node:test';
import assert from 'node:assert/strict';
import { dropTargetAt } from '../../apps/ui/drop-targets.mjs';

test('hit testing resolves nested content to its role-specific target', () => {
  const target = { dataset: { dropRole: 'reference' } };
  const document = { elementFromPoint(x, y) {
    assert.equal(x, 21); assert.equal(y, 34);
    return { closest(selector) { assert.equal(selector, '[data-drop-role]'); return target; } };
  } };
  assert.equal(dropTargetAt(document, { x: 21, y: 34 }), target);
});

test('outside, output-folder and malformed positions cannot become file targets', () => {
  const document = { elementFromPoint() { return { closest() { return { dataset: { dropRole: 'output' } }; } }; } };
  for (const position of [null, {}, { x: NaN, y: 0 }, { x: 0, y: Infinity }, { x: -1, y: 2 }]) {
    assert.equal(dropTargetAt(document, position), null);
  }
  assert.equal(dropTargetAt(document, { x: 0, y: 0 }), null);
  assert.equal(dropTargetAt({ elementFromPoint() { return null; } }, { x: 1, y: 2 }), null);
});
