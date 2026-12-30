//! SPEC-W120 §3.1: the ASR backend seam.
//!
//! [`AsrBackend`] is the ONLY coupling between the HTTP layer and the
//! recognition engine. Production wires [`TinyasrBackend`] (the real
//! Apache-2.0 tinyasr crate); tests inject scripted fakes through the same
//! trait — no mocks on the production path (SPEC §2.3). Errors are typed so
//! routes can fail closed with the right status (SPEC §2.4).

use serde::Serialize;
use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};

#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct WordOut {
    pub text: String,
    pub start: f32,
    pub end: f32,
}

#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct TranscriptionOut {
    pub language: String,
    pub text: String,
    pub words: Vec<WordOut>,
}

#[derive(Debug, Clone, PartialEq)]
pub enum BackendError {
    /// Model/VAD/LID file absent or unloadable → 503 model_unavailable.
    ModelUnavailable(String),
    /// Model loaded but does not name the language → 422 unsupported_language.
    UnsupportedLanguage(String),
    /// Decode failure after a model accepted the work → 500.
    Decode(String),
}

pub trait AsrBackend: Send + Sync {
    /// Transcribe 16 kHz mono f32 audio with the given group file.
    /// `context` words bias the decode (tenant/contact names; empty = off).
    fn transcribe(
        &self,
        group_file: &str,
        lang: &str,
        pcm: &[f32],
        context: &[String],
    ) -> Result<TranscriptionOut, BackendError>;

    /// Spoken-language identification among `candidates`; `None` = no speech
    /// found (NOT an error). `Err(ModelUnavailable)` = no LID model deployed.
    fn detect(&self, pcm: &[f32], candidates: &[String]) -> Result<Option<(String, f32)>, BackendError>;
}

// ---------------------------------------------------------------------------
// Production: the real tinyasr crate
// ---------------------------------------------------------------------------

pub struct TinyasrBackend {
    models_dir: PathBuf,
    vad_path: PathBuf,
    lid_path: PathBuf,
    threads: u32,
    cache: Mutex<HashMap<String, Arc<tinyasr::Models>>>,
}

impl TinyasrBackend {
    pub fn new(models_dir: PathBuf, vad_file: &str, lid_file: &str, threads: u32) -> TinyasrBackend {
        TinyasrBackend {
            vad_path: models_dir.join(vad_file),
            lid_path: models_dir.join(lid_file),
            models_dir,
            threads,
            cache: Mutex::new(HashMap::new()),
        }
    }

    fn group_path(&self, group_file: &str) -> PathBuf {
        self.models_dir.join(group_file)
    }

    /// Load + cache a group model. Missing/unreadable files are
    /// ModelUnavailable — the honest 503, never a guessed decode.
    fn models_for(&self, group_file: &str) -> Result<Arc<tinyasr::Models>, BackendError> {
        {
            let cache = self.cache.lock().expect("model cache poisoned");
            if let Some(m) = cache.get(group_file) {
                return Ok(m.clone());
            }
        }
        let path = self.group_path(group_file);
        if !path.is_file() {
            return Err(BackendError::ModelUnavailable(format!(
                "model file {} not deployed",
                path.display()
            )));
        }
        if !self.vad_path.is_file() {
            return Err(BackendError::ModelUnavailable(format!(
                "vad file {} not deployed",
                self.vad_path.display()
            )));
        }
        let mut models = tinyasr::Models::load_file(&path, &self.vad_path)
            .map_err(|e| BackendError::ModelUnavailable(format!("load {}: {e}", path.display())))?;
        if self.threads > 0 {
            models.set_threads(self.threads as usize);
        }
        let models = Arc::new(models);
        self.cache
            .lock()
            .expect("model cache poisoned")
            .insert(group_file.to_string(), models.clone());
        Ok(models)
    }
}

