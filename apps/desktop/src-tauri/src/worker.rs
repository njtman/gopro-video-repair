use crate::native::stream_diagnostics;
use serde::Serialize;
use serde_json::{json, Value};
use std::fs;
use std::io::{BufRead, BufReader, Read, Write};
use std::os::unix::process::CommandExt;
use std::os::unix::fs::DirBuilderExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::{Arc, Mutex, atomic::{AtomicBool, Ordering}};
use std::time::{Duration, Instant};

#[derive(Clone)]
pub(crate) struct WorkerTools {
    pub python: PathBuf,
    pub worker: PathBuf,
    pub ffmpeg: PathBuf,
    pub ffprobe: PathBuf,
}

#[derive(Clone, Serialize)]
pub(crate) struct WorkerRequest {
    pub version: u8,
    pub job_id: String,
    pub reference: PathBuf,
    pub damaged: PathBuf,
    pub lrv: Option<PathBuf>,
    pub output: PathBuf,
}

pub(crate) struct Outcome {
    pub status: String,
    pub result: Option<Value>,
    pub error: Option<Value>,
    pub diagnostics: String,
    pub exit_code: Option<i32>,
    pub cleanup_failed: bool,
    pub worker_crashed: bool,
}

impl Outcome {
    pub fn failed(code: &str, message: impl Into<String>) -> Self {
        Self { status: "failed".into(), result: None,
            error: Some(json!({"code":code,"message":message.into()})), diagnostics: String::new(),
            exit_code: None, cleanup_failed: false, worker_crashed: false }
    }
    pub fn cancelled() -> Self {
        Self { status: "cancelled".into(), result: None, error: None,
            diagnostics: String::new(), exit_code: None, cleanup_failed: false, worker_crashed: false }
    }
}

pub(crate) fn identifier() -> Result<String, String> {
    let mut bytes = [0u8; 16];
    fs::File::open("/dev/urandom").and_then(|mut file| file.read_exact(&mut bytes))
        .map_err(|error| format!("Could not allocate a recovery identifier: {error}"))?;
    Ok(bytes.iter().map(|byte| format!("{byte:02x}")).collect())
}

pub(crate) fn signal_group(pid: u32, signal: i32) -> Result<(), String> {
    if unsafe { libc::kill(-(pid as i32), signal) } == 0 { return Ok(()); }
    let error = std::io::Error::last_os_error();
    if error.raw_os_error() == Some(libc::ESRCH) { Ok(()) } else { Err(error.to_string()) }
}

fn valid_frame_rate(value: &str) -> bool {
    value.split_once('/').is_some_and(|(numerator, denominator)| {
        [numerator, denominator].iter().all(|part|
            part.as_bytes().first().is_some_and(|first| (b'1'..=b'9').contains(first)) &&
            part.bytes().all(|byte| byte.is_ascii_digit()))
    })
}

fn valid_stage(event: &Value) -> bool {
    const STAGES: [&str; 7] = ["reading_reference", "recovering_video", "recovering_audio",
        "checking_video", "wrapping_video", "muxing_output", "validating_output"];
    match event["index"].as_u64() {
        Some(index @ 1..=7) => event["total"].as_u64() == Some(7) &&
            event["stage"].as_str() == Some(STAGES[index as usize - 1]),
        _ => false,
    }
}

fn valid_result(result: &Value, output: &PathBuf) -> bool {
    result["output"].as_str() == output.to_str() &&
    ["duration_seconds", "container_duration_seconds", "skipped_seconds"].iter()
        .all(|key| result[*key].as_f64().is_some_and(|value| value.is_finite() && value >= 0.0)) &&
    result["duration_seconds"].as_f64().is_some_and(|value| value > 0.0) &&
    result["width"].as_u64().is_some_and(|value| value > 0) &&
    result["height"].as_u64().is_some_and(|value| value > 0) &&
    result["frame_rate"].as_str().is_some_and(valid_frame_rate) &&
    result["telemetry_included"].is_boolean()
}

