const KEY = 'gopro-recovery-web-v1';
const ID = /^[0-9a-f]{32}$/;
const REQUEST = /^[A-Za-z0-9_-]{1,64}$/;
const ROLES = ['damaged', 'reference', 'lrv'];
const TERMINAL = ['completed', 'failed', 'cancelled', 'interrupted'];
const validId = value => typeof value === 'string' && ID.test(value);
const validRequest = value => typeof value === 'string' && REQUEST.test(value);

class APIError extends Error {
  constructor(message, status = 0) { super(message); this.status = status; }
}
const aborted = () => Object.assign(new Error('Upload cancelled.'), { name: 'AbortError' });
const uncertain = error => !(error instanceof APIError) || error.status === 0 || (error.status >= 500 && error.status !== 507);
function localStorageOrNull() { try { return globalThis.localStorage; } catch { return null; } }
function validFile(role, file) {
  return ROLES.includes(role) && file && typeof file.name === 'string' &&
  // eslint-disable-next-line no-control-regex -- Reject control characters in uploaded filenames.
    file.name.length > 0 && file.name.length <= 240 && !/[\\/\x00-\x1f]/.test(file.name) &&
    file.name.toLowerCase().endsWith(role === 'lrv' ? '.lrv' : '.mp4') &&
    Number.isSafeInteger(file.size) && file.size > 0;
}

export class WebAdapter {
  constructor(options = {}) {
    this.platform = 'web'; this.available = true; this.requiresOutput = false;
    this.fetch = options.fetch || ((...args) => globalThis.fetch(...args));
    this.createXHR = options.createXHR || (() => new globalThis.XMLHttpRequest());
    this.storage = options.storage === undefined ? localStorageOrNull() : options.storage;
    this.document = options.document || globalThis.document;
    this.schedule = options.schedule || ((fn, ms) => globalThis.setTimeout(fn, ms));
    this.cancelSchedule = options.cancelSchedule || (id => globalThis.clearTimeout(id));
    this.requestSchedule = options.requestSchedule || ((fn, ms) => globalThis.setTimeout(fn, ms));
    this.cancelRequestSchedule = options.cancelRequestSchedule || (id => globalThis.clearTimeout(id));
    this.requestTimeoutMs = options.requestTimeoutMs || 15000;
    this.pickFile = options.pickFile || (role => this._pick(role));
    this.files = {}; this.job = null; this.cursor = 0; this.stage = 0;
    this.timer = null; this.inFlight = false; this.disposed = false; this.delay = 750;
    this.callback = null; this.transferCallback = null; this.xhr = null;
    this.transferEpoch = 0;
    this.connection = null; this.dropCleanup = null;
  }

  async subscribe(callback) { this.callback = callback; return () => { this.callback = null; }; }
  async subscribeTransfers(callback) { this.transferCallback = callback; return () => { this.transferCallback = null; }; }
  _emit(event) {
    if (this.disposed || !this.job) return;
    try { this.callback?.({ version: 1, job_id: this.job.localId, ...event }); }
    catch (error) { console.error('Recovery view event failed.', error); }
  }
  _transfer(event) { try { this.transferCallback?.(event); } catch (error) { console.error('Upload view event failed.', error); } }
  _connected(connected, message = '') {
    if (this.connection === connected) return;
    if (this.connection === null && connected) { this.connection = true; return; }
    this.connection = connected;
    this._emit({ event: 'connection', connected, message: message || (connected ? 'Connected to your server.' : 'Connection lost. Recovery may still be running; reconnecting…') });
  }
  _save(required = false) {
    try {
      if (!this.storage) throw new Error('Storage unavailable');
      this.storage.setItem(KEY, JSON.stringify({ version: 1, files: this.files, job: this.job }));
    } catch {
      if (required) throw new Error('Enable browser storage for this site before starting recovery. It preserves your job and retry identifier across reloads.');
    }
  }
  async restore() {
    try {
      const raw = this.storage?.getItem(KEY);
      if (!raw) return null;
      if (raw.length > 16384) throw new Error('Oversized saved state');
      const saved = JSON.parse(raw);
      if (saved.version !== 1 || !saved.files || typeof saved.files !== 'object') throw new Error('Invalid saved state');
      const files = {};
      for (const role of ROLES) {
        const file = saved.files[role];
        if (file && validId(file.id) && typeof file.name === 'string' && file.name.length <= 240) {
          files[role] = { id: file.id, name: file.name, detail: 'Uploaded to this server' };
        }
      }
      this.files = files;
      const job = saved.job;
      if (job) {
        if (!validRequest(job.localId) || (job.serverId !== null && !validId(job.serverId)) ||
            !job.payload || job.payload.request_id !== job.localId ||
            !validId(job.payload.reference_id) || !validId(job.payload.damaged_id) ||
            (job.payload.lrv_id !== null && !validId(job.payload.lrv_id))) throw new Error('Invalid saved job');
        this.job = { localId: job.localId, serverId: job.serverId,
          payload: { request_id: job.localId, reference_id: job.payload.reference_id,
            damaged_id: job.payload.damaged_id, lrv_id: job.payload.lrv_id },
          cancelRequested: Boolean(job.cancelRequested), terminal: false };
      }
      return { files: { ...this.files }, jobId: this.job?.localId || null,
        busy: Boolean(this.job), cancelling: Boolean(this.job?.cancelRequested) };
    } catch {
      this.files = {}; this.job = null;
      return null;
    }
  }
  resume() { if (this.job && !this.disposed) void this._cycle(false); }

