// Presentation only: technical output never becomes user-facing error copy.
const TECHNICAL_BYTES = 32 * 1024;
const TRUNCATED = '\n[Technical details truncated]';
const encoder = new TextEncoder();
const decoder = new TextDecoder();
const STAGES = Object.freeze({
  reading_reference: 'Reading reference',
  recovering_video: 'Recovering video',
  recovering_audio: 'Recovering audio',
  checking_video: 'Checking video',
  wrapping_video: 'Preparing video',
  muxing_output: 'Combining tracks',
  validating_output: 'Checking recovered file',
});

export function stageProgress(stage) {
  const code = read(stage, 'stage'), index = read(stage, 'index'), total = read(stage, 'total');
  if (typeof code !== 'string' || !Object.hasOwn(STAGES, code) ||
      !Number.isInteger(index) || index < 1 || index > 7 || total !== 7 ||
      Object.keys(STAGES)[index - 1] !== code) return null;
  return { label: STAGES[code], index, total: 7 };
}

function read(value, key) {
  if (!value || typeof value !== 'object') return undefined;
  try { return value[key]; } catch { return undefined; }
}

function bounded(text) {
  // Bound before encoding too, so a multi-megabyte exception cannot cause an
  // equally large temporary allocation in this presentation helper.
  const part = text.slice(0, TECHNICAL_BYTES);
  const bytes = encoder.encode(part);
  if (bytes.length <= TECHNICAL_BYTES && text.length <= part.length) return part;
  let end = TECHNICAL_BYTES - TRUNCATED.length;
  while (end > 0 && (bytes[end] & 0xc0) === 0x80) end -= 1;
  return decoder.decode(bytes.subarray(0, end)) + TRUNCATED;
}

function inspect(error) {
  const providedMessage = read(error, 'message'), providedError = read(error, 'error');
  const providedCode = read(error, 'code'), providedName = read(error, 'name');
  const message = typeof error === 'string' ? error
    : typeof providedMessage === 'string' ? providedMessage
    : typeof providedError === 'string' ? providedError : '';
  const code = typeof providedCode === 'string' ? providedCode.slice(0, 128).toLowerCase() : '';
  const name = typeof providedName === 'string' ? providedName.slice(0, 128) : '';
  const parts = [];
  if (code) parts.push('Code: ' + code);
  if (message) parts.push(bounded(message));
  for (const key of ['stack', 'technical', 'details', 'diagnostics']) {
    const value = read(error, key);
    if (typeof value === 'string' && value && value !== message) parts.push(bounded(value));
  }
  const technical = bounded(parts.join('\n'));
  const text = message.slice(0, TECHNICAL_BYTES);
  const first = text.split(/[\r\n]/, 1)[0].replace(/^(?:Error|RecoveryError):\s*/, '').trim();
  return { code, name, status: read(error, 'status'), text, first, technical };
}

// Only exact application-authored selection messages are passed through. A
// similar-looking FFmpeg line, filename, or appended log is not trusted copy.
const SELECTION_MESSAGES = new Set([
  'Choose a damaged video, reference, or LRV.',
  'Choose one nonempty MP4 file.',
  'Choose one nonempty LRV file.',
  'Choose nonempty .MP4 files for this input.',
  'Choose nonempty .LRV files for this input.',
  'Choose up to 32 files for this batch input.',
  'Choose up to 32 files for each input. Remove a video before adding more.',
  'Drop one file at a time into each input section.',
  'Choose an output folder.',
  'Choose a healthy reference.',
  'Choose damaged footage.',
  'Upload a healthy reference and damaged video first.',
  'Choose distinct damaged filenames so recovered outputs have unique names.',
  'A batch supports up to 32 damaged videos. Remove clips before adding more.',
  'A batch supports up to 32 files for each input role.',
  'Too many files. A batch supports up to 32 files for each input role.',
]);

