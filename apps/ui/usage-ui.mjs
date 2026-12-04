// Aggregate interaction signals only; host validation is authoritative.
let adapter = null;
let enabled = false;
let opened = false;
let pending = 0;
export function configureUsage(host, consent) {
  adapter = host; enabled = Boolean(consent);
  if (enabled && !opened) { opened = true; trackUsage('app_opened'); }
}
export function trackUsage(action, attributes = {}) {
  if (!enabled || !adapter?.trackUsage || pending >= 4) return;
  pending++;
  try {
    Promise.resolve(adapter.trackUsage({ action, ...attributes })).catch(() => {}).finally(() => { pending--; });
  } catch { pending--; }
}