fn publish_no_replace(source: &Path, target: &Path) -> std::io::Result<()> {
    #[cfg(target_os = "macos")]
    {
        use std::ffi::CString;
        use std::os::unix::ffi::OsStrExt;
        let source = CString::new(source.as_os_str().as_bytes())
            .map_err(|_| std::io::Error::new(std::io::ErrorKind::InvalidInput, "Invalid source path"))?;
        let target = CString::new(target.as_os_str().as_bytes())
            .map_err(|_| std::io::Error::new(std::io::ErrorKind::InvalidInput, "Invalid output path"))?;
        // Apple's SDK declares this API since macOS10.12 (below our target).
        // RENAME_EXCL atomically refuses any existing destination. ENOTSUP is
        // propagated for unsupported volumes: ordinary rename could overwrite.
        if unsafe { libc::renamex_np(source.as_ptr(), target.as_ptr(), libc::RENAME_EXCL) } == 0 {
            Ok(())
        } else { Err(std::io::Error::last_os_error()) }
    }
    #[cfg(not(target_os = "macos"))]
    {
        fs::hard_link(source, target)
    }
}

/// Supervise one worker. A private, exclusively created workspace makes every
/// intermediate ours to remove, including after forceful cancellation. Only a
/// validated result is published into the user folder, without overwrite.
pub(crate) fn run(
    tools: WorkerTools, request: WorkerRequest,
    on_pid: impl Fn(u32),
    cancelled: impl Fn() -> bool + Send + Sync + 'static,
    emit: impl Fn(Value) + Send + Sync + 'static,
) -> Outcome {
    if cancelled() { return Outcome::cancelled(); }
    if fs::symlink_metadata(&request.output).is_ok() {
        return Outcome::failed("output_exists", "A recovered output already exists. It will not be replaced.");
    }
    let Some(folder) = request.output.parent() else { return Outcome::failed("output_folder", "Choose an output folder."); };
    // Python resolves paths before reporting its result. In particular, macOS
    // /var and /tmp aliases resolve under /private; stage using that same path.
    let folder = match folder.canonicalize() {
        Ok(folder) => folder,
        Err(error) => return Outcome::failed("output_folder", format!("Could not access the output folder: {error}")),
    };
    let name = match identifier() { Ok(value) => value, Err(error) => return Outcome::failed("worker_start", error) };
    let workspace = folder.join(format!(".recover-gopro-desktop-{name}"));
    if let Err(error) = fs::DirBuilder::new().mode(0o700).create(&workspace) {
        return Outcome::failed("working_space", format!("Could not create temporary working space: {error}"));
    }
    let mut staged = request.clone();
    staged.output = workspace.join("recovered.MP4");
    let mut outcome = run_staged(tools, staged.clone(), on_pid, cancelled, emit);
    if outcome.status == "completed" {
        match publish_no_replace(&staged.output, &request.output) {
            Ok(()) => { if let Some(result) = outcome.result.as_mut() { result["output"] = json!(request.output); } }
            Err(error) => {
                outcome.status = "failed".into(); outcome.result = None;
                outcome.error = Some(json!({"code":"publish_failed","message":format!("Could not save the recovered video without replacing another file: {error}")}));
            }
        }
    }
    if let Err(error) = fs::remove_dir_all(&workspace) {
        outcome.cleanup_failed = true;
        // An already validated/published output remains completed. Tell the
        // supervisor to stop the remaining queue until cleanup is resolved.
        outcome.error = Some(json!({"code":"cleanup_failed","message":format!("Could not remove temporary working files. Remaining clips were stopped: {error}")}));
        if outcome.status != "completed" { outcome.status = "failed".into(); }
    }
    outcome
}

