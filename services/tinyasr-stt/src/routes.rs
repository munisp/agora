//! SPEC-W120 §3.1: HTTP surface. Fail-closed status mapping (SPEC §2.4):
//! 400 bad_audio · 413 too_long · 422 unsupported_language / no_speech ·
//! 503 model_unavailable / registry_unavailable. Errors are NEVER empty
//! 200s.

use crate::audio::{self, AudioError};
use crate::engine::{group_file_present, AsrBackend, BackendError, TranscriptionOut, WordOut};
use crate::registry::Registry;
use axum::extract::State;
use axum::http::StatusCode;
use axum::Json;
use base64::Engine as _;
use serde::{Deserialize, Serialize};
use std::path::PathBuf;
use std::sync::Arc;

#[derive(Clone)]
pub struct AppState {
    pub backend: Arc<dyn AsrBackend>,
    pub registry: Option<Arc<Registry>>,
    pub models_dir: PathBuf,
    pub max_minutes: u32,
}

#[derive(Debug, Deserialize)]
pub struct DetectRequest {
    pub audio_b64: String,
    #[serde(default = "default_format")]
    pub format: String,
    #[serde(default = "default_rate")]
    pub sample_rate: u32,
    #[serde(default = "default_channels")]
    pub channels: u16,
}

#[derive(Debug, Deserialize)]
pub struct TranscribeRequest {
    pub audio_b64: String,
    #[serde(default = "default_format")]
    pub format: String,
    #[serde(default = "default_rate")]
    pub sample_rate: u32,
    #[serde(default = "default_channels")]
    pub channels: u16,
    pub language: Option<String>,
    pub context: Option<ContextHints>,
}

#[derive(Debug, Deserialize)]
pub struct ContextHints {
    pub title: Option<String>,
    pub description: Option<String>,
    pub caption: Option<String>,
}

fn default_format() -> String {
    "pcm_s16le".to_string()
}
fn default_rate() -> u32 {
    16_000
}
fn default_channels() -> u16 {
    1
}

#[derive(Serialize)]
pub struct ErrorBody {
    pub error: String,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub supported: Vec<String>,
}

type ApiResult<T> = Result<(StatusCode, Json<T>), (StatusCode, Json<ErrorBody>)>;

fn err(status: StatusCode, msg: impl Into<String>) -> (StatusCode, Json<ErrorBody>) {
    (
        status,
        Json(ErrorBody {
            error: msg.into(),
            supported: vec![],
        }),
    )
}

fn audio_err(e: AudioError) -> (StatusCode, Json<ErrorBody>) {
    match e {
        AudioError::TooLong { seconds, cap_seconds } => err(
            StatusCode::PAYLOAD_TOO_LARGE,
            format!("audio too long: {seconds:.1}s exceeds {cap_seconds:.0}s cap"),
        ),
        other => err(StatusCode::BAD_REQUEST, format!("bad_audio: {other:?}")),
    }
}

fn backend_err(e: BackendError, supported: Vec<String>) -> (StatusCode, Json<ErrorBody>) {
    match e {
        BackendError::ModelUnavailable(m) => err(StatusCode::SERVICE_UNAVAILABLE, format!("model_unavailable: {m}")),
        BackendError::UnsupportedLanguage(m) => (
            StatusCode::UNPROCESSABLE_ENTITY,
            Json(ErrorBody {
                error: format!("unsupported_language: {m}"),
                supported,
            }),
        ),
        BackendError::Decode(m) => err(StatusCode::INTERNAL_SERVER_ERROR, format!("decode: {m}")),
    }
}

fn decode_req(
    audio_b64: &str,
    format: &str,
    rate: u32,
    channels: u16,
    max_minutes: u32,
) -> Result<Vec<f32>, (StatusCode, Json<ErrorBody>)> {
    let bytes = base64::engine::general_purpose::STANDARD
        .decode(audio_b64)
        .map_err(|_| err(StatusCode::BAD_REQUEST, "bad_audio: invalid base64"))?;
    audio::decode(
        &bytes,
        format,
        rate,
        channels,
        max_minutes as f32 * 60.0,
    )
    .map_err(audio_err)
}

