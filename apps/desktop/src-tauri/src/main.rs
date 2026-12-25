#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod batch;
mod native;
mod reporting;
mod metadata;
mod analytics;
mod worker;

use batch::{BatchInput, SelectedHandle};
use native::{physical_drop_position, valid_role, SelectedFile, Session};
use serde_json::{json, Value};
use std::path::PathBuf;
use std::sync::Mutex;
use std::time::Instant;
use tauri::{Emitter, Manager};
use tauri_plugin_dialog::DialogExt;
use worker::{Outcome, WorkerRequest, WorkerTools};

#[tauri::command]
fn project_links() -> Result<Value, String> {
    serde_json::from_str(include_str!("../../../ui/project-links.json"))
        .map_err(|_| "Project links are unavailable.".to_string())
}

#[tauri::command]
async fn open_project_link(kind: String) -> Result<(), String> {
    let links = project_links()?;
    let url = links.get(kind).and_then(Value::as_str)
        .filter(|url| url.starts_with("https://"))
        .ok_or_else(|| "Unknown project link.".to_string())?.to_owned();
    // The webview can select a bundled link, but cannot supply a destination.
    tauri::async_runtime::spawn_blocking(move || {
        let status = std::process::Command::new("/usr/bin/open").arg(url).status();
        match status {
            Ok(status) if status.success() => Ok(()),
            _ => Err("Could not open the link.".into()),
        }
    }).await.map_err(|error| error.to_string())?
}

#[tauri::command]
async fn acknowledgments(app: tauri::AppHandle) -> Result<String, String> {
    let path = app.path().resource_dir().map_err(|error| error.to_string())?
        .join("recovery/notices/ACKNOWLEDGMENTS.txt");
    // A fixed bundled document; the frontend cannot request arbitrary files.
    tauri::async_runtime::spawn_blocking(move || std::fs::read_to_string(path)
        .map_err(|_| "Bundled acknowledgments could not be read. Reinstall the app.".to_string()))
        .await.map_err(|error| error.to_string())?
}

#[tauri::command]
async fn choose_file(app: tauri::AppHandle, role: String) -> Result<Option<SelectedFile>, String> {
    if !valid_role(&role) { return Err("Unknown file selection.".into()); }
    tauri::async_runtime::spawn_blocking(move || {
        if app.state::<Mutex<Session>>().lock().unwrap().busy() { return Err("Wait for recovery to finish before changing files.".into()); }
        let dialog = app.dialog().file();
        let selected = if role == "output" { dialog.blocking_pick_folder() }
        else if role == "lrv" { dialog.add_filter("Matching GoPro proxy", &["LRV", "lrv"]).blocking_pick_file() }
        else { dialog.add_filter("GoPro video", &["MP4", "mp4"]).blocking_pick_file() };
        let Some(selected) = selected else { return Ok(None) };
        let path = selected.into_path().map_err(|error| error.to_string())?;
        app.state::<Mutex<Session>>().lock().unwrap().select(&role, &path).map(Some)
    }).await.map_err(|error| error.to_string())?
}

#[tauri::command]
async fn choose_dropped_file(app: tauri::AppHandle, role: String, paths: Vec<PathBuf>) -> Result<SelectedFile, String> {
    tauri::async_runtime::spawn_blocking(move || {
        app.state::<Mutex<Session>>().lock().unwrap().select_drop(&role, &paths, Instant::now())
    }).await.map_err(|error| error.to_string())?
}

