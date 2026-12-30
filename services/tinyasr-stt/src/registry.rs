//! SPEC-W120 §3.1: language-group registry.
//!
//! The registry is the ops source of truth for WHICH tinyasr group files a
//! deployment ships and which languages each group serves (routing hints —
//! the model file itself remains the final authority; a language the model
//! does not name is rejected by the library, surfaced as
//! `unsupported_language`). Language matching is case-insensitive and
//! `-`/`_`-insensitive, mirroring tinyasr's own `one_lang`.

use serde::{Deserialize, Serialize};
use std::path::Path;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Group {
    pub file: String,
    pub languages: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Registry {
    pub version: u32,
    #[serde(default = "default_vad")]
    pub vad_file: String,
    #[serde(default = "default_lid")]
    pub lid_file: String,
    pub groups: Vec<Group>,
}

fn default_vad() -> String {
    "silero_vad.onnx".to_string()
}
fn default_lid() -> String {
    "tinylid.bin".to_string()
}

/// Case- and `-`/`_`-insensitive code comparison (mirrors tinyasr one_lang).
pub fn code_eq(a: &str, b: &str) -> bool {
    a.len() == b.len()
        && a.bytes()
            .zip(b.bytes())
            .all(|(a, b)| a.eq_ignore_ascii_case(&b) || (matches!(a, b'-' | b'_') && matches!(b, b'-' | b'_')))
}

impl Registry {
    pub fn load(path: &Path) -> Result<Registry, String> {
        let raw = std::fs::read_to_string(path)
            .map_err(|e| format!("registry read {}: {e}", path.display()))?;
        let reg: Registry = serde_json::from_str(&raw)
            .map_err(|e| format!("registry parse {}: {e}", path.display()))?;
        if reg.groups.is_empty() {
            return Err("registry has no groups".to_string());
        }
        Ok(reg)
    }

    /// The group serving `lang`, if the registry names it at all.
    pub fn group_for(&self, lang: &str) -> Option<&Group> {
        let lang = lang.trim();
        self.groups
            .iter()
            .find(|g| g.languages.iter().any(|c| code_eq(c, lang)))
    }

    /// The registry's canonical code for `lang` (case/`-_` insensitive).
    pub fn canonical_code(&self, lang: &str) -> Option<String> {
        let lang = lang.trim();
        self.groups
            .iter()
            .flat_map(|g| g.languages.iter())
            .find(|c| code_eq(c, lang))
            .cloned()
    }

    /// Every registry language (routing hint order = registry order).
    pub fn languages(&self) -> Vec<String> {
        self.groups
            .iter()
            .flat_map(|g| g.languages.iter().cloned())
            .collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn reg() -> Registry {
        Registry {
            version: 1,
            vad_file: default_vad(),
            lid_file: default_lid(),
            groups: vec![
                Group {
                    file: "en-es-it-pt.tzf".into(),
                    languages: vec!["en".into(), "es".into(), "it".into(), "pt".into()],
                },
                Group {
                    file: "zh.tzf".into(),
                    languages: vec!["zh-Hans".into(), "zh-Hant".into()],
                },
            ],
        }
    }

    #[test]
    fn group_lookup_is_code_insensitive() {
        let r = reg();
        assert_eq!(r.group_for("EN").unwrap().file, "en-es-it-pt.tzf");
        assert_eq!(r.group_for("zh_Hans").unwrap().file, "zh.tzf");
        assert!(r.group_for("pcm").is_none());
    }

    #[test]
    fn languages_flattens_groups_in_order() {
        let r = reg();
        assert_eq!(
            r.languages(),
            vec!["en", "es", "it", "pt", "zh-Hans", "zh-Hant"]
        );
    }

    #[test]
    fn load_rejects_empty_groups() {
        let dir = std::env::temp_dir().join(format!("tinyasr-reg-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let p = dir.join("registry.json");
        std::fs::write(&p, r#"{"version":1,"groups":[]}"#).unwrap();
        assert!(Registry::load(&p).unwrap_err().contains("no groups"));
        let _ = std::fs::remove_dir_all(&dir);
    }
}
