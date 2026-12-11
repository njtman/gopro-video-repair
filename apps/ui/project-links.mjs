const STORAGE_KEY = 'gopro-recovery-donation-v1';

async function loadLinks(adapter) {
  if (adapter.projectLinks) return adapter.projectLinks();
  const response = await fetch(new URL('./project-links.json', import.meta.url));
  if (!response.ok) throw new Error('Project links are unavailable.');
  return response.json();
}

export function initProjectLinks(adapter) {
  const prompt = document.getElementById('donation-prompt');
  const checkbox = document.getElementById('donation-opt-out');
  let shownBatch = null;
  let optedOut = false;
  let currentBatch = null;
  let links = {};

  function preferences() {
    try { return JSON.parse(globalThis.localStorage.getItem(STORAGE_KEY)) || {}; }
    catch { return {}; }
  }

  function save() {
    try { globalThis.localStorage.setItem(STORAGE_KEY, JSON.stringify({ shownBatch, optedOut })); }
    catch { /* Keep the preference for this window if storage is unavailable. */ }
  }

  function configureLink(id, kind) {
    const link = document.getElementById(id);
    if (!links[kind]) return;
    link.href = links[kind];
    link.hidden = false;
    if (adapter.openProjectLink) {
      const error = link.closest('section').querySelector('.project-link-error');
      link.addEventListener('click', async event => {
        event.preventDefault();
        error.hidden = true;
        try { await adapter.openProjectLink(kind); }
        catch { error.hidden = false; }
      });
    }
  }

  checkbox.addEventListener('change', () => {
    optedOut = checkbox.checked;
    save();
  });
  document.getElementById('donation-dismiss').addEventListener('click', () => {
    prompt.hidden = true;
    document.getElementById('settings-open').focus({ preventScroll: true });
  });

  function updateDonation(batchId) {
    currentBatch = batchId;
    if (!batchId) { prompt.hidden = true; return; }
    const saved = preferences();
    if (!links.donation || optedOut || saved.optedOut || batchId === shownBatch || batchId === saved.shownBatch) return;
    shownBatch = batchId;
    save();
    checkbox.checked = false;
    prompt.querySelector('.project-link-error').hidden = true;
    prompt.hidden = false;
  }

  // External links are optional. Loading them must never block Settings or recovery.
  void loadLinks(adapter).then(config => {
    links = config;
    configureLink('feedback-link', 'feedback');
    configureLink('donation-settings-link', 'donation');
    configureLink('donation-prompt-link', 'donation');
    updateDonation(currentBatch);
  }).catch(() => {});
  return updateDonation;
}
