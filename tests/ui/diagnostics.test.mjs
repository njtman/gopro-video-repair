import test from 'node:test';
import assert from 'node:assert/strict';
import { DiagnosticBuffer, DiagnosticView, isAtBottom } from '../../apps/ui/diagnostics.mjs';

class Element {
  constructor() {
    this.listeners = {};
    this.textContent = '';
    this.scrollTop = 0;
    this.scrollHeight = 1000;
    this.clientHeight = 100;
    this.open = true;
  }
  addEventListener(name, callback) { this.listeners[name] = callback; }
  fire(name) { this.listeners[name]?.(); }
  focus(options) { this.focusOptions = options; }
}

function view() {
  const parts = { viewport: new Element(), latest: new Element(), note: new Element(), details: new Element() };
  const scheduled = [];
  const result = new DiagnosticView({ ...parts, schedule: callback => scheduled.push(callback) });
  return { result, ...parts, scheduled, flush() { while (scheduled.length) scheduled.shift()(); } };
}

test('default frame scheduler invokes the browser API with its window receiver', t => {
  const previous = globalThis.requestAnimationFrame;
  t.after(() => {
    if (previous === undefined) delete globalThis.requestAnimationFrame;
    else globalThis.requestAnimationFrame = previous;
  });
  const scheduled = [];
  globalThis.requestAnimationFrame = function(callback) {
    assert.equal(this, globalThis, 'native requestAnimationFrame requires the Window receiver');
    scheduled.push(callback);
  };
  const parts = { viewport: new Element(), latest: new Element(), note: new Element(), details: new Element() };
  const result = new DiagnosticView(parts);
  result.append('real worker output');
  assert.equal(scheduled.length, 1);
  scheduled.shift()();
  assert.equal(parts.viewport.textContent, 'real worker output');
  assert.equal(result.scheduled, false);
});

test('a frame scheduling failure cannot latch rendering or interrupt later diagnostics', () => {
  const parts = { viewport: new Element(), latest: new Element(), note: new Element(), details: new Element() };
  const scheduled = [];
  let attempts = 0;
  const result = new DiagnosticView({ ...parts, schedule(callback) {
    if (++attempts === 1) throw new TypeError('Native scheduling failed');
    scheduled.push(callback);
  } });
  assert.doesNotThrow(() => result.append('first'));
  assert.equal(parts.viewport.textContent, 'first', 'a failed scheduling attempt falls back to immediate rendering');
  assert.equal(result.scheduled, false);
  result.append(' second');
  assert.equal(scheduled.length, 1);
  scheduled.shift()();
  assert.equal(parts.viewport.textContent, 'first second');
  assert.equal(result.scheduled, false);
});

test('retention stays bounded across sustained output and preserves Unicode pairs', () => {
  const buffer = new DiagnosticBuffer(31);
  for (let index = 0; index < 2000; index++) buffer.append('diagnostic 🚀\n');
  assert.ok(buffer.text.length <= 31);
  assert.ok(buffer.trimmed);
  assert.ok(!/^[\uDC00-\uDFFF]/u.test(buffer.text));
  assert.match(buffer.text, /🚀\n$/u);
});

test('stream sequence ignores duplicates and old chunks; settled tail is not duplicated', () => {
  const buffer = new DiagnosticBuffer();
  buffer.append('Bundled tools\n');
  assert.equal(buffer.appendStream({ sequence: 1, text: 'first\n' }), true);
  assert.equal(buffer.appendStream({ sequence: 3, text: 'third\n' }), true);
  assert.equal(buffer.appendStream({ sequence: 2, text: 'stale\n' }), false);
  assert.equal(buffer.appendStream({ sequence: 3, text: 'duplicate\n' }), false);
  assert.equal(buffer.appendStream({ sequence: NaN, text: 'invalid\n' }), false);
  assert.equal(buffer.settle('first\nthird\n'), false);
  assert.equal(buffer.text, 'Bundled tools\nfirst\nthird\n');
});

test('fallback diagnostics work without streaming and reset accepts a new job sequence', () => {
  const buffer = new DiagnosticBuffer();
  buffer.appendStream({ sequence: 1, text: 'previous job' });
  buffer.reset();
  buffer.append('tools');
  assert.equal(buffer.settle('legacy tail'), true);
  assert.equal(buffer.text, 'tools\nlegacy tail');
  assert.equal(buffer.appendStream({ sequence: 1, text: '\nnew stream' }), true);
  assert.equal(buffer.trimmed, false);
});

test('scrolling up preserves rendered text and selection until Jump to latest', () => {
  const v = view();
  v.result.append('first\n'); v.flush();
  assert.equal(v.viewport.scrollTop, v.viewport.scrollHeight);
  v.viewport.scrollTop = 200; v.viewport.fire('scroll');
  v.viewport.selection = 'first';
  v.result.stream({ sequence: 1, text: 'new\n' }); v.flush();
  assert.equal(v.viewport.textContent, 'first\n');
  assert.equal(v.viewport.scrollTop, 200);
  assert.equal(v.viewport.selection, 'first');
  assert.equal(v.latest.hidden, false);
  assert.match(v.note.textContent, /paused/);
  v.latest.fire('click'); v.flush();
  assert.equal(v.viewport.textContent, 'first\nnew\n');
  assert.equal(v.viewport.scrollTop, v.viewport.scrollHeight);
  assert.equal(v.latest.hidden, true);
  assert.deepEqual(v.viewport.focusOptions, { preventScroll: true });
});

test('returning to the bottom resumes follow mode and coalesces rendering', () => {
  const v = view();
  v.result.append('first'); v.result.append(' second');
  assert.equal(v.scheduled.length, 1);
  v.flush();
  v.viewport.scrollTop = 100; v.viewport.fire('scroll');
  v.result.append(' third');
  assert.equal(v.scheduled.length, 0);
  v.viewport.scrollTop = 900; v.viewport.fire('scroll'); v.flush();
  assert.equal(v.viewport.textContent, 'first second third');
  assert.equal(v.result.follow, true);
  assert.equal(isAtBottom(v.viewport), true);
});

test('paused sustained output bounds both retained and rendered text', () => {
  const v = view();
  v.result.append('earlier output'); v.flush();
  v.viewport.scrollTop = 0; v.viewport.fire('scroll');
  for (let index = 0; index < 300; index++) v.result.append('x'.repeat(1000));
  assert.ok(v.result.buffer.text.length <= 65536);
  assert.equal(v.viewport.textContent, 'earlier output');
  v.result.jumpToLatest(); v.flush();
  assert.ok(v.viewport.textContent.length <= 65536);
  assert.match(v.note.textContent, /trimmed/);
});

test('collapsed diagnostics retain follow mode and reset clears prior output', () => {
  const v = view();
  v.viewport.clientHeight = 0;
  v.result.append('hidden output'); v.flush();
  v.viewport.fire('scroll');
  assert.equal(v.result.follow, true);
  v.details.open = true; v.viewport.clientHeight = 100;
  v.details.fire('toggle'); v.flush();
  assert.equal(v.viewport.scrollTop, v.viewport.scrollHeight);
  v.result.reset();
  assert.equal(v.viewport.textContent, '');
  assert.equal(v.result.buffer.text, '');
  assert.equal(v.latest.hidden, true);
});