fn run_staged(
    tools: WorkerTools, request: WorkerRequest, on_pid: impl Fn(u32),
    cancelled: impl Fn() -> bool + Send + Sync + 'static,
    emit: impl Fn(Value) + Send + Sync + 'static,
) -> Outcome {
    let mut command = Command::new(tools.python);
    command.arg("-B").arg(tools.worker)
        .arg("--ffmpeg").arg(tools.ffmpeg).arg("--ffprobe").arg(tools.ffprobe)
        .env_clear().env("PATH", "/usr/bin:/bin").env("PYTHONDONTWRITEBYTECODE", "1")
        .env("PYTHONUNBUFFERED", "1").env("PYTHONOPTIMIZE", "0").env("PYTHONUTF8", "1");
    let metadata = crate::metadata::application_metadata();
    command.env("GOPRO_APP_ENVIRONMENT", metadata.environment)
        .env("GOPRO_APP_RELEASE", metadata.release);
    let mut child = match command
        .stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped()).process_group(0).spawn() {
            Ok(child) => child,
            Err(error) => return Outcome::failed("worker_start", format!("Could not launch the bundled worker: {error}")),
        };
    let pid = child.id(); on_pid(pid);
    let stderr = child.stderr.take().unwrap();
    let mut input = child.stdin.take().unwrap();
    let mut stdout = BufReader::new(child.stdout.take().unwrap());
    let child = Arc::new(Mutex::new(child));
    let done = Arc::new(AtomicBool::new(false));
    let forced = Arc::new(AtomicBool::new(false));
    let watchdog_done = done.clone(); let watchdog_forced = forced.clone(); let watchdog_child = child.clone();
    let watchdog = std::thread::spawn(move || {
        let mut deadline = None;
        while !watchdog_done.load(Ordering::Acquire) {
            // A worker can exit while a descendant retains stdout/stderr. Reap
            // it independently of pipe EOF, then stop that private group so the
            // readers finish. Child caches try_wait's status for the main loop.
            if !matches!(watchdog_child.lock().unwrap().try_wait(), Ok(None)) {
                let _ = signal_group(pid, libc::SIGKILL); break;
            }
            if (cancelled() || watchdog_forced.load(Ordering::Acquire)) && deadline.is_none() {
                let _ = signal_group(pid, libc::SIGINT);
                deadline = Some(Instant::now() + Duration::from_secs(5));
            }
            if deadline.is_some_and(|deadline| Instant::now() >= deadline) {
                let _ = signal_group(pid, libc::SIGKILL);
            }
            std::thread::sleep(Duration::from_millis(25));
        }
        deadline.is_some()
    });
    let emit = Arc::new(emit); let log_emit = emit.clone(); let log_job = request.job_id.clone();
    let log = std::thread::spawn(move || stream_diagnostics(stderr, |sequence, text| {
        log_emit(json!({"version":1,"job_id":log_job,"event":"diagnostic","sequence":sequence,"text":text}));
    }));
    let mut terminal: Option<Value> = None;
    let mut malformed = false;
    if input.write_all(serde_json::to_string(&request).unwrap().as_bytes()).is_err() {
        malformed = true; forced.store(true, Ordering::Release);
    }
    drop(input);
    loop {
        let mut line = Vec::new();
        let read = stdout.by_ref().take(65537).read_until(b'\n', &mut line);
        if matches!(read, Ok(0)) { break; }
        if read.is_err() || line.len() > 65536 {
            malformed = true; forced.store(true, Ordering::Release); break;
        }
        let event = serde_json::from_slice::<Value>(&line);
        let valid = match event {
            Ok(event) if event["version"] == 1 && event["job_id"] == request.job_id => {
                match event["event"].as_str() {
                    Some("completed" | "failed" | "cancelled") if terminal.is_none() => { terminal = Some(event); true }
                    Some("started") if terminal.is_none() => { emit(event); true }
                    Some("stage") if terminal.is_none() && valid_stage(&event) => { emit(event); true }
                    _ => false,
                }
            }
            _ => false,
        };
        if !valid { malformed = true; forced.store(true, Ordering::Release); break; }
    }
    // Do not hold the child mutex across a blocking wait: the watchdog must
    // remain able to observe exit and enforce cancellation while this settles.
    let status = loop {
        match child.lock().unwrap().try_wait() {
            Ok(Some(status)) => break Ok(status),
            Ok(None) => {},
            Err(error) => break Err(error),
        }
        std::thread::sleep(Duration::from_millis(25));
    };
    // A crashed worker must not leave a descendant holding a pipe open.
    let _ = signal_group(pid, libc::SIGKILL);
    done.store(true, Ordering::Release);
    let cancelled = watchdog.join().unwrap_or(true);
    let diagnostics = log.join().unwrap_or_default();
    let code = status.ok().and_then(|status| status.code());
    let mut outcome = if !malformed && code == Some(0) && terminal.as_ref().is_some_and(|event| event["event"] == "completed") &&
        terminal.as_ref().is_some_and(|event| valid_result(&event["result"], &request.output)) &&
        fs::symlink_metadata(&request.output).is_ok_and(|metadata| metadata.is_file() && !metadata.is_symlink()) {
            Outcome { status: "completed".into(), result: Some(terminal.as_ref().unwrap()["result"].clone()), error: None,
                diagnostics: String::new(), exit_code: code, cleanup_failed: false, worker_crashed: false }
    } else if cancelled && !malformed || terminal.as_ref().is_some_and(|event| event["event"] == "cancelled") {
        Outcome::cancelled()
    } else {
        let message = terminal.as_ref().and_then(|event| event["message"].as_str())
            .unwrap_or("The recovery worker did not finish successfully.");
        Outcome::failed(if malformed { "worker_protocol" } else { "recovery_failed" }, message.chars().take(4096).collect::<String>())
    };
    outcome.diagnostics = diagnostics; outcome.exit_code = code;
    outcome.worker_crashed = !cancelled && !malformed && code != Some(0) &&
        (terminal.is_none() || terminal.as_ref().is_some_and(|event|
            event["event"] == "failed" && event["code"] == "worker_failed"));
    outcome
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Mutex;

    #[test]
    fn exclusive_publication_refuses_late_files_and_symlinks() {
        use std::os::unix::fs::symlink;
        let root = std::env::temp_dir().join(format!("gopro-publish-{}", identifier().unwrap()));
        fs::create_dir(&root).unwrap();
        let source = root.join("staged.MP4"); let target = root.join("result.MP4");
        fs::write(&source, b"validated clip").unwrap(); fs::write(&target, b"existing result").unwrap();
        assert_eq!(publish_no_replace(&source, &target).unwrap_err().kind(), std::io::ErrorKind::AlreadyExists);
        assert_eq!(fs::read(&source).unwrap(), b"validated clip");
        assert_eq!(fs::read(&target).unwrap(), b"existing result");
        let alias = root.join("alias.MP4"); symlink(root.join("not-present.MP4"), &alias).unwrap();
        assert!(publish_no_replace(&source, &alias).is_err()); assert!(alias.is_symlink());
        fs::remove_file(&target).unwrap(); publish_no_replace(&source, &target).unwrap();
        assert_eq!(fs::read(&target).unwrap(), b"validated clip");
        #[cfg(target_os = "macos")] assert!(!source.exists());
        fs::remove_dir_all(root).unwrap();
    }

    fn setup(mode: &str) -> (PathBuf, WorkerTools, WorkerRequest) {
        let root = std::env::temp_dir().join(format!("gopro-desktop-worker-{}", identifier().unwrap()));
        fs::create_dir(&root).unwrap();
        let script = root.join("worker.py");
        fs::write(&script, r#"import json,sys,time,signal,subprocess,os
from pathlib import Path
r=json.load(sys.stdin);p=Path(r['output']);mode=Path(r['damaged']).read_text()
def emit(kind,**data): print(json.dumps(dict(version=1,job_id=r['job_id'],event=kind,**data)),flush=True)
emit('started');emit('stage',index=4,total=7,stage='checking_video')
print('diagnostic café',file=sys.stderr,flush=True)
if mode=='fail': emit('failed',message='bad clip');sys.exit(1)
if mode=='worker_error':
 assert 'GOPRO_SENTRY_BACKEND_DSN' not in os.environ
 assert 'GOPRO_SENTRY_BACKEND_ENABLED' not in os.environ
 emit('failed',code='worker_failed',message='PRIVATE_WORKER_DETAILS');sys.exit(1)
if mode=='crash':
 child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)'])
 (Path(r['damaged']).parent/'child.pid').write_text(str(child.pid))
 os._exit(3)
if mode=='wait':
 signal.signal(signal.SIGINT,lambda *_: sys.exit(130));time.sleep(30)
if mode=='stubborn':
 signal.signal(signal.SIGINT,signal.SIG_IGN)
 (Path(r['damaged']).parent/'ready').write_text('ready')
 time.sleep(30)
p.write_bytes(b'validated clip')
emit('completed',result=dict(output=str(p),duration_seconds=2,container_duration_seconds=2,skipped_seconds=1,frame_rate='30/1',width=320,height=180,telemetry_included=False))
"#).unwrap();
        let damaged = root.join("clip.MP4"); fs::write(&damaged, mode).unwrap();
        let python = PathBuf::from(std::env::var("GOPRO_TEST_PYTHON").unwrap_or_else(|_| "/usr/bin/python3".into()));
        let tools = WorkerTools { python, worker: script, ffmpeg: "/usr/bin/true".into(), ffprobe: "/usr/bin/true".into() };
        let request = WorkerRequest { version:1, job_id: identifier().unwrap(), reference: damaged.clone(), damaged, lrv:None, output: root.join("clip-fixed.MP4") };
        (root, tools, request)
    }

    #[test]
    fn shared_protocol_cases_refuse_invalid_publication() {
        let cases: Vec<Value> = serde_json::from_str(include_str!("../../../../tests/worker-protocol-cases.json")).unwrap();
        for case in cases {
            let (root, tools, request) = setup("normal");
            let cases_file = root.join("events.json");
            fs::write(&cases_file, serde_json::to_vec(&case["events"]).unwrap()).unwrap();
            fs::write(&tools.worker, format!(r#"import json,sys
from pathlib import Path
r=json.load(sys.stdin);p=Path(r['output']);p.write_bytes(b'validated fake result')
base=dict(output=str(p),duration_seconds=2,container_duration_seconds=2,skipped_seconds=1,
    frame_rate='30/1',width=320,height=180,telemetry_included=False)
events=json.loads(Path({:?}).read_text())
for event in events:
 if event['event']=='completed': event['result']={{**base,**event.get('result',{{}})}}
 print(json.dumps(dict(version=1,job_id=r['job_id'],**event)),flush=True)
print('diagnostic after terminal',file=sys.stderr,flush=True)
"#, cases_file.to_string_lossy())).unwrap();
            let output = request.output.clone();
            let outcome = run(tools, request, |_| {}, || false, |_| {});
            let valid = case["valid"].as_bool().unwrap();
            assert_eq!(outcome.status, if valid { "completed" } else { "failed" }, "{}", case["name"]);
            assert_eq!(output.exists(), valid, "{}", case["name"]);
            assert!(!fs::read_dir(&root).unwrap().any(|entry| entry.unwrap().file_name().to_string_lossy().starts_with(".recover-gopro-")));
            fs::remove_dir_all(root).unwrap();
        }
    }
    #[test]
    fn publishes_after_success_and_never_replaces_existing_results() {
        let (root, tools, request) = setup("normal");
        let output = request.output.clone(); let events = Arc::new(Mutex::new(Vec::new())); let collected = events.clone();
        let outcome = run(tools.clone(), request.clone(), |_| {}, || false, move |event| collected.lock().unwrap().push(event));
        assert_eq!(outcome.status, "completed"); assert_eq!(outcome.result.unwrap()["output"], json!(output));
        assert_eq!(fs::read(&output).unwrap(), b"validated clip");
        assert!(events.lock().unwrap().iter().any(|event| event["event"] == "diagnostic"));
        let second = run(tools, request, |_| {}, || false, |_| {});
        assert_eq!(second.error.unwrap()["code"], "output_exists");
        assert_eq!(fs::read(&output).unwrap(), b"validated clip");
        assert!(!fs::read_dir(&root).unwrap().any(|entry| entry.unwrap().file_name().to_string_lossy().starts_with(".recover-gopro-")));
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn failure_is_clean_and_a_later_clip_can_recover() {
        let (root, tools, request) = setup("fail");
        let output = request.output.clone();
        assert_eq!(run(tools.clone(), request.clone(), |_| {}, || false, |_| {}).status, "failed");
        assert!(!output.exists());
        fs::write(&request.damaged, "normal").unwrap();
        assert_eq!(run(tools, request, |_| {}, || false, |_| {}).status, "completed");
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn cancellation_reaps_and_cleans_private_intermediates() {
        let (root, tools, request) = setup("wait");
        let output = request.output.clone(); let start = Instant::now();
        let outcome = run(tools, request, |_| {}, move || start.elapsed() > Duration::from_millis(150), |_| {});
        assert_eq!(outcome.status, "cancelled"); assert!(!output.exists());
        assert!(!fs::read_dir(&root).unwrap().any(|entry| entry.unwrap().file_name().to_string_lossy().starts_with(".recover-gopro-")));
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn unexpected_worker_failure_is_classified_without_worker_credentials() {
        let (root, tools, request) = setup("worker_error");
        let outcome = run(tools, request, |_| {}, || false, |_| {});
        assert!(outcome.worker_crashed);
        assert_eq!(outcome.status, "failed");
        fs::remove_dir_all(root).unwrap();
        let (root, tools, request) = setup("fail");
        assert!(!run(tools, request, |_| {}, || false, |_| {}).worker_crashed);
        fs::remove_dir_all(root).unwrap();
    }
    #[test]
    fn worker_crash_does_not_wait_for_descendant_pipe_eof() {
        let (root, tools, request) = setup("crash"); let start = Instant::now();
        let outcome = run(tools, request, |_| {}, || false, |_| {});
        assert_eq!(outcome.status, "failed"); assert!(start.elapsed() < Duration::from_secs(3));
        let pid: i32 = fs::read_to_string(root.join("child.pid")).unwrap().parse().unwrap();
        for _ in 0..100 {
            if unsafe { libc::kill(pid, 0) } != 0 { break; }
            std::thread::sleep(Duration::from_millis(10));
        }
        let gone = unsafe { libc::kill(pid, 0) } != 0;
        let zombie = fs::read_to_string(format!("/proc/{pid}/stat")).is_ok_and(|stat| stat.split_whitespace().nth(2) == Some("Z"));
        assert!(gone || zombie, "descendant must no longer execute or hold worker pipes");
        assert!(!fs::read_dir(&root).unwrap().any(|entry| entry.unwrap().file_name().to_string_lossy().starts_with(".recover-gopro-")));
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn an_uncooperative_worker_is_force_stopped_after_the_grace_period() {
        let (root, tools, request) = setup("stubborn");
        let ready = root.join("ready"); let start = Instant::now();
        let outcome = run(tools, request, |_| {}, move || ready.exists(), |_| {});
        assert_eq!(outcome.status, "cancelled");
        assert!(start.elapsed() >= Duration::from_secs(5) && start.elapsed() < Duration::from_secs(8));
        assert!(!root.join("clip-fixed.MP4").exists());
        assert!(!fs::read_dir(&root).unwrap().any(|entry| entry.unwrap().file_name().to_string_lossy().starts_with(".recover-gopro-")));
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn real_engine_recovers_with_and_without_lrv_through_private_staging() {
        let root = std::env::temp_dir().join(format!("gopro-native-engine-{}", identifier().unwrap()));
        fs::create_dir(&root).unwrap();
        let repo = PathBuf::from(env!("CARGO_MANIFEST_DIR")).ancestors().nth(3).unwrap().to_path_buf();
        let python = PathBuf::from(std::env::var("GOPRO_TEST_PYTHON").unwrap_or_else(|_| "/usr/bin/python3".into()));
        let find = |name: &str| std::env::split_paths(&std::env::var_os("PATH").unwrap_or_default())
            .map(|folder| folder.join(name)).find(|path| path.is_file()).expect("Host FFmpeg/ffprobe must be installed for native engine tests");
        let tools = WorkerTools { python:python.clone(), worker:repo.join("tools/worker.py"), ffmpeg:find("ffmpeg"), ffprobe:find("ffprobe") };
        let fixture = root.join("fixture");
        let generated = Command::new(python).arg("-B").arg(repo.join("tests/create_desktop_fixture.py")).arg(&fixture).output().unwrap();
        assert!(generated.status.success(), "{}", String::from_utf8_lossy(&generated.stderr));
        for telemetry in [false, true] {
            let output = root.join(if telemetry { "with-fixed.MP4" } else { "without-fixed.MP4" });
            let request = WorkerRequest { version:1, job_id:identifier().unwrap(), reference:fixture.join("good.MP4"),
                damaged:fixture.join("GX000001.MP4"), lrv:telemetry.then(|| fixture.join("GL000001.LRV")), output:output.clone() };
            let outcome = run(tools.clone(), request, |_| {}, || false, |_| {});
            assert_eq!(outcome.status, "completed", "{:?}\n{}", outcome.error, outcome.diagnostics);
            let result = outcome.result.unwrap();
            assert_eq!(result["output"], json!(output)); assert_eq!(result["duration_seconds"], 2.0);
            assert_eq!(result["telemetry_included"], telemetry);
            let decoded = Command::new(&tools.ffmpeg).args(["-v","error","-xerror","-i"]).arg(&output).args(["-f","null","-"]).output().unwrap();
            assert!(decoded.status.success() && decoded.stderr.is_empty(), "{}", String::from_utf8_lossy(&decoded.stderr));
        }
        assert!(!fs::read_dir(&root).unwrap().any(|entry| entry.unwrap().file_name().to_string_lossy().starts_with(".recover-gopro-")));
        fs::remove_dir_all(root).unwrap();
    }
}
