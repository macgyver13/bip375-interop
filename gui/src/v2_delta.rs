//! The delta panel under the Providers table: what differs for one provider's checkout, from
//! `providers --delta ID --baseline-lock LOCK --json`. Three collapsible sections (uncommitted
//! files, files changed since the build stamp, and the comparison with the baseline lock), and
//! the spdk note when the CLI gives one.

use crate::v2::copyable;
use crate::v2_providers::short_path;
use eframe::egui::{self, RichText};
use serde::Deserialize;
use std::collections::BTreeMap;

#[derive(Deserialize, Debug, Default)]
#[serde(default)]
pub struct Delta {
    pub id: String,
    pub path: Option<String>,
    pub uncommitted: Option<Uncommitted>,
    pub since_build: Option<SinceBuild>,
    pub baseline: Option<Baseline>,
    pub note: Option<String>,
    /// Why each section is null, by section key.
    pub unavailable: BTreeMap<String, String>,
}

#[derive(Deserialize, Debug, Default)]
#[serde(default)]
pub struct Uncommitted {
    pub files: Vec<UncommittedFile>,
}

/// Line counts are null for a binary file.
#[derive(Deserialize, Debug, Default)]
#[serde(default)]
pub struct UncommittedFile {
    pub path: String,
    pub added: Option<u64>,
    pub removed: Option<u64>,
}

#[derive(Deserialize, Debug, Default)]
#[serde(default)]
pub struct SinceBuild {
    pub stale: bool,
    pub files: Vec<BuildChange>,
}

#[derive(Deserialize, Debug, Default)]
#[serde(default)]
pub struct BuildChange {
    pub artifact: String,
    pub source: String,
    pub path: String,
    pub change: String,
}

#[derive(Deserialize, Debug, Default)]
#[serde(default)]
pub struct Baseline {
    pub baseline_revision: Option<String>,
    pub revision: Option<String>,
    pub status: String,
    pub ahead: Option<u64>,
    pub behind: Option<u64>,
    pub commits: Vec<Commit>,
    pub changed_files: Vec<String>,
    pub error: Option<String>,
}

#[derive(Deserialize, Debug, Default)]
#[serde(default)]
pub struct Commit {
    pub revision: String,
    pub subject: String,
}

pub fn parse(text: &str) -> Result<Delta, String> {
    serde_json::from_str(text).map_err(|error| error.to_string())
}

/// What the panel asks of the screen after a frame.
#[derive(Default)]
pub struct Actions {
    /// The Compare with choice changed, so the delta must be read again.
    pub baseline_changed: bool,
    pub open_regression: bool,
}

/// The panel under the table. `baseline` is the index into the comparison baselines.
pub fn show(
    ui: &mut egui::Ui,
    provider: &str,
    delta: Option<&Result<Delta, String>>,
    baseline: &mut usize,
    loading: bool,
) -> Actions {
    let mut actions = Actions::default();
    ui.separator();
    // The baseline cannot change while a read is running, since that read would be dropped.
    ui.add_enabled_ui(!loading, |ui| {
        ui.horizontal_wrapped(|ui| {
            ui.strong(provider);
            if let Some(Ok(Delta { path: Some(path), .. })) = delta {
                let home = std::env::var("HOME").ok();
                copyable(ui, RichText::new(short_path(path, home.as_deref())).small().weak(), path);
            }
            ui.label("Compare with");
            egui::ComboBox::from_id_salt("delta-baseline")
                .selected_text(crate::COMPARISON_BASELINES[*baseline].0)
                .show_ui(ui, |ui| {
                    for (index, (name, _)) in crate::COMPARISON_BASELINES.iter().enumerate() {
                        if ui.selectable_value(&mut *baseline, index, *name).changed() {
                            actions.baseline_changed = true;
                        }
                    }
                });
        });
    });
    match delta {
        _ if loading => {
            ui.small("Reading the checkout");
        }
        None => {}
        Some(Err(error)) => {
            let color = ui.visuals().error_fg_color;
            ui.colored_label(color, error);
        }
        Some(Ok(delta)) => {
            actions.open_regression = body(ui, delta);
        }
    }
    actions
}

