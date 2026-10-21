//! The Rules screen: the rules in `findings.yaml` and how often each one matched a
//! finding in the newest runs.

use crate::v2_overview;
use crate::v2_report::Run;
use eframe::egui::{self, RichText};
use serde::Deserialize;
use std::collections::{BTreeMap, BTreeSet};
use std::path::{Path, PathBuf};

pub const RULES_FILE: &str = "findings.yaml";
/// How many of the newest readable runs the hit counts cover.
pub const WINDOW: usize = 20;

#[derive(Deserialize, Debug, Clone, Default, PartialEq)]
#[serde(default)]
pub struct Rule {
    pub id: String,
    pub class: String,
    pub provider: String,
    pub role: String,
    pub reason: String,
    pub status: String,
    pub title: String,
    pub detail: String,
    pub reference: String,
}

#[derive(Deserialize, Default)]
#[serde(default)]
struct RuleFile {
    rules: Vec<Rule>,
}

/// Reads `findings.yaml` from the repo root.
pub fn load(root: &Path) -> Result<Vec<Rule>, String> {
    let path = root.join(RULES_FILE);
    let text = std::fs::read_to_string(&path).map_err(|error| format!("{}: {error}", path.display()))?;
    parse(&text)
}

pub fn parse(text: &str) -> Result<Vec<Rule>, String> {
    serde_yaml::from_str::<RuleFile>(text).map(|file| file.rules).map_err(|error| error.to_string())
}

/// The runs a rule matched in and how many findings it matched across them.
#[derive(Debug, Default, PartialEq)]
pub struct RuleHits {
    pub runs: Vec<PathBuf>,
    pub findings: u64,
}

/// Hit counts over the newest runs. `window` is how many runs were counted, which is
/// fewer than `WINDOW` when fewer readable runs exist.
#[derive(Debug, Default, PartialEq)]
pub struct Hits {
    pub window: usize,
    pub by_rule: BTreeMap<String, RuleHits>,
}

/// Counts the findings of the newest `WINDOW` readable runs by rule id. `runs` is newest first.
pub fn hits(runs: &[Run]) -> Hits {
    let mut hits = Hits::default();
    for run in runs.iter().filter(|run| run.report.is_ok()).take(WINDOW) {
        let Ok(report) = &run.report else {
            continue;
        };
        hits.window += 1;
        let mut matched = BTreeSet::new();
        for finding in report.cases.iter().flat_map(|case| &case.findings) {
            let Some(rule) = finding.rule.as_deref().filter(|rule| !rule.is_empty()) else {
                continue;
            };
            let entry = hits.by_rule.entry(rule.to_owned()).or_default();
            entry.findings += 1;
            if matched.insert(rule) {
                entry.runs.push(run.dir.clone());
            }
        }
    }
    hits
}

/// What a click on the screen asks for: open this run with this rule's cause expanded.
pub type OpenRun = (PathBuf, String);

/// Paints every rule. `selected` is the rule whose recent runs are listed.
pub fn show(
    ui: &mut egui::Ui,
    rules: &Result<Vec<Rule>, String>,
    runs: &[Run],
    hits: &Hits,
    selected: &mut Option<String>,
) -> Option<OpenRun> {
    let rules = match rules {
        Ok(rules) => rules,
        Err(error) => {
            let color = ui.visuals().error_fg_color;
            ui.colored_label(color, format!("{RULES_FILE}: {error}"));
            return None;
        }
    };
    if rules.is_empty() {
        ui.label(format!("{RULES_FILE} lists no rules."));
        return None;
    }
    let mut open = None;
    for rule in rules {
        let counts = hits.by_rule.get(&rule.id);
        ui.separator();
        ui.horizontal_wrapped(|ui| {
            let is_open = selected.as_deref() == Some(rule.id.as_str());
            let title = if rule.title.is_empty() { rule.id.as_str() } else { rule.title.as_str() };
            if ui.selectable_label(is_open, RichText::new(title).strong()).clicked() {
                *selected = if is_open { None } else { Some(rule.id.clone()) };
            }
            let color = v2_overview::status_color(ui.visuals(), &rule.status);
            v2_overview::badge(ui, &rule.status, color);
        });
        ui.small(format!(
            "Matches provider {}, role {}, class {}",
            or_any(&rule.provider),
            or_any(&rule.role),
            or_any(&rule.class)
        ));
        if !rule.detail.is_empty() {
            ui.label(RichText::new(&rule.detail).weak());
        }
        if !rule.reference.is_empty() {
            ui.small(format!("Reference: {}", rule.reference));
        }
        match counts {
            Some(counts) => ui.label(format!(
                "Hit in {} of {}, {} findings",
                counts.runs.len(),
                window_text(hits.window),
                counts.findings
            )),
            None => {
                let color = ui.visuals().warn_fg_color;
                ui.colored_label(color, format!("Not hit in {}", window_text(hits.window)))
            }
        };
        if selected.as_deref() == Some(rule.id.as_str()) {
            if let Some(counts) = counts {
                for dir in &counts.runs {
                    if let Some(run) = runs.iter().find(|run| &run.dir == dir) {
                        if ui.button(run_label(run)).clicked() {
                            open = Some((dir.clone(), rule.id.clone()));
                        }
                    }
                }
            }
        }
    }
    open
}

