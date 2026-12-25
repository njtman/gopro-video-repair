use serde::{Deserialize, Serialize};
use std::fs;
use std::path::PathBuf;
use std::sync::{atomic::{AtomicBool, Ordering}, Arc, Mutex};
use std::time::Duration;
use tauri::{AppHandle, Manager};

const MACOS_SENTRY_DSN: Option<&str> = option_env!("GOPRO_SENTRY_MACOS_DSN");
const BACKEND_SENTRY_DSN: Option<&str> = option_env!("GOPRO_SENTRY_BACKEND_DSN");
const SETTINGS_FILE: &str = "reporting-preferences.json";
static REPORTING_ENABLED: AtomicBool = AtomicBool::new(false);

fn valid_dsn(dsn: Option<&str>) -> bool {
    dsn.is_some_and(|dsn| dsn.starts_with("https://") && dsn.parse::<sentry::types::Dsn>().is_ok())
}

fn configured() -> bool {
    macos_configured() || backend_configured()
}

fn macos_configured() -> bool {
    valid_dsn(MACOS_SENTRY_DSN)
}

fn backend_configured() -> bool {
    valid_dsn(BACKEND_SENTRY_DSN)
}

#[derive(Clone, Copy, Debug, Default, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Preferences {
    pub crash_reports: bool,
    #[serde(default)] pub usage_analytics: bool,
    #[serde(default)] pub consent_decided: bool,
    #[serde(default)] pub consent_version: u8,
}

#[derive(Serialize)]
pub(crate) struct Status {
    pub metadata: crate::metadata::ApplicationMetadata,
    pub configured: bool,
    #[serde(rename = "usageConfigured")] pub usage_configured: bool,
    #[serde(rename = "usageEnabled")] pub usage_enabled: bool,
    #[serde(rename = "consentDecided")] pub consent_decided: bool,
    #[serde(rename = "macosConfigured")]
    pub macos_configured: bool,
    #[serde(rename = "backendConfigured")]
    pub backend_configured: bool,
    pub preferences: Preferences,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub dsn: Option<&'static str>,
}

#[derive(Default)]
pub(crate) struct State {
    guard: Option<sentry::ClientInitGuard>,
    preferences: Preferences,
    workers: WorkerReports,
}

#[derive(Default)]
struct WorkerReports {
    enabled: bool,
    generation: u64,
    client: Option<Arc<sentry::Client>>,
}

impl WorkerReports {
    fn configure(&mut self, enabled: bool, client: Option<Arc<sentry::Client>>) {
        if self.enabled != enabled { self.generation += 1; }
        self.enabled = enabled;
        if let Some(old) = self.client.take() { old.close(Some(Duration::ZERO)); }
        self.client = client;
    }
    fn ticket(&self) -> Option<u64> {
        if self.enabled && self.client.is_some() { Some(self.generation) } else { None }
    }
    fn capture(&self, ticket: Option<u64>) {
        if ticket.is_none() || ticket != self.ticket() { return; }
        if let Some(client) = &self.client {
            client.capture_event(worker_event(sentry::protocol::Event::default()), None);
        }
    }
}

