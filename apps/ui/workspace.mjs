import { trackUsage } from './usage-ui.mjs';
import { BatchWeb, terminal, downloadPath } from './batch-web.mjs';
import { DiagnosticView } from './diagnostics.mjs';
import { friendlyError } from './recovery-messages.mjs';
import { dropTargetAt } from './drop-targets.mjs';
import { createRecoveryProgress } from './recovery-progress.mjs';
import { addSelections as addPrepared, validateSelections, readyToRecover } from './workspace-model.mjs';
import { formatDuration, formatGiB, t } from './i18n.mjs';

const uid = () => crypto.randomUUID();
const element = (tag, text, className) => {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
};

// The view owns preparation; execution belongs to the server/native host, so a
// browser window is never responsible for advancing a running queue.
export async function initWorkspace({ adapter, updateDonation }) {
  const web = adapter.platform === 'web';
  const transport = web ? new BatchWeb() : adapter;
  const root = document.getElementById('batch-panel');
  if (!root || typeof transport.startBatch !== 'function') return null;
  const $ = name => document.getElementById('batch-' + name);
  const brand = document.getElementById('app-brand');
  const scroller = web ? document.scrollingElement : document.querySelector('main');
  const recoveryProgress = createRecoveryProgress($('progress'), 'batch-', brand);
  const diagnostics = new DiagnosticView({ viewport: $('log'), latest: $('log-latest'),
    note: $('log-note'), details: $('diagnostics') });
  let logJob = null, logCursor = 0;
  function diagnosticJob(jobId) {
    if (logJob !== jobId) { logJob = jobId; logCursor = 0; diagnostics.reset(); }
  }
  async function updateDiagnostics(snapshot) {
    const clip = snapshot.clips.find(clip => ['running','cancelling'].includes(clip.status)) ||
      [...snapshot.clips].reverse().find(clip => clip.status !== 'queued');
    if (!clip?.job_id) return;
    diagnosticJob(clip.job_id);
    const generation = state.generation;
    for (let page = 0; page < 4; page++) {
      const events = await transport.events(clip.job_id, logCursor);
      if (generation !== state.generation || logJob !== clip.job_id) return;
      if (events.version !== 1 || events.job_id !== clip.job_id || !Array.isArray(events.events)) return;
      if (events.gap) diagnostics.append('Earlier diagnostic history expired on the server.\n');
      for (const event of events.events) {
        if (!Number.isSafeInteger(event.sequence) || event.sequence <= logCursor) continue;
        logCursor = event.sequence;
        if (event.event === 'diagnostic') diagnostics.stream(event);
      }
      $('diagnostics').hidden = !diagnostics.buffer.text;
      if (!events.events.length || logCursor >= events.last_sequence) break;
    }
  }
  const state = { clips: [], references: [], lrvs: [], output: null, archive: [], batchId: null,
    batchIds: [],
    requestId: null, snapshot: null, booting: true, selecting: false, submitting: false,
    controlling: false, resetting: false, polling: false, message: '', transfer: '', timer: null, generation: 0 };
  const running = () => state.submitting || Boolean(state.snapshot && !terminal(state.snapshot.status));
  let cleanupAction = null;
  let cleanupTrigger = null;
  const locked = () => state.booting || state.selecting || state.controlling || state.resetting || Boolean(cleanupAction) || running();
  const canEdit = () => !locked() && !state.snapshot;
  function remember(required = false) {
    if (!web) return;
    try { transport.save({ version: 1, clips: state.clips, references: state.references, lrvs: state.lrvs,
      archive: state.archive, requestId: state.requestId, batchId: state.batchId, batchIds: state.batchIds }); }
    catch (error) { if (required) throw error; }
  }
  if (web) transport.onUpload = () => remember();
  const technical = new Map();
  let technicalFingerprint = '', queueFingerprint = '', archiveFingerprint = '';
  function noteTechnical(key, title, text) {
    if (!text) return;
    technical.set(key, { title, text: text.slice(0, 8192) });
    while (technical.size > 32) technical.delete(technical.keys().next().value);
  }
  function message(error, kind = 'selection') {
    const summary = friendlyError(error, { kind });
    state.message = summary.message;
    noteTechnical(kind, summary.title, summary.technical);
  }
  function openTechnical() {
    trackUsage('details_opened');
    $('storage').open = true; $('technical').open = true;
    $('technical').scrollIntoView({ block: 'nearest' });
    $('technical-list').focus({ preventScroll: true });
  }
  function renderTechnical() {
    const next = JSON.stringify([...technical]);
    if (next === technicalFingerprint) return;
    technicalFingerprint = next; $('technical-list').replaceChildren();
    for (const value of technical.values()) {
      const title = typeof value.title === 'string'
        ? t(value.title)
        : `${value.title.name} · ${t(value.title.key)}`;
      const item = element('li'); item.append(element('h3', title), element('pre', value.text));
      $('technical-list').append(item);
    }
    $('technical').hidden = !technical.size;
  }
  let storageStatus = null;
  async function refreshStorage() {
    if (!web) return;
    try {
      const storage = await transport.storageStatus();
      storageStatus = storage;
      $('storage-summary').textContent = t('{used} of {maximum} configured storage used · {unusedBytes} in {unusedCount} unused uploads · {finishedBytes} in {finishedCount} finished recoveries · {retained} retained inputs · {free} free on disk', {
        used: formatGiB(storage.used_bytes), maximum: formatGiB(storage.max_storage_bytes),
        unusedBytes: formatGiB(storage.unused_upload_bytes), unusedCount: storage.unused_upload_count,
        finishedBytes: formatGiB(storage.finished_recovery_bytes || 0), finishedCount: storage.finished_job_count || 0,
        retained: formatGiB(storage.retained_upload_bytes || 0), free: formatGiB(storage.free_disk_bytes),
      });
      $('clear-unused').disabled = locked() || storage.busy || !storage.unused_upload_count;
      $('clear-finished').disabled = locked() || storage.busy || !(storage.finished_job_count || storage.unused_upload_count);
      $('storage-help').textContent = t(storage.busy ? 'Cleanup is available after uploads and recovery finish.'
        : storage.finished_job_count ? 'Finished recovery files are retained for download. After downloading, use Clear finished recoveries to reclaim their space.'
        : !storage.unused_upload_count ? 'There are no unused uploads or finished recoveries to clear.'
        : 'Unused uploads can be removed without deleting finished recovery files.');
    } catch { $('storage-summary').textContent = t('Storage details are unavailable. Check your server connection.'); }
  }
  function resultLink(row, clip) {
    const result = clip?.result;
    if (!result) return;
    if (web) {
      const path = downloadPath(clip);
      if (path) {
        const a = element('a', t('Download recovered video'), 'download-primary');
        a.setAttribute('aria-label', t('Download recovered video: {name}', { name: result.output_name || 'recovered.MP4' }));
        a.addEventListener('click', () => trackUsage('download_clicked'));
        a.href = path; a.download = result.output_name || 'recovered.MP4'; row.append(a);
      }
    } else row.append(element('p', result.output, 'path'));
    if (typeof result.duration_seconds === 'number') row.append(element('small',
      t(result.telemetry_included ? '{duration} · LRV telemetry included' : '{duration} · No telemetry', { duration: formatDuration(result.duration_seconds) })));
    if (Number.isFinite(result.skipped_seconds) && result.skipped_seconds > 0)
      row.append(element('small', t('Skipped the first {duration} to start at a usable keyframe.', { duration: formatDuration(result.skipped_seconds) })));
  }
  function selectControl(label, values, options, current, change, allowNone = false, needsReview = false) {
    const localizedLabel = t(label, values);
    const wrapper = element('label', localizedLabel);
    const select = document.createElement('select');
    select.setAttribute('aria-label', localizedLabel);
    select.disabled = !canEdit();
    if (needsReview) { const prompt = element('option', t('Choose a matching LRV or recover without telemetry')); prompt.value = '__review'; prompt.disabled = true; select.append(prompt); }
    if (allowNone || !options.length) {
      const none = element('option', t(allowNone ? 'Without telemetry' : 'Choose a working reference')); none.value = ''; select.append(none);
    }
    for (const [index, file] of options.entries()) {
      const duplicate = options.filter(item => item.name.toLowerCase() === file.name.toLowerCase()).length > 1;
      const option = element('option', file.name + (duplicate ? ` (selection ${index + 1})` : ''));
      option.value = file.id; select.append(option);
    }
    select.value = needsReview ? '__review' : current?.id || '';
    select.addEventListener('change', () => { trackUsage(allowNone ? 'lrv_changed' : 'reference_changed'); change(options.find(file => file.id === select.value) || null); remember(); render(); });
    wrapper.append(select); return wrapper;
  }
  let setupWasReady = false;
  let focusRecoveryOutcome = false;
  let publishedOutcome = false;
  function render() {
    const focused = document.activeElement;
    const focusedRow = focused?.closest?.('[data-client-id]');
    const focusIndex = focusedRow ? [...focusedRow.querySelectorAll('select,button,a,summary')].indexOf(focused) : -1;
    const scrollTop = scroller.scrollTop;
    const many = state.clips.length > 1;
    document.querySelectorAll('[data-role]').forEach(node => { node.disabled = !adapter.available || !canEdit(); });
    $('output-choice').hidden = web;
    document.querySelector('.batch-inputs').hidden = Boolean(state.snapshot) || state.submitting;
    $('output-name').textContent = state.output?.path || t('Choose a folder for recovered videos');
    $('damaged-summary').textContent = state.clips.length === 1 ? state.clips[0].damaged.name
      : state.clips.length ? t('{count} video selected', { count: state.clips.length }) : t('No videos selected');
    $('reference-summary').textContent = state.references.length ? state.references.map(file => file.name).join(', ') : t('No reference selected');
    $('lrv-summary').textContent = state.lrvs.length ? t('{count} LRV(s) supplied', { count: state.lrvs.length }) : t('No LRV selected · Recovery works without telemetry');
    $('lifecycle-hint').textContent = `${many ? t('Cancel current skips a video and continues. Stop batch also cancels the remaining queue.') + ' ' : ''}${web ? t('Download your results before starting a new recovery. New recovery clears these server copies after confirmation.') : t('Recovered files stay in your chosen output folder.')}`;
    $('files-summary').textContent = t('{count} working reference(s) · {lrvCount} LRV(s) supplied · Up to 32 clips', { count: state.references.length, lrvCount: state.lrvs.length });
    $('files-summary').hidden = !many || Boolean(state.snapshot) || state.submitting;
    $('intro').textContent = t(state.snapshot ? (many ? 'Your videos recover one at a time. Download recovered videos before starting a new recovery.' : 'Follow recovery below, then download your video before starting a new recovery.')
      : 'Choose or drop one or more damaged videos. Add a working reference from the same recording mode and, optionally, matching LRVs.');
    const ready = readyToRecover(state, web);
    if (ready && !setupWasReady) trackUsage('setup_ready', { mode: many ? 'batch' : 'single' });
    setupWasReady = ready;
    root.dataset.presentation = many ? 'multiple' : 'single';
    $('start').textContent = many ? t('Recover {count} videos', { count: state.clips.length }) : t('Recover video');
    $('new').textContent = t('New recovery');
    $('cancel-current').textContent = t(many ? 'Cancel current' : 'Cancel recovery');
    $('retry').textContent = t(many ? 'Retry unfinished' : 'Retry recovery');
    $('start').disabled = !adapter.available || !canEdit() || !ready;
    $('start').hidden = Boolean(state.snapshot) || state.submitting;
    $('cancel-current').hidden = !state.snapshot || terminal(state.snapshot.status);
    const current = state.snapshot?.clips.find(clip => ['running', 'cancelling'].includes(clip.status));
    $('cancel-current').disabled = state.controlling || !current || current.status === 'cancelling' || state.snapshot?.status === 'stopping';
    $('stop').hidden = !running() || !many; $('stop').disabled = state.controlling || !state.batchId || state.snapshot?.status === 'stopping';
    $('cancel-upload').hidden = !state.selecting || !web;
    $('retry').hidden = !state.snapshot || !terminal(state.snapshot.status) || !state.snapshot.clips.some(clip => clip.status !== 'completed');
    $('retry').disabled = locked();
    $('new').hidden = !state.clips.length && !state.archive.length && !state.references.length && !state.lrvs.length && !state.output && !uploadQueue.rows.length;
    $('new').disabled = locked();
    $('clear-unused').disabled = !web || locked() || !storageStatus || storageStatus.busy || !storageStatus.unused_upload_count;
    $('clear-finished').disabled = !web || locked() || !storageStatus || storageStatus.busy || !(storageStatus.finished_job_count || storageStatus.unused_upload_count);
    const completed = state.snapshot?.clips.filter(clip => clip.status === 'completed').length || 0;
    const failed = state.snapshot?.clips.filter(clip => clip.status === 'failed').length || 0;
    const interrupted = state.snapshot?.clips.filter(clip => clip.status === 'interrupted').length || 0;
    const cancelled = state.snapshot?.clips.filter(clip => clip.status === 'cancelled').length || 0;
    const finished = state.snapshot?.clips.filter(clip => terminal(clip.status)).length || 0;
    const outcome = [completed && t('{count} recovered', { count: completed }),
      failed && t('{count} not recovered', { count: failed }),
      cancelled && t('{count} cancelled', { count: cancelled }),
      interrupted && t('{count} interrupted', { count: interrupted })].filter(Boolean).join(' · ');
    $('progress').hidden = !state.snapshot && !state.submitting;
    const activeIndex = current ? state.snapshot.clips.indexOf(current) : -1;
    const done = state.snapshot && terminal(state.snapshot.status);
    const fullyRecovered = done && completed > 0 && completed === state.snapshot.clips.length;
    const outcomeHeading = done ? t(state.snapshot.status === 'completed'
      ? fullyRecovered ? (many ? 'Recovery complete' : 'Your video is ready.')
        : failed ? 'Recovery finished with errors' : 'Recovery finished'
      : 'Recovery stopped') : '';
    if (brand) {
      brand.dataset.state = running() ? 'recovering' : fullyRecovered ? 'repaired' : 'idle';
    }
    recoveryProgress.update(current?.stage, {
      context: current ? (many ? t('Recovering video {current} of {total} · {filename}', {
        current: activeIndex + 1, total: state.clips.length,
        filename: state.clips.find(clip => clip.client_id === current.client_id)?.damaged.name || t('Video'),
      }) : state.clips.find(clip => clip.client_id === current.client_id)?.damaged.name || t('Video'))
        : done ? outcome : (many ? t('Preparing {count} videos', { count: state.clips.length }) : t('Preparing your video')),
      heading: done ? outcomeHeading
        : state.snapshot?.status === 'stopping' ? t('Stopping batch…')
        : current?.status === 'cancelling' ? t('Cancelling current video…') : undefined,
      terminal: done,
    });
    const statusText = state.transfer || (state.submitting ? t('Starting recovery · Reconnecting if necessary…')
      : state.snapshot ? t('{finished} of {total} clips {status} · {outcome}{suffix}', {
        finished, total: state.clips.length, status: t(state.snapshot.status === 'completed' ? 'completed' : 'finished'), outcome,
        suffix: !terminal(state.snapshot.status) ? state.snapshot.status === 'stopping' ? t(' · Stopping batch') : t(' · Recovering') : '',
      })
      : state.clips.length ? t(state.clips.length === 1 ? '{count} video selected · Review inputs, then recover' : '{count} videos selected · Review inputs, then recover', { count: state.clips.length }) : t('Choose your files to continue'));
    if ($('status').textContent !== statusText) $('status').textContent = statusText;
    $('message').textContent = t(state.message);
    $('message').hidden = !state.message;
    $('message-details').hidden = !state.message || !technical.size;
    const fingerprint = JSON.stringify([state.clips, state.references, state.lrvs, canEdit(),
      state.snapshot?.clips.map(clip => [clip.client_id, clip.status, clip.stage, clip.result, clip.error])]);
    const opened = new Set([...$('queue').querySelectorAll('li[data-client-id]')]
      .filter(row => row.querySelector('.batch-pairing-details')?.open).map(row => row.dataset.clientId));
    if (fingerprint !== queueFingerprint) {
    queueFingerprint = fingerprint; $('queue').replaceChildren();
    for (const clip of state.clips) {
      const snapshot = state.snapshot?.clips.find(item => item.client_id === clip.client_id);
      const row = element('li'); row.dataset.clientId = clip.client_id;
      const statusCode = snapshot?.status || 'prepared'; row.dataset.status = statusCode;
      const labels = { completed: ['✓', 'Recovered'], failed: ['×', 'Not recovered'], cancelled: ['—', 'Cancelled'],
        interrupted: ['!', 'Interrupted'], running: ['', 'Recovering'], cancelling: ['', 'Cancelling'], queued: ['·', 'Waiting'], prepared: ['·', clip.reference ? 'Ready to recover' : 'Choose a working reference'] };
      const [symbol, label] = labels[statusCode] || labels.queued;
      const heading = element('div', undefined, 'batch-card-heading');
      const icon = element('span', symbol, 'batch-outcome'); icon.setAttribute('aria-hidden', 'true');
      if (['running', 'cancelling'].includes(statusCode)) icon.append(element('span', undefined, 'processing-spinner'));
      const title = element('div'); title.append(element('h2', clip.damaged.name), element('p', t(label), 'batch-clip-status'));
      heading.append(icon, title); row.append(heading);
      if (!snapshot && !state.submitting) {
        row.append(selectControl('Working reference for {name}', { name: clip.damaged.name }, state.references, clip.reference, value => { clip.reference = value; }));
        row.append(selectControl('LRV for {name}', { name: clip.damaged.name }, state.lrvs, clip.lrv, value => { clip.lrv = value; clip.proxyReviewed = true; }, true, clip.ambiguous && !clip.proxyReviewed));
      } else {
        const details = element('details', undefined, 'batch-pairing-details'); details.open = opened.has(clip.client_id);
        details.append(element('summary', t('Input details')), element('p', t('Working reference: {name}', { name: clip.reference?.name || t('Unavailable') })),
          element('p', t('LRV: {name}', { name: clip.lrv?.name || t('Without telemetry') })));
        row.append(details);
      }
      if (!clip.lrv && !snapshot) row.append(element('small', clip.ambiguous && !clip.proxyReviewed
        ? t('Multiple matching LRVs: select the correct proxy, or continue without telemetry.')
        : t('No matching LRV selected · This clip will recover without telemetry.')));
      if (snapshot?.error) {
        const summary = friendlyError(snapshot.error, { kind: 'recovery', stage: snapshot.stage });
        row.append(element('p', t(summary.message), 'batch-error'));
        noteTechnical(snapshot.job_id || clip.client_id, { name: clip.damaged.name, key: summary.title }, summary.technical);
        const detailsButton = element('button', t('View details')); detailsButton.type = 'button';
        detailsButton.addEventListener('click', openTechnical); row.append(detailsButton);
      }
      resultLink(row, snapshot);
      if (canEdit()) {
        const remove = element('button', t('Remove {name}', { name: clip.damaged.name }));
        remove.type = 'button'; remove.addEventListener('click', () => {
          state.clips = state.clips.filter(item => item !== clip); remember(); render();
        }); row.append(remove);
      }
      $('queue').append(row);
    }
    }
    const previous = JSON.stringify(state.archive);
    if (previous !== archiveFingerprint) {
      archiveFingerprint = previous; $('previous').replaceChildren();
      for (const clip of state.archive) { const row = element('li'); resultLink(row, clip); $('previous').append(row); }
    }
    $('previous-results').hidden = !state.archive.length;
    const hasOutput = state.snapshot?.clips.some(clip => clip.status === 'completed' &&
      (web ? downloadPath(clip) : clip.result?.output));
    updateDonation(hasOutput ? state.snapshot.id : null);
    if (web) renderUploads();
    renderTechnical();
    if (focusedRow && focusIndex >= 0) {
      const row = [...$('queue').children].find(row => row.dataset.clientId === focusedRow.dataset.clientId);
      row?.querySelectorAll('select,button,a,summary')[focusIndex]?.focus({ preventScroll: true });
      scroller.scrollTop = scrollTop;
    }
    if (web && !done) {
      publishedOutcome = false;
      const live = $('outcome-announcement');
      if (live.textContent) live.textContent = '';
    } else if (web && !publishedOutcome) {
      publishedOutcome = true;
      const recoveryHadFocus = focused === document.body || focused === $('start')
        || focused === $('cancel-current') || focused === $('stop');
      // The control that started recovery goes away. Move focus to the result
      // if the user has not since focused another control or opened a dialog.
      if (focusRecoveryOutcome && recoveryHadFocus && document.hasFocus() && !document.querySelector('dialog[open]')) {
        const heading = $('stage-name');
        heading.tabIndex = -1;
        heading.setAttribute('aria-describedby', $('progress-context').id);
        heading.focus();
      } else {
        $('outcome-announcement').textContent = [outcomeHeading, outcome].filter(Boolean).join(' · ');
      }
      focusRecoveryOutcome = false;
    }
  }
  function addSelections(role, selected) {
    addPrepared(state, role, selected); remember();
    if (selected.length && role !== 'output') trackUsage('files_selected', { role, mode: state.clips.length > 1 ? 'batch' : 'single' });
  }
  if (web) transport.validateSelection = (role, files) => validateSelections(state, role, files);
  async function choose(role, files) {
    if (!canEdit()) return;
    state.selecting = true; state.message = ''; state.transfer = ''; transport.cancelled = false; render();
    try {
      const count = role === 'damaged' ? state.clips.length : role === 'reference' ? state.references.length : state.lrvs.length;
      // Browser drops carry File objects; native drops carry raw path strings.
      // The native host validates its single-use drop grant and returns named
      // handles; addSelections applies common validation to those handles.
      if (files && web) validateSelections(state, role, files);
      const selected = await (files ? transport.chooseBatchDropped(role, files) : transport.chooseBatch(role, 32 - count));
      if (!Array.isArray(selected)) throw new Error('The file chooser returned an invalid selection.');
      addSelections(role, selected);
    } catch (error) {
      if (role !== 'output' && error.name !== 'AbortError') trackUsage('selection_failed', { role, mode: state.clips.length > 1 ? 'batch' : 'single' });
      if (error.selected?.length) addSelections(role, error.selected);
      if (error.name === 'AbortError') state.message = 'Upload cancelled. Files already uploaded are kept.';
      else message(error, 'selection');
    }
    finally { state.selecting = false; state.transfer = ''; render(); void refreshStorage(); }
  }
  const uploadNodes = new Map();
  let uploadQueue = { rows: [], active: false, completed: 0, total: 0 };
  function renderUploads(snapshot = uploadQueue) {
    const wasActive = uploadQueue.active;
    uploadQueue = snapshot;
    if (snapshot.active && !wasActive) $('upload-details').open = true;
    else if (!snapshot.active && snapshot.completed === snapshot.total) $('upload-details').open = false;
    else if (snapshot.rows.some(row => row.needsReselection)) $('upload-details').open = true;
    $('upload-panel').hidden = !web || !snapshot.rows.length || Boolean(state.snapshot) || state.submitting;
    $('upload-overall').textContent = t('{count} of {total} uploaded', { count: snapshot.completed, total: snapshot.total });
    $('upload-heading').textContent = t(snapshot.active ? 'Uploading your files'
      : snapshot.completed === snapshot.total ? 'Files uploaded' : 'Review your uploads');
    const keys = new Set(snapshot.rows.map(row => row.id));
    for (const [key, nodes] of uploadNodes) if (!keys.has(key)) { nodes.row.remove(); uploadNodes.delete(key); }
    for (const item of snapshot.rows) {
      let nodes = uploadNodes.get(item.id);
      if (!nodes) {
        const row = element('li'); row.dataset.uploadId = item.id;
        const name = element('strong'), status = element('span', undefined, 'upload-status'),
          progress = element('progress'), detail = element('small'), retry = element('button', t('Retry upload'));
        retry.type = 'button'; retry.addEventListener('click', () => retryUploads(item.id));
        const heading = element('div', undefined, 'upload-file-heading'); heading.append(name, status);
        row.append(heading, progress, detail, retry); $('upload-list').append(row);
        nodes = { row, name, status, progress, detail, retry }; uploadNodes.set(item.id, nodes);
      }
      nodes.name.textContent = item.name;
      const labels = { waiting: 'Waiting', uploading: 'Uploading', uploaded: 'Uploaded', failed: 'Failed', cancelled: 'Cancelled' };
      nodes.status.textContent = t(labels[item.status] || 'Waiting'); nodes.row.dataset.status = item.status;
      nodes.progress.max = 1;
      nodes.progress.value = item.status === 'uploaded' ? 1 : item.total > 0 ? Math.min(1, item.loaded / item.total) : 0;
      nodes.progress.setAttribute('aria-label', t('Upload progress for {name}', { name: item.name }));
      nodes.detail.textContent = item.needsReselection ? t('Choose this file again to upload; uploads cannot resume after reload.')
        : item.error ? t(friendlyError(item.error, { kind: 'upload' }).message)
        : item.status === 'uploading' ? t('{percent}% · {role}', {
          percent: Math.round(nodes.progress.value * 100), role: t(item.role === 'reference' ? 'Working reference' : item.role === 'lrv' ? 'Optional LRV' : 'Damaged video'),
        })
        : t(item.role === 'reference' ? 'Working reference' : item.role === 'lrv' ? 'Optional LRV' : 'Damaged video');
      if (item.error) noteTechnical('upload-' + item.id, { name: item.name, key: 'Upload details' }, friendlyError(item.error, { kind: 'upload' }).technical);
      nodes.retry.hidden = !item.canRetry; nodes.retry.disabled = !canEdit();
      nodes.retry.setAttribute('aria-label', t('Retry upload: {name}', { name: item.name }));
    }
    $('upload-retry').hidden = !snapshot.rows.some(row => row.canRetry);
    $('upload-retry').disabled = !canEdit();
    const current = snapshot.rows.find(row => row.status === 'uploading');
    state.transfer = snapshot.active
      ? `${t('Uploading {count} of {total}', { count: snapshot.completed, total: snapshot.total })}${current?.name ? ' · ' + current.name : ''}`
      : '';
    if (snapshot.active) $('status').textContent = state.transfer;
    renderTechnical();
  }
  async function retryUploads(id = null) {
    if (!canEdit()) return;
    state.selecting = true; state.message = ''; transport.cancelled = false; render();
    try {
      const result = id ? await transport.retryUpload(id) : await transport.retryPendingUploads();
      for (const group of result.groups || [result]) addSelections(group.role, group.selected);
    } catch (error) {
      for (const group of error.groups || []) addSelections(group.role, group.selected);
      if (!error.groups?.length && error.selected?.length && id) {
        const role = uploadQueue.rows.find(row => row.id === id)?.role;
        if (role) addSelections(role, error.selected);
      }
      message(error, 'upload');
    } finally { state.selecting = false; state.transfer = ''; render(); void refreshStorage(); }
  }
  $('upload-retry').addEventListener('click', () => retryUploads());
  $('message-details').addEventListener('click', openTechnical);
  function request() {
    return { request_id: state.requestId, clips: state.clips.map(clip => ({ client_id: clip.client_id,
      damaged: clip.damaged, reference: clip.reference, lrv: clip.lrv || null })), output: state.output };
  }
  function accept(snapshot) {
    const statuses = ['queued', 'running', 'cancelling', 'completed', 'failed', 'cancelled', 'interrupted'];
    if (snapshot?.version !== 1 || !/^[0-9a-f]{32}$/.test(snapshot.id) ||
        (state.batchId && snapshot.id !== state.batchId) ||
        !['running', 'stopping', 'completed', 'failed', 'cancelled', 'interrupted'].includes(snapshot.status) ||
        !Array.isArray(snapshot.clips) || snapshot.clips.length !== state.clips.length ||
        new Set(snapshot.clips.map(clip => clip.client_id)).size !== state.clips.length ||
        snapshot.clips.some(clip => !state.clips.some(item => item.client_id === clip.client_id) || !statuses.includes(clip.status)))
      throw new Error('The recovery host returned an invalid batch status.');
    if (state.snapshot && snapshot.updated < state.snapshot.updated) return;
    state.batchId = snapshot.id; state.snapshot = snapshot; state.submitting = false;
    if (!transport.isLegacy?.(snapshot.id) && !state.batchIds.includes(snapshot.id)) state.batchIds.push(snapshot.id);
    state.message = snapshot.status === 'interrupted' ? 'Recovery was interrupted. Review the results and retry unfinished clips.' : '';
    remember(); render();
  }
  async function poll() {
    if (state.polling && state.polling.generation === state.generation) return;
    clearTimeout(state.timer); state.timer = null;
    const generation = state.generation;
    const token = { generation }; state.polling = token;
    try {
      const snapshot = state.batchId ? await transport.getBatch(state.batchId) : await transport.startBatch(request());
      if (generation === state.generation) {
        accept(snapshot);
        // Diagnostic delivery is best effort and never changes job status.
        if (web) try { await updateDiagnostics(snapshot); } catch { /* Reconnect on the next status poll. */ }
      }
    } catch (error) {
      if (generation !== state.generation) return;
      message(error, 'recovery');
      if ((!web && !state.batchId) || [400, 404, 409, 410, 413, 422, 507].includes(error.status)) {
        // These responses definitively reject admission. Never retry with a
        // fresh identifier after an uncertain transport/5xx response.
        if (!state.batchId) { state.submitting = false; state.requestId = null; remember(); }
        else if (error.status === 404 || error.status === 410) {
          state.submitting = false;
          state.snapshot = { version: 1, id: state.batchId, status: 'interrupted',
            clips: state.clips.map(clip => ({ client_id: clip.client_id, status: 'interrupted' })) };
          state.message = 'This batch is no longer available on the server. Retry unfinished clips or start a new batch.';
        }
      } else state.message = 'Connection lost. Work may still be running; reconnecting…';
      render();
    } finally {
      if (state.polling === token) state.polling = false;
      if (generation === state.generation && running()) state.timer = setTimeout(poll, 1000);
    }
  }
  document.querySelectorAll('[data-role]').forEach(button => {
    button.addEventListener('click', () => choose(button.dataset.role));
  });
  $('start').addEventListener('click', async () => {
    if (!canEdit() || !readyToRecover(state, web)) return;
    try { state.requestId = uid(); remember(true); }
    catch (error) { state.requestId = null; message(error, 'selection'); render(); return; }
    focusRecoveryOutcome = web;
    state.submitting = true; state.message = ''; render(); await poll();
  });
  async function control(stop) {
    trackUsage(stop ? 'stop_clicked' : 'cancel_clicked');
    if (state.controlling || !state.batchId || !running()) return;
    const current = state.snapshot?.clips.find(clip => ['running', 'cancelling'].includes(clip.status));
    if (!stop && !current) return;
    state.controlling = true; render();
    try { accept(await (stop ? transport.stopBatch(state.batchId) : transport.cancelBatchCurrent(state.batchId, current.job_id))); }
    catch (error) { message(error, 'cancel'); }
    finally { state.controlling = false; render(); }
  }
  $('cancel-current').addEventListener('click', () => control(false));
  $('stop').addEventListener('click', () => control(true));
  $('cancel-upload').addEventListener('click', () => transport.cancelTransfer?.());
  async function resetBatch() {
    trackUsage('new_recovery');
    if (locked()) return;
    state.resetting = true; render();
    try { if (web) await transport.reset({ batchIds: state.batchIds, jobIds: state.archive.map(clip => clip.job_id) }); }
    catch (error) { state.resetting = false; message(error, 'cleanup'); render(); return; }
    state.generation++; clearTimeout(state.timer); state.timer = null;
    diagnostics.reset(); $('diagnostics').hidden = true; $('diagnostics').open = false; logJob = null; logCursor = 0;
    technical.clear();
    Object.assign(state, { clips: [], references: [], lrvs: [], output: null, archive: [], batchId: null, batchIds: [],
      requestId: null, snapshot: null, resetting: false, message: '', transfer: '' });
    render(); void refreshStorage();
  }
  function requestCleanup(action, trigger) {
    if (!web || locked()) return;
    cleanupAction = action;
    cleanupTrigger = trigger;
    $('cleanup-heading').textContent = t(action === 'batch' ? 'Start a new recovery?' : 'Clear finished recoveries?');
    $('cleanup-detail').textContent = t(action === 'batch'
      ? 'Download your recovered videos first. Continuing removes this recovery’s uploaded copies and recovered files from the server, including earlier retry attempts. Inputs shared with other recoveries are kept. Your original files and downloaded videos stay untouched.'
      : 'Download any recovered videos you want to keep first. Continuing removes all finished recovery files and unused uploads from this server. Prepared browser selections will be reset. Your original files and downloaded videos stay untouched.');
    $('cleanup-confirm').textContent = t(action === 'batch' ? 'Clear files and start new' : 'Clear finished recoveries');
    render(); $('cleanup-dialog').showModal(); $('cleanup-cancel').focus();
  }
  $('new').addEventListener('click', event => web ? requestCleanup('batch', event.currentTarget) : resetBatch());
  $('cleanup-cancel').addEventListener('click', () => $('cleanup-dialog').close());
  $('cleanup-dialog').addEventListener('close', () => {
    cleanupAction = null;
    render();
    if (cleanupTrigger && !cleanupTrigger.disabled && !cleanupTrigger.hidden) cleanupTrigger.focus();
    cleanupTrigger = null;
  });
  $('cleanup-confirm').addEventListener('click', async () => {
    const action = cleanupAction;
    cleanupAction = null; $('cleanup-dialog').close();
    if (action === 'batch') return resetBatch();
    if (action !== 'finished' || locked()) return;
    state.resetting = true; render();
    try {
      await transport.discardFinished(); await transport.reset(); await adapter.reset?.();
      globalThis.location.reload();
    } catch (error) { state.resetting = false; message(error, 'cleanup'); render(); void refreshStorage(); }
  });
  $('clear-finished').addEventListener('click', event => requestCleanup('finished', event.currentTarget));
  $('clear-unused').addEventListener('click', async () => {
    if (!web || locked()) return;
    state.resetting = true; render();
    try {
      await transport.discardUnused();
      await transport.reset();
      // Explicit global operator cleanup also retires old screen state while
      // preserving appearance preferences.
      globalThis.location.reload();
    } catch (error) {
      state.resetting = false; message(error, 'cleanup'); render(); void refreshStorage();
    }
  });
  $('retry').addEventListener('click', () => {
    trackUsage('retry_clicked');
    if (locked() || !state.snapshot) return;
    state.generation++; clearTimeout(state.timer); state.timer = null;
    state.archive.push(...state.snapshot.clips.filter(clip => clip.status === 'completed'));
    state.archive = state.archive.slice(-128);
    state.clips = state.clips.filter(clip => state.snapshot.clips.find(item => item.client_id === clip.client_id)?.status !== 'completed')
      .map(clip => ({ ...clip, client_id: uid() }));
    transport.releaseLegacy?.();
    state.batchId = null; state.requestId = null; state.snapshot = null;
    state.message = 'Review unfinished videos, then choose Recover to retry.'; remember(); render();
  });
  if (web) {
    $('server-storage').hidden = false;
    globalThis.addEventListener('gopro-settings-open', () => { void refreshStorage(); });
    await transport.subscribeUploadQueue(renderUploads);
    const saved = transport.restore();
    if (saved) {
      const { recoveredUploads = [], ...restored } = saved;
      Object.assign(state, restored, { archive: Array.isArray(saved.archive) ? saved.archive.slice(0, 128) : [] });
      for (const group of recoveredUploads) {
        const known = new Set(group.role === 'damaged' ? state.clips.map(clip => clip.damaged.id)
          : (group.role === 'reference' ? state.references : state.lrvs).map(file => file.id));
        const additions = group.selected.filter(file => !known.has(file.id));
        if (additions.length) addSelections(group.role, additions);
      }
      if (state.batchId || state.requestId) state.submitting = true;
      render(); if (state.submitting) void poll();
    }
  }
  if (!adapter.available) state.message = 'Open the packaged macOS application to select files and recover footage.';
  globalThis.addEventListener('gopro-language-change', () => {
    queueFingerprint = ''; archiveFingerprint = ''; technicalFingerprint = '';
    render();
    if (web) void refreshStorage();
  });
  render();
  void refreshStorage();
  const view = {
    subscribeDrops: () => transport.transfer.subscribeDrops(event => view.onDrop(event)),
    update: render,
    openStorage() {
      if (locked()) return;
      render(); globalThis.dispatchEvent(new Event('gopro-open-settings')); void refreshStorage();
    },
    onEvent(event) {
      if (web || event.version !== 1 || event.batch_id !== state.batchId) return;
      if (event.event === 'diagnostic') {
        diagnosticJob(event.job_id); diagnostics.stream(event); $('diagnostics').hidden = false;
      } else if (event.event === 'settled') diagnostics.settle(event.diagnostics);
    },
    async onDrop(event) {
      document.querySelectorAll('.drop-active').forEach(node => node.classList.remove('drop-active'));
      if (event.type === 'leave') return;
      const target = event.role ? root.querySelector(`[data-drop-role="${event.role}"]`)
        : dropTargetAt(document, event.position);
      if (!canEdit()) {
        if (event.type === 'drop') { state.message = 'Wait for the current operation to finish before changing files.'; render(); }
        return;
      }
      if (event.type !== 'drop') { target?.classList.add('drop-active'); return; }
      if (target) await choose(target.dataset.dropRole, web ? event.files : event.paths);
      else { state.message = 'Drop videos onto the damaged video, working reference, or optional LRV section.'; render(); }
    },
  };
  // Controls must not become usable before their drop/event handlers exist.
  if (!web && adapter.available) {
    await adapter.subscribe(event => view.onEvent(event));
    await adapter.subscribeDrops(event => view.onDrop(event));
  } else if (web) await view.subscribeDrops();
  state.booting = false;
  root.setAttribute('aria-busy', 'false');
  render();
  return view;
}
