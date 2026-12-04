// This classic external script runs before the stylesheet, so a saved explicit
// appearance is applied before the first styled paint without relaxing CSP.
(() => {
  'use strict';
  const key = 'gopro-recovery-appearance-v1';
  const valid = value => ['system', 'light', 'dark'].includes(value) ? value : 'system';
  let appearance = 'system';
  let storageUnavailable = false;
  let nativeUnavailable = false;
  let nativeSequence = 0;
  let select, status;
  try { appearance = valid(globalThis.localStorage.getItem(key)); }
  catch { storageUnavailable = true; }
  document.documentElement.dataset.appearance = appearance;

  function notice() {
    if (!status) return;
    const translate = message => globalThis.goproI18n?.t(message) || message;
    const messages = [];
    if (storageUnavailable) messages.push(translate('Appearance applies to this window; browser storage is unavailable.'));
    if (nativeUnavailable) messages.push(translate('Page appearance changed, but native window appearance could not be updated.'));
    status.textContent = messages.join(' ');
    status.hidden = !status.textContent;
  }

  async function syncNative() {
    const tauri = globalThis.__TAURI__;
    if (!tauri?.core?.invoke) return;
    const sequence = ++nativeSequence;
    try {
      await tauri.core.invoke('set_appearance', { appearance });
      if (sequence === nativeSequence) nativeUnavailable = false;
    } catch {
      if (sequence === nativeSequence) nativeUnavailable = true;
    }
    notice();
  }

  function apply(value, persist) {
    appearance = valid(value);
    document.documentElement.dataset.appearance = appearance;
    if (select) select.value = appearance;
    if (persist) {
      try { globalThis.localStorage.setItem(key, appearance); storageUnavailable = false; }
      catch { storageUnavailable = true; }
    }
    notice();
    void syncNative();
  }

  globalThis.addEventListener('storage', event => {
    if (event.key === key || event.key === null) apply(event.newValue, false);
  });
  globalThis.addEventListener('gopro-language-change', notice);

  function initialize() {
    select = document.getElementById('appearance-select');
    status = document.getElementById('appearance-status');
    if (select) {
      select.value = appearance;
      select.addEventListener('change', () => apply(select.value, true));
    }
    notice();
    void syncNative();
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', initialize, { once: true });
  else initialize();
})();
