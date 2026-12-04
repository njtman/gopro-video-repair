//! Fixed-schema aggregate metrics. No job, file, device, or user identifiers.
use serde_json::{json, Value};
use std::sync::OnceLock;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::time::Duration;

pub(crate) static ENABLED: AtomicBool = AtomicBool::new(false);
pub(crate) static USAGE_GENERATION: AtomicU64 = AtomicU64::new(0);
pub(crate) static GENERATION: AtomicU64 = AtomicU64::new(0);
fn catalog() -> &'static Value {
    static CATALOG: OnceLock<Value> = OnceLock::new();
    CATALOG.get_or_init(|| serde_json::from_str(include_str!("../../../../src/gopro_video_repair/resources/usage-catalog.json")).expect("valid usage catalog"))
}
pub(crate) fn consent_version() -> u8 { catalog()["consent_version"].as_u64().unwrap() as u8 }
pub(crate) fn permitted(name: &str, attributes: &Value) -> bool {
    let Some(fields) = catalog()["metrics"][name].as_array() else { return false; };
    let Some(attributes) = attributes.as_object() else { return false; };
    if !catalog()["required"][name].as_array().unwrap().iter().all(|key| attributes.contains_key(key.as_str().unwrap())) { return false; }
    attributes.iter().all(|(key, value)| fields.iter().any(|f| f.as_str() == Some(key))
        && (value.is_string() || value.is_boolean())
        && catalog()["attributes"][key].as_array().is_some_and(|choices| choices.contains(value)))
}
pub(crate) fn sanitize(mut metric: sentry::protocol::Metric) -> Option<sentry::protocol::Metric> {
    if !ENABLED.load(Ordering::Acquire) || metric.value != 1.0 || metric.r#type != sentry::protocol::MetricType::Counter { return None; }
    let fields = catalog()["metrics"][metric.name.as_ref()].as_array()?;
    let attributes: serde_json::Map<String, Value> = metric.attributes.iter()
        .filter(|(key, _)| fields.iter().any(|f| f.as_str() == Some(key.as_ref())))
        .map(|(key, value)| (key.to_string(), value.0.clone())).collect();
    if !permitted(&metric.name, &Value::Object(attributes.clone())) { return None; }
    metric.attributes.clear();
    for (key, value) in attributes { metric.attributes.insert(key.into(), sentry::protocol::LogAttribute(value)); }
    let metadata = crate::metadata::application_metadata();
    for (key, value) in [("platform",json!("macos")), ("schema_version",json!(1)),
                         ("environment",json!(metadata.environment)), ("release",json!(metadata.release)),
                         ("sentry.environment",json!(metadata.environment)), ("sentry.release",json!(metadata.release)),
                         ("sentry.sdk.name",json!("sentry.rust"))] {
        metric.attributes.insert(key.into(), sentry::protocol::LogAttribute(value));
    }
    // Each metric gets an unrelated random trace ID, never a device/session ID.
    metric.trace_id = sentry::protocol::TraceId::default(); metric.span_id = None;
    Some(metric)
}
pub(crate) fn record(name: &'static str, attributes: Value) {
    if !ENABLED.load(Ordering::Acquire) || !permitted(name, &attributes) { return; }
    if name == "gopro.usage" {
        static RATE: OnceLock<std::sync::Mutex<(std::time::Instant, u32)>> = OnceLock::new();
        let mut rate = RATE.get_or_init(|| std::sync::Mutex::new((std::time::Instant::now(), 0))).lock().unwrap_or_else(|e| e.into_inner());
        if rate.0.elapsed() >= Duration::from_secs(60) { *rate = (std::time::Instant::now(), 0); }
        if rate.1 >= 120 { return; } rate.1 += 1;
    }
    let mut metric = sentry::metrics::counter(name, 1);
    for (key,value) in attributes.as_object().unwrap() {
        if let Some(value) = value.as_str() { metric = metric.attribute(key.clone(), value.to_owned()); }
        else if let Some(value) = value.as_bool() { metric = metric.attribute(key.clone(), value); }
    }
    // Always use the current host client, including on recovery threads created
    // before the settings changed.
    sentry::Hub::main().capture_metric(metric);
}
pub(crate) fn duration_bucket(duration: Duration) -> &'static str {
    match duration.as_secs() { 0..60 => "under_1m", 60..300 => "1_to_5m", 300..900 => "5_to_15m", 900..3600 => "15_to_60m", _ => "over_60m" }
}
pub(crate) struct ConsentTransport {
    pub inner: std::sync::Arc<dyn sentry::Transport>,
    pub generation: u64,
}
impl sentry::Transport for ConsentTransport {
    fn send_envelope(&self, envelope: sentry::Envelope) {
        if self.generation != GENERATION.load(Ordering::Acquire) { return; }
        if let Some(envelope) = envelope.filter(|item: &sentry::protocol::EnvelopeItem| match item {
            sentry::protocol::EnvelopeItem::Event(_) => crate::reporting::crash_enabled(),
            sentry::protocol::EnvelopeItem::ItemContainer(sentry::protocol::ItemContainer::Metrics(_)) => ENABLED.load(Ordering::Acquire),
            _ => false,
        }) { self.inner.send_envelope(envelope); }
    }
    fn flush(&self, timeout: Duration) -> bool { self.inner.flush(timeout) }
    fn shutdown(&self, timeout: Duration) -> bool { self.inner.shutdown(timeout) }
}
pub(crate) struct ConsentFactory { pub generation: u64 }
impl sentry::TransportFactory for ConsentFactory {
    fn create_transport_with_options(&self, options: sentry::TransportOptions) -> std::sync::Arc<dyn sentry::Transport> {
        let inner = sentry::TransportFactory::create_transport_with_options(&sentry::transports::DefaultTransportFactory, options);
        std::sync::Arc::new(ConsentTransport { inner, generation:self.generation })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn required_schema_and_private_fields_are_enforced() {
        assert!(permitted("gopro.usage", &json!({"action":"app_opened"})));
        assert!(!permitted("gopro.videos.repaired", &json!({})));
        assert!(!permitted("gopro.usage", &json!({"action":"app_opened","filename":"private.MP4"})));
        assert!(!permitted("gopro.usage", &json!({"action":"/private/video.MP4"})));
        assert!(permitted("gopro.videos.repaired", &json!({"mode":"batch","telemetry":true})));
    }
    #[test]
    fn metric_filter_strips_sdk_context_and_honors_opt_out() {
        let metric = sentry::protocol::Metric {
            r#type:sentry::protocol::MetricType::Counter, name:"gopro.videos.repaired".into(), value:1.0,
            timestamp:std::time::SystemTime::now(), trace_id:sentry::protocol::TraceId::default(), span_id:None,unit:None,
            attributes:[("mode".into(),sentry::protocol::LogAttribute(json!("single"))),
                ("telemetry".into(),sentry::protocol::LogAttribute(json!(false))),
                ("filename".into(),sentry::protocol::LogAttribute(json!("PRIVATE_MARKER.MP4")))].into_iter().collect(),
        };
        ENABLED.store(false,Ordering::Release);assert!(sanitize(metric.clone()).is_none());
        ENABLED.store(true,Ordering::Release);
        let safe=sanitize(metric).unwrap();
        assert!(!serde_json::to_string(&safe).unwrap().contains("PRIVATE_MARKER"));
        assert_eq!(safe.attributes["platform"].0,json!("macos"));
        assert_eq!(safe.attributes["schema_version"].0,json!(1));
        ENABLED.store(false,Ordering::Release);
        assert_eq!(duration_bucket(Duration::from_secs(60)),"1_to_5m");
    }
}
