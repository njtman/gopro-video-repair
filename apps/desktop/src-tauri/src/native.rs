use serde::Serialize;
use std::fs::File;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

const DROP_LIFETIME: Duration = Duration::from_secs(30);
const LOG_CHUNK_BYTES: usize = 4096;
const LOG_TAIL_BYTES: usize = 65536;

#[derive(Default)]
pub(crate) struct Session {
    pub reference: Option<PathBuf>,
    pub damaged: Option<PathBuf>,
    pub lrv: Option<PathBuf>,
    pub output: Option<PathBuf>,
    pub active: Option<u32>,
    pub cancelling: bool,
    pub closing: bool,
    pub dropped: Option<DropGrant>,
    pub running_job: Option<String>,
    pub batches: crate::batch::BatchStore,
}

pub(crate) struct DropGrant {
    paths: Vec<PathBuf>,
    received: Instant,
}

#[derive(Serialize)]
pub(crate) struct SelectedFile {
    pub name: String,
    pub path: String,
}

pub(crate) fn valid_role(role: &str) -> bool {
    matches!(role, "reference" | "damaged" | "lrv" | "output")
}

pub(crate) fn physical_drop_position(x: f64, y: f64, window_scale: f64) -> (f64, f64) {
    // Pinned Wry 0.57.2's wkwebview/drag_drop.rs reports AppKit points, while
    // tauri-runtime-wry wraps them as PhysicalPosition without conversion.
    // Normalize here; the JS adapter then consistently converts physical to CSS
    // pixels, including Retina screens and webview zoom. Recheck on Wry updates.
    let scale = if cfg!(target_os = "macos") { window_scale } else { 1.0 };
    (x * scale, y * scale)
}

pub(crate) fn validate_selection(role: &str, selected: &Path) -> Result<PathBuf, String> {
    if !valid_role(role) { return Err("Unknown file selection.".into()); }
    let path = selected.canonicalize().map_err(|e| format!("Could not access selection: {e}"))?;
    let metadata = path.metadata().map_err(|e| format!("Could not read selection: {e}"))?;
    if role == "output" {
        if !metadata.is_dir() { return Err("Choose an output folder.".into()); }
    } else {
        if !metadata.is_file() { return Err("Choose a regular video or LRV file.".into()); }
        let expected = if role == "lrv" { "lrv" } else { "mp4" };
        if !selected.extension().and_then(|s| s.to_str())
            .is_some_and(|s| s.eq_ignore_ascii_case(expected)) {
            return Err(format!("Choose a .{} file for this field.", expected.to_uppercase()));
        }
        File::open(&path).map_err(|e| format!("The selected file is not readable: {e}"))?;
    }
    // The JS adapter exchanges Unicode paths, so do not silently substitute
    // replacement characters and then operate on a different file.
    if path.to_str().is_none() { return Err("The selected path is not valid Unicode.".into()); }
    Ok(path)
}

impl Session {
    pub fn busy(&self) -> bool {
        self.active.is_some() || self.running_job.is_some() || self.batches.active.is_some()
    }
    pub fn select(&mut self, role: &str, path: &Path) -> Result<SelectedFile, String> {
        if self.busy() {
            return Err("Wait for recovery to finish before changing files.".into());
        }
        let path = validate_selection(role, path)?;
        match role {
            "reference" => self.reference = Some(path.clone()),
            "damaged" => self.damaged = Some(path.clone()),
            "lrv" => self.lrv = Some(path.clone()),
            "output" => self.output = Some(path.clone()),
            _ => unreachable!(),
        }
        Ok(SelectedFile {
            name: path.file_name().unwrap_or_default().to_string_lossy().into_owned(),
            path: path.to_string_lossy().into_owned(),
        })
    }

    pub fn grant_drop(&mut self, paths: &[PathBuf], received: Instant) {
        // Only an actual native Drop event grants access. Hover events do not.
        self.dropped = if !self.busy() && !paths.is_empty() && paths.len() <= crate::batch::MAX_CLIPS {
            Some(DropGrant { paths: paths.to_vec(), received })
        } else { None };
    }

    pub fn select_drop(&mut self, role: &str, paths: &[PathBuf], now: Instant) -> Result<SelectedFile, String> {
        if !matches!(role, "reference" | "damaged" | "lrv") {
            self.dropped = None;
            return Err("Drop a file onto the damaged, reference, or LRV field.".into());
        }
        self.accept_drop(paths, now, 1)?;
        self.select(role, &paths[0])
    }

