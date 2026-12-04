// Read-only import of the pre-unification single-video key. New work always
// uses the common queue. Never resubmit an old job under a new request ID.
export const LEGACY_KEY = 'gopro-recovery-web-v1';
const id = value => typeof value === 'string' && /^[0-9a-f]{32}$/.test(value);
const requestId = value => typeof value === 'string' && /^[A-Za-z0-9_-]{1,64}$/.test(value);
const file = entry => entry && id(entry.id) && typeof entry.name === 'string' && entry.name.length <= 240;

export function cleanLegacyJob(job) {
  if (!job || !requestId(job.localId) || (job.serverId !== null && !id(job.serverId)) ||
      job.payload?.request_id !== job.localId || !id(job.payload.damaged_id) || !id(job.payload.reference_id) ||
      (job.payload.lrv_id !== null && !id(job.payload.lrv_id))) return null;
  return { localId: job.localId, serverId: job.serverId, cancelRequested: Boolean(job.cancelRequested),
    payload: { request_id: job.localId, damaged_id: job.payload.damaged_id,
      reference_id: job.payload.reference_id, lrv_id: job.payload.lrv_id } };
}

export function readLegacyWorkspace(storage) {
  try {
    const raw = storage?.getItem(LEGACY_KEY);
    if (!raw || raw.length > 16384) return null;
    const saved = JSON.parse(raw);
    if (saved.version !== 1 || !saved.files || typeof saved.files !== 'object') return null;
    const files = Object.fromEntries(['damaged', 'reference', 'lrv'].filter(role => file(saved.files[role]))
      .map(role => [role, { id: saved.files[role].id, name: saved.files[role].name }]));
    const job = saved.job ? cleanLegacyJob(saved.job) : null;
    if (saved.job && !job) return null;
    if (job) {
      for (const role of ['damaged', 'reference', 'lrv']) {
        const expected = job.payload[role + '_id'];
        if (expected && files[role]?.id !== expected) return null;
      }
    }
    if (!Object.keys(files).length) return null;
    return { version: 1, clips: files.damaged ? [{ client_id: job?.localId || crypto.randomUUID(),
      damaged: files.damaged, reference: files.reference || null, lrv: files.lrv || null, proxyReviewed: Boolean(files.lrv) }] : [],
      references: files.reference ? [files.reference] : [], lrvs: files.lrv ? [files.lrv] : [], archive: [],
      requestId: job?.localId || null, batchId: job?.serverId || null, batchIds: [],
      legacyJob: job, legacyJobIds: job?.serverId ? [job.serverId] : [],
      uploadIds: Object.values(files).map(entry => entry.id), uploadQueue: [] };
  } catch { return null; }
}