  async _api(path, options = {}) {
    const controller = new AbortController();
    let timer;
    const deadline = new Promise((_, reject) => {
      timer = this.requestSchedule(() => { controller.abort(); reject(new APIError('The server request timed out. Reconnecting…')); }, this.requestTimeoutMs);
    });
    const request = async () => {
      let response;
      try { response = await this.fetch(path, { cache: 'no-store', credentials: 'same-origin', ...options, signal: controller.signal }); }
      catch { throw new APIError('Cannot reach your recovery server.'); }
      let body;
      try { body = await response.json(); } catch { throw new APIError('The server returned an unreadable response.', response.ok ? 0 : response.status); }
      if (!response.ok) throw new APIError(typeof body?.error === 'string' ? body.error.slice(0, 1000) : 'The server could not complete the request.', response.status);
      return body;
    };
    try { return await Promise.race([request(), deadline]); }
    finally { this.cancelRequestSchedule(timer); }
  }

  async reportingStatus() {
    const response = await this._api('/api/reporting');
    if (!response || typeof response.configured !== 'boolean' ||
        typeof response.enabled !== 'boolean' ||
        (response.dsn !== undefined && typeof response.dsn !== 'string')) {
      throw new Error('The server returned invalid privacy settings.');
    }
    return response;
  }

  async acknowledgments() {
    let response;
    try {
      response = await this.fetch('/acknowledgments.txt', {
        cache: 'no-store', credentials: 'same-origin',
      });
    } catch {
      throw new Error('Acknowledgments are not available.');
    }
    if (!response.ok) throw new Error('Acknowledgments are not available.');
    return response.text();
  }