fn worker_event(event: sentry::protocol::Event<'static>) -> sentry::protocol::Event<'static> {
    // Reconstruct a fixed event: never forward worker errors, logs or paths.
    sentry::protocol::Event { event_id: event.event_id,
        message: Some("Recovery worker exited unexpectedly".into()),
        level: sentry::Level::Error, environment: event.environment, release: event.release,
        tags: [("component".into(), "python-worker".into())].into(),
        ..Default::default() }
}

fn worker_client(enabled: bool) -> Option<Arc<sentry::Client>> {
    if !enabled || !backend_configured() { return None; }
    let metadata = crate::metadata::application_metadata();
    Some(Arc::new(sentry::Client::from_config(sentry::ClientOptions::new()
        .dsn(BACKEND_SENTRY_DSN.unwrap()).environment(metadata.environment).release(metadata.release)
        .default_integrations(false).send_default_pii(false)
        .transport(crate::analytics::ConsentFactory { generation: crate::analytics::GENERATION.load(Ordering::Acquire) })
        .transport_channel_capacity(32).before_send(|event| Some(worker_event(event))))))
}

fn settings_path(app: &AppHandle) -> Result<PathBuf, String> {
    let directory = app.path().app_config_dir().map_err(|_| "Application settings are unavailable.".to_string())?;
    fs::create_dir_all(&directory).map_err(|_| "Application settings could not be saved.".to_string())?;
    Ok(directory.join(SETTINGS_FILE))
}

fn decode_preferences(bytes: &[u8]) -> Option<Preferences> {
    let legacy: serde_json::Value = serde_json::from_slice(bytes).ok()?;
    let mut preferences: Preferences = serde_json::from_value(legacy.clone()).ok()?;
    if legacy.get("consent_decided").is_none() { preferences.consent_decided = true; }
    Some(preferences)
}

fn load(app: &AppHandle) -> Preferences {
    settings_path(app).ok().and_then(|path| fs::read(path).ok())
        .and_then(|bytes| decode_preferences(&bytes)).unwrap_or_default()
}

fn save(app: &AppHandle, preferences: Preferences) -> Result<(), String> {
    let path = settings_path(app)?;
    let bytes = serde_json::to_vec(&preferences).map_err(|_| "Application settings could not be saved.".to_string())?;
    let temporary = path.with_extension("tmp");
    fs::write(&temporary, bytes).map_err(|_| "Application settings could not be saved.".to_string())?;
    fs::rename(temporary, path).map_err(|_| "Application settings could not be saved.".to_string())
}

fn retain_app_debug_image(debug_meta: &mut sentry::protocol::DebugMeta) {
    // Keep the app UUID and load address for symbolication without sending
    // install paths or an inventory of the other loaded libraries.
    let executable = env!("CARGO_PKG_NAME");
    debug_meta.images.retain_mut(|image| {
        let sentry::protocol::DebugImage::Symbolic(image) = image else { return false; };
        if std::path::Path::new(&image.name).file_name().and_then(|name| name.to_str()) != Some(executable) {
            return false;
        }
        image.name = executable.into();
        image.debug_file = None;
        true
    });
}

fn initialize(enabled: bool, usage_enabled: bool) -> Option<sentry::ClientInitGuard> {
    let generation = crate::analytics::GENERATION.fetch_add(1, Ordering::AcqRel) + 1;
    crate::analytics::ENABLED.store(usage_enabled, Ordering::Release);
    if !enabled && !usage_enabled {
        REPORTING_ENABLED.store(false, Ordering::Release);
        sentry::Hub::main().bind_client(None);
        sentry::Hub::current().bind_client(None);
        return None;
    }
    REPORTING_ENABLED.store(enabled, Ordering::Release);
    let Some(dsn) = MACOS_SENTRY_DSN else {
        sentry::Hub::main().bind_client(None);
        return None;
    };
    if !valid_dsn(Some(dsn)) {
        sentry::Hub::main().bind_client(None);
        return None;
    }
    REPORTING_ENABLED.store(enabled, Ordering::Release);
    let before_send = |mut event: sentry::protocol::Event<'static>| {
        if !REPORTING_ENABLED.load(Ordering::Acquire) { return None; }
        // Panic text, source paths, and local variables can include private
        // data. Keep symbols and line numbers for diagnosis, but no values,
        // source text, local paths, user context, or breadcrumbs.
        event.message = Some("Native application panic".into());
        for exception in event.exception.iter_mut() {
            exception.value = Some("Details removed for privacy".into());
            exception.raw_stacktrace = None;
            if let Some(stacktrace) = exception.stacktrace.as_mut() {
                for frame in &mut stacktrace.frames {
                    frame.filename = None;
                    frame.abs_path = None;
                    frame.module = None;
                    frame.package = None;
                    frame.pre_context.clear();
                    frame.context_line = None;
                    frame.post_context.clear();
                    frame.vars.clear();
                }
            }
        }
        event.threads.values.clear();
        event.stacktrace = None;
        event.user = None;
        event.request = None;
        event.server_name = None;
        event.breadcrumbs.values.clear();
        event.extra.clear();
        event.tags.clear();
        event.contexts.clear();
        event.transaction = None;
        retain_app_debug_image(event.debug_meta.to_mut());
        event.tags.insert("component".into(), "desktop-host".into());
        Some(event)
    };
    let metadata = crate::metadata::application_metadata();
    let guard = sentry::init(sentry::ClientOptions::new()
        .dsn(dsn)
        .environment(metadata.environment)
        .release(metadata.release)
        .send_default_pii(false)
        .default_integrations(false)
        .add_integration(sentry::integrations::panic::PanicIntegration::new())
        .add_integration(sentry::integrations::debug_images::DebugImagesIntegration::new())
        .transport(crate::analytics::ConsentFactory { generation })
        .transport_channel_capacity(32)
        .before_send_metric(crate::analytics::sanitize)
        .before_send(before_send));
    // Sentry's Hub is thread-local. Make the opted-in client the base for the
    // app's host and recovery worker threads as they are created.
    sentry::Hub::main().bind_client(sentry::Hub::current().client());
    Some(guard)
}