/// The sections for a loaded delta. Returns whether the Regression checks link was clicked.
fn body(ui: &mut egui::Ui, delta: &Delta) -> bool {
    if ui.button("Copy all").clicked() {
        ui.ctx().copy_text(plain_text(delta));
    }
    if let Some(note) = &delta.note {
        let color = ui.visuals().warn_fg_color;
        ui.colored_label(color, note);
    }
    uncommitted_section(ui, delta);
    since_build_section(ui, delta);
    baseline_section(ui, delta);
    ui.link("Open in Regression checks").clicked()
}

fn uncommitted_section(ui: &mut egui::Ui, delta: &Delta) {
    let title = match &delta.uncommitted {
        Some(section) => format!("Uncommitted files ({})", section.files.len()),
        None => "Uncommitted files".to_owned(),
    };
    section(ui, delta, "uncommitted", title, true, |ui| match &delta.uncommitted {
        Some(section) if section.files.is_empty() => {
            ui.label("No uncommitted files.");
        }
        Some(section) => {
            for file in &section.files {
                ui.horizontal(|ui| {
                    copyable(ui, RichText::new(&file.path).monospace(), &file.path);
                    ui.small(line_counts(file.added, file.removed));
                });
            }
        }
        None => unavailable(ui, delta, "uncommitted"),
    });
}

fn since_build_section(ui: &mut egui::Ui, delta: &Delta) {
    let stale = delta.since_build.as_ref().is_some_and(|section| section.stale);
    let title = match &delta.since_build {
        Some(section) => format!("Changed since the build ({})", section.files.len()),
        None => "Changed since the build".to_owned(),
    };
    section(ui, delta, "since_build", title, stale, |ui| match &delta.since_build {
        Some(section) if section.files.is_empty() => {
            ui.label("Matches the build stamp.");
        }
        Some(section) => {
            for change in &section.files {
                ui.horizontal(|ui| {
                    copyable(ui, RichText::new(&change.path).monospace(), &change.path);
                    ui.small(format!("{} in {} ({})", change.change, change.artifact, change.source));
                });
            }
        }
        None => unavailable(ui, delta, "since_build"),
    });
}

fn baseline_section(ui: &mut egui::Ui, delta: &Delta) {
    section(ui, delta, "baseline", "Against baseline".to_owned(), false, |ui| match &delta.baseline {
        Some(baseline) => {
            ui.label(format!(
                "{} · locked {} · live {}",
                status_text(baseline),
                short(baseline.baseline_revision.as_deref()),
                short(baseline.revision.as_deref()),
            ));
            if let Some(error) = &baseline.error {
                let color = ui.visuals().warn_fg_color;
                ui.colored_label(color, error);
            }
            ui.strong("Commit history · live commits absent from baseline");
            if baseline.commits.is_empty() {
                ui.label("No live-only commits recorded.");
            }
            for commit in &baseline.commits {
                let plain = format!("{} {}", commit.revision, commit.subject);
                copyable(ui, format!("{}  {}", short(Some(&commit.revision)), commit.subject), &plain);
            }
            if baseline.ahead.is_some_and(|count| count > baseline.commits.len() as u64) {
                ui.small(format!("Showing the latest {} live commits.", baseline.commits.len()));
            }
            ui.strong("Changed files · baseline to live commit");
            if baseline.changed_files.is_empty() {
                ui.label("No files recorded.");
            }
            for path in &baseline.changed_files {
                copyable(ui, RichText::new(path).monospace(), path);
            }
        }
        None => unavailable(ui, delta, "baseline"),
    });
}

/// A collapsible section whose state is kept per provider and section.
fn section(
    ui: &mut egui::Ui,
    delta: &Delta,
    key: &str,
    title: String,
    default_open: bool,
    add_contents: impl FnOnce(&mut egui::Ui),
) {
    egui::CollapsingHeader::new(title)
        .id_salt((delta.id.as_str(), key))
        .default_open(default_open)
        .show(ui, add_contents);
}

