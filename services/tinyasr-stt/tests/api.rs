//! SPEC-W120: HTTP-surface tests against the scripted fake backend
//! (cfg(test) seam — production always wires TinyasrBackend).
//!
//! NOTE: these tests live in the crate's integration-test target, so the
//! modules under src/ are re-declared via path attributes.

#[path = "../src/audio.rs"]
mod audio;
#[path = "../src/config.rs"]
mod config;
#[path = "../src/engine.rs"]
mod engine;
#[path = "../src/registry.rs"]
mod registry;
#[path = "../src/routes.rs"]
mod routes;

use base64::Engine as _;
use engine::fakes::FakeBackend;
use engine::AsrBackend;
use registry::Registry;
use routes::AppState;
use serde_json::json;
use std::sync::Arc;

fn fixture() -> (axum::Router, std::path::PathBuf) {
    let dir = std::env::temp_dir().join(format!("tinyasr-stt-test-{}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    // Deploy one group file so routing passes the file-present check.
    std::fs::write(dir.join("en-es-it-pt.tzf"), b"").unwrap();
    let reg = Registry {
        version: 1,
        vad_file: "silero_vad.onnx".into(),
        lid_file: "tinylid.bin".into(),
        groups: vec![
            registry::Group {
                file: "en-es-it-pt.tzf".into(),
                languages: vec!["en".into(), "es".into(), "it".into(), "pt".into()],
            },
            registry::Group {
                file: "fr-de.tzf".into(), // NOT deployed on disk
                languages: vec!["fr".into(), "de".into()],
            },
        ],
    };
    let st = AppState {
        backend: Arc::new(FakeBackend::ok()) as Arc<dyn AsrBackend>,
        registry: Some(Arc::new(reg)),
        models_dir: dir.clone(),
        max_minutes: 30,
    };
    (routes::router(st), dir)
}

fn pcm_b64(seconds: f32) -> String {
    let n = (16_000f32 * seconds) as usize;
    let mut b = Vec::with_capacity(n * 2);
    for i in 0..n {
        let s = ((i as f32 * 0.1).sin() * 8000.0) as i16;
        b.extend_from_slice(&s.to_le_bytes());
    }
    base64::engine::general_purpose::STANDARD.encode(b)
}

async fn post(app: axum::Router, uri: &str, body: serde_json::Value) -> (u16, serde_json::Value) {
    use http_body_util::BodyExt;
    use tower::ServiceExt;
    let req = axum::http::Request::builder()
        .method("POST")
        .uri(uri)
        .header("content-type", "application/json")
        .body(axum::body::Body::from(body.to_string()))
        .unwrap();
    let resp = app.oneshot(req).await.unwrap();
    let status = resp.status().as_u16();
    let bytes = resp.into_body().collect().await.unwrap().to_bytes();
    (status, serde_json::from_slice(&bytes).unwrap_or(json!(null)))
}

async fn get(app: axum::Router, uri: &str) -> (u16, serde_json::Value) {
    use http_body_util::BodyExt;
    use tower::ServiceExt;
    let req = axum::http::Request::builder()
        .method("GET")
        .uri(uri)
        .body(axum::body::Body::empty())
        .unwrap();
    let resp = app.oneshot(req).await.unwrap();
    let status = resp.status().as_u16();
    let bytes = resp.into_body().collect().await.unwrap().to_bytes();
    (status, serde_json::from_slice(&bytes).unwrap_or(json!(null)))
}

#[tokio::test]
async fn transcribe_happy_path_explicit_language() {
    let (app, _dir) = fixture();
    let (status, body) = post(
        app,
        "/v1/transcribe",
        json!({"audio_b64": pcm_b64(1.0), "language": "EN"}),
    )
    .await;
    assert_eq!(status, 200);
    assert_eq!(body["language"], "en");
    assert!(body["text"].as_str().unwrap().contains("fake transcript"));
    assert_eq!(body["words"][0]["text"], "fake");
}

#[tokio::test]
async fn transcribe_auto_detects_via_lid() {
    let (app, _dir) = fixture();
    let (status, body) = post(app, "/v1/transcribe", json!({"audio_b64": pcm_b64(1.0)})).await;
    assert_eq!(status, 200);
    assert_eq!(body["language"], "en");
}

#[tokio::test]
async fn unknown_language_is_422_with_supported_list() {
    let (app, _dir) = fixture();
    let (status, body) = post(
        app,
        "/v1/transcribe",
        json!({"audio_b64": pcm_b64(1.0), "language": "pcm"}),
    )
    .await;
    assert_eq!(status, 422);
    assert!(body["error"].as_str().unwrap().contains("unsupported_language"));
    assert!(body["supported"].as_array().unwrap().contains(&json!("en")));
}

#[tokio::test]
async fn undeployed_group_is_503_model_unavailable() {
    let (app, _dir) = fixture();
    // fr is in the registry but fr-de.tzf is not on disk.
    let (status, body) = post(
        app,
        "/v1/transcribe",
        json!({"audio_b64": pcm_b64(1.0), "language": "fr"}),
    )
    .await;
    assert_eq!(status, 503);
    assert!(body["error"].as_str().unwrap().contains("model_unavailable"));
}

#[tokio::test]
async fn detect_only_considers_deployed_groups() {
    let (app, _dir) = fixture();
    let (status, body) = post(app, "/v1/detect", json!({"audio_b64": pcm_b64(0.5)})).await;
    assert_eq!(status, 200);
    assert_eq!(body["language"], "en");
    assert!(body["probability"].as_f64().unwrap() > 0.9);
}

#[tokio::test]
async fn junk_audio_is_400_and_oversize_is_413() {
    let (app, _dir) = fixture();
    let (status, _) = post(
        app.clone(),
        "/v1/transcribe",
        json!({"audio_b64": "!!!not-base64!!!"}),
    )
    .await;
    assert_eq!(status, 400);

    // 31 minutes > 30-minute cap → 413.
    let big = base64::engine::general_purpose::STANDARD
        .encode(vec![0u8; 2 * 16_000 * 60 * 31]);
    let (status, body) = post(
        app,
        "/v1/transcribe",
        json!({"audio_b64": big, "language": "en"}),
    )
    .await;
    assert_eq!(status, 413);
    assert!(body["error"].as_str().unwrap().contains("too long"));
}

#[tokio::test]
async fn healthz_reports_registry_and_deployment() {
    let (app, _dir) = fixture();
    let (status, body) = get(app, "/healthz").await;
    assert_eq!(status, 200);
    assert_eq!(body["service"], "tinyasr-stt");
    assert_eq!(body["registry"], true);
    assert_eq!(body["groups_total"], 2);
    assert_eq!(body["groups_deployed"], 1);
    assert_eq!(body["tinyasr_version"], 10);
}

#[tokio::test]
async fn languages_lists_deployment_flags() {
    let (app, _dir) = fixture();
    let (status, body) = get(app, "/v1/languages").await;
    assert_eq!(status, 200);
    let langs = body["languages"].as_array().unwrap();
    let en = langs.iter().find(|l| l["code"] == "en").unwrap();
    let fr = langs.iter().find(|l| l["code"] == "fr").unwrap();
    assert_eq!(en["deployed"], true);
    assert_eq!(fr["deployed"], false);
}

#[tokio::test]
async fn missing_registry_fails_closed_503() {
    let dir = std::env::temp_dir().join(format!("tinyasr-stt-noreg-{}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    let st = AppState {
        backend: Arc::new(FakeBackend::ok()) as Arc<dyn AsrBackend>,
        registry: None,
        models_dir: dir,
        max_minutes: 30,
    };
    let app = routes::router(st);
    let (status, body) = post(
        app,
        "/v1/transcribe",
        json!({"audio_b64": pcm_b64(0.5), "language": "en"}),
    )
    .await;
    assert_eq!(status, 503);
    assert!(body["error"].as_str().unwrap().contains("registry_unavailable"));
}
