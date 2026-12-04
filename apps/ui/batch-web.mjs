import { WebAdapter } from './web-adapter.mjs';
import { readLegacyWorkspace, cleanLegacyJob, LEGACY_KEY } from './legacy-workspace.mjs';
import { UploadQueue } from './upload-progress.mjs';

export const BATCH_KEY = 'gopro-recovery-batch-v1';
const id = value => typeof value === 'string' && /^[0-9a-f]{32}$/.test(value);
export const terminal = status => ['completed', 'failed', 'cancelled', 'interrupted'].includes(status);
export function downloadPath(clip) {
  const expected = id(clip.job_id) ? `/api/jobs/${clip.job_id}/result` : null;
  return expected && clip.result?.download_url === expected ? expected : null;
}
export function matchingProxy(name) {
  return name.replace(/^GX/i, 'GL').replace(/\.mp4$/i, '.lrv').toLowerCase();
}

// One upload/job transport for one or many clips. The persisted key remains
// stable so previously prepared queues reconnect after the UI consolidation.
export class BatchWeb {
  constructor(options = {}) {
    this.transfer = options.transfer || new WebAdapter({ storage: null });
    this.uploadIds = new Set();
    this.legacyJob = null; this.legacyJobIds = new Set();
    this.queueCallbacks = new Set(); this.transferCallbacks = new Set();
    this.uploading = false; this.currentUpload = null; this.cancelled = false;
    this.storage = options.storage;
    if (this.storage === undefined) {
      try { this.storage = globalThis.localStorage; } catch { this.storage = null; }
    }
    this.uploadQueue = new UploadQueue({ onChange: (snapshot, persist) => {
      if (persist) this._persistUploadQueue();
      for (const callback of this.queueCallbacks) { try { callback(snapshot); } catch { /* A view cannot fail an upload. */ } }
    } });
  }
  async chooseBatch(role, remaining = 32) {
    const files = await new Promise(resolve => {
      const input = document.createElement('input');
      input.type = 'file'; input.multiple = true; input.hidden = true;
      input.accept = role === 'lrv' ? '.lrv' : '.mp4';
      let done = false;
      const finish = files => { if (done) return; done = true; input.remove(); resolve(files); };
      input.addEventListener('change', () => finish(Array.from(input.files || [])));
      input.addEventListener('cancel', () => finish([]));
      document.body.append(input); input.click();
    });
    if (files.length > remaining) throw new Error('Too many files. A batch supports up to 32 files for each input role.');
    return this.chooseBatchDropped(role, files);
  }
  async chooseBatchDropped(role, files) {
    if (!['damaged', 'reference', 'lrv'].includes(role) || !Array.isArray(files) || files.length > 32)
      throw new Error('Choose up to 32 files for this batch input.');
    const suffix = role === 'lrv' ? '.lrv' : '.mp4';
    if (files.some(file => !file?.name?.toLowerCase().endsWith(suffix) || !(file.size > 0)))
      throw new Error(`Choose nonempty ${suffix.toUpperCase()} files for this input.`);
    if (this.uploading) throw new Error('Wait for the current upload to finish.');
    this.validateSelection?.(role, files);
    const identifiers = this.uploadQueue.add(role, files);
    try { return (await this._runUploads(identifiers)).flatMap(group => group.selected); }
    catch (error) { error.selected = (error.groups || []).flatMap(group => group.selected); throw error; }
  }
  subscribeUploadQueue(callback) {
    this.queueCallbacks.add(callback); callback(this.uploadQueue.snapshot());
    return () => this.queueCallbacks.delete(callback);
  }
  async subscribeTransfers(callback) {
    this.transferCallbacks.add(callback); await this._listenTransfers();
    return () => this.transferCallbacks.delete(callback);
  }
  _listenTransfers() {
    if (!this.transferSubscription) this.transferSubscription = Promise.resolve(this.transfer.subscribeTransfers?.(event => {
      if (this.currentUpload) this.uploadQueue.progress(this.currentUpload, event.loaded);
      for (const callback of this.transferCallbacks) { try { callback(event); } catch { /* Display-only subscriber. */ } }
    }));
    return this.transferSubscription;
  }
  async _runUploads(identifiers) {
    if (this.uploading) throw new Error('Wait for the current upload to finish.');
    this.uploading = true; this.cancelled = false;
    const groups = new Map();
    try {
      this.uploadQueue.begin(identifiers); await this._listenTransfers();
      for (const identifier of identifiers) {
        if (this.cancelled) break;
        const row = this.uploadQueue.row(identifier);
        this.currentUpload = identifier; this.uploadQueue.start(identifier);
        try {
          if (this.uploadIds.size >= 128) throw new Error('Start a new batch to discard unused selections before adding more files.');
          const uploaded = await this.transfer._upload(row.role, this.uploadQueue.files.get(identifier));
          this.uploadIds.add(uploaded.id);
          if (!groups.has(row.role)) groups.set(row.role, []);
          groups.get(row.role).push(uploaded);
          this.uploadQueue.uploaded(identifier, uploaded.id);
          try { this.onUpload?.(); } catch { /* Metadata display must not turn a success into a retry. */ }
        } catch (error) {
          if (this.cancelled || error.name === 'AbortError') {
            this.cancelled = true; this.uploadQueue.cancel();
            throw Object.assign(new Error('Upload cancelled.'), { name: 'AbortError', cause: error });
          } else this.uploadQueue.fail(identifier, error);
          throw error;
        } finally { this.currentUpload = null; }
      }
      return [...groups].map(([role, selected]) => ({ role, selected }));
    } catch (error) {
      error.groups = [...groups].map(([role, selected]) => ({ role, selected })); throw error;
    } finally { this.currentUpload = null; this.uploading = false; this.uploadQueue.finish(); }
  }
  async retryUpload(identifier) {
    const row = this.uploadQueue.row(identifier);
    if (!row || !this.uploadQueue.files.has(identifier) || row.status === 'uploaded')
      throw new Error('Select this file again to retry. Uploads restart from the beginning.');
    try {
      const groups = await this._runUploads([identifier]);
      return { role: row.role, selected: groups.flatMap(group => group.selected) };
    } catch (error) { error.role = row.role; error.selected = (error.groups || []).flatMap(group => group.selected); throw error; }
  }
  async retryPendingUploads() {
    return { groups: await this._runUploads(this.uploadQueue.pending()) };
  }
  cancelTransfer() { this.cancelled = true; this.uploadQueue.cancel(); this.transfer.cancelTransfer?.(); }
  _persistUploadQueue() {
    try {
      const raw = this.storage?.getItem(BATCH_KEY);
      let value = raw && raw.length <= 300000 ? JSON.parse(raw) : null;
      if (!value || value.version !== 1 || !Array.isArray(value.clips) || !Array.isArray(value.references) || !Array.isArray(value.lrvs))
        value = { version: 1, clips: [], references: [], lrvs: [], archive: [], requestId: null, batchId: null };
      this._markIntegrated(value);
      this.storage?.setItem(BATCH_KEY, JSON.stringify({ ...value, legacyJob: this.legacyJob, legacyJobIds: [...this.legacyJobIds], uploadIds: [...this.uploadIds], uploadQueue: this.uploadQueue.serialize() }));
    } catch { /* Upload metadata can be displayed even when storage is blocked. */ }
  }
  _markIntegrated(value) {
    const selected = new Set([...(value.references || []), ...(value.lrvs || []),
      ...(value.clips || []).flatMap(clip => [clip.damaged, clip.reference, clip.lrv])].filter(Boolean).map(file => file.id));
    // Remember integration permanently for this row. Removing a prepared clip
    // later must not resurrect it from upload history after another reload.
    for (const row of this.uploadQueue.rows) if (row.uploadId && selected.has(row.uploadId)) row.integrated = true;
  }
  isLegacy(identifier) { return this.legacyJob?.serverId === identifier; }
  releaseLegacy() { this.legacyJob = null; }
  async _legacySnapshot() {
    const job = this.legacyJob;
    if (!job.serverId) {
      const created = await this.transfer._api('/api/jobs', { method: 'POST',
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(job.payload) });
      if (!id(created.job_id)) throw new Error('Invalid saved recovery identifier.');
      job.serverId = created.job_id;
    }
    this.legacyJobIds.add(job.serverId);
    this._persistUploadQueue();
    if (job.cancelRequested) await this.transfer._api(`/api/jobs/${job.serverId}/cancel`, { method: 'POST', body: '' });
    const snapshot = await this.transfer._api('/api/jobs/' + job.serverId);
    if (snapshot.version !== 1 || snapshot.job_id !== job.serverId ||
        !['running', 'cancelling', 'completed', 'failed', 'cancelled', 'interrupted'].includes(snapshot.status))
      throw new Error('Invalid saved recovery status.');
    const status = snapshot.status === 'cancelling' ? 'stopping' : snapshot.status === 'failed' ? 'completed' : snapshot.status;
    return { version: 1, id: job.serverId, status, updated: snapshot.updated,
      clips: [{ ...snapshot, client_id: job.localId }] };
  }
  async startBatch(request) {
    if (this.legacyJob && request.request_id === this.legacyJob.localId) return this._legacySnapshot();
    const clips = request.clips.map(clip => ({ client_id: clip.client_id,
      damaged_id: clip.damaged.id, reference_id: clip.reference.id, lrv_id: clip.lrv?.id || null }));
    return this.transfer._api('/api/batches', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ request_id: request.request_id, clips }) });
  }
  getBatch(identifier) {
    if (!id(identifier)) throw new Error('Invalid batch identifier.');
    if (this.isLegacy(identifier)) return this._legacySnapshot();
    return this.transfer._api('/api/batches/' + identifier);
  }
  events(jobId, after) {
    if (!id(jobId)) throw new Error('Invalid recovery identifier.');
    return this.transfer._api(`/api/jobs/${jobId}/events?after=${after}`);
  }
  cancelBatchCurrent(identifier, jobId) { return this._control(identifier, 'cancel-current', { job_id: jobId }); }
  stopBatch(identifier) { return this._control(identifier, 'stop', null); }
  _control(identifier, action, body = {}) {
    if (!id(identifier)) throw new Error('Invalid batch identifier.');
    if (this.isLegacy(identifier)) {
      this.legacyJob.cancelRequested = true; this._persistUploadQueue();
      return this._legacySnapshot();
    }
    return this.transfer._api(`/api/batches/${identifier}/${action}`, { method: 'POST',
      headers: { 'Content-Type': 'application/json' }, body: body === null ? '' : JSON.stringify(body) });
  }
  save(value) {
    try {
      if (!this.storage) throw new Error('Storage unavailable');
      this._markIntegrated(value);
      this.storage.setItem(BATCH_KEY, JSON.stringify({ ...value, legacyJob: this.legacyJob, legacyJobIds: [...this.legacyJobIds], uploadIds: [...this.uploadIds], uploadQueue: this.uploadQueue.serialize() }));
    } catch { throw new Error('Enable browser storage before starting a batch so it can reconnect after reload.'); }
  }
  restore() {
    try {
      const raw = this.storage?.getItem(BATCH_KEY);
      if (raw && raw.length > 300000) return null;
      const saved = raw ? JSON.parse(raw) : null;
      const empty = saved && !saved.clips?.length && !saved.references?.length && !saved.lrvs?.length && !saved.archive?.length && !saved.uploadIds?.length && !saved.uploadQueue?.length && !saved.batchId && !saved.requestId;
      const value = (!saved || empty) ? readLegacyWorkspace(this.storage) || saved : saved;
      if (!value) return null;
      if (value.version !== 1 || !Array.isArray(value.clips) || value.clips.length > 32 ||
          !Array.isArray(value.references) || value.references.length > 32 ||
          !Array.isArray(value.lrvs) || value.lrvs.length > 32 ||
          (value.batchId && !id(value.batchId))) return null;
      const file = entry => entry && id(entry.id) && typeof entry.name === 'string' && entry.name.length <= 240;
      if (![...value.references, ...value.lrvs].every(file) || !value.clips.every(clip =>
        typeof clip.client_id === 'string' && /^[A-Za-z0-9_-]{1,64}$/.test(clip.client_id) && file(clip.damaged) &&
        (!clip.reference || file(clip.reference)) && (!clip.lrv || file(clip.lrv)))) return null;
      if (value.requestId && !/^[A-Za-z0-9_-]{1,64}$/.test(value.requestId)) return null;
      const legacyJob = value.legacyJob ? cleanLegacyJob(value.legacyJob) : null;
      if (value.legacyJob && (!legacyJob || value.clips.length !== 1 || value.clips[0].client_id !== legacyJob.localId ||
          value.clips[0].damaged.id !== legacyJob.payload.damaged_id || value.clips[0].reference?.id !== legacyJob.payload.reference_id ||
          (value.clips[0].lrv?.id || null) !== legacyJob.payload.lrv_id)) return null;
      const legacyJobIds = value.legacyJobIds || [];
      if (!Array.isArray(legacyJobIds) || legacyJobIds.length > 128 || !legacyJobIds.every(id)) return null;
      this.legacyJob = legacyJob; this.legacyJobIds = new Set(legacyJobIds);
      const batchIds = value.batchIds === undefined ? [] : value.batchIds;
      if (!Array.isArray(batchIds) || batchIds.length > 128 || !batchIds.every(id)) return null;
      if (new Set(value.clips.map(clip => clip.client_id)).size !== value.clips.length) return null;
      const uploadIds = value.uploadIds === undefined ? [] : value.uploadIds;
      if (!Array.isArray(uploadIds) || uploadIds.length > 128 || !uploadIds.every(id)) return null;
      this.uploadIds = new Set([...uploadIds, ...value.clips.map(clip => clip.damaged.id),
        ...value.references.map(file => file.id), ...value.lrvs.map(file => file.id)]);
      if (this.uploadIds.size > 128) { this.uploadIds.clear(); return null; }
      this.uploadQueue.restore(value.uploadQueue || []);
      const recovered = new Map();
      for (const row of this.uploadQueue.rows) {
        if (row.status !== 'uploaded' || row.integrated || !this.uploadIds.has(row.uploadId)) continue;
        if (!recovered.has(row.role)) recovered.set(row.role, []);
        recovered.get(row.role).push({ id: row.uploadId, name: row.name });
      }
      const cleanFile = entry => entry ? { id: entry.id, name: entry.name } : null;
      const archive = Array.isArray(value.archive) ? value.archive.slice(-128).filter(clip =>
        id(clip?.job_id) && clip.status === 'completed' && downloadPath(clip) &&
        typeof clip.result.output_name === 'string' && clip.result.output_name.length <= 260 &&
        Number.isFinite(clip.result.duration_seconds) && clip.result.duration_seconds > 0 &&
        typeof clip.result.telemetry_included === 'boolean').map(clip => ({
          job_id: clip.job_id, status: 'completed', result: { output_name: clip.result.output_name,
            download_url: clip.result.download_url, duration_seconds: clip.result.duration_seconds,
            telemetry_included: clip.result.telemetry_included } })) : [];
      // Only restore input identifiers and reconnect keys, never arbitrary
      // lifecycle fields supplied by stale or corrupt browser storage.
      return { version: 1, clips: value.clips.map(clip => ({ client_id: clip.client_id,
        damaged: cleanFile(clip.damaged), reference: cleanFile(clip.reference), lrv: cleanFile(clip.lrv),
        proxyReviewed: Boolean(clip.proxyReviewed), ambiguous: Boolean(clip.ambiguous) })),
        references: value.references.map(cleanFile), lrvs: value.lrvs.map(cleanFile), archive,
        recoveredUploads: [...recovered].map(([role, selected]) => ({ role, selected })),
        requestId: value.requestId || null, batchId: value.batchId || null,
        batchIds: [...new Set([...batchIds, ...(value.batchId && !legacyJob ? [value.batchId] : [])])] };
    } catch { return null; }
  }
  storageStatus() { return this.transfer._api('/api/storage'); }
  async discardUnused() {
    return this.transfer._api('/api/uploads/discard-unused', { method: 'POST', body: '' });
  }
  async discardFinished() {
    return this.transfer._api('/api/recoveries/discard-finished', { method: 'POST', body: '' });
  }
  async reset(scope = null) {
    if (this.uploading) throw new Error('Wait for the current upload to finish before starting a new batch.');
    if (scope) {
      await this.transfer._api('/api/recoveries/discard', { method: 'POST',
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({
          batch_ids: [...new Set(scope.batchIds || [])], job_ids: [...new Set([...(scope.jobIds || []), ...this.legacyJobIds])],
          upload_ids: [...this.uploadIds] }) });
    } else if (this.uploadIds.size) {
      await this.transfer._api('/api/uploads/discard', { method: 'POST',
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ ids: [...this.uploadIds] }) });
    }
    try { this.storage?.removeItem(BATCH_KEY); this.storage?.removeItem(LEGACY_KEY); }
    catch { throw new Error('Could not clear saved batch. Enable browser storage and try again.'); }
    this.uploadIds.clear(); this.legacyJob = null; this.legacyJobIds.clear();
    // Suppress persistence while clearing, or the queue notification would
    // immediately recreate the workspace key that reset just removed.
    const storage = this.storage; this.storage = null;
    try { this.uploadQueue.clear(); } finally { this.storage = storage; }
  }
}
