use crate::native::validate_selection;
use crate::worker::{identifier, Outcome, WorkerRequest};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};
use std::fs;
use std::path::PathBuf;
use std::time::{SystemTime, UNIX_EPOCH};

pub(crate) const MAX_CLIPS: usize = 32;
fn now() -> f64 { SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_secs_f64() }
pub(crate) fn valid_client_id(id: &str) -> bool {
    !id.is_empty() && id.len() <= 64 && id.bytes().all(|byte| byte.is_ascii_alphanumeric() || byte == b'_' || byte == b'-')
}

#[derive(Clone, Serialize)]
pub(crate) struct SelectedHandle { pub id: String, pub name: String, pub path: String }
struct Grant { role: String, path: PathBuf, handle: SelectedHandle }

// Display names/paths in submitted handles are deliberately ignored. The only
// authority is the opaque ID mapped to a native selection in this process.
#[derive(Clone, Deserialize, Serialize)]
pub(crate) struct Handle { id: String }
#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ClipInput {
    client_id: String, damaged: Handle, reference: Handle, lrv: Option<Handle>,
}
#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct BatchInput {
    request_id: String, clips: Vec<ClipInput>, output: Handle,
}

#[derive(Clone, Serialize)]
pub(crate) struct Clip {
    pub client_id: String,
    pub job_id: String,
    pub status: String,
    pub stage: Option<Value>,
    pub result: Option<Value>,
    pub error: Option<Value>,
    #[serde(skip)] pub plan: WorkerRequest,
}
#[derive(Clone, Serialize)]
pub(crate) struct Batch {
    version: u8,
    pub id: String,
    pub status: String,
    pub clips: Vec<Clip>,
    created: f64,
    updated: f64,
    #[serde(skip)] request_id: String,
    #[serde(skip)] fingerprint: String,
    #[serde(skip)] pub stopping: bool,
}

#[derive(Default)]
pub(crate) struct BatchStore {
    grants: HashMap<String, Grant>,
    batches: Vec<Batch>,
    pub active: Option<String>,
}

impl BatchStore {
    pub fn select(&mut self, role: &str, paths: &[PathBuf]) -> Result<Vec<SelectedHandle>, String> {
        if !matches!(role, "damaged" | "reference" | "lrv" | "output") { return Err("Unknown batch input role.".into()); }
        if paths.is_empty() || paths.len() > MAX_CLIPS || role == "output" && paths.len() != 1 {
            return Err("Choose between one and 32 files, or one output folder.".into());
        }
        let mut validated = Vec::new();
        for path in paths { validated.push(validate_selection(role, path)?); }
        let mut handles = Vec::new();
        for path in validated {
            if let Some(grant) = self.grants.values().find(|grant| grant.role == role && grant.path == path) {
                handles.push(grant.handle.clone()); continue;
            }
            if self.grants.len() >= 512 { return Err("Too many unused selections. Close and reopen the app to clear them.".into()); }
            let handle = SelectedHandle { id: identifier()?,
                name: path.file_name().unwrap_or_default().to_string_lossy().into_owned(), path: path.to_string_lossy().into_owned() };
            self.grants.insert(handle.id.clone(), Grant { role: role.into(), path, handle: handle.clone() });
            handles.push(handle);
        }
        Ok(handles)
    }

    fn resolve(&self, handle: &Handle, role: &str) -> Result<PathBuf, String> {
        let grant = self.grants.get(&handle.id).filter(|grant| grant.role == role)
            .ok_or("Choose this batch input again using a native picker or drop.")?;
        let metadata = fs::symlink_metadata(&grant.path).map_err(|_| "A selected input is no longer available. Choose it again.")?;
        if metadata.is_symlink() || (if role == "output" { !metadata.is_dir() } else { !metadata.is_file() }) {
            return Err("A selected input changed. Choose it again.".into());
        }
        if role != "output" { fs::File::open(&grant.path).map_err(|_| "A selected file is no longer readable.")?; }
        Ok(grant.path.clone())
    }