#[tauri::command]
async fn choose_batch_files(app: tauri::AppHandle, role: String) -> Result<Vec<SelectedHandle>, String> {
    if !valid_role(&role) { return Err("Unknown batch file selection.".into()); }
    tauri::async_runtime::spawn_blocking(move || {
        if app.state::<Mutex<Session>>().lock().unwrap().busy() { return Err("Wait for recovery to finish before changing files.".into()); }
        let dialog = app.dialog().file();
        let selected = if role == "output" { dialog.blocking_pick_folder().map(|path| vec![path]) }
        else if role == "lrv" { dialog.add_filter("Matching GoPro proxies", &["LRV", "lrv"]).blocking_pick_files() }
        else { dialog.add_filter("GoPro videos", &["MP4", "mp4"]).blocking_pick_files() };
        let Some(selected) = selected else { return Ok(Vec::new()) };
        let paths = selected.into_iter().map(|path| path.into_path().map_err(|error| error.to_string())).collect::<Result<Vec<_>, _>>()?;
        let binding = app.state::<Mutex<Session>>(); let mut state = binding.lock().unwrap();
        if state.busy() { return Err("Wait for recovery to finish before changing files.".into()); }
        state.batches.select(&role, &paths)
    }).await.map_err(|error| error.to_string())?
}

#[tauri::command]
async fn choose_batch_dropped(app: tauri::AppHandle, role: String, paths: Vec<PathBuf>) -> Result<Vec<SelectedHandle>, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let binding = app.state::<Mutex<Session>>(); let mut state = binding.lock().unwrap();
        state.accept_drop(&paths, Instant::now(), if role == "output" { 1 } else { batch::MAX_CLIPS })?;
        state.batches.select(&role, &paths)
    }).await.map_err(|error| error.to_string())?
}

fn forward_drop(window: &tauri::Window, event: &tauri::DragDropEvent) {
    let position = |point: &tauri::PhysicalPosition<f64>| {
        let (x, y) = physical_drop_position(point.x, point.y, window.scale_factor().unwrap_or(1.0));
        json!({"x":x,"y":y})
    };
    let binding = window.app_handle().state::<Mutex<Session>>(); let mut state = binding.lock().unwrap();
    let payload = match event {
        tauri::DragDropEvent::Enter { position: point, .. } => { state.dropped = None; json!({"type":"enter","position":position(point)}) }
        tauri::DragDropEvent::Over { position: point } => json!({"type":"over","position":position(point)}),
        tauri::DragDropEvent::Drop { paths, position: point } => {
            state.grant_drop(paths, Instant::now());
            let visible: Vec<_> = paths.iter().take(batch::MAX_CLIPS + 1).collect();
            json!({"type":"drop","paths":visible,"position":position(point)})
        }
        tauri::DragDropEvent::Leave => json!({"type":"leave"}),
        _ => return,
    };
    drop(state); let _ = window.emit("recovery-drop", payload);
}

#[tauri::command]
fn clear_lrv(state: tauri::State<'_, Mutex<Session>>) -> Result<(), String> {
    let mut state = state.lock().unwrap();
    if state.busy() { return Err("Recovery is already running.".into()); }
    state.lrv = None; Ok(())
}

fn appearance_theme(appearance: &str) -> Result<Option<tauri::Theme>, String> {
    match appearance { "system" => Ok(None), "light" => Ok(Some(tauri::Theme::Light)),
        "dark" => Ok(Some(tauri::Theme::Dark)), _ => Err("Choose system, light, or dark appearance.".into()) }
}

#[tauri::command]
fn set_appearance(window: tauri::Window, appearance: String) -> Result<(), String> {
    window.set_theme(appearance_theme(&appearance)?).map_err(|error| error.to_string())
}

#[tauri::command]
fn reporting_status(state: tauri::State<'_, Mutex<reporting::State>>) -> Result<reporting::Status, String> {
    reporting::status(&state)
}

#[tauri::command]
fn set_crash_reporting(app: tauri::AppHandle, state: tauri::State<'_, Mutex<reporting::State>>, enabled: bool) -> Result<reporting::Status, String> {
    reporting::set(&app, &state, enabled)
}

