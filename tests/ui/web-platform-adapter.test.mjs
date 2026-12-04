import test from 'node:test';
import assert from 'node:assert/strict';
import { pathToFileURL } from 'node:url';

test('web platform exposes reporting status and preference updates', async t => {
  const previous = {
    window: Object.getOwnPropertyDescriptor(globalThis, 'window'),
    location: Object.getOwnPropertyDescriptor(globalThis, 'location'),
    fetch: Object.getOwnPropertyDescriptor(globalThis, 'fetch'),
  };
  const calls = [];
  globalThis.window = { __TAURI__: undefined };
  globalThis.location = { protocol: 'http:' };
  globalThis.fetch = async (url, options = {}) => {
    calls.push({ url, ...options });
    const enabled = options.method === 'POST' && JSON.parse(options.body).enabled;
    return new Response(JSON.stringify({ configured: true, enabled,
      webConfigured: true, backendConfigured: true,
      ...(enabled ? { dsn: 'https://public@example.ingest.sentry.io/1' } : {}) }),
    { status: 200, headers: { 'Content-Type': 'application/json' } });
  };
  t.after(() => {
    for (const [key, descriptor] of Object.entries(previous)) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else delete globalThis[key];
    }
  });

  const source = pathToFileURL(new URL('../../apps/ui/adapter.mjs', import.meta.url).pathname);
  const { adapter } = await import(`${source.href}?web-platform-test`);
  assert.equal(adapter.platform, 'web');
  assert.equal((await adapter.reportingStatus()).enabled, false);
  assert.equal((await adapter.setCrashReporting(true)).enabled, true);
  assert.deepEqual(calls.map(call => [call.url, call.method || 'GET']), [
    ['/api/reporting', 'GET'], ['/api/reporting', 'POST'],
  ]);
  assert.equal(calls[1].credentials, 'same-origin');
  assert.equal(JSON.parse(calls[1].body).enabled, true);
});
