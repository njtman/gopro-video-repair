const roles = ['damaged', 'reference', 'lrv'];
const statuses = ['waiting', 'uploading', 'uploaded', 'failed', 'cancelled'];
const retryable = status => ['waiting', 'failed', 'cancelled'].includes(status);
const bounded = value => Array.from(String(value || '').slice(0, 480)).slice(0, 240).join('');
const validName = (role, name) => roles.includes(role) && typeof name === 'string' && name.length > 0 && name.length <= 240 &&
  // eslint-disable-next-line no-control-regex -- Reject control characters in uploaded filenames.
  !/[\\/\x00-\x1f]/.test(name) && name.toLowerCase().endsWith(role === 'lrv' ? '.lrv' : '.mp4');

// File objects live only in this map. Snapshots and serialized records contain
// display metadata, never bytes, paths, or a promise of resumable HTTP uploads.
export class UploadQueue {
  constructor({ onChange = () => {}, makeId = () => crypto.randomUUID() } = {}) {
    this.rows = []; this.files = new Map(); this.active = false;
    this.onChange = onChange; this.makeId = makeId;
  }
  add(role, files) {
    if (this.active) throw new Error('Wait for the current upload to finish.');
    if (files.some(file => !validName(role, file?.name) || !Number.isSafeInteger(file.size) || file.size <= 0))
      throw new Error('Choose valid nonempty files for this upload input.');
    const used = new Set();
    const plan = files.map(file => {
      const row = this.rows.find(row => !used.has(row.id) && retryable(row.status) && !this.files.has(row.id) &&
        row.role === role && row.name === file.name && row.total === file.size);
      if (row) used.add(row.id);
      return { file, row };
    });
    if (this.rows.length + plan.filter(item => !item.row).length > 128)
      throw new Error('Start a new batch before adding more than 128 upload entries.');
    const added = plan.map(({ file, row: previous }) => {
      if (previous) {
        Object.assign(previous, { status: 'waiting', loaded: 0, error: '' });
        this.files.set(previous.id, file); return previous.id;
      }
      const row = { id: this.makeId(), role, name: file.name, status: 'waiting', loaded: 0, total: file.size, error: '' };
      this.rows.push(row); this.files.set(row.id, file); return row.id;
    });
    this.changed(true); return added;
  }
  row(identifier) { return this.rows.find(row => row.id === identifier); }
  pending() { return this.rows.filter(row => retryable(row.status) && this.files.has(row.id)).map(row => row.id); }
  begin(identifiers) {
    if (this.active) throw new Error('Wait for the current upload to finish.');
    if (identifiers.some(id => !this.files.has(id) || !retryable(this.row(id)?.status)))
      throw new Error('Select this file again to retry. Uploads restart from the beginning.');
    this.active = true;
    for (const id of identifiers) Object.assign(this.row(id), { status: 'waiting', loaded: 0, error: '' });
    this.changed(true);
  }
  start(identifier) {
    Object.assign(this.row(identifier), { status: 'uploading', loaded: 0, error: '' }); this.changed(true);
  }
  progress(identifier, loaded) {
    const row = this.row(identifier);
    if (row?.status !== 'uploading' || !Number.isFinite(loaded)) return;
    const next = Math.max(row.loaded, Math.min(row.total, Math.max(0, Math.floor(loaded))));
    if (next !== row.loaded) { row.loaded = next; this.changed(false); }
  }
  uploaded(identifier, uploadId) {
    const row = this.row(identifier);
    Object.assign(row, { status: 'uploaded', loaded: row.total, error: '' });
    if (typeof uploadId === 'string' && /^[0-9a-f]{32}$/.test(uploadId)) row.uploadId = uploadId;
    // Once uploaded there is nothing to retry; release potentially large File
    // references promptly while retaining the small visible history row.
    this.files.delete(identifier); this.changed(true);
  }
  fail(identifier, error) {
    Object.assign(this.row(identifier), { status: 'failed', error: bounded(error?.message || error || 'Upload failed.') });
    this.changed(true);
  }
  cancel() {
    for (const row of this.rows) {
      if (['waiting', 'uploading'].includes(row.status)) {
        row.status = 'cancelled'; row.error = 'Upload cancelled. Retry starts this file from the beginning.';
      }
    }
    this.changed(true);
  }
  finish() { this.active = false; this.changed(true); }
  clear() { this.rows = []; this.files.clear(); this.active = false; this.changed(true); }
  snapshot() {
    const rows = this.rows.map(row => ({ ...row,
      canRetry: !this.active && retryable(row.status) && this.files.has(row.id),
      needsReselection: retryable(row.status) && !this.files.has(row.id) }));
    return { rows, active: this.active, completed: rows.filter(row => row.status === 'uploaded').length,
      total: rows.length, loadedBytes: rows.reduce((sum, row) => sum + (['uploaded','uploading'].includes(row.status) ? row.loaded : 0), 0),
      totalBytes: rows.reduce((sum, row) => sum + row.total, 0) };
  }
  serialize() { return this.rows.map(row => ({ ...row })); }
  restore(records) {
    this.rows = []; this.files.clear(); this.active = false;
    const seen = new Set();
    if (Array.isArray(records) && records.length <= 128) {
      for (const row of records) {
        if (!row || typeof row.id !== 'string' || !/^[A-Za-z0-9_-]{1,64}$/.test(row.id) || seen.has(row.id) ||
            !validName(row.role, row.name) || !statuses.includes(row.status) || !Number.isSafeInteger(row.total) || row.total <= 0) continue;
        seen.add(row.id);
        const uploaded = row.status === 'uploaded' && typeof row.uploadId === 'string' && /^[0-9a-f]{32}$/.test(row.uploadId);
        this.rows.push({ id: row.id, role: row.role, name: row.name,
          status: uploaded ? 'uploaded' : row.status === 'failed' ? 'failed' : 'cancelled',
          loaded: uploaded ? row.total : 0, total: row.total,
          error: uploaded ? '' : 'Select this file again to retry. Uploads restart from the beginning.',
          ...(uploaded ? { uploadId: row.uploadId, integrated: row.integrated === true } : {}) });
      }
    }
    this.changed(false);
  }
  changed(persist) { this.onChange(this.snapshot(), persist); }
}