#[tauri::command]
fn set_usage_analytics(app: tauri::AppHandle, state: tauri::State<'_, Mutex<reporting::State>>, enabled: bool) -> Result<reporting::Status, String> {
    reporting::set_usage(&app, &state, enabled)
}
#[tauri::command]
fn set_reporting_consent(app: tauri::AppHandle, state: tauri::State<'_, Mutex<reporting::State>>, enabled: bool) -> Result<reporting::Status, String> {
    reporting::set_consent(&app, &state, enabled)
}
#[tauri::command]
fn track_usage(event: Value) -> Result<(), String> {
    if !analytics::permitted("gopro.usage", &event) || event.get("action").is_none() { return Err("Invalid usage event.".into()); }
    analytics::record("gopro.usage", event); Ok(())
}

#[tauri::command]
fn cancel_recovery(state: tauri::State<'_, Mutex<Session>>) -> Result<(), String> {
    let mut state = state.lock().unwrap();
    if state.batches.active.is_some() { return Err("Use the active batch cancellation controls.".into()); }
    state.cancelling = true; Ok(())
}

fn tools(app: &tauri::AppHandle) -> Result<WorkerTools, String> {
    let root = app.path().resource_dir().map_err(|error| error.to_string())?.join("recovery");
    Ok(WorkerTools { python:root.join("python/bin/python3"), worker:root.join("engine/worker.py"),
        ffmpeg:root.join("ffmpeg/bin/ffmpeg"), ffprobe:root.join("ffmpeg/bin/ffprobe") })
}

fn execute(app: tauri::AppHandle, tools: WorkerTools, request: WorkerRequest, context: Option<(String, String)>) -> Outcome {
    let crash_ticket = reporting::worker_ticket(&app.state::<Mutex<reporting::State>>());
    let reporting_app = app.clone();
    let usage_started = analytics::ENABLED.load(std::sync::atomic::Ordering::Acquire);
    let usage_generation = analytics::USAGE_GENERATION.load(std::sync::atomic::Ordering::Acquire);
    let started = Instant::now();
    let stage = std::sync::Arc::new(std::sync::atomic::AtomicU8::new(0));
    let event_stage = stage.clone();
    let telemetry = request.lrv.is_some();
    let mode = context.as_ref().and_then(|(id,_)| app.state::<Mutex<Session>>().lock().ok()
        .and_then(|state| state.batches.snapshot(id).ok()))
        .and_then(|snapshot| snapshot["clips"].as_array().map(|clips| clips.len()))
        .map(|count| if count > 1 { "batch" } else { "single" }).unwrap_or("single");
    if usage_started { analytics::record("gopro.recovery", json!({"outcome":"started","mode":mode,"telemetry":telemetry,"stage":"preparing"})); }
    let pid_app = app.clone(); let pid_job = request.job_id.clone();
    let cancel_app = app.clone(); let cancel_job = request.job_id.clone();
    let outcome = worker::run(tools, request,
        move |pid| { let binding = pid_app.state::<Mutex<Session>>(); let mut state = binding.lock().unwrap();
            if state.running_job.as_ref() == Some(&pid_job) { state.active = Some(pid); } },
        move || { let binding = cancel_app.state::<Mutex<Session>>(); let state = binding.lock().unwrap();
            state.running_job.as_ref() != Some(&cancel_job) || state.cancelling || state.closing },
        move |mut event| {
            if event["event"] == "stage" { event_stage.store(event["index"].as_u64().unwrap_or(0) as u8, std::sync::atomic::Ordering::Release); }
            if let Some((batch_id, client_id)) = &context {
                if event["event"] == "stage" {
                    let binding = app.state::<Mutex<Session>>(); let mut state = binding.lock().unwrap();
                    state.batches.stage(batch_id, event["job_id"].as_str().unwrap_or(""), &event);
                }
                event["batch_id"] = json!(batch_id); event["client_id"] = json!(client_id);
            }
            let _ = app.emit("recovery-event", event);
        });
    if outcome.worker_crashed {
        reporting::capture_worker_crash(&reporting_app.state::<Mutex<reporting::State>>(), crash_ticket);
    }
    if usage_started && usage_generation == analytics::USAGE_GENERATION.load(std::sync::atomic::Ordering::Acquire) {
        analytics::record("gopro.recovery", json!({"outcome":outcome.status,"mode":mode,"telemetry":telemetry,
            "duration_bucket":analytics::duration_bucket(started.elapsed()),
            "stage":match stage.load(std::sync::atomic::Ordering::Acquire) { 1..=7 => stage.load(std::sync::atomic::Ordering::Acquire).to_string(), _ => "preparing".into() }}));
        if outcome.status == "completed" {
            analytics::record("gopro.videos.repaired", json!({"mode":mode,"telemetry":telemetry}));
        }
    }
    outcome
}

