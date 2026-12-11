// Only this adapter knows about Tauri. The UI uses the same small interface a
// future web adapter can implement with upload IDs, HTTP and job events.
const tauri = window.__TAURI__;

export const adapter = {
  available: Boolean(tauri),
  acknowledgments: () => tauri.core.invoke('acknowledgments'),
  projectLinks: () => tauri.core.invoke('project_links'),
  openProjectLink: kind => tauri.core.invoke('open_project_link', { kind }),
  reportingStatus: () => tauri.core.invoke('reporting_status'),
  setCrashReporting: enabled => tauri.core.invoke('set_crash_reporting', { enabled }),
  setUsageAnalytics: enabled => tauri.core.invoke('set_usage_analytics', { enabled }),
  setReportingConsent: enabled => tauri.core.invoke('set_reporting_consent', { enabled }),
  trackUsage: event => tauri.core.invoke('track_usage', { event }),
  choose: role => tauri.core.invoke('choose_file', { role }),
  chooseDropped: (role, paths) => tauri.core.invoke('choose_dropped_file', { role, paths }),
  chooseBatch: role => tauri.core.invoke('choose_batch_files', { role }),
  chooseBatchDropped: (role, paths) => tauri.core.invoke('choose_batch_dropped', { role, paths }),
  startBatch: request => tauri.core.invoke('start_batch', { request }),
  getBatch: id => tauri.core.invoke('get_batch', { id }),
  cancelBatchCurrent: (id, jobId) => tauri.core.invoke('cancel_batch_current', { id, jobId }),
  stopBatch: id => tauri.core.invoke('stop_batch', { id }),
  clearTelemetry: () => tauri.core.invoke('clear_lrv'),
  start: jobId => tauri.core.invoke('start_recovery', { jobId }),
  cancel: () => tauri.core.invoke('cancel_recovery'),
  subscribe: callback => tauri.event.listen('recovery-event', event => callback(event.payload)),
  subscribeDrops: callback => tauri.event.listen('recovery-drop', event => {
    const payload = event.payload;
    // Native positions are physical pixels; elementFromPoint and DOM bounds
    // use CSS viewport pixels, including on Retina displays.
    const scale = window.devicePixelRatio || 1;
    callback({ ...payload, position: payload.position ? {
      x: payload.position.x / scale, y: payload.position.y / scale,
    } : undefined });
  }),
};