pub(crate) fn worker_ticket(state: &Mutex<State>) -> Option<u64> {
    state.lock().ok()?.workers.ticket()
}

pub(crate) fn capture_worker_crash(state: &Mutex<State>, ticket: Option<u64>) {
    // Serialize capture with preference updates; network requests already handed
    // to transport cannot be recalled, but revoked jobs never become eligible again.
    if let Ok(state) = state.lock() { state.workers.capture(ticket); }
}

pub(crate) fn crash_enabled() -> bool { REPORTING_ENABLED.load(Ordering::Acquire) }

pub(crate) fn restore(app: &AppHandle) {
    let mut preferences = load(app);
    preferences.crash_reports &= configured();
    preferences.usage_analytics &= macos_configured() && preferences.consent_version >= crate::analytics::consent_version();
    if let Some(state) = app.try_state::<Mutex<State>>() {
        let mut state = state.lock().unwrap();
        state.preferences = preferences;
        state.guard = initialize(preferences.crash_reports, preferences.usage_analytics);
        state.workers.configure(preferences.crash_reports, worker_client(preferences.crash_reports));
    }
}

fn snapshot(state: &State) -> Status {
    let preferences = state.preferences;
    let dsn = if preferences.crash_reports && macos_configured() { MACOS_SENTRY_DSN } else { None };
    Status { metadata: crate::metadata::application_metadata(), configured: configured(),
        usage_configured: macos_configured(), usage_enabled: preferences.usage_analytics,
        consent_decided: preferences.consent_version >= crate::analytics::consent_version(),
        macos_configured: macos_configured(),
        backend_configured: backend_configured(), preferences, dsn }
}
pub(crate) fn status(state: &Mutex<State>) -> Result<Status, String> {
    let state = state.lock().map_err(|_| "Application settings are unavailable.".to_string())?;
    Ok(snapshot(&state))
}
fn update(app: &AppHandle, state: &Mutex<State>, crash: Option<bool>, usage: Option<bool>) -> Result<Status, String> {
    if crash == Some(true) && !configured() || usage == Some(true) && !macos_configured() {
        return Err("Reporting is not configured in this build.".into());
    }
    let mut state = state.lock().map_err(|_| "Application settings are unavailable.".to_string())?;
    let mut preferences = state.preferences;
    if let Some(value) = crash { preferences.crash_reports = value; }
    if let Some(value) = usage { preferences.usage_analytics = value; preferences.consent_version = crate::analytics::consent_version(); }
    preferences.consent_decided = true;
    save(app, preferences)?;
    if state.preferences.usage_analytics != preferences.usage_analytics {
        crate::analytics::USAGE_GENERATION.fetch_add(1, Ordering::AcqRel);
    }
    // Invalidate SDK buffers before closing/replacing the old client. Existing
    // network requests cannot be recalled; no revoked batches are replayed later.
    crate::analytics::GENERATION.fetch_add(1, Ordering::AcqRel);
    if let Some(guard) = state.guard.take() { guard.close(Some(Duration::ZERO)); }
    state.preferences = preferences;
    state.guard = initialize(preferences.crash_reports, preferences.usage_analytics);
    state.workers.configure(preferences.crash_reports, worker_client(preferences.crash_reports));
    Ok(snapshot(&state))
}
pub(crate) fn set(app: &AppHandle, state: &Mutex<State>, enabled: bool) -> Result<Status, String> {
    update(app, state, Some(enabled), None)
}
pub(crate) fn set_usage(app: &AppHandle, state: &Mutex<State>, enabled: bool) -> Result<Status, String> {
    update(app, state, None, Some(enabled))
}
pub(crate) fn set_consent(app: &AppHandle, state: &Mutex<State>, enabled: bool) -> Result<Status, String> {
    update(app, state, Some(enabled && configured()), Some(enabled && macos_configured()))
}

#[cfg(test)]
mod consent_tests {
    use super::*;

