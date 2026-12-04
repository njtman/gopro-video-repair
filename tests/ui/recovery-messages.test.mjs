import test from 'node:test';
import assert from 'node:assert/strict';
import { friendlyError, stageProgress } from '../../apps/ui/recovery-messages.mjs';

const main = result => result.title + '\n' + result.message;

test('actual HEVC decode and IRAP/assertion dumps stay technical without inventing a reference mismatch', () => {
  for (const raw of [
    'Recovered HEVC failed the full decode validation. The final MP4 was not created. First errors:\n[hevc @ 0x123abc] IRAPFrame /Users/private/clip.MP4 failed\nAssertion pps_id < 64 failed at libavcodec/hevc/ps.c:42',
    'AssertionError: IRAPFrame /Users/private/working.MP4 0x123abc',
    'validating recovered AAC failed:\nFFmpeg: Error while opening decoder\n/Users/private/audio.aac',
  ]) {
    const result = friendlyError({ code: 'recovery_failed', message: raw }, { stage: 'checking_video' });
    assert.match(result.message, /check.*reference.*same camera and recording mode/i);
    assert.doesNotMatch(main(result), /IRAPFrame|Assertion|libavcodec|0x123abc|\/Users\/private|FFmpeg/i);
    assert.doesNotMatch(main(result), /reference.*(?:is wrong|does not match|mismatch|incompatible)/i);
    assert.ok(result.technical.includes(raw));
  }
});

test('only the exact descriptor timing validation confirms a timing mismatch', () => {
  const actual = 'Damaged video descriptor timing does not match good.MP4. Expected about 512.000000 ticks/frame for 30/1 fps, but observed 1000 ticks x 89. Use a healthy reference recorded in the same mode.';
  const known = friendlyError(actual);
  assert.equal(known.title, 'Reference timing does not match');
  assert.match(known.message, /healthy reference.*same camera mode/);
  for (const raw of ['Unknown recovery failure', 'FFmpeg failed:\n' + actual,
    'Maybe reference mismatch? IRAPFrame packet', 'bad /Users/private/descriptor timing does not match good.MP4']) {
    const result = friendlyError(raw, { stage: { stage: 'recovering_video', index: 2, total: 7 } });
    assert.notEqual(result.title, known.title);
    assert.doesNotMatch(main(result), /reference.*(?:is wrong|does not match|mismatch|incompatible)/i);
  }
});

test('actual healthy-reference and supported-format errors get brief actionable messages', () => {
  for (const raw of [
    'The healthy reference has no readable video stream.',
    'Damaged recording metadata does not match the healthy reference. Choose a reference with the same resolution and frame rate as the original recording.',
    'The healthy reference has invalid video timing or dimensions.',
    "The healthy reference's first-frame duration is inconsistent with its frame rate (30) and time base (1/15360).",
    'Could not extract complete HEVC VPS/SPS/PPS data from the healthy reference (missing NAL type(s): [32, 33]).',
  ]) {
    const result = friendlyError(raw);
    assert.equal(result.title, 'Check the healthy reference');
    assert.match(result.message, /playable reference.*same camera and recording mode/);
  }
  const codec = friendlyError("The healthy reference video is 'h264', not HEVC. Use a healthy GoPro recording made with matching HEVC settings.");
  assert.equal(codec.title, 'Choose an HEVC reference');
  const descriptor = friendlyError('No structurally valid GP 00 01/02/03 video descriptors were found.');
  assert.match(descriptor.message, /may use an unsupported recording format or be too damaged/);
  assert.doesNotMatch(main(descriptor), /GP 00|descriptor/);
  const audio = friendlyError('Recovered audio format is unexpected: codec=aac, sample_rate=44100, channels=1.');
  assert.match(audio.message, /48 kHz stereo AAC/);
  assert.doesNotMatch(main(audio), /sample_rate|channels=1/);
});

test('telemetry validation recommends the exact proxy or omitting optional telemetry', () => {
  for (const raw of [
    'Matching LRV is not a readable file: /Users/private/GL000001.LRV',
    'The supplied LRV does not contain a readable data stream tagged gpmd. Confirm that it is the intact proxy matching the damaged recording.',
    'The LRV gpmd track is too short for the recovered video (needs original time through 760.9 sec; telemetry ends at 12.3 sec).',
    'inspecting telemetry in the matching LRV failed:\n/private/sensitive.LRV: Invalid data',
    'Final MP4 is missing the requested gpmd telemetry track.',
  ]) {
    const result = friendlyError(raw);
    assert.equal(result.title, 'Check the matching LRV');
    assert.match(result.message, /exact clip.*remove it.*without telemetry/);
    assert.doesNotMatch(main(result), /\/Users|\/private|760\.9|gpmd/);
    assert.ok(result.technical.includes(raw));
  }
});

test('quota, actual disk exhaustion, upload size and cleanup failure remain distinct', () => {
  const quota = friendlyError('The configured storage quota cannot fit this upload. Requires 8,000 bytes. Open Advanced.');
  assert.equal(quota.title, 'Recovery storage limit reached');
  assert.match(quota.message, /Advanced.*storage budget.*Save wanted videos/);
  const disk = friendlyError('Could not create temporary working space: No space left on device (os error 28)', { stage: 'checking_video' });
  assert.equal(disk.title, 'More disk space is needed');
  assert.match(disk.message, /Free space|another output folder/);
  assert.equal(friendlyError({ status: 413, message: 'too large /private/input.MP4' }, { kind: 'upload' }).title, 'File exceeds the upload limit');
  const cleanup = friendlyError({ code: 'cleanup_failed', message: 'Could not remove temporary working files. Remaining clips were stopped: /private/.recover-gopro-x' }, { kind: 'cleanup' });
  assert.equal(cleanup.title, 'Temporary files need attention');
  assert.doesNotMatch(main(cleanup), /\/private|recover-gopro/);
  assert.equal(friendlyError({ status: 507, message: 'Unknown refusal' }).title, 'Storage needs attention');
});