fn finish_events(app: &tauri::AppHandle, job_id: &str, outcome: &Outcome, context: Option<(&str, &str)>) {
    let mut terminal = json!({"version":1,"job_id":job_id,"event":outcome.status});
    if let Some(result) = &outcome.result { terminal["result"] = result.clone(); }
    if let Some(error) = &outcome.error {
        terminal["code"] = error["code"].clone(); terminal["message"] = error["message"].clone();
    }
    if let Some((batch_id, client_id)) = context { terminal["batch_id"] = json!(batch_id); terminal["client_id"] = json!(client_id); }
    let _ = app.emit("recovery-event", terminal);
    let mut settled = json!({"version":1,"job_id":job_id,"event":"settled","exit_code":outcome.exit_code,"diagnostics":outcome.diagnostics});
    if let Some((batch_id, client_id)) = context { settled["batch_id"] = json!(batch_id); settled["client_id"] = json!(client_id); }
    let _ = app.emit("recovery-event", settled);
}

#[tauri::command]
fn start_recovery(app: tauri::AppHandle, job_id: String) -> Result<String, String> {
    if !batch::valid_client_id(&job_id) { return Err("Invalid job identifier.".into()); }
    let tools = tools(&app)?;
    let binding = app.state::<Mutex<Session>>(); let mut state = binding.lock().unwrap();
    if state.busy() { return Err("A recovery is already running.".into()); }
    let reference = state.reference.clone().ok_or("Choose a healthy reference.")?;
    let damaged = state.damaged.clone().ok_or("Choose damaged footage.")?;
    let folder = state.output.as_ref().ok_or("Choose an output folder.")?;
    let stem = damaged.file_stem().ok_or("Invalid damaged filename.")?.to_string_lossy();
    let output = folder.join(format!("{stem}-fixed.MP4")); let returned = output.to_string_lossy().into_owned();
    let request = WorkerRequest { version:1, job_id:job_id.clone(), reference, damaged, output, lrv:state.lrv.clone() };
    state.dropped = None; state.running_job = Some(job_id.clone()); state.cancelling = false; drop(state);
    std::thread::spawn(move || {
        let outcome = execute(app.clone(), tools, request, None);
        let closing = { let binding = app.state::<Mutex<Session>>(); let mut state = binding.lock().unwrap();
            state.active = None; state.running_job = None; state.closing };
        finish_events(&app, &job_id, &outcome, None);
        if closing { app.exit(0); }
    });
    Ok(returned)
}

#[tauri::command]
fn start_batch(app: tauri::AppHandle, request: BatchInput) -> Result<Value, String> {
    let tools = tools(&app)?;
    let binding = app.state::<Mutex<Session>>(); let mut state = binding.lock().unwrap();
    if state.running_job.is_some() && state.batches.active.is_none() { return Err("A single recovery is already running.".into()); }
    let (snapshot, started) = state.batches.start(request)?;
    if !started { return Ok(snapshot); }
    let id = snapshot["id"].as_str().unwrap().to_owned(); state.dropped = None; drop(state);
    std::thread::spawn(move || loop {
        let clip = {
            let binding = app.state::<Mutex<Session>>(); let mut state = binding.lock().unwrap();
            if state.batches.active.as_ref() != Some(&id) {
                let closing = state.closing; drop(state); if closing { app.exit(0); } return;
            }
            match state.batches.next(&id) {
                Some(clip) => { state.running_job = Some(clip.job_id.clone()); state.cancelling = false; clip }
                None => { let closing = state.closing; drop(state); if closing { app.exit(0); } return; }
            }
        };
        let outcome = execute(app.clone(), tools.clone(), clip.plan.clone(), Some((id.clone(), clip.client_id.clone())));
        {
            let binding = app.state::<Mutex<Session>>(); let mut state = binding.lock().unwrap();
            state.active = None; state.running_job = None;
            state.batches.settle(&id, &clip.job_id, &outcome);
        }
        finish_events(&app, &clip.job_id, &outcome, Some((&id, &clip.client_id)));
    });
    Ok(snapshot)
}