/// "last 20 runs", or "last 1 run" for a single run.
fn window_text(window: usize) -> String {
    format!("last {window} run{}", if window == 1 { "" } else { "s" })
}

fn or_any(value: &str) -> &str {
    if value.is_empty() || value == "*" { "any" } else { value }
}

/// The run's label in the run picker and here: mode, seed, case count and start time.
fn run_label(run: &Run) -> String {
    match &run.report {
        Ok(report) => v2_overview::picker_label(report),
        Err(_) => format!("{} (unreadable)", run.name()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::v2_report;

    const OVERVIEW: &str = include_str!("../tests/fixtures/report-overview.json");
    const SAMPLE: &str = include_str!("../tests/fixtures/report-sample.json");

    fn run(name: &str, text: &str) -> Run {
        Run { dir: PathBuf::from(format!("/nonexistent/artifacts/v2/{name}")), report: v2_report::parse(text) }
    }

    #[test]
    fn rules_parse_with_title_detail_status_and_reference() {
        let rules = parse(
            "rules:\n  - id: r1\n    class: judge-split\n    provider: \"*\"\n    role: finalize\n    reason: \"x\"\n    status: known\n    title: T\n    detail: D\n    reference: R\n",
        )
        .unwrap();
        assert_eq!(rules.len(), 1);
        assert_eq!(rules[0].title, "T");
        assert_eq!(rules[0].reference, "R");
        assert_eq!(rules[0].provider, "*");
    }

    #[test]
    fn hits_count_runs_and_findings_per_rule_from_fixture_reports() {
        let runs = vec![run("a", OVERVIEW), run("b", SAMPLE), run("c", OVERVIEW)];
        let hits = hits(&runs);
        assert_eq!(hits.window, 3);
        let caravan = &hits.by_rule["caravan-rejects-finalized-psbt"];
        assert_eq!(caravan.runs.len(), 2);
        assert_eq!(caravan.findings, 2);
        assert!(!hits.by_rule.contains_key("no-such-rule"));
    }

    #[test]
    fn hits_cover_only_the_newest_twenty_readable_runs() {
        let mut runs: Vec<Run> = (0..25).map(|index| run(&format!("r{index:02}"), OVERVIEW)).collect();
        runs.insert(0, Run { dir: PathBuf::from("/nonexistent/broken"), report: Err("bad".into()) });
        let hits = hits(&runs);
        assert_eq!(hits.window, WINDOW);
        assert_eq!(hits.by_rule["caravan-rejects-finalized-psbt"].runs.len(), WINDOW);
    }

    #[test]
    fn a_rule_with_no_hits_is_absent_from_the_counts() {
        let hits = hits(&[run("sample", SAMPLE)]);
        assert_eq!(hits.by_rule.get("caravan-rejects-finalized-psbt"), None);
        assert_eq!(hits.window, 1);
    }

    #[test]
    fn the_real_findings_file_parses() {
        let root = Path::new(env!("CARGO_MANIFEST_DIR")).parent().unwrap();
        let rules = load(root).unwrap();
        assert!(!rules.is_empty());
        assert!(rules.iter().all(|rule| !rule.id.is_empty()));
    }
}
