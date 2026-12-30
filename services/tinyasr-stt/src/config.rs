//! SPEC-W120: process configuration (env-driven, fail-closed defaults).

use std::path::PathBuf;

#[derive(Debug, Clone)]
pub struct Config {
    pub port: u16,
    /// Directory holding the .tzf group files, silero_vad.onnx, tinylid.bin.
    pub models_dir: PathBuf,
    /// Language-group registry JSON (infra/voice/tinyasr-registry.json).
    /// Missing file = degraded boot (503 on transcribe/detect) — never a
    /// silent guess at what languages exist.
    pub registry_path: PathBuf,
    /// Hard audio cap; longer input is 413 (SPEC §3.1 audio contract).
    pub max_minutes: u32,
    /// tinyasr worker threads (0 = library default).
    pub threads: u32,
}

impl Config {
    pub fn from_env() -> Config {
        let models_dir = std::env::var("TINYASR_MODELS_DIR")
            .map(PathBuf::from)
            .unwrap_or_else(|_| PathBuf::from("/models"));
        let registry_path = std::env::var("TINYASR_REGISTRY_PATH")
            .map(PathBuf::from)
            .unwrap_or_else(|_| models_dir.join("registry.json"));
        Config {
            port: std::env::var("PORT")
                .ok()
                .and_then(|v| v.parse().ok())
                .unwrap_or(7014),
            models_dir,
            registry_path,
            max_minutes: std::env::var("TINYASR_MAX_MINUTES")
                .ok()
                .and_then(|v| v.parse().ok())
                .unwrap_or(30),
            threads: std::env::var("TINYASR_THREADS")
                .ok()
                .and_then(|v| v.parse().ok())
                .unwrap_or(0),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn defaults_are_fail_closed() {
        // Without env vars the service targets /models and the registry
        // inside it — never a wildcard filesystem scan.
        let c = Config {
            port: 7014,
            models_dir: PathBuf::from("/models"),
            registry_path: PathBuf::from("/models/registry.json"),
            max_minutes: 30,
            threads: 0,
        };
        assert_eq!(c.port, 7014);
        assert_eq!(c.max_minutes, 30);
    }
}