fn unavailable(ui: &mut egui::Ui, delta: &Delta, key: &str) {
    let reason = delta.unavailable.get(key).map_or("No reason recorded.", String::as_str);
    ui.small(reason);
}

fn line_counts(added: Option<u64>, removed: Option<u64>) -> String {
    match (added, removed) {
        (Some(added), Some(removed)) => format!("+{added} -{removed}"),
        _ => "binary".to_owned(),
    }
}

fn status_text(baseline: &Baseline) -> String {
    let ahead = baseline.ahead.unwrap_or(0);
    let behind = baseline.behind.unwrap_or(0);
    match baseline.status.as_str() {
        "matches" => "Matches the lock".to_owned(),
        "ahead" => format!("{ahead} ahead"),
        "behind" => format!("{behind} behind"),
        "diverged" => format!("Diverged: {ahead} ahead, {behind} behind"),
        "revision-differs" => "Revision differs from the lock".to_owned(),
        "unpinned" => "No baseline pin".to_owned(),
        _ => "Comparison unavailable".to_owned(),
    }
}

fn short(revision: Option<&str>) -> String {
    revision.map_or_else(|| "none".to_owned(), |revision| revision.chars().take(8).collect())
}

/// Every section as plain lines, for the Copy all button.
pub fn plain_text(delta: &Delta) -> String {
    let mut lines = vec![format!("provider: {}", delta.id)];
    if let Some(path) = &delta.path {
        lines.push(format!("path: {path}"));
    }
    if let Some(note) = &delta.note {
        lines.push(note.clone());
    }
    lines.push("Uncommitted files:".to_owned());
    match &delta.uncommitted {
        Some(section) => {
            for file in &section.files {
                lines.push(format!("  {}  {}", file.path, line_counts(file.added, file.removed)));
            }
        }
        None => lines.push(format!("  unavailable: {}", reason(delta, "uncommitted"))),
    }
    lines.push("Changed since the build:".to_owned());
    match &delta.since_build {
        Some(section) => {
            for change in &section.files {
                lines.push(format!("  {} {} ({} in {})", change.change, change.path, change.source, change.artifact));
            }
        }
        None => lines.push(format!("  unavailable: {}", reason(delta, "since_build"))),
    }
    lines.push("Against baseline:".to_owned());
    match &delta.baseline {
        Some(baseline) => {
            lines.push(format!(
                "  {}, locked {}, live {}",
                status_text(baseline),
                short(baseline.baseline_revision.as_deref()),
                short(baseline.revision.as_deref()),
            ));
            for commit in &baseline.commits {
                lines.push(format!("  {} {}", commit.revision, commit.subject));
            }
            for path in &baseline.changed_files {
                lines.push(format!("  changed {path}"));
            }
        }
        None => lines.push(format!("  unavailable: {}", reason(delta, "baseline"))),
    }
    lines.join("\n")
}

fn reason<'a>(delta: &'a Delta, key: &str) -> &'a str {
    delta.unavailable.get(key).map_or("no reason recorded", String::as_str)
}

#[cfg(test)]
mod tests {
    use super::*;

