// Each platform supplies its own notices through the same plain-text viewer.
import { t } from './i18n.mjs';

export function initAcknowledgments(adapter) {
  if (!adapter.available || !adapter.acknowledgments) return;
  const button = document.getElementById('acknowledgments-open');
  const dialog = document.getElementById('acknowledgments-dialog');
  const content = document.getElementById('acknowledgments-content');
  button.hidden = false;
  button.addEventListener('click', async () => {
    content.textContent = t('Loading acknowledgments…');
    dialog.showModal();
    try {
      content.textContent = await adapter.acknowledgments();
    } catch {
      content.textContent = adapter.platform === 'web'
        ? t('Acknowledgments could not be read. Check that the local recovery server is running, then close this window and try again.')
        : t('Acknowledgments could not be read. The notices are also included inside the app at Contents/Resources/recovery/notices.');
    }
    content.scrollTop = 0;
  });
  document.getElementById('acknowledgments-close').addEventListener('click', () => dialog.close());
  dialog.addEventListener('close', () => button.focus());
}