    #[test]
    fn debug_images_keep_only_app_addresses_and_identifier() {
        let executable = env!("CARGO_PKG_NAME");
        let mut debug_meta: sentry::protocol::DebugMeta = serde_json::from_value(serde_json::json!({
            "images": [
                {"type": "symbolic", "name": format!("/Users/Private/GoPro.app/Contents/MacOS/{executable}"),
                 "debug_file": "/Users/Private/app.dSYM", "id": "cf18970d-3aae-3bd9-981c-26c8f03c9d75",
                 "image_addr": "0x100010000", "image_size": 65536},
                {"type": "symbolic", "name": "/Users/Private/other.dylib",
                 "id": "7f37970d-3aae-3bd9-981c-26c8f03c9d75",
                 "image_addr": "0x180010000", "image_size": 8192}
            ]
        })).unwrap();
        retain_app_debug_image(&mut debug_meta);
        let value = serde_json::to_value(&debug_meta).unwrap();
        assert_eq!(debug_meta.images.len(), 1);
        assert_eq!(value["images"][0]["name"], executable);
        assert_eq!(value["images"][0]["image_addr"], "0x100010000");
        assert_eq!(value["images"][0]["id"], "cf18970d-3aae-3bd9-981c-26c8f03c9d75");
        assert!(!value.to_string().contains("/Users/Private"));
    }

    #[test]
    fn paused_worker_revocation_and_reenable_do_not_replay_reports() {
        #[derive(Default)]
        struct Sink(Mutex<Vec<sentry::Envelope>>);
        impl sentry::Transport for Sink {
            fn send_envelope(&self, event: sentry::Envelope) { self.0.lock().unwrap().push(event); }
        }
        let sink = Arc::new(Sink::default());
        let client = || Arc::new(sentry::Client::from_config(sentry::ClientOptions::new()
            .dsn("https://public@example.invalid/1").default_integrations(false)
            .environment("beta").release("consent-test")
            .transport(sink.clone()).before_send(|event| Some(worker_event(event)))));
        let reports = Arc::new(Mutex::new(WorkerReports::default()));
        for (initial, changes, expected) in [(true, vec![false], 0), (true, vec![], 1),
                (true, vec![false, true], 1), (false, vec![true], 1), (true, vec![], 2),
                (true, vec![true], 3)] {
            reports.lock().unwrap().configure(initial, if initial { Some(client()) } else { None });
            let ticket = reports.lock().unwrap().ticket();
            let (release, paused) = std::sync::mpsc::channel();
            let worker_reports = reports.clone();
            let worker = std::thread::spawn(move || {
                paused.recv().unwrap();
                worker_reports.lock().unwrap().capture(ticket);
            });
            for enabled in changes {
                reports.lock().unwrap().configure(enabled, if enabled { Some(client()) } else { None });
            }
            release.send(()).unwrap(); worker.join().unwrap();
            assert_eq!(sink.0.lock().unwrap().len(), expected);
        }
        for envelope in sink.0.lock().unwrap().iter() {
            for item in envelope.items() {
                if let sentry::protocol::EnvelopeItem::Event(event) = item {
                    assert_eq!(event.tags["component"], "python-worker");
                    assert_eq!(event.environment.as_deref(), Some("beta"));
                    assert_eq!(event.release.as_deref(), Some("consent-test"));
                    assert!(event.exception.is_empty() && event.extra.is_empty() && event.user.is_none());
                }
            }
        }
    }
    #[test]
    fn crash_only_and_unversioned_preferences_prompt_for_reporting_once() {
        for text in [r#"{"crash_reports":true}"#,
                     r#"{"crash_reports":false,"usage_analytics":false,"consent_decided":true}"#,
                     r#"{"crash_reports":true,"usage_analytics":true,"consent_decided":true,"consent_version":1}"#] {
            let preferences=decode_preferences(text.as_bytes()).unwrap();
            let status=snapshot(&State {preferences,..State::default()});
            assert!(!status.consent_decided);
            let answered=Preferences {consent_version:crate::analytics::consent_version(),..preferences};
            let restored=decode_preferences(&serde_json::to_vec(&answered).unwrap()).unwrap();
            let status=snapshot(&State {preferences:restored,..State::default()});
            assert!(status.consent_decided);
            assert_eq!(status.preferences.crash_reports,preferences.crash_reports);
        }
        assert!(!snapshot(&State::default()).consent_decided);
    }
    #[test]
    fn older_preferences_do_not_enable_usage_collection() {
        let legacy: Preferences = serde_json::from_str(r#"{"crash_reports":true}"#).unwrap();
        assert!(legacy.crash_reports);assert!(!legacy.usage_analytics);
        let fresh=Preferences::default();assert!(!fresh.crash_reports && !fresh.usage_analytics && !fresh.consent_decided);
    }
}