    const SAMPLE: &str = include_str!("../tests/fixtures/delta-sample.json");
    const NULL_SECTIONS: &str = r#"{"id": "jade", "path": null, "uncommitted": null, "since_build": null,
        "baseline": null, "note": null, "unavailable": {"uncommitted": "provider has no checkout",
        "since_build": "no build stamp for flash_image.bin", "baseline": "provider has no checkout"}}"#;

    fn render(delta: &Result<Delta, String>, width: f32) -> f32 {
        let context = egui::Context::default();
        let input = egui::RawInput {
            screen_rect: Some(egui::Rect::from_min_size(egui::Pos2::ZERO, egui::vec2(width, 1100.0))),
            ..Default::default()
        };
        let mut right_edge = 0.0;
        let mut output = context.run_ui(input, |root_ui| {
            egui::CentralPanel::default().show(root_ui, |ui| {
                let mut baseline = 0;
                show(ui, "spdk", Some(delta), &mut baseline, false);
                right_edge = ui.min_rect().right();
            });
        });
        output.textures_delta.clear();
        right_edge
    }

    #[test]
    fn sample_parses_every_section() {
        let delta = parse(SAMPLE).unwrap();
        assert_eq!(delta.id, "spdk");
        let uncommitted = delta.uncommitted.as_ref().unwrap();
        assert_eq!(uncommitted.files[0].path, "Cargo.toml");
        assert_eq!((uncommitted.files[0].added, uncommitted.files[0].removed), (Some(4), Some(1)));
        assert_eq!(uncommitted.files[2].added, None, "binary files have no line counts");
        let since = delta.since_build.as_ref().unwrap();
        assert!(since.stale);
        assert_eq!(since.files[0].change, "changed");
        assert_eq!(since.files[1].source, "crate");
        let baseline = delta.baseline.as_ref().unwrap();
        assert_eq!((baseline.ahead, baseline.behind, baseline.status.as_str()), (Some(34), Some(13), "diverged"));
        assert_eq!(baseline.commits.len(), 2);
        assert!(delta.note.as_deref().unwrap().contains("rust-psbt b1728695"));
        assert!(delta.unavailable.is_empty());
    }

    #[test]
    fn null_sections_carry_their_reasons() {
        let delta = parse(NULL_SECTIONS).unwrap();
        assert!(delta.uncommitted.is_none() && delta.since_build.is_none() && delta.baseline.is_none());
        assert_eq!(delta.unavailable["since_build"], "no build stamp for flash_image.bin");
        assert!(delta.path.is_none() && delta.note.is_none());
    }

    #[test]
    fn listing_that_is_not_json_is_an_error() {
        assert!(parse("not json").is_err());
    }

    #[test]
    fn plain_text_lists_files_commits_and_reasons() {
        let text = plain_text(&parse(SAMPLE).unwrap());
        assert!(text.starts_with("provider: spdk\npath: /Users/macgyver/src/spdk\n"));
        assert!(text.contains("  Cargo.toml  +4 -1\n"));
        assert!(text.contains("  psbt/src/musig2/shares.bin  binary\n"));
        assert!(text.contains("  changed spdk-cli/Cargo.lock (crate in spdk-cli)\n"));
        assert!(text.contains("  removed spdk-coordinator/src/main.rs (crate in spdk-coordinator)\n"));
        assert!(text.contains("  Diverged: 34 ahead, 13 behind, locked 7df4615a, live 74013d3e\n"));
        assert!(text.contains("  74013d3ef7bf14bab1d774319ff3ca217fc3c1b2 TEMP: local crate\n"));
        assert!(!text.contains("unavailable"));
        let null = plain_text(&parse(NULL_SECTIONS).unwrap());
        assert!(null.contains("  unavailable: no build stamp for flash_image.bin\n"));
    }

    #[test]
    fn status_words_cover_every_comparison_status() {
        let status = |word: &str| {
            status_text(&Baseline { status: word.into(), ahead: Some(2), behind: Some(1), ..Default::default() })
        };
        assert_eq!(status("matches"), "Matches the lock");
        assert_eq!(status("ahead"), "2 ahead");
        assert_eq!(status("behind"), "1 behind");
        assert_eq!(status("diverged"), "Diverged: 2 ahead, 1 behind");
        assert_eq!(status("revision-differs"), "Revision differs from the lock");
        assert_eq!(status("unpinned"), "No baseline pin");
        assert_eq!(status("missing"), "Comparison unavailable");
    }

    #[test]
    fn panel_fits_desktop_and_narrow_windows() {
        let delta: Result<Delta, String> = parse(SAMPLE);
        assert!(render(&delta, 640.0) <= 640.0);
        assert!(render(&delta, 1280.0) <= 1280.0);
    }
}