    pub fn accept_drop(&mut self, paths: &[PathBuf], now: Instant, maximum: usize) -> Result<(), String> {
        let grant = self.dropped.take(); // Single use, including rejected requests.
        if self.busy() {
            return Err("Wait for recovery to finish before changing files.".into());
        }
        if paths.is_empty() || paths.len() > maximum { return Err(format!("Drop between one and {maximum} files onto this field.")); }
        let grant = grant.ok_or("Drop a file onto this field before selecting it.")?;
        if now.saturating_duration_since(grant.received) > DROP_LIFETIME || paths != grant.paths {
            return Err("This drop has expired or does not match the dropped file. Drop it again.".into());
        }
        Ok(())
    }
}

fn append_tail(tail: &mut String, text: &str) {
    tail.push_str(text);
    if tail.len() > LOG_TAIL_BYTES {
        let mut split = tail.len() - LOG_TAIL_BYTES;
        while !tail.is_char_boundary(split) { split += 1; }
        tail.drain(..split);
    }
}

// Keep an incomplete final UTF-8 character until the next read. Invalid bytes
// are displayed as replacement characters; a split valid character is intact.
fn decode_available(pending: &mut Vec<u8>, eof: bool) -> String {
    let mut text = String::new();
    let mut consumed = 0;
    while consumed < pending.len() {
        match std::str::from_utf8(&pending[consumed..]) {
            Ok(valid) => { text.push_str(valid); consumed = pending.len(); }
            Err(error) => {
                let end = consumed + error.valid_up_to();
                text.push_str(std::str::from_utf8(&pending[consumed..end]).unwrap());
                consumed = end;
                if let Some(length) = error.error_len() {
                    text.push('\u{fffd}'); consumed += length;
                } else { break; }
            }
        }
    }
    pending.drain(..consumed);
    if eof && !pending.is_empty() {
        text.push_str(&String::from_utf8_lossy(pending));
        pending.clear();
    }
    text
}

