import { stageProgress } from './recovery-messages.mjs';
import { t } from './i18n.mjs';

const stages = [
  ['Reference', 'Reading the healthy reference…'],
  ['Video', 'Recovering video…'],
  ['Audio', 'Recovering audio…'],
  ['Decode', 'Checking video for decode errors…'],
  ['Wrap', 'Wrapping recovered video…'],
  ['Combine', 'Combining video, audio and telemetry…'],
  ['Validate', 'Validating the recovered file…'],
];

// Both modes mount the same markup and use the same stage validation/rendering.
// The parent owns visibility; batch context is separate from per-video progress.
export function createRecoveryProgress(root, prefix = '', illustration = null) {
  const node = (tag, suffix, className) => {
    const item = document.createElement(tag);
    item.setAttribute('id', prefix + suffix);
    item.className = className;
    return item;
  };
  const context = node('p', 'progress-context', 'progress-context');
  const heading = node('h2', 'stage-name', 'stage-name');
  heading.setAttribute('aria-live', 'polite');
  context.setAttribute('aria-live', 'polite');
  const detail = node('p', 'stage-detail', 'stage-detail');
  const track = node('ol', 'stage-track', 'stage-track');
  track.setAttribute('aria-label', t('Recovery stages'));
  const items = stages.map(([label]) => {
    const item = document.createElement('li'); item.textContent = t(label);
    track.append(item); return item;
  });
  const summary = node('div', 'progress-heading', 'progress-heading');
  const copy = node('div', 'progress-copy', 'progress-copy');
  copy.replaceChildren(context, heading, detail);
  summary.replaceChildren(...(illustration ? [copy, illustration] : [copy]));
  root.replaceChildren(summary, track);
  const text = (item, value) => { if (item.textContent !== value) item.textContent = value; };
  function update(stage = null, { context: caption = '', heading: override, terminal = false } = {}) {
    const progress = stageProgress(stage);
    text(context, caption); context.hidden = !caption;
    track.hidden = terminal;
    text(heading, override || t(progress ? stages[progress.index - 1][1] : 'Preparing recovery…'));
    text(detail, progress ? `${t('Step {index} of {total}', { index: progress.index, total: progress.total })}${progress.index === 4 ? ' · ' + t('This may take a while') : ''}` : '');
    items.forEach((item, index) => {
      text(item, t(stages[index][0]));
      item.className = progress && index + 1 < progress.index ? 'done'
        : progress && index + 1 === progress.index ? 'current' : '';
      if (progress && index + 1 === progress.index) item.setAttribute('aria-current', 'step');
      else item.removeAttribute('aria-current');
    });
  }
  update();
  return { update };
}
