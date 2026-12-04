// Shared application identity, also available to future usage instrumentation.
use serde::{Deserialize, Serialize};

#[derive(Clone, Deserialize, Serialize)]
pub(crate) struct ApplicationMetadata {
    pub environment: String,
    pub release: String,
}

pub(crate) fn application_metadata() -> ApplicationMetadata {
    let defaults: serde_json::Value = serde_json::from_str(include_str!("../../../../src/gopro_video_repair/resources/application-metadata.json"))
        .expect("valid application metadata defaults");
    let environment = option_env!("GOPRO_APP_ENVIRONMENT").unwrap_or("");
    let environment = if defaults["environments"].as_array().unwrap().iter().any(|v| v.as_str() == Some(environment)) {
        environment
    } else { defaults["environment"].as_str().unwrap() };
    let release = option_env!("GOPRO_APP_RELEASE").filter(|value| !value.is_empty()
        && value.chars().count() <= 200 && !value.chars().any(char::is_control))
        .unwrap_or(defaults["release"].as_str().unwrap());
    ApplicationMetadata { environment: environment.into(), release: release.into() }
}