#[tauri::command]
fn get_batch(state: tauri::State<'_, Mutex<Session>>, id: String) -> Result<Value, String> {
    state.lock().unwrap().batches.snapshot(&id)
}
#[tauri::command]
fn cancel_batch_current(state: tauri::State<'_, Mutex<Session>>, id: String, job_id: String) -> Result<Value, String> {
    let mut state = state.lock().unwrap();
    if state.batches.cancel_current(&id, &job_id)? { state.cancelling = true; }
    state.batches.snapshot(&id)
}
#[tauri::command]
fn stop_batch(state: tauri::State<'_, Mutex<Session>>, id: String) -> Result<Value, String> {
    let mut state = state.lock().unwrap();
    if state.batches.stop(&id)? { state.cancelling = true; }
    state.batches.snapshot(&id)
}

fn cancel_before_exit(app: &tauri::AppHandle) -> bool {
    let binding = app.state::<Mutex<Session>>(); let mut state = binding.lock().unwrap();
    if let Some(id) = state.batches.active.clone() {
        let _ = state.batches.stop(&id); state.closing = true; state.cancelling = true; true
    } else if state.running_job.is_some() {
        state.closing = true; state.cancelling = true; true
    } else { false }
}

fn main() {
    tauri::Builder::default().plugin(tauri_plugin_dialog::init()).manage(Mutex::new(Session::default()))
        .manage(Mutex::new(reporting::State::default()))
        .invoke_handler(tauri::generate_handler![choose_file, choose_dropped_file, clear_lrv, start_recovery,
            cancel_recovery, choose_batch_files, choose_batch_dropped, start_batch, get_batch,
            cancel_batch_current, stop_batch, set_appearance, acknowledgments, project_links, open_project_link, reporting_status,
            set_crash_reporting, set_usage_analytics, set_reporting_consent, track_usage])
        .setup(|app| {
            reporting::restore(app.handle());
            #[cfg(feature = "reporting-smoke")]
            match std::env::args().nth(1).as_deref() {
                Some("--reporting-check-native") => {
                    let _ = std::thread::spawn(reporting_check_panic).join();
                    std::process::exit(1);
                }
                Some("--reporting-check-webkit") => {
                    if let Some(window) = app.get_webview_window("main") {
                        window.open_devtools();
                    }
                }
                _ => {}
            }
            Ok(())
        })
        .on_window_event(|window, event| {
            if let tauri::WindowEvent::DragDrop(event) = event { forward_drop(window, event); }
            if let tauri::WindowEvent::CloseRequested { api, .. } = event {
                if cancel_before_exit(window.app_handle()) { api.prevent_close(); }
            }
        })
        .build(tauri::generate_context!()).expect("could not build recovery app")
        .run(|app, event| {
            if let tauri::RunEvent::ExitRequested { api, .. } = event {
                if cancel_before_exit(app) { api.prevent_exit(); }
            }
        });
}

#[cfg(feature = "reporting-smoke")]
#[inline(never)]
fn reporting_check_panic() {
    panic!("Synthetic native reporting check");
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn appearance_is_window_scoped_and_validated() {
        assert_eq!(appearance_theme("system").unwrap(), None);
        assert_eq!(appearance_theme("light").unwrap(), Some(tauri::Theme::Light));
        assert_eq!(appearance_theme("dark").unwrap(), Some(tauri::Theme::Dark));
        assert!(appearance_theme("unknown").is_err());
    }
}
