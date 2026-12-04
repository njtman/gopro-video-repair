import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import vm from 'node:vm';

const source = await readFile(new URL('../../apps/ui/appearance.js', import.meta.url), 'utf8');
const key = 'gopro-recovery-appearance-v1';

function appearance({ saved, blocked = false, invoke } = {}) {
  const storage = new Map(saved === undefined ? [] : [[key, saved]]);
  const writes = [];
  const globalListeners = new Map(), documentListeners = new Map(), selectListeners = new Map();
  const select = { value: '', addEventListener(name, callback) { selectListeners.set(name, callback); } };
  const status = { textContent: '', hidden: true };
  const document = {
    readyState: 'loading', documentElement: { dataset: {} },
    addEventListener(name, callback) { documentListeners.set(name, callback); },
    getElementById(id) { return id === 'appearance-select' ? select : status; },
  };
  const context = {
    document,
    addEventListener(name, callback) { globalListeners.set(name, callback); },
    get localStorage() {
      if (blocked) throw new Error('Storage blocked');
      return {
        getItem: name => storage.get(name) ?? null,
        setItem(name, value) { writes.push([name, value]); storage.set(name, value); },
      };
    },
    ...(invoke ? { __TAURI__: { core: { invoke } } } : {}),
  };
  vm.runInNewContext(source, context);
  return { document, select, status, storage, writes,
    initialize() { documentListeners.get('DOMContentLoaded')(); },
    change(value) { select.value = value; selectListeners.get('change')(); },
    storageEvent(event) { globalListeners.get('storage')(event); } };
}

test('saved appearance applies synchronously before DOM readiness and only persists its own key', () => {
  const a = appearance({ saved: 'dark' });
  assert.equal(a.document.documentElement.dataset.appearance, 'dark');
  assert.equal(a.select.value, '');
  a.initialize();
  assert.equal(a.select.value, 'dark');
  a.change('light');
  assert.equal(a.document.documentElement.dataset.appearance, 'light');
  assert.deepEqual(a.writes, [[key, 'light']]);
});

test('missing or invalid preferences use System and selection cannot store unsupported values', () => {
  for (const saved of [undefined, '', 'automatic', 'Dark', '"dark"']) {
    const a = appearance({ saved }); a.initialize();
    assert.equal(a.select.value, 'system');
    assert.equal(a.document.documentElement.dataset.appearance, 'system');
    a.change('invalid');
    assert.equal(a.storage.get(key), 'system');
  }
});

test('blocked storage keeps the current window usable and explains non-persistence', () => {
  const a = appearance({ blocked: true }); a.initialize();
  a.change('dark');
  assert.equal(a.document.documentElement.dataset.appearance, 'dark');
  assert.equal(a.select.value, 'dark');
  assert.equal(a.status.hidden, false);
  assert.match(a.status.textContent, /storage is unavailable/);
});

test('cross-tab preferences update without writing back and recovery resets are ignored', () => {
  const a = appearance({ saved: 'dark' }); a.initialize();
  a.storageEvent({ key: 'gopro-recovery-web-v1', newValue: null });
  assert.equal(a.select.value, 'dark');
  a.storageEvent({ key, newValue: 'light' });
  assert.equal(a.select.value, 'light');
  a.storageEvent({ key, newValue: null });
  assert.equal(a.select.value, 'system');
  assert.deepEqual(a.writes, []);
});

test('native synchronization sends valid window-only commands and failures do not block the control', async () => {
  const calls = [];
  let reject = true;
  const a = appearance({ saved: 'dark', invoke: async (command, args) => {
    calls.push([command, args.appearance]);
    if (reject) throw new Error('Native window unavailable');
  } });
  assert.deepEqual(calls, [], 'prepaint does not need the native bridge to be initialized');
  a.initialize(); await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(calls, [['set_appearance', 'dark']]);
  assert.match(a.status.textContent, /native window/);
  reject = false; a.change('system'); await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(calls[1], ['set_appearance', 'system']);
  assert.equal(a.status.hidden, true);
});
