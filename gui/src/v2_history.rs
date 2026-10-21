//! The History screen: every run in one compact table, with filters by kind, verdict and run id.

use crate::v2::select_row;
use crate::v2_overview::{self, run_id};
use crate::v2_report::{Report, Run};
use eframe::egui::{self, Color32};
use std::path::PathBuf;

#[derive(Clone, Copy, Debug, PartialEq, Default)]
pub enum Kind {
    #[default]
    All,
    Case,
    Gate,
    Vectors,
    Fuzz,
    Replay,
}

impl Kind {
    const ALL: [Kind; 6] = [Kind::All, Kind::Case, Kind::Gate, Kind::Vectors, Kind::Fuzz, Kind::Replay];

    fn label(self) -> &'static str {
        match self {
            Kind::All => "All",
            Kind::Case => "Single case",
            Kind::Gate => "Project gate",
            Kind::Vectors => "BIP-375 vectors",
            Kind::Fuzz => "Random fuzz",
            Kind::Replay => "Replay",
        }
    }

    fn matches(self, report: &Report) -> bool {
        let mode = match self {
            Kind::All => return true,
            Kind::Case => "case",
            Kind::Gate => "gate",
            Kind::Vectors => "vectors",
            Kind::Fuzz => "fuzz",
            Kind::Replay => "replay",
        };
        report.mode == mode
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Default)]
pub enum Verdict {
    #[default]
    All,
    New,
    Explained,
}

impl Verdict {
    const ALL: [Verdict; 3] = [Verdict::All, Verdict::New, Verdict::Explained];

    fn label(self) -> &'static str {
        match self {
            Verdict::All => "All",
            Verdict::New => "New problems",
            Verdict::Explained => "Explained",
        }
    }

    fn matches(self, report: &Report) -> bool {
        let is_new = v2_overview::for_report(report).verdict == "new";
        match self {
            Verdict::All => true,
            Verdict::New => is_new,
            Verdict::Explained => !is_new,
        }
    }
}

/// The History screen's filters. A run is listed when it passes all three.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct Filter {
    pub kind: Kind,
    pub verdict: Verdict,
    /// Matched without regard to case against the run id.
    pub text: String,
}

impl Filter {
    pub fn matches(&self, run: &Run) -> bool {
        let Ok(report) = &run.report else {
            return false;
        };
        let needle = self.text.trim().to_lowercase();
        let id = run_id(run, report).to_lowercase();
        self.kind.matches(report) && self.verdict.matches(report) && id.contains(&needle)
    }
}

/// Paints the filters and the table. Returns the run directory of a clicked row.
pub fn show(ui: &mut egui::Ui, filter: &mut Filter, runs: &[Run]) -> Option<PathBuf> {
    ui.horizontal_wrapped(|ui| {
        ui.label("Kind");
        egui::ComboBox::from_id_salt("v2-history-kind")
            .selected_text(filter.kind.label())
            .show_ui(ui, |ui| {
                for kind in Kind::ALL {
                    ui.selectable_value(&mut filter.kind, kind, kind.label());
                }
            });
        ui.label("Verdict");
        egui::ComboBox::from_id_salt("v2-history-verdict")
            .selected_text(filter.verdict.label())
            .show_ui(ui, |ui| {
                for verdict in Verdict::ALL {
                    ui.selectable_value(&mut filter.verdict, verdict, verdict.label());
                }
            });
        ui.label("Run id");
        ui.add(egui::TextEdit::singleline(&mut filter.text).hint_text("filter by run id").desired_width(220.0));
    });
    let mut open = None;
    let listed: Vec<&Run> = runs.iter().filter(|run| filter.matches(run)).collect();
    ui.small(format!("{} of {} runs", listed.len(), runs.len()));
    egui::Grid::new("v2-history").striped(true).show(ui, |ui| {
        for header in ["Started", "Kind", "Cases", "Verdict", "Run id"] {
            ui.strong(header);
        }
        ui.end_row();
        for run in listed {
            let Ok(report) = &run.report else {
                continue;
            };
            let overview = v2_overview::for_report(report);
            let (verdict, tone) = verdict_cell(ui.visuals(), &overview);
            let cells = [
                (started_text(&report.started), None),
                (v2_overview::mode_label(report), None),
                (report.cases.len().to_string(), None),
                (verdict, tone),
                (run_id(run, report), None),
            ];
            if select_row(ui, false, &cells) {
                open = Some(run.dir.clone());
            }
            ui.end_row();
        }
    });
    open
}

/// The new root causes in the warn color, or "explained".
fn verdict_cell(visuals: &egui::Visuals, overview: &v2_overview::Overview) -> (String, Option<Color32>) {
    if overview.verdict != "new" {
        return ("explained".to_owned(), None);
    }
    let new = overview.causes.iter().filter(|cause| cause.status == "new").count();
    (format!("{new} new"), Some(visuals.warn_fg_color))
}