export function friendlyError(error, { kind, stage } = {}) {
  const info = inspect(error);
  const { code, name, text, first, status, technical } = info;
  const result = (title, message) => ({ title, message, technical });
  const stageCode = typeof stage === 'string' ? stage : typeof read(stage, 'stage') === 'string' ? read(stage, 'stage') : '';
  const upload = kind === 'upload';
  const cleanup = kind === 'cleanup';

  if (code === 'cancelled' || code === 'canceled' || /^(?:Upload|Recovery|Batch) cancel(?:led|ed)[.!]?$/.test(first)) {
    return result(upload ? 'Upload cancelled' : 'Recovery cancelled',
      upload ? 'The upload stopped. Choose the file again when you are ready.' : 'Recovery stopped. You can start another recovery when you are ready.');
  }
  if (code === 'server_restart' || code === 'interrupted' || /^The (?:service|server) stopped (?:before|during)/.test(first)) {
    return result('Recovery was interrupted', 'Reconnect to check the current status. If the server restarted, start a new recovery.');
  }
  if (code === 'cleanup_failed' || /^Could not (?:clean previous temporary working files|remove temporary working files)/.test(first)) {
    return result('Temporary files need attention', 'Check storage access and free space before trying again. Open Advanced for technical details.');
  }
  if (/^The configured (?:storage quota|upload-count limit)/.test(first) ||
      /^Job retention limit reached\./.test(first) || /^Upload retention limit reached\./.test(first) || code === 'storage_quota') {
    return result('Recovery storage limit reached', 'Open Advanced to clear unwanted uploaded copies or finished recoveries, or ask the server operator to increase the storage budget. Save wanted videos first.');
  }
  if (/^The disk does not have enough free space/.test(first) || /\b(?:no space left on device|disk quota exceeded|ENOSPC|EDQUOT)\b/i.test(text) ||
      /^Insufficient (?:configured storage|storage for recovery)/.test(first) || code === 'disk_full') {
    return result('More disk space is needed', 'Free space on the recovery disk or choose another output folder, then try again. Open Advanced to review retained server files.');
  }
  if (/^(?:This file exceeds the server upload limit|Upload exceeds the configured size limit|Request body exceeds the configured limit)/.test(first) || status === 413) {
    return result('File exceeds the upload limit', 'Choose a smaller file or ask the server operator to increase the upload and storage limits.');
  }
  if (status === 507) {
    return result('Storage needs attention', 'Check available space and retained files in Advanced before trying again. Save wanted recovered videos before clearing storage.');
  }
  if (name === 'QuotaExceededError' || /^(?:Enable browser storage|Could not clear (?:the )?saved (?:recovery|batch)\..*Enable browser storage)/.test(first)) {
    return result('Browser storage is needed', 'Allow storage for this site, then try again. Keep this tab open while a recovery is active.');
  }
  if (code === 'output_exists' || /^Output already exists; refusing to overwrite it:/.test(first) ||
      /^A recovered output already exists\./.test(first) || /^The output must not overwrite an input file\.$/.test(first)) {
    return result('Choose a different output', 'A file at the output location is protected from replacement. Choose another folder or a new output name.');
  }
  if (code === 'missing_job' || code === 'missing_input' || status === 404 || status === 410 ||
      /^(?:The saved job or uploaded inputs are no longer available|This recovery (?:request )?was cleared|A selected input is no longer available|Choose this batch input again using a native picker)/.test(first)) {
    return result('Choose the inputs again', 'A selected file or saved recovery is no longer available. Select the damaged video, reference, and optional LRV again.');
  }
  if (/^Matching LRV is (?:not a readable file|implausibly small):/.test(first) ||
      /^The (?:supplied LRV|LRV gpmd)/.test(first) ||
      /^Final (?:MP4 is missing the requested gpmd|gpmd telemetry)/.test(first) ||
      /^(?:reading GPMF telemetry from|inspecting).*\bLRV\b/i.test(first) || code === 'telemetry_invalid') {
    return result('Check the matching LRV', 'Choose the intact LRV from this exact clip, or remove it to recover video and audio without telemetry.');
  }
  if (/^Damaged video descriptor timing does not match good\.MP4\./.test(first)) {
    return result('Reference timing does not match', 'Choose a healthy reference recorded in the same camera mode, then try again.');
  }
  if (/^The healthy reference video is .+, not HEVC\./.test(first)) {
    return result('Choose an HEVC reference', 'Use a playable GoPro reference recorded with matching HEVC settings.');
  }
  if (/^Damaged recording metadata does not match the healthy reference\./.test(first) ||
      /^The healthy reference(?: has no readable video stream| has invalid video timing or dimensions|'s first-frame duration)/.test(first) ||
      /^Could not extract complete HEVC VPS\/SPS\/PPS data from the healthy reference/.test(first)) {
    return result('Check the healthy reference', 'Choose a playable reference from the same camera and recording mode, then try again.');
  }
  if (/^(?:Healthy reference|Damaged input) is (?:not a readable file|implausibly small):/.test(first)) {
    return result('Check the selected video', 'Choose a readable, nonempty damaged clip and a playable healthy reference. If a file moved, select it again.');
  }
  if (/^No structurally valid GP 00 01\/02\/03 video descriptors were found\.$/.test(first) || code === 'unsupported_mode' || code === 'unsupported_codec') {
    return result('This recording could not be recovered', 'The file may use an unsupported recording format or be too damaged. Check the damaged clip and a reference from the same recording mode.');
  }
  if (/^No valid GP 00 01 random-access frame was found/.test(first)) {
    return result('No usable starting frame found', 'Check the damaged clip and its reference. Try another copy of the damaged footage if one is available.');
  }
  if (/^(?:Unexpected AAC stream|Recovered audio format is unexpected|Final audio is not 48 kHz AAC|AAC packet is too large for ADTS)/.test(first)) {
    return result('Audio format could not be recovered', 'Recovery supports 48 kHz stereo AAC audio. Check the recording mode and matching reference.');
  }
  if (/^No structurally valid GP 04 00 AAC descriptors were found\.$/.test(first) || /^Audio contains only \d+ valid AAC packets/.test(first)) {
    return result('Audio could not be recovered', 'No usable audio could be kept. Check the damaged clip and a reference recorded in the same mode.');
  }
  if (code === 'permission_denied' || code === 'eacces' || code === 'eperm' ||
      /\b(?:permission denied|operation not permitted|EACCES|EPERM)\b/i.test(text) ||
      /^Output directory is not writable:/.test(first) || /^The selected file is not readable:/.test(first) ||
      /^A selected file is no longer readable\.$/.test(first)) {
    return result('File access is needed', 'Choose files and an output folder you can access. Check permissions or try another folder.');
  }
  if (/^Output directory does not exist:/.test(first) || code === 'output_folder') {
    return result('Choose an output folder', 'Select an available, writable folder for the recovered video, then try again.');
  }
  if (code === 'worker_start' || /^Required program\(s\) not found:/.test(first) || /^Bundled tool is not executable:/.test(first)) {
    return result('Recovery tools could not start', 'Restart the app or check the recovery server. If this continues, open Advanced and share the technical details.');
  }
  if (code === 'publish_failed') {
    return result('Recovered video could not be saved', 'Choose another writable output folder and try again. Open Advanced for the storage error.');
  }
  if (code === 'working_space' || code === 'storage_failed') {
    return result('Working storage is unavailable', 'Check free space and storage access, then restart recovery. Open Advanced for details.');
  }
  if (name === 'AbortError' || code === 'connection_lost' ||
      /^(?:Cannot reach your recovery server|The server request timed out|Upload (?:stalled|timed out|failed\. Check the server connection)|Failed to fetch|NetworkError)/.test(first)) {
    return result(upload ? 'Upload connection was interrupted' : 'Connection to recovery was lost', upload
      ? 'Check the server connection, then choose the file again.'
      : 'Recovery may still be running. Reconnect to check its status before starting another job.');
  }
  if (SELECTION_MESSAGES.has(text)) return result('Check your selections', text);
  if (/^(?:Wait for the current upload or recovery to finish|Wait for recovery to finish|A recovery (?:is already|or batch is already) running|A batch is already running|A recovery is already active)/.test(first)) {
    return result('Recovery is still active', 'Wait for the current work to finish, or use its cancellation controls.');
  }
  if (cleanup) return result('Recovery files could not be cleared', 'Your selections are kept. Wait for active work to finish and check storage access, then try again. Open Advanced for details.');
  if (upload) return result('Upload could not finish', 'Check the file and server connection, then choose the file again. Open Advanced for details.');
  if (code === 'duplicate_selection') return result('Video is already selected', 'That damaged filename is already selected. Remove it first to replace it, or choose videos with distinct filenames.');
  if (kind === 'selection') return result('File selection could not finish', 'Check the selected files and server connection, then choose the files again. Open Advanced for details.');
  if (kind === 'reset') return result('Workspace could not be reset', 'Your selections and recovered video are still available. Try New recovery again, or open Advanced for details.');
  const decoding = /^Recovered HEVC failed the full decode validation\./.test(first) ||
    /\b(?:IRAPFrame|AssertionError|assertion[^\r\n]{0,300}failed|decode errors?|decoding failed)\b/i.test(text) ||
    ['reading_reference', 'recovering_video', 'recovering_audio', 'checking_video', 'wrapping_video', 'muxing_output', 'validating_output'].includes(stageCode);
  if (decoding) {
    return result('Recovered video could not be verified', 'Check that the healthy reference uses the same camera and recording mode. The damaged clip may also have missing data. Open Advanced for details.');
  }
  return result(kind === 'batch' ? 'This clip could not be recovered' : 'Recovery could not finish',
    'Check the selected files and matching reference, then try again. Open Advanced for technical details.');
}
