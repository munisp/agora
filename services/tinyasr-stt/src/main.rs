//! SPEC-W120: tinyasr-stt — HTTP sidecar serving Apache-2.0 tinyasr ASR
//! to the OpenDesk voice stack (voice-agent-runtime pipeline backend).

mod audio;
mod config;
mod engine;
mod registry;
mod routes;

use config::Config;
use engine::{AsrBackend, TinyasrBackend};
use registry::Registry;
use routes::AppState;
use std::sync::Arc;

fn main() {
    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| "info".into()),
        )
        .json()
        .init();
    let cfg = Config::from_env();

    // Fail-closed degraded boot: a missing registry never pretends to know
    // any language; transcribe/detect 503 until it is deployed (SPEC §2.4).
    let registry = match Registry::load(&cfg.registry_path) {
        Ok(reg) => {
            tracing::info!(
                path = %cfg.registry_path.display(),
                groups = reg.groups.len(),
                "registry loaded"
            );
            Some(Arc::new(reg))
        }
        Err(e) => {
            tracing::warn!(error = %e, "registry unavailable — degraded boot");
            None
        }
    };
    let vad_file = registry
        .as_ref()
        .map(|r| r.vad_file.clone())
        .unwrap_or_else(|| "silero_vad.onnx".into());
    let lid_file = registry
        .as_ref()
        .map(|r| r.lid_file.clone())
        .unwrap_or_else(|| "tinylid.bin".into());

    let backend: Arc<dyn AsrBackend> = Arc::new(TinyasrBackend::new(
        cfg.models_dir.clone(),
        &vad_file,
        &lid_file,
        cfg.threads,
    ));
    let st = AppState {
        backend,
        registry,
        models_dir: cfg.models_dir.clone(),
        max_minutes: cfg.max_minutes,
    };
    let app = routes::router(st);

    let rt = tokio::runtime::Runtime::new().expect("tokio runtime");
    rt.block_on(async move {
        let listener = tokio::net::TcpListener::bind(("0.0.0.0", cfg.port))
            .await
            .expect("bind");
        tracing::info!(port = cfg.port, "tinyasr-stt listening");
        axum::serve(listener, app).await.expect("serve");
    });
}