fn require_registry(st: &AppState) -> Result<Arc<Registry>, (StatusCode, Json<ErrorBody>)> {
    st.registry.clone().ok_or_else(|| {
        err(
            StatusCode::SERVICE_UNAVAILABLE,
            "registry_unavailable: no language registry deployed",
        )
    })
}

#[derive(Serialize)]
pub struct HealthOut {
    pub status: &'static str,
    pub service: &'static str,
    pub tinyasr_version: u32,
    pub registry: bool,
    pub groups_total: usize,
    pub groups_deployed: usize,
}

pub async fn healthz(State(st): State<AppState>) -> Json<HealthOut> {
    let (total, deployed) = match &st.registry {
        Some(reg) => {
            let t = reg.groups.len();
            let d = reg
                .groups
                .iter()
                .filter(|g| group_file_present(&st.models_dir, &g.file))
                .count();
            (t, d)
        }
        None => (0, 0),
    };
    Json(HealthOut {
        status: if st.registry.is_some() { "ok" } else { "degraded" },
        service: "tinyasr-stt",
        tinyasr_version: tinyasr::version(),
        registry: st.registry.is_some(),
        groups_total: total,
        groups_deployed: deployed,
    })
}

#[derive(Serialize)]
pub struct LanguageEntry {
    pub code: String,
    pub group: String,
    pub deployed: bool,
}

#[derive(Serialize)]
pub struct LanguagesOut {
    pub languages: Vec<LanguageEntry>,
}

pub async fn languages(State(st): State<AppState>) -> ApiResult<LanguagesOut> {
    let reg = require_registry(&st)?;
    let languages = reg
        .groups
        .iter()
        .flat_map(|g| {
            let deployed = group_file_present(&st.models_dir, &g.file);
            g.languages.iter().map(move |c| LanguageEntry {
                code: c.clone(),
                group: g.file.clone(),
                deployed,
            })
        })
        .collect();
    Ok((StatusCode::OK, Json(LanguagesOut { languages })))
}

#[derive(Serialize)]
pub struct DetectOut {
    pub language: String,
    pub probability: f32,
}

pub async fn detect(
    State(st): State<AppState>,
    Json(req): Json<DetectRequest>,
) -> ApiResult<DetectOut> {
    let reg = require_registry(&st)?;
    let pcm = decode_req(
        &req.audio_b64,
        &req.format,
        req.sample_rate,
        req.channels,
        st.max_minutes,
    )?;
    // Candidates are restricted to languages whose group file is actually
    // deployed — tinylid must never point at a model we cannot run (SPEC §2.5).
    let candidates: Vec<String> = reg
        .groups
        .iter()
        .filter(|g| group_file_present(&st.models_dir, &g.file))
        .flat_map(|g| g.languages.iter().cloned())
        .collect();
    if candidates.is_empty() {
        return Err(err(
            StatusCode::SERVICE_UNAVAILABLE,
            "model_unavailable: no group models deployed",
        ));
    }
    let backend = st.backend.clone();
    let answer = tokio::task::spawn_blocking(move || backend.detect(&pcm, &candidates))
        .await
        .map_err(|e| err(StatusCode::INTERNAL_SERVER_ERROR, format!("join: {e}")))?
        .map_err(|e| backend_err(e, vec![]))?;
    match answer {
        Some((language, probability)) => Ok((StatusCode::OK, Json(DetectOut { language, probability }))),
        None => Err(err(StatusCode::UNPROCESSABLE_ENTITY, "no_speech")),
    }
}

#[derive(Serialize)]
pub struct TranscribeOut {
    pub language: String,
    pub text: String,
    pub words: Vec<WordOut>,
}

