//! The case files New run offers in its Case dropdown: `cases/*.yaml`, then
//! `cases/pinned/*.yaml`, each with a one-line summary read from the YAML.

use std::path::Path;

pub const CASE_DIRS: [&str; 2] = ["cases", "cases/pinned"];

#[derive(Clone, Debug, Default, PartialEq)]
pub struct CaseFile {
    /// Path relative to the repo root, as `case run` takes it.
    pub path: String,
    pub id: String,
    pub coordinator: String,
    pub participants: Vec<String>,
    pub spender: Option<String>,
    pub finalizer: String,
}

impl CaseFile {
    /// "btclib creates; coldcard signs; spdk finalizes; coldcard spends".
    pub fn summary(&self) -> String {
        let mut parts = vec![format!("{} creates", self.coordinator)];
        if !self.participants.is_empty() {
            parts.push(format!("{} sign", self.participants.join(", ")));
        }
        if !self.finalizer.is_empty() {
            parts.push(format!("{} finalizes", self.finalizer));
        }
        if let Some(spender) = &self.spender {
            parts.push(format!("{spender} spends"));
        }
        parts.join("; ")
    }

    /// Every provider the case needs, for the installed check.
    pub fn providers(&self) -> Vec<&str> {
        let mut all: Vec<&str> = vec![self.coordinator.as_str(), self.finalizer.as_str()];
        all.extend(self.participants.iter().map(String::as_str));
        all.extend(self.spender.as_deref());
        all.retain(|provider| !provider.is_empty());
        all.sort_unstable();
        all.dedup();
        all
    }
}

pub fn list_cases(root: &Path) -> Vec<CaseFile> {
    let mut cases = Vec::new();
    for dir in CASE_DIRS {
        let Ok(entries) = std::fs::read_dir(root.join(dir)) else { continue };
        let mut paths: Vec<_> = entries
            .filter_map(Result::ok)
            .map(|entry| entry.path())
            .filter(|path| path.extension().is_some_and(|ext| ext == "yaml"))
            .collect();
        paths.sort();
        for path in paths {
            let Ok(text) = std::fs::read_to_string(&path) else { continue };
            let name = path.file_name().unwrap_or_default().to_string_lossy();
            cases.push(parse(&format!("{dir}/{name}"), &text));
        }
    }
    cases
}

/// Reads the handful of fields the summary needs. Case files are machine written
/// in either block or flow style, so a line scan is enough; anything unexpected
/// just leaves a field blank.
pub fn parse(path: &str, text: &str) -> CaseFile {
    let mut case = CaseFile { path: path.to_owned(), ..Default::default() };
    let mut section = String::new();
    for line in text.lines() {
        if line.trim_start().starts_with('#') || line.trim().is_empty() {
            continue;
        }
        if !line.starts_with(' ') && !line.starts_with('-') {
            let (key, value) = line.split_once(':').unwrap_or((line, ""));
            section = key.trim().to_owned();
            let value = value.trim().to_owned();
            match section.as_str() {
                "id" => case.id = value,
                "coordinator" => case.coordinator = value,
                "finalizer" => case.finalizer = value,
                _ => {}
            }
            continue;
        }
        if let Some(provider) = field(line, "provider") {
            match section.as_str() {
                "participants" => case.participants.push(provider),
                "spend" => case.spender = Some(provider),
                _ => {}
            }
        }
    }
    if case.id.is_empty() {
        case.id = Path::new(path).file_stem().unwrap_or_default().to_string_lossy().into_owned();
    }
    case
}

/// The value of `key:` on a line such as `  provider: coldcard` or
/// `- {name: a, provider: coldcard, seed_id: test-a}`.
fn field(line: &str, key: &str) -> Option<String> {
    let start = line.find(&format!("{key}:"))? + key.len() + 1;
    let value = line[start..].split([',', '}']).next()?.trim();
    (!value.is_empty()).then(|| value.to_owned())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn flow_style_case_with_a_spend() {
        let case = parse("cases/m4.yaml", "id: m4-spend\nparticipants:\n  - {name: coldcard-a, provider: coldcard, seed_id: test-a}\n\
            coordinator: btclib\nfinalizer: spdk\nspend:\n  provider: coldcard\n  outputs: []\n");
        assert_eq!(case.id, "m4-spend");
        assert_eq!(case.summary(), "btclib creates; coldcard sign; spdk finalizes; coldcard spends");
        assert_eq!(case.providers(), ["btclib", "coldcard", "spdk"]);
    }

    #[test]
    fn block_style_pinned_case_without_an_id_uses_the_file_name() {
        let case = parse("cases/pinned/two-way.yaml", "# generated\nparticipants:\n- name: coldcard-a\n  provider: coldcard\n\
            - name: jade-b\n  provider: jade\ncoordinator: btclib\nfinalizer: spdk\n");
        assert_eq!(case.id, "two-way");
        assert_eq!(case.participants, ["coldcard", "jade"]);
        assert_eq!(case.spender, None);
    }

    #[test]
    fn repo_cases_all_parse_with_a_coordinator() {
        let root = Path::new(env!("CARGO_MANIFEST_DIR")).parent().unwrap();
        let cases = list_cases(root);
        assert!(cases.iter().any(|case| case.path == "cases/m4-btclib-coldcard-spend.yaml"));
        for case in &cases {
            assert!(!case.coordinator.is_empty() && !case.participants.is_empty(), "{case:?}");
        }
    }
}