impl AsrBackend for TinyasrBackend {
    fn transcribe(
        &self,
        group_file: &str,
        lang: &str,
        pcm: &[f32],
        context: &[String],
    ) -> Result<TranscriptionOut, BackendError> {
        let models = self.models_for(group_file)?;
        let mut t = tinyasr::Transcription::new(&models, lang, tinyasr::DEFAULT_BEAM)
            .map_err(|e| {
                if e.contains("does not have the language") {
                    BackendError::UnsupportedLanguage(e)
                } else {
                    BackendError::Decode(e)
                }
            })?;
        if !context.is_empty() {
            let sources: Vec<(&str, f32)> = context
                .iter()
                .map(|s| (s.as_str(), tinyasr::DEFAULT_CONTEXT_SCORE))
                .collect();
            t.set_context(&sources, tinyasr::DEFAULT_CONTEXT_SCORE);
        }
        t.push(pcm);
        t.finish();
        let language = t.lang().to_string();
        let mut words: Vec<WordOut> = Vec::new();
        let mut text = String::new();
        for piece in &mut t {
            for w in piece {
                // `join`: written without a space before it (scriptio
                // continua scripts, punctuation).
                if !text.is_empty() && !w.join {
                    text.push(' ');
                }
                text.push_str(&w.text);
                words.push(WordOut {
                    text: w.text,
                    start: w.start,
                    end: w.end,
                });
            }
        }
        Ok(TranscriptionOut {
            language,
            text,
            words,
        })
    }

    fn detect(&self, pcm: &[f32], candidates: &[String]) -> Result<Option<(String, f32)>, BackendError> {
        if !self.lid_path.is_file() {
            return Err(BackendError::ModelUnavailable(format!(
                "lid file {} not deployed",
                self.lid_path.display()
            )));
        }
        let vad = std::fs::read(&self.vad_path)
            .map_err(|e| BackendError::ModelUnavailable(format!("vad read: {e}")))?;
        let mut lid = tinyasr::lid::Model::from_file(&self.lid_path)
            .map_err(|e| BackendError::ModelUnavailable(format!("lid load: {e}")))?;
        lid.set_vad(&vad)
            .map_err(|e| BackendError::ModelUnavailable(format!("lid vad: {e}")))?;
        let cands: Vec<&str> = candidates.iter().map(String::as_str).collect();
        Ok(lid.detect(pcm, &cands))
    }
}

/// Whether a deployed group file exists on disk (routing before load).
pub fn group_file_present(models_dir: &Path, group_file: &str) -> bool {
    models_dir.join(group_file).is_file()
}

#[cfg(test)]
pub mod fakes {
    //! Scripted test backend — exists ONLY under cfg(test) (SPEC §2.3).

    use super::*;

    pub struct FakeBackend {
        pub detect_answer: Option<(String, f32)>,
        pub fail_detect: bool,
        pub missing_groups: Vec<String>,
    }

    impl FakeBackend {
        pub fn ok() -> FakeBackend {
            FakeBackend {
                detect_answer: Some(("en".to_string(), 0.97)),
                fail_detect: false,
                missing_groups: vec![],
            }
        }
    }

    impl AsrBackend for FakeBackend {
        fn transcribe(
            &self,
            group_file: &str,
            lang: &str,
            pcm: &[f32],
            context: &[String],
        ) -> Result<TranscriptionOut, BackendError> {
            if self.missing_groups.iter().any(|g| g == group_file) {
                return Err(BackendError::ModelUnavailable(format!(
                    "model file {group_file} not deployed"
                )));
            }
            if lang == "xx" {
                return Err(BackendError::UnsupportedLanguage(format!(
                    "this model does not have the language given: {lang}"
                )));
            }
            let bias = if context.is_empty() { "" } else { " [biased]" };
            Ok(TranscriptionOut {
                language: lang.to_string(),
                text: format!("fake transcript of {} samples{bias}", pcm.len()),
                words: vec![WordOut {
                    text: "fake".into(),
                    start: 0.0,
                    end: 0.5,
                }],
            })
        }

        fn detect(&self, _pcm: &[f32], _c: &[String]) -> Result<Option<(String, f32)>, BackendError> {
            if self.fail_detect {
                return Err(BackendError::ModelUnavailable(
                    "lid file not deployed".into(),
                ));
            }
            Ok(self.detect_answer.clone())
        }
    }
}

#[cfg(test)]
mod tests {
    use super::fakes::*;
    use super::*;

    #[test]
    fn fake_backend_contract() {
        let b = FakeBackend::ok();
        let out = b.transcribe("g.tzf", "en", &[0.0; 1600], &[]).unwrap();
        assert_eq!(out.language, "en");
        assert!(!out.text.is_empty());
        assert!(matches!(
            b.transcribe("g.tzf", "xx", &[], &[]),
            Err(BackendError::UnsupportedLanguage(_))
        ));
        let biased = b
            .transcribe("g.tzf", "en", &[0.0; 10], &["Unilag".into()])
            .unwrap();
        assert!(biased.text.contains("[biased]"));
        assert!(matches!(
            b.detect(&[0.0; 1600], &["en".into()]),
            Ok(Some((ref l, _))) if l == "en"
        ));
    }
}