pub async fn transcribe(
    State(st): State<AppState>,
    Json(req): Json<TranscribeRequest>,
) -> ApiResult<TranscribeOut> {
    let reg = require_registry(&st)?;
    let pcm = decode_req(
        &req.audio_b64,
        &req.format,
        req.sample_rate,
        req.channels,
        st.max_minutes,
    )?;
    // Language resolution: explicit (validated against the registry) or
    // tinylid auto-detect among deployed groups (SPEC §2.5).
    let language = match req.language.as_deref().map(str::trim).filter(|s| !s.is_empty()) {
        Some(lang) => {
            // Canonicalize to the registry's code (case/`-_` insensitive) so
            // the model always receives a code the registry stands behind.
            match reg.canonical_code(lang) {
                Some(code) => code,
                None => {
                    return Err((
                        StatusCode::UNPROCESSABLE_ENTITY,
                        Json(ErrorBody {
                            error: format!("unsupported_language: {lang}"),
                            supported: reg.languages(),
                        }),
                    ));
                }
            }
        }
        None => {
            let candidates: Vec<String> = reg
                .groups
                .iter()
                .filter(|g| group_file_present(&st.models_dir, &g.file))
                .flat_map(|g| g.languages.iter().cloned())
                .collect();
            if candidates.is_empty() {
                return Err(err(
                    StatusCode::SERVICE_UNAVAILABLE,
                    "model_unavailable: no group models deployed",
                ));
            }
            let backend = st.backend.clone();
            let pcm2 = pcm.clone();
            let answer = tokio::task::spawn_blocking(move || backend.detect(&pcm2, &candidates))
                .await
                .map_err(|e| err(StatusCode::INTERNAL_SERVER_ERROR, format!("join: {e}")))?
                .map_err(|e| backend_err(e, vec![]))?;
            match answer {
                Some((lang, _)) => reg.canonical_code(&lang).unwrap_or(lang),
                None => return Err(err(StatusCode::UNPROCESSABLE_ENTITY, "no_speech")),
            }
        }
    };
    let group = reg
        .group_for(&language)
        .expect("registry validated above")
        .file
        .clone();
    if !group_file_present(&st.models_dir, &group) {
        return Err(err(
            StatusCode::SERVICE_UNAVAILABLE,
            format!("model_unavailable: group file {group} not deployed"),
        ));
    }
    let context: Vec<String> = req
        .context
        .map(|c| {
            [c.title, c.description, c.caption]
                .into_iter()
                .flatten()
                .collect()
        })
        .unwrap_or_default();
    let backend = st.backend.clone();
    let group2 = group.clone();
    let out: TranscriptionOut = tokio::task::spawn_blocking(move || {
        backend.transcribe(&group2, &language, &pcm, &context)
    })
    .await
    .map_err(|e| err(StatusCode::INTERNAL_SERVER_ERROR, format!("join: {e}")))?
    .map_err(|e| backend_err(e, reg.languages()))?;
    Ok((
        StatusCode::OK,
        Json(TranscribeOut {
            language: out.language,
            text: out.text,
            words: out.words,
        }),
    ))
}

pub fn router(st: AppState) -> axum::Router {
    // Body cap must fit a base64'd max_minutes+1 of s16le mono 16 kHz audio
    // (minutes*60*16000*2 bytes * 4/3 + slack) so a just-over-cap request
    // reaches the audio contract's typed 413; far-over-cap gets the
    // framework's bare 413 either way — both honest, never a silent decode.
    let limit = ((st.max_minutes as usize) + 1) * 60 * 16_000 * 2 * 4 / 3 + (1 << 20);
    axum::Router::new()
        .route("/healthz", axum::routing::get(healthz))
        .route("/v1/languages", axum::routing::get(languages))
        .route("/v1/detect", axum::routing::post(detect))
        .route("/v1/transcribe", axum::routing::post(transcribe))
        .layer(axum::extract::DefaultBodyLimit::max(limit))
        .with_state(st)
}