test('missing inputs, permissions and overwrite errors never display raw paths', () => {
  for (const error of [
    { code: 'missing_job', message: 'saved /private/input.MP4 is missing' },
    { status: 404, message: 'Unknown identifier.' },
    { status: 410, message: 'Recovery copy cleared' },
  ]) assert.equal(friendlyError(error).title, 'Choose the inputs again');
  const inaccessible = friendlyError('Output directory is not writable: /Users/private/output');
  assert.equal(inaccessible.title, 'File access is needed');
  const overwrite = friendlyError('Output already exists; refusing to overwrite it: /Users/private/recovered.MP4');
  assert.equal(overwrite.title, 'Choose a different output');
  assert.match(overwrite.message, /protected from replacement/);
  for (const error of [inaccessible, overwrite]) assert.doesNotMatch(main(error), /\/Users|private/);
  assert.equal(friendlyError({ code: 'publish_failed', message: 'Could not save the recovered video without replacing another file: Operation not supported' }).title, 'Recovered video could not be saved');
});

test('disconnect, interruption and intentional cancellation have different recovery guidance', () => {
  const disconnected = friendlyError(new Error('Cannot reach your recovery server.'));
  assert.match(disconnected.message, /may still be running.*before starting another job/);
  assert.doesNotMatch(disconnected.title, /cancelled|failed/i);
  const interrupted = friendlyError({ code: 'server_restart', message: 'The service stopped before the job settled. Submit a new job.' });
  assert.equal(interrupted.title, 'Recovery was interrupted');
  assert.match(interrupted.message, /server restarted.*new recovery/);
  const cancelled = friendlyError(Object.assign(new Error('Upload cancelled.'), { name: 'AbortError' }), { kind: 'upload' });
  assert.equal(cancelled.title, 'Upload cancelled');
  assert.equal(friendlyError(Object.assign(new Error('Unspecified abort'), { name: 'AbortError' })).title, 'Connection to recovery was lost');
});

test('only exact controlled selection text can pass through into the main message', () => {
  const safe = 'A batch supports up to 32 damaged videos. Remove clips before adding more.';
  assert.equal(friendlyError(safe).message, safe);
  const injected = safe + '\n/Users/private/film.MP4 <script>alert(1)</script>';
  const result = friendlyError(injected, { kind: 'batch' });
  assert.notEqual(result.message, injected);
  assert.doesNotMatch(main(result), /\/Users|<script>|alert\(1\)/);
  assert.ok(result.technical.includes('<script>alert(1)</script>'));
  for (const value of [undefined, null, 42, {}, { message: null }]) {
    const fallback = friendlyError(value, { kind: 'cleanup' });
    assert.equal(fallback.title, 'Recovery files could not be cleared');
    assert.equal(typeof fallback.technical, 'string');
  }
  assert.equal(friendlyError('Unknown cleanup error', { kind: 'cleanup', stage: 'checking_video' }).title, 'Recovery files could not be cleared');
  assert.equal(friendlyError('Unknown upload error', { kind: 'upload', stage: 'checking_video' }).title, 'Upload could not finish');
});

test('technical details have a strict UTF-8 byte bound including truncation', () => {
  for (const text of ['x'.repeat(200000), '📷é'.repeat(50000)]) {
    const result = friendlyError({ code: 'recovery_failed', message: text, stack: text, diagnostics: text });
    assert.ok(Buffer.byteLength(result.technical, 'utf8') <= 32 * 1024);
    assert.match(result.technical, /Technical details truncated/);
    assert.doesNotMatch(result.technical, /\ufffd/);
    assert.ok(result.title.length < 70 && result.message.length < 300);
  }
});

test('stage progress comes only from consistent structured metadata for known stages', () => {
  assert.deepEqual(stageProgress({ stage: 'checking_video', index: 4, total: 7 }), { label: 'Checking video', index: 4, total: 7 });
  assert.deepEqual(stageProgress({ stage: 'validating_output', index: 7, total: 7 }), { label: 'Checking recovered file', index: 7, total: 7 });
  for (const value of [null, 'checking_video', { stage: 'checking_video' },
    { stage: 'checking_video', index: 4, total: 100 }, { stage: 'checking_video', index: 0, total: 7 },
    { stage: 'checking_video', index: '4', total: 7 }, { stage: 'checking_video', index: 2, total: 7 },
    { stage: 'unknown', index: 4, total: 7 }, { stage: '__proto__', index: 4, total: 7 }]) {
    assert.equal(stageProgress(value), null);
  }
});

test('duplicate selection has actionable copy without exposing raw error text', () => {
  const result = friendlyError({ code: 'duplicate_selection', message: '/private/footage/path' }, { kind: 'selection' });
  assert.match(result.message, /already selected/);
  assert.ok(!result.message.includes('/private/footage/path'));
  assert.ok(result.technical.includes('/private/footage/path'));
});