  async setUsageAnalytics(enabled) {
    return this._api('/api/reporting', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ usage_enabled: enabled }) });
  }
  async setReportingConsent(enabled) {
    return this._api('/api/reporting', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ consent: enabled }) });
  }
  async trackUsage(event) {
    return this._api('/api/usage', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(event) });
  }

  async setCrashReporting(enabled) {
    if (typeof enabled !== 'boolean') throw new Error('Choose whether crash reporting is enabled.');
    const response = await this._api('/api/reporting', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled }),
    });
    if (!response || typeof response.configured !== 'boolean' ||
        typeof response.enabled !== 'boolean' ||
        (response.dsn !== undefined && typeof response.dsn !== 'string')) {
      throw new Error('The server returned invalid privacy settings.');
    }
    return response;
  }
  async _version() {
    const version = await this._api('/api/version');
    if (version.version !== 1 || version.service !== 'gopro-recovery-foundation' ||
        !Number.isSafeInteger(version.max_upload_bytes) || version.max_upload_bytes < 1) {
      throw new Error('This server does not support the recovery UI protocol.');
    }
    return version;
  }

  _pick(role) {
    return new Promise(resolve => {
      const input = this.document.createElement('input');
      input.type = 'file'; input.accept = role === 'lrv' ? '.lrv' : '.mp4';
      input.hidden = true;
      let done = false;
      const finish = file => { if (done) return; done = true; input.remove(); resolve(file || null); };
      input.addEventListener('change', () => finish(input.files?.[0]));
      input.addEventListener('cancel', () => finish(null));
      this.document.body.append(input); input.click();
    });
  }
  async choose(role) {
    if (!ROLES.includes(role)) throw new Error('Choose a damaged video, reference, or LRV.');
    const file = await this.pickFile(role);
    return file ? this._upload(role, file) : null;
  }
  async chooseDropped(role, files) {
    if (!Array.isArray(files) || files.length !== 1) throw new Error('Drop one file at a time into each input section.');
    return this._upload(role, files[0]);
  }
  async _upload(role, file) {
    if (this.uploading || this.xhr || (this.job && !this.job.terminal)) throw new Error('Wait for the current upload or recovery to finish.');
    if (!validFile(role, file)) throw new Error(role === 'lrv' ? 'Choose one nonempty LRV file.' : 'Choose one nonempty MP4 file.');
    const epoch = this.transferEpoch;
    this.uploading = true;
    let version;
    try {
      version = await this._version();
      if (epoch !== this.transferEpoch) throw aborted();
      if (file.size > version.max_upload_bytes) throw new Error('This file exceeds the server upload limit.');
    } catch (error) { this.uploading = false; throw error; }
    return new Promise((resolve, reject) => {
      const xhr = this.createXHR(); this.xhr = xhr;
      let finished = false;
      let idleTimer;
      const finish = (status, error, value) => {
        if (finished) return; finished = true; this.xhr = null;
        this.cancelRequestSchedule(idleTimer);
        this._transfer({ role, status, loaded: status === 'complete' ? file.size : loaded, total: file.size });
        error ? reject(error) : resolve(value);
      };
      const activity = () => {
        this.cancelRequestSchedule(idleTimer);
        idleTimer = this.requestSchedule(() => {
          finish('failed', new Error('Upload stalled. Check your server connection and choose the file again.'));
          xhr.abort();
        }, this.requestTimeoutMs);
      };
      let loaded = 0;
      xhr.open('POST', '/api/uploads?role=' + encodeURIComponent(role) + '&name=' + encodeURIComponent(file.name));
      xhr.setRequestHeader('Content-Type', 'application/octet-stream');
      xhr.upload.onprogress = event => {
        activity();
        loaded = Math.max(loaded, Math.min(file.size, event.loaded));
        this._transfer({ role, status: 'uploading', loaded, total: file.size });
      };
      xhr.onload = () => {
        let result;
        try { result = JSON.parse(xhr.responseText); } catch { finish('failed', new Error('The server returned an unreadable upload response.')); return; }
        if (!result || typeof result !== 'object' || Array.isArray(result)) { finish('failed', new Error('The server returned an invalid uploaded file.')); return; }
        if (xhr.status !== 201) { finish('failed', new Error(result.error || 'Upload failed.')); return; }
        if (!validId(result.id) || result.role !== role || result.name !== file.name) { finish('failed', new Error('The server returned an invalid uploaded file.')); return; }
        const selected = { id: result.id, name: result.name, detail: 'Uploaded to this server' };
        if (this.job?.terminal) { this.job = null; this.cursor = 0; this.stage = 0; }
        this.files[role] = selected; this._save(); finish('complete', null, selected);
      };
      xhr.onerror = () => finish('failed', new Error('Upload failed. Check the server connection and choose the file again.'));
      xhr.onabort = () => finish('cancelled', aborted());
      xhr.ontimeout = () => finish('failed', new Error('Upload timed out. Choose the file again.'));
      xhr.onprogress = activity;
      this._transfer({ role, status: 'uploading', loaded: 0, total: file.size });
      if (epoch !== this.transferEpoch) { finish('cancelled', aborted()); return; }
      try { activity(); xhr.send(file); } catch (error) { finish('failed', error); }
    }).finally(() => { this.uploading = false; });
  }
  cancelTransfer() { this.transferEpoch++; this.xhr?.abort(); }
  async clearTelemetry() {
    if (this.uploading || (this.job && !this.job.terminal)) throw new Error('Wait for the current upload or recovery to finish.');
    if (this.files.lrv && this.job?.terminal) { this.job = null; this.cursor = 0; this.stage = 0; }
    delete this.files.lrv; this._save();
  }

  async reset() {
    if (this.uploading || this.xhr || (this.job && !this.job.terminal)) {
      throw new Error('Wait for the current upload or recovery to finish before starting the next video.');
    }
    // Clear persistence first: a failed reset must not resurrect the previous
    // job on reload while pretending the workspace was cleared successfully.
    try { this.storage?.removeItem(KEY); }
    catch { throw new Error('Could not clear the saved recovery. Enable browser storage for this site and try again.'); }
    this._clearTimer();
    this.files = {}; this.job = null; this.cursor = 0; this.stage = 0;
    this.connection = null; this.delay = 750;
  }

  async subscribeDrops(callback) {
    const listeners = [];
    for (const [name, type] of [['dragenter', 'enter'], ['dragover', 'over'], ['dragleave', 'leave'], ['drop', 'drop']]) {
      const handler = event => {
        if (!Array.from(event.dataTransfer?.types || []).includes('Files')) return;
        event.preventDefault();
        const files = type === 'drop' ? Array.from(event.dataTransfer.files || []) : [];
        callback({ type, position: { x: event.clientX, y: event.clientY },
          role: event.target?.closest?.('[data-drop-role]')?.dataset.dropRole,
          paths: files.map(file => file.name), files });
      };
      this.document.addEventListener(name, handler); listeners.push([name, handler]);
    }
    const cleanup = () => listeners.forEach(([name, handler]) => this.document.removeEventListener(name, handler));
    this.dropCleanup = cleanup; return cleanup;
  }

  async start(localId) {
    if (!validRequest(localId)) throw new Error('Invalid recovery identifier.');
    if (this.job && !this.job.terminal) throw new Error('A recovery is already active.');
    if (!this.files.reference || !this.files.damaged) throw new Error('Upload a healthy reference and damaged video first.');
    const previous = this.job;
    this.job = { localId, serverId: null, terminal: false, cancelRequested: false,
      payload: { reference_id: this.files.reference.id, damaged_id: this.files.damaged.id,
        lrv_id: this.files.lrv?.id || null, request_id: localId } };
    try { this._save(true); } catch (error) { this.job = previous; throw error; }
    this.cursor = 0; this.stage = 0; this.connection = null; this.delay = 750;
    this._clearTimer();
    await this._cycle(true);
  }
  async cancel() {
    const job = this.job;
    if (!job || job.terminal) return;
    job.cancelRequested = true; this._save();
    if (job.serverId) {
      try { await this._api('/api/jobs/' + job.serverId + '/cancel', { method: 'POST', body: '' }); }
      catch (error) { if (!uncertain(error)) throw error; this._connected(false); }
    }
    if (!this.inFlight) { this._clearTimer(); void this._cycle(false); }
  }
  _clearTimer() { if (this.timer !== null) this.cancelSchedule(this.timer); this.timer = null; }
  _later() {
    if (this.disposed || !this.job || this.job.terminal || this.timer !== null) return;
    this.timer = this.schedule(() => { this.timer = null; void this._cycle(false); }, this.delay);
  }
  _snapshot(value, job) {
    if (!value || value.version !== 1 || !validId(value.job_id) ||
        (job.serverId && value.job_id !== job.serverId) ||
        !['running', 'cancelling', ...TERMINAL].includes(value.status)) throw new APIError('Invalid server job state.', 422);
    return value;
  }
  _finish(snapshot) {
    const job = this.job;
    if (job.terminal) return;
    let event;
    if (snapshot.status === 'completed') {
      const result = snapshot.result;
      const url = '/api/jobs/' + job.serverId + '/result';
      if (!result || result.download_url !== url || typeof result.output_name !== 'string' ||
          !['duration_seconds', 'skipped_seconds', 'width', 'height'].every(key => Number.isFinite(result[key]) && result[key] >= 0) ||
          typeof result.frame_rate !== 'string' || typeof result.telemetry_included !== 'boolean') throw new APIError('Invalid server recovery result.', 422);
      event = { event: 'completed', result: { ...result, output: result.output_name, download_url: url } };
    } else if (snapshot.status === 'failed') event = { event: 'failed', code: snapshot.error?.code || 'recovery_failed', message: snapshot.error?.message || 'Recovery did not finish.' };
    else if (snapshot.status === 'interrupted') event = { event: 'interrupted', message: snapshot.error?.message || 'The server stopped during recovery. Start a new recovery.' };
    else event = { event: 'cancelled' };
    job.terminal = true; this._save(); this._clearTimer();
    this._emit(event); this._emit({ event: 'settled', diagnostics: '' });
  }
  async _cycle(initial) {
    if (this.inFlight || this.disposed || !this.job || this.job.terminal) return;
    this.inFlight = true;
    const job = this.job;
    try {
      let snapshot;
      if (!job.serverId) {
        snapshot = this._snapshot(await this._api('/api/jobs', { method: 'POST',
          headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(job.payload) }), job);
        if (this.job !== job || this.disposed) return;
        job.serverId = snapshot.job_id; this._save();
      }
      if (job.cancelRequested) await this._api('/api/jobs/' + job.serverId + '/cancel', { method: 'POST', body: '' });
      snapshot = this._snapshot(await this._api('/api/jobs/' + job.serverId), job);
      if (this.job !== job || this.disposed) return;
      let gapNoted = false;
      for (let page = 0; page < 8; page += 1) {
        const events = await this._api('/api/jobs/' + job.serverId + '/events?after=' + this.cursor);
        if (this.job !== job || this.disposed) return;
        if (events.version !== 1 || events.job_id !== job.serverId || !Array.isArray(events.events) || events.events.length > 64) throw new APIError('Invalid server event response.', 422);
        if (events.gap && !gapNoted) { gapNoted = true; this._emit({ event: 'history_gap', message: 'Earlier diagnostic history expired on the server. Current job state is restored.' }); }
        let advanced = false;
        for (const event of events.events) {
          if (!Number.isSafeInteger(event.sequence) || event.sequence <= this.cursor || event.version !== 1 || event.job_id !== job.serverId) throw new APIError('Invalid event sequence.', 422);
          this.cursor = event.sequence; advanced = true;
          if (event.event === 'diagnostic' && typeof event.text === 'string') this._emit({ event: 'diagnostic', text: event.text, sequence: event.sequence });
          else if (event.event === 'started') this._emit({ event: 'started' });
          else if (event.event === 'stage' && Number.isInteger(event.index) && event.index >= this.stage && event.index <= 7) {
            this.stage = event.index; this._emit({ event: 'stage', stage: event.stage, index: event.index, total: 7 });
          }
        }
        if (!advanced || this.cursor >= events.last_sequence) break;
      }
      if (snapshot.stage && snapshot.stage.index > this.stage) {
        this.stage = snapshot.stage.index; this._emit(snapshot.stage);
      }
      this._connected(true); this.delay = 750;
      if (TERMINAL.includes(snapshot.status)) this._finish(snapshot);
    } catch (error) {
      if (this.job !== job || this.disposed) return;
      if (!uncertain(error)) {
        if (error.status === 404 || error.status === 410) {
          this.files = {};
          this._finish({ status: 'failed', error: { code: 'missing_job', message: 'The saved job or uploaded inputs are no longer available on this server. Choose your input files again.' } });
          this.job = null; this._save(); return;
        }
        if (initial && !job.serverId) { this.job = null; this._save(); throw error; }
        this._finish({ status: 'failed', error: { code: 'server_request', message: error.message } });
      } else {
        this._connected(false); this.delay = Math.min(5000, this.delay * 2);
      }
    } finally { this.inFlight = false; this._later(); }
  }
  dispose() { this.disposed = true; this._clearTimer(); this.cancelTransfer(); this.dropCleanup?.(); }
}