pub(crate) fn stream_diagnostics(mut source: impl Read, mut emit: impl FnMut(u64, &str)) -> String {
    let mut bytes = [0; LOG_CHUNK_BYTES];
    let mut pending = Vec::with_capacity(LOG_CHUNK_BYTES + 3);
    let mut tail = String::new();
    let mut sequence = 0;
    loop {
        let (count, error) = match source.read(&mut bytes) {
            Ok(count) => (count, None),
            Err(error) if error.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(error) => (0, Some(error)),
        };
        pending.extend_from_slice(&bytes[..count]);
        let mut text = decode_available(&mut pending, count == 0);
        if let Some(error) = error { text.push_str(&format!("\nCould not read worker diagnostics: {error}\n")); }
        append_tail(&mut tail, &text);
        // Malformed byte sequences can expand when replaced. Bound emitted
        // UTF-8 payloads as well as the read buffer and retained tail.
        while !text.is_empty() {
            let mut end = text.len().min(LOG_CHUNK_BYTES);
            while !text.is_char_boundary(end) { end -= 1; }
            sequence += 1;
            emit(sequence, &text[..end]);
            text.drain(..end);
        }
        if count == 0 { break; }
    }
    tail
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use std::os::unix::fs::{symlink, PermissionsExt};
    use std::sync::atomic::{AtomicU64, Ordering};

    struct Fixture(PathBuf);
    impl Fixture {
        fn new() -> Self {
            static NEXT: AtomicU64 = AtomicU64::new(0);
            let path = std::env::temp_dir().join(format!("gopro-native-{}-{}", std::process::id(), NEXT.fetch_add(1, Ordering::Relaxed)));
            fs::create_dir(&path).unwrap(); Self(path)
        }
        fn file(&self, name: &str) -> PathBuf {
            let path = self.0.join(name); fs::write(&path, b"fixture").unwrap(); path
        }
    }
    impl Drop for Fixture { fn drop(&mut self) { let _ = fs::remove_dir_all(&self.0); } }

    #[test]
    fn native_drop_coordinates_are_normalized_before_css_conversion() {
        let position = physical_drop_position(120.0, 240.0, 2.0);
        if cfg!(target_os = "macos") {
            assert_eq!(position, (240.0, 480.0));
            assert_eq!((position.0 / 2.0, position.1 / 2.0), (120.0, 240.0));
        } else { assert_eq!(position, (120.0, 240.0)); }
    }

    #[test]
    fn chooser_and_drop_share_validation_and_support_unicode_spaces() {
        let fixture = Fixture::new();
        let path = fixture.file("broken vidéo.Mp4");
        let mut chooser = Session::default();
        let selected = chooser.select("damaged", &path).unwrap();
        let mut drop = Session::default(); let now = Instant::now();
        drop.grant_drop(&[path.clone()], now);
        let dropped = drop.select_drop("damaged", &[path], now).unwrap();
        assert_eq!(selected.path, dropped.path);
        assert_eq!(selected.name, "broken vidéo.Mp4");
        assert_eq!(chooser.damaged, drop.damaged);
        assert!(drop.select_drop("damaged", &[PathBuf::from(&dropped.path)], now).is_err());
    }

    #[test]
    fn rejects_ungranted_expired_different_and_multiple_paths() {
        let fixture = Fixture::new(); let a = fixture.file("a.MP4"); let b = fixture.file("b.MP4");
        let mut state = Session::default(); let now = Instant::now();
        assert!(state.select_drop("damaged", &[a.clone()], now).is_err());
        state.grant_drop(&[a.clone()], now);
        assert!(state.select_drop("damaged", &[b.clone()], now).is_err());
        state.grant_drop(&[a.clone()], now);
        assert!(state.select_drop("damaged", &[a.clone()], now + DROP_LIFETIME + Duration::from_millis(1)).is_err());
        state.grant_drop(&[a.clone(), b.clone()], now);
        assert!(state.select_drop("damaged", &[a, b], now).is_err());
        assert!(state.damaged.is_none());
    }

    #[test]
    fn rejects_wrong_type_unreadable_and_nonregular_without_replacing_selection() {
        let fixture = Fixture::new(); let good = fixture.file("good.MP4");
        let wrong = fixture.file("other.LRV"); let unreadable = fixture.file("private.MP4");
        let mut state = Session::default(); state.select("damaged", &good).unwrap();
        assert!(state.select("damaged", &wrong).is_err());
        assert!(state.select("lrv", &good).is_err());
        assert!(state.select("damaged", &fixture.0).is_err());
        assert!(state.select("output", &good).is_err());
        fs::set_permissions(&unreadable, fs::Permissions::from_mode(0o0)).unwrap();
        if unsafe { libc::geteuid() } != 0 { assert!(state.select("damaged", &unreadable).is_err()); }
        fs::set_permissions(&unreadable, fs::Permissions::from_mode(0o600)).unwrap();
        assert_eq!(state.damaged, Some(good.canonicalize().unwrap()));
        let alias = fixture.0.join("alias.MP4"); symlink(&good, &alias).unwrap();
        assert_eq!(state.select("reference", &alias).unwrap().path, good.canonicalize().unwrap().to_str().unwrap());
    }

    #[test]
    fn busy_jobs_cannot_receive_or_apply_selections() {
        let fixture = Fixture::new(); let path = fixture.file("input.MP4"); let now = Instant::now();
        let mut state = Session::default(); state.grant_drop(&[path.clone()], now);
        state.active = Some(123);
        assert!(state.select("damaged", &path).is_err());
        assert!(state.select_drop("damaged", &[path.clone()], now).is_err());
        state.grant_drop(&[path], now);
        assert!(state.dropped.is_none()); assert!(state.damaged.is_none());
    }

    struct Chunks { bytes: Vec<u8>, position: usize, chunk: usize }
    impl Read for Chunks {
        fn read(&mut self, out: &mut [u8]) -> std::io::Result<usize> {
            let count = (self.bytes.len() - self.position).min(self.chunk).min(out.len());
            out[..count].copy_from_slice(&self.bytes[self.position..self.position + count]);
            self.position += count; Ok(count)
        }
    }

    #[test]
    fn diagnostic_chunks_preserve_split_utf8_and_bound_long_lines_and_tail() {
        let original = "é🦀 long line ".repeat(16000);
        let mut all = String::new(); let mut count = 0;
        let tail = stream_diagnostics(Chunks { bytes: original.as_bytes().to_vec(), position: 0, chunk: 7 }, |sequence, text| {
            count += 1; assert_eq!(sequence, count); assert!(text.len() <= LOG_CHUNK_BYTES);
            all.push_str(text);
        });
        assert_eq!(all, original); assert!(tail.len() <= LOG_TAIL_BYTES);
        assert!(original.ends_with(&tail)); assert!(!tail.contains('\u{fffd}'));
    }

    #[test]
    fn malformed_and_incomplete_utf8_remain_bounded_and_visible() {
        let mut bytes = vec![0xff; 20000]; bytes.extend_from_slice(&[0xf0, 0x9f]);
        let mut emitted = String::new();
        let tail = stream_diagnostics(bytes.as_slice(), |_, text| { assert!(text.len() <= LOG_CHUNK_BYTES); emitted.push_str(text); });
        assert_eq!(emitted, String::from_utf8_lossy(&bytes)); assert!(tail.len() <= LOG_TAIL_BYTES);
    }
}