/// "2026-10-21 17:06" for a report's ISO start time. Other text is shown as it is.
pub fn started_text(started: &str) -> String {
    match started.get(..16) {
        Some(head) if head.as_bytes().get(10) == Some(&b'T') => head.replacen('T', " ", 1),
        _ => started.to_owned(),
    }
}

/// Runs that could not be read, with their errors. Shown in a collapsed section.
pub fn unreadable(ui: &mut egui::Ui, runs: &[Run]) {
    let failed: Vec<&Run> = runs.iter().filter(|run| run.report.is_err()).collect();
    if failed.is_empty() {
        return;
    }
    egui::CollapsingHeader::new(format!("Unreadable reports ({})", failed.len()))
        .id_salt("v2-history-unreadable")
        .default_open(false)
        .show(ui, |ui| {
            for run in failed {
                if let Err(error) = &run.report {
                    let color = ui.visuals().error_fg_color;
                    ui.colored_label(color, format!("{}: {error}", run.name()));
                }
            }
        });
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::v2_report;

    const OVERVIEW: &str = include_str!("../tests/fixtures/report-overview.json");
    const SAMPLE: &str = include_str!("../tests/fixtures/report-sample.json");
    const VECTORS: &str = include_str!("../tests/fixtures/report-vectors.json");

    fn run(name: &str, text: &str) -> Run {
        Run { dir: PathBuf::from(format!("/nonexistent/artifacts/v2/{name}")), report: v2_report::parse(text) }
    }

    /// The run ids of the runs the filter lists.
    fn listed(runs: &[Run], filter: &Filter) -> Vec<String> {
        runs.iter()
            .filter(|run| filter.matches(run))
            .filter_map(|run| run.report.as_ref().ok().map(|report| run_id(run, report)))
            .collect()
    }

    fn sample_runs() -> Vec<Run> {
        vec![run("fuzz", OVERVIEW), run("case", SAMPLE), run("vectors", VECTORS)]
    }

    #[test]
    fn kind_filter_keeps_only_the_chosen_mode() {
        let runs = sample_runs();
        let fuzz = Filter { kind: Kind::Fuzz, ..Filter::default() };
        assert_eq!(listed(&runs, &fuzz), ["20261021T090000Z-0v3rv1"]);
        let case = Filter { kind: Kind::Case, ..Filter::default() };
        assert_eq!(listed(&runs, &case), ["20261020-220000-a1b2"]);
        assert_eq!(listed(&runs, &Filter::default()).len(), 3);
    }

    #[test]
    fn verdict_filter_splits_new_problems_from_explained_runs() {
        let mut report = v2_report::parse(OVERVIEW).unwrap();
        report.run_id = "new-problem".into();
        report.overview.as_mut().unwrap().verdict = "new".into();
        let mut explained = v2_report::parse(OVERVIEW).unwrap();
        explained.run_id = "all-explained".into();
        let runs = vec![
            Run { dir: PathBuf::from("/nonexistent/new"), report: Ok(report) },
            Run { dir: PathBuf::from("/nonexistent/explained"), report: Ok(explained) },
        ];
        let new = Filter { verdict: Verdict::New, ..Filter::default() };
        assert_eq!(listed(&runs, &new), ["new-problem"]);
        let explained = Filter { verdict: Verdict::Explained, ..Filter::default() };
        assert_eq!(listed(&runs, &explained), ["all-explained"]);
    }

    #[test]
    fn text_filter_matches_the_run_id_without_regard_to_case() {
        let runs = sample_runs();
        let text = Filter { text: "  VECTORS ".into(), ..Filter::default() };
        assert_eq!(listed(&runs, &text), ["vectors-20261020T210000Z"]);
        let none = Filter { text: "no-such-run".into(), ..Filter::default() };
        assert!(listed(&runs, &none).is_empty());
    }

    #[test]
    fn filters_combine_and_unreadable_reports_never_match() {
        let mut runs = sample_runs();
        runs.push(Run { dir: PathBuf::from("/nonexistent/broken"), report: Err("bad json".into()) });
        let fuzz_id = Filter { kind: Kind::Fuzz, text: "0v3rv1".into(), ..Filter::default() };
        assert_eq!(listed(&runs, &fuzz_id), ["20261021T090000Z-0v3rv1"]);
        let fuzz_case = Filter { kind: Kind::Fuzz, text: "a1b2".into(), ..Filter::default() };
        assert!(listed(&runs, &fuzz_case).is_empty());
    }

    #[test]
    fn started_time_reads_as_date_and_minutes() {
        assert_eq!(started_text("2026-10-21T17:06:30Z"), "2026-10-21 17:06");
        assert_eq!(started_text("unknown"), "unknown");
    }
}
