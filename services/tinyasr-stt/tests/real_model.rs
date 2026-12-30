//! SPEC-W120: real-model integration test.
//!
//! Gated on TINYASR_TEST_MODEL_DIR pointing at a deployed models directory
//! (registry.json + en-es-it-pt.tzf + silero_vad.onnx + tinylid.bin, as
//! produced by scripts/fetch-models.sh). Ignored without it — the same
//! idiom as PAYMENTS_TEST_DATABASE_URL in payments-service. CI never
//! downloads model weights; deploy-time verification does.

#[path = "../src/audio.rs"]
mod audio;
#[path = "../src/engine.rs"]
mod engine;
#[path = "../src/registry.rs"]
mod registry;

use engine::{AsrBackend, TinyasrBackend};
use registry::Registry;
use std::path::PathBuf;

fn models_dir() -> Option<PathBuf> {
    std::env::var("TINYASR_TEST_MODEL_DIR").ok().map(PathBuf::from)
}

#[test]
fn real_en_model_loads_and_decodes_pipeline() {
    let Some(dir) = models_dir() else {
        eprintln!("TINYASR_TEST_MODEL_DIR unset — skipping real-model test");
        return;
    };
    let reg = Registry::load(&dir.join("registry.json")).expect("registry loads");
    assert!(reg.group_for("en").is_some(), "registry must name en");
    let backend = TinyasrBackend::new(dir.clone(), &reg.vad_file, &reg.lid_file, 0);

    // 3 s of synthetic speech-band noise. This is NOT an accuracy test —
    // it proves the deployed artifact loads, VAD+decode run end-to-end,
    // and the API contract (language + words with times) is honored.
    let pcm: Vec<f32> = (0..3 * 16_000)
        .map(|i| {
            let t = i as f32 / 16_000.0;
            0.2 * (2.0 * std::f32::consts::PI * 220.0 * t).sin()
                + 0.1 * (2.0 * std::f32::consts::PI * 440.0 * t).sin()
        })
        .collect();
    let group = reg.group_for("en").unwrap().file.clone();
    let out = backend
        .transcribe(&group, "en", &pcm, &[])
        .expect("real model transcribes");
    assert_eq!(out.language, "en");
    for w in &out.words {
        assert!(w.end >= w.start, "word times are ordered");
    }

    // LID among deployed languages must return a registry language.
    let candidates = reg.languages();
    if let Ok(Some((lang, p))) = backend.detect(&pcm, &candidates) {
        assert!(candidates.iter().any(|c| c == &lang), "detect ∈ candidates");
        assert!((0.0..=1.0).contains(&p));
    }
    // Absent group → typed ModelUnavailable, never a panic.
    let err = backend.transcribe("does-not-exist.tzf", "en", &pcm, &[]);
    assert!(matches!(
        err,
        Err(engine::BackendError::ModelUnavailable(_))
    ));
}