    pub fn start(&mut self, input: BatchInput) -> Result<(Value, bool), String> {
        if !valid_client_id(&input.request_id) || input.clips.is_empty() || input.clips.len() > MAX_CLIPS {
            return Err("Use a valid request ID and between one and 32 clips.".into());
        }
        let fingerprint = serde_json::to_string(&input).unwrap();
        if let Some(batch) = self.batches.iter().find(|batch| batch.request_id == input.request_id) {
            if batch.fingerprint != fingerprint { return Err("This batch request ID was already used for different inputs.".into()); }
            return Ok((json!(batch), false));
        }
        if self.active.is_some() { return Err("A batch recovery is already running.".into()); }
        if self.batches.len() >= 128 {
            return Err("This app session reached its batch-history limit. Close and reopen the app before starting another batch.".into());
        }
        let folder = self.resolve(&input.output, "output")?;
        let mut client_ids = HashSet::new(); let mut outputs = HashSet::new(); let mut clips = Vec::new();
        let mut used_handles = HashSet::from([input.output.id.clone()]);
        for item in input.clips {
            if !valid_client_id(&item.client_id) || !client_ids.insert(item.client_id.clone()) {
                return Err("Every clip needs a unique valid client ID.".into());
            }
            let damaged = self.resolve(&item.damaged, "damaged")?;
            let reference = self.resolve(&item.reference, "reference")?;
            let lrv = item.lrv.as_ref().map(|handle| self.resolve(handle, "lrv")).transpose()?;
            let stem = damaged.file_stem().ok_or("Invalid damaged filename.")?.to_string_lossy();
            let filename = format!("{stem}-fixed.MP4");
            if !outputs.insert(filename.to_lowercase()) { return Err("Two clips would use the same output name. Select distinct damaged filenames.".into()); }
            used_handles.insert(item.damaged.id); used_handles.insert(item.reference.id);
            if let Some(handle) = item.lrv { used_handles.insert(handle.id); }
            let job_id = identifier()?;
            clips.push(Clip { client_id: item.client_id, job_id: job_id.clone(), status:"queued".into(),
                stage:None, result:None, error:None, plan:WorkerRequest { version:1, job_id, reference,
                    damaged, lrv, output:folder.join(filename) } });
        }
        let id = identifier()?; let time = now();
        self.grants.retain(|id, _| used_handles.contains(id));
        self.batches.push(Batch { version:1, id:id.clone(), status:"running".into(), clips,
            created:time, updated:time, request_id:input.request_id, fingerprint, stopping:false });
        self.active = Some(id.clone());
        Ok((self.snapshot(&id)?, true))
    }

