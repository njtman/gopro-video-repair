import { adapter } from './adapter.mjs';
import { initWorkspace } from './workspace.mjs';
import { initAcknowledgments } from './acknowledgments.mjs';
import { disableFrontendReporting, enableFrontendReporting } from './sentry-frontend.mjs';
import { configureUsage } from './usage-ui.mjs';
import { initI18n, t } from './i18n.mjs';
import { initProjectLinks } from './project-links.mjs';

const web = adapter.platform === 'web';
if (web) document.documentElement.dataset.platform = 'web';
initI18n();

function initSettings() {
  const dialog = document.getElementById('settings-dialog');
  const open = () => {
    if (!dialog.open) {
      dialog.showModal();
      document.getElementById('settings-heading').focus({ preventScroll: true });
      dialog.querySelector('.settings-content').scrollTop = 0;
    }
    globalThis.dispatchEvent(new Event('gopro-settings-open'));
  };
  document.getElementById('settings-open').addEventListener('click', open);
  document.getElementById('settings-close').addEventListener('click', () => dialog.close());
  globalThis.addEventListener('gopro-open-settings', open);
  dialog.addEventListener('close', () => document.getElementById('settings-open').focus());
}

async function initReporting() {
  const crash = document.getElementById('crash-reporting-enabled');
  const usage = document.getElementById('usage-analytics-enabled');
  const message = document.getElementById('crash-reporting-status');
  const consent = document.getElementById('reporting-consent-dialog');
  const yes = document.getElementById('reporting-consent-yes');
  const no = document.getElementById('reporting-consent-no');
  let state = null, saving = false, frontendStarted = false;
  let frontendDsn = null;
  let messageKey = '';
  const crashEnabled = () => Boolean(web ? state?.enabled : state?.preferences?.crash_reports);
  const usageEnabled = () => Boolean(state?.usageEnabled);
  function render() {
    if (!saving) { crash.checked = crashEnabled(); usage.checked = usageEnabled(); }
    crash.disabled = saving || !state?.configured;
    usage.disabled = saving || !state?.usageConfigured;
    yes.disabled = no.disabled = saving;
    document.getElementById('reporting-consent-heading').textContent = t('Help improve GoPro Video Repair?');
    document.getElementById('reporting-consent-detail').textContent = t('Share crash reports and usage counts. No videos, filenames, paths or recovery logs. Reports may include your IP address.');
    yes.textContent = t('Yes, share reports');
    message.hidden = !messageKey; message.textContent = messageKey ? t(messageKey) : '';
    const consentStatus = document.getElementById('reporting-consent-status');
    consentStatus.hidden = !messageKey; consentStatus.textContent = messageKey ? t(messageKey) : '';
  }
  async function apply(updated) {
    state = updated;
    const enabled = crashEnabled();
    const nextDsn = enabled ? state.dsn : null;
    if (!enabled) { disableFrontendReporting(); frontendStarted = false; frontendDsn = null; }
    else if (nextDsn && (nextDsn !== frontendDsn || !frontendStarted)) {
      frontendStarted = await enableFrontendReporting(nextDsn, web ? 'web-ui' : 'desktop-ui', state.metadata);
      frontendDsn = nextDsn;
    }
    configureUsage(adapter, usageEnabled());
    messageKey = enabled && nextDsn && !frontendStarted ? 'Interface crash reporting could not start.' : '';
    if (!state.configured && !state.usageConfigured) messageKey = 'Reports are unavailable in this build.';
    render();
  }
  async function save(kind, enabled) {
    if (saving) return;
    saving = true; messageKey = ''; render();
    // Stop local captures immediately when withdrawing consent, before the request.
    if (kind === 'usage' || kind === 'consent') configureUsage(adapter, false);
    if (!enabled && kind !== 'usage') { disableFrontendReporting(); frontendStarted = false; }
    try {
      const updated = await (kind === 'consent' ? adapter.setReportingConsent(enabled)
        : kind === 'usage' ? adapter.setUsageAnalytics(enabled) : adapter.setCrashReporting(enabled));
      await apply(updated);
      if (kind === 'consent') consent.close();
    } catch {
      // The server may have saved a request whose response was lost. Reconcile
      // rather than allowing the local and host consent flags to diverge.
      try { await apply(await adapter.reportingStatus()); }
      catch { disableFrontendReporting(); configureUsage(adapter, false); }
      messageKey = 'The setting could not be saved. Recovery is unaffected.';
    } finally { saving = false; render(); }
  }
  crash.addEventListener('change', () => save('crash', crash.checked));
  usage.addEventListener('change', () => save('usage', usage.checked));
  yes.addEventListener('click', () => save('consent', true));
  no.addEventListener('click', () => save('consent', false));
  consent.addEventListener('cancel', event => { event.preventDefault(); void save('consent', false); });
  globalThis.addEventListener('gopro-language-change', render);
  if (typeof adapter.reportingStatus !== 'function') { messageKey = 'Reports are unavailable in this build.'; render(); return; }
  try {
    await apply(await adapter.reportingStatus());
    if (state.consentDecided === false && (state.configured || state.usageConfigured)) consent.showModal();
  } catch { messageKey = 'Privacy settings could not be loaded. Reporting remains off.'; render(); }
}

try {
  initSettings();
  await initReporting();
  initAcknowledgments(adapter);
  await initWorkspace({ adapter, updateDonation: initProjectLinks(adapter) });
} catch {
  const failure = document.getElementById('app-failure');
  failure.textContent = t('Recovery could not start. Reload the page or restart the app and try again.');
  failure.hidden = false;
  document.getElementById('batch-panel').setAttribute('aria-busy', 'false');
  document.querySelectorAll('[data-role], footer button').forEach(button => { button.disabled = true; });
}