    fn get_mut(&mut self, id: &str) -> Result<&mut Batch, String> {
        self.batches.iter_mut().find(|batch| batch.id == id).ok_or_else(|| "This batch is not available in this app session.".into())
    }
    pub fn snapshot(&self, id: &str) -> Result<Value, String> {
        self.batches.iter().find(|batch| batch.id == id).map(|batch| json!(batch))
            .ok_or_else(|| "This batch is not available in this app session.".into())
    }
    pub fn next(&mut self, id: &str) -> Option<Clip> {
        let batch = self.get_mut(id).ok()?;
        if let Some(clip) = batch.clips.iter_mut().find(|clip| clip.status == "queued") {
            if !batch.stopping { clip.status = "running".into(); batch.updated = now(); return Some(clip.clone()); }
        }
        batch.status = if batch.stopping { "cancelled" } else { "completed" }.into(); batch.updated = now();
        self.active = None; None
    }
    pub fn stage(&mut self, id: &str, job_id: &str, event: &Value) {
        if let Ok(batch) = self.get_mut(id) {
            if let Some(clip) = batch.clips.iter_mut().find(|clip| clip.job_id == job_id) {
                clip.stage = Some(json!({"event":"stage","stage":event["stage"],"index":event["index"],"total":event["total"]}));
                batch.updated = now();
            }
        }
    }
    pub fn settle(&mut self, id: &str, job_id: &str, outcome: &Outcome) {
        if let Ok(batch) = self.get_mut(id) {
            if let Some(clip) = batch.clips.iter_mut().find(|clip| clip.job_id == job_id) {
                clip.status = outcome.status.clone(); clip.result = outcome.result.clone(); clip.error = outcome.error.clone();
            }
            batch.updated = now();
            if outcome.cleanup_failed {
                batch.status = "interrupted".into();
                for clip in &mut batch.clips { if clip.status == "queued" { clip.status = "interrupted".into(); } }
                self.active = None;
            }
        }
    }
    pub fn cancel_current(&mut self, id: &str, job_id: &str) -> Result<bool, String> {
        let batch = self.get_mut(id)?;
        if let Some(clip) = batch.clips.iter_mut().find(|clip| clip.job_id == job_id && matches!(clip.status.as_str(), "running" | "cancelling")) {
            clip.status = "cancelling".into(); batch.updated = now(); return Ok(true);
        }
        Ok(false)
    }
    pub fn stop(&mut self, id: &str) -> Result<bool, String> {
        let batch = self.get_mut(id)?;
        if !matches!(batch.status.as_str(), "running" | "stopping") { return Ok(false); }
        batch.stopping = true; batch.status = "stopping".into(); batch.updated = now();
        let mut active = false;
        for clip in &mut batch.clips {
            if clip.status == "queued" { clip.status = "cancelled".into(); }
            if matches!(clip.status.as_str(), "running" | "cancelling") { clip.status = "cancelling".into(); active = true; }
        }
        Ok(active)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn fixture() -> (PathBuf, BatchStore, Value) {
        let root = std::env::temp_dir().join(format!("gopro-batch-{}", identifier().unwrap())); fs::create_dir(&root).unwrap();
        let mut store = BatchStore::default();
        let reference = root.join("healthy.MP4"); fs::write(&reference, b"reference").unwrap();
        let reference = store.select("reference", &[reference]).unwrap().remove(0);
        let mut clips = Vec::new();
        for index in 0..3 {
            let path = root.join(format!("clip-{index}.MP4")); fs::write(&path, b"damaged").unwrap();
            let damaged = store.select("damaged", &[path]).unwrap().remove(0);
            clips.push(json!({"client_id":format!("clip-{index}"),"damaged":damaged,"reference":reference,"lrv":null}));
        }
        let folder = store.select("output", &[root.clone()]).unwrap().remove(0);
        (root, store, json!({"request_id":"request","clips":clips,"output":folder}))
    }
    #[test]
    fn tokens_are_role_bound_and_javascript_paths_are_never_authority() {
        let (root, mut store, mut input) = fixture();
        input["clips"][0]["damaged"]["path"] = json!("/private/not-selected.MP4");
        let (snapshot, _) = store.start(serde_json::from_value(input.clone()).unwrap()).unwrap();
        let id = snapshot["id"].as_str().unwrap(); let clip = store.next(id).unwrap();
        assert!(clip.plan.damaged.starts_with(root.canonicalize().unwrap()));
        let (other_root, mut different, mut bad) = fixture();
        bad["clips"][0]["reference"] = bad["clips"][0]["damaged"].clone();
        assert!(different.start(serde_json::from_value(bad).unwrap()).unwrap_err().contains("native picker or drop"));
        fs::remove_dir_all(root).unwrap(); fs::remove_dir_all(other_root).unwrap();
    }
    #[test]
    fn idempotent_requests_and_sequential_failure_cancel_and_stop() {
        let (root, mut store, input) = fixture();
        let (snapshot, started) = store.start(serde_json::from_value(input.clone()).unwrap()).unwrap(); assert!(started);
        let id = snapshot["id"].as_str().unwrap().to_owned();
        assert!(!store.start(serde_json::from_value(input.clone()).unwrap()).unwrap().1);
        let mut changed = input.clone(); changed["clips"][0]["client_id"] = json!("changed");
        assert!(store.start(serde_json::from_value(changed).unwrap()).unwrap_err().contains("already used"));
        let first = store.next(&id).unwrap(); store.settle(&id, &first.job_id, &Outcome::failed("bad", "bad clip"));
        let second = store.next(&id).unwrap();
        assert!(!store.cancel_current(&id, &first.job_id).unwrap(), "late cancel must not target the next clip");
        assert!(store.cancel_current(&id, &second.job_id).unwrap()); store.settle(&id, &second.job_id, &Outcome::cancelled());
        let third = store.next(&id).unwrap(); assert_eq!(third.client_id, "clip-2");
        assert!(store.stop(&id).unwrap()); assert!(store.stop(&id).unwrap());
        store.settle(&id, &third.job_id, &Outcome::cancelled()); assert!(store.next(&id).is_none());
        let done = store.snapshot(&id).unwrap(); assert_eq!(done["status"], "cancelled");
        assert_eq!(done["clips"][0]["status"], "failed"); assert_eq!(done["clips"][1]["status"], "cancelled");
        assert!(store.active.is_none()); fs::remove_dir_all(root).unwrap();
    }
    #[test]
    fn stop_preserves_finished_results_and_cancels_pending() {
        let (root, mut store, input) = fixture(); let (snapshot, _) = store.start(serde_json::from_value(input).unwrap()).unwrap();
        let id = snapshot["id"].as_str().unwrap(); let first = store.next(id).unwrap();
        let outcome = Outcome { status:"completed".into(), result:Some(json!({"output":"retained.MP4"})), error:None,
            diagnostics:String::new(), exit_code:Some(0), cleanup_failed:false, worker_crashed:false };
        store.settle(id, &first.job_id, &outcome); assert!(!store.stop(id).unwrap()); assert!(store.next(id).is_none());
        let snapshot = store.snapshot(id).unwrap(); assert_eq!(snapshot["clips"][0]["result"], json!({"output":"retained.MP4"}));
        assert_eq!(snapshot["clips"][1]["status"], "cancelled"); assert_eq!(snapshot["status"], "cancelled");
        fs::remove_dir_all(root).unwrap();
    }
    #[test]
    fn rejects_duplicate_names_request_reuse_and_oversized_batches() {
        let (root, mut store, mut input) = fixture();
        input["clips"][1]["damaged"] = input["clips"][0]["damaged"].clone();
        assert!(store.start(serde_json::from_value(input.clone()).unwrap()).is_err());
        let clips = vec![input["clips"][0].clone();33]; input["clips"] = json!(clips);
        assert!(store.start(serde_json::from_value(input).unwrap()).is_err());
        fs::remove_dir_all(root).unwrap();
    }
}
