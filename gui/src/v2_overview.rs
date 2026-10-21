//! The Run overview at the top of Runs: a verdict, one case bar with the ground truth
//! under it, the root causes behind the findings, and where the findings land.
//!
//! A report written with an `overview` block shows that block. A report without one
//! gets the same structure computed from its cases and findings.

use crate::v2::value_text;
use crate::v2_history;
use crate::v2_report::{Case, Finding, Report, Run};
use eframe::egui::{self, Align2, Color32, FontId, Pos2, Rect, RichText, Sense, Stroke, vec2};
use serde::Deserialize;
use std::collections::{BTreeMap, BTreeSet};
use std::path::PathBuf;

/// Muted green for clean cases and the explained verdict.
const CLEAN: Color32 = Color32::from_rgb(110, 170, 120);
/// Blue-ish for known root causes.
const KNOWN: Color32 = Color32::from_rgb(110, 160, 220);
/// Orange for cases that stop before a transaction.
const STOPPED: Color32 = Color32::from_rgb(220, 140, 70);
const INK: Color32 = Color32::from_rgb(20, 20, 20);
/// Workflow roles in the order the grid lists them. Other roles follow by name.
const ROLE_ORDER: [&str; 8] = ["create", "contribute", "resolve", "sign", "finalize", "extract", "receive", "spend"];

#[derive(Deserialize, Debug, Clone, Default, PartialEq)]
#[serde(default)]
pub struct Overview {
    /// "explained" when every finding matches a rule, "new" otherwise.
    pub verdict: String,
    pub cases: CaseCounts,
    pub ground_truth: GroundTruth,
    pub causes: Vec<Cause>,
    pub grid: Grid,
}

#[derive(Deserialize, Debug, Clone, Default, PartialEq)]
#[serde(default)]
pub struct CaseCounts {
    pub total: u64,
    pub clean: u64,
    pub known: u64,
    pub stopped: u64,
    pub new: u64,
}

#[derive(Deserialize, Debug, Clone, Default, PartialEq)]
#[serde(default)]
pub struct GroundTruth {
    pub script_valid: u64,
    pub script_total: u64,
    pub found: u64,
    pub found_expected: u64,
    pub stopped: u64,
    pub spent: u64,
    pub spend_attempted: u64,
    pub mempool: u64,
    pub mined: u64,
}

/// One root cause: a rule, or a group of rule-less findings that agree.
#[derive(Deserialize, Debug, Clone, Default, PartialEq)]
#[serde(default)]
pub struct Cause {
    pub key: String,
    /// "new", "known", "upstream-reported" or "wontfix".
    pub status: String,
    pub stops_cases: bool,
    pub title: String,
    pub detail: String,
    pub rule: Option<String>,
    pub cases: Vec<String>,
    pub findings: u64,
    #[serde(rename = "where")]
    pub places: Vec<Place>,
}

/// How many findings of one cause came from one provider in one role.
#[derive(Deserialize, Debug, Clone, Default, PartialEq)]
#[serde(default)]
pub struct Place {
    pub provider: String,
    pub role: String,
    pub count: u64,
}

#[derive(Deserialize, Debug, Clone, Default, PartialEq)]
#[serde(default)]
pub struct Grid {
    pub roles: Vec<String>,
    pub rows: Vec<GridRow>,
}

#[derive(Deserialize, Debug, Clone, Default, PartialEq)]
#[serde(default)]
pub struct GridRow {
    pub provider: String,
    pub cells: Vec<GridCell>,
}

#[derive(Deserialize, Debug, Clone, Default, PartialEq)]
#[serde(default)]
pub struct GridCell {
    pub role: String,
    pub kind: Kind,
    pub count: u64,
}

/// The state of a case, or of a grid cell. Ordered from least to most urgent, so the
/// worst of several cells is their maximum.
#[derive(Deserialize, Debug, Clone, Copy, Default, PartialEq, Eq, PartialOrd, Ord)]
#[serde(rename_all = "lowercase")]
pub enum Kind {
    #[default]
    None,
    Clean,
    Known,
    Stopped,
    New,
}

/// What the overview's clicks ask for. The Runs screen applies them after the frame.
#[derive(Default)]
pub struct Actions {
    pub open_html: bool,
    pub show_cases: bool,
    pub case: Option<String>,
    pub toggle_cause: Option<String>,
    pub pick_run: Option<PathBuf>,
    pub more_history: bool,
}

/// The overview a report carries, or the same structure computed from its cases.
pub fn for_report(report: &Report) -> Overview {
    report.overview.clone().unwrap_or_else(|| computed(report))
}

/// The report's mode in words. A `mode_label` from the report wins.
pub fn mode_label(report: &Report) -> String {
    if !report.mode_label.is_empty() {
        return report.mode_label.clone();
    }
    match report.mode.as_str() {
        "case" => "Single case",
        "gate" => "Project gate (pairwise)",
        "vectors" => "BIP-375 vectors",
        "fuzz" => "Random fuzz",
        "replay" => "Replay",
        other => other,
    }
    .to_owned()
}

/// Builds the overview from the cases and findings of a report that has no `overview` block.
pub fn computed(report: &Report) -> Overview {
    let mut cases = CaseCounts { total: report.cases.len() as u64, ..CaseCounts::default() };
    let mut truth = GroundTruth { script_total: report.cases.len() as u64, ..GroundTruth::default() };
    for case in &report.cases {
        match case_kind(case) {
            Kind::New => cases.new += 1,
            Kind::Stopped => cases.stopped += 1,
            Kind::Known => cases.known += 1,
            Kind::Clean | Kind::None => cases.clean += 1,
        }
        if let Some(result) = &case.final_result {
            if result.script.verdict == "valid" {
                truth.script_valid += 1;
                truth.found_expected += 1;
                if !result.receivers.is_empty() && result.receivers.iter().all(|receiver| receiver.verdict == "found") {
                    truth.found += 1;
                }
            }
            if let Some(verdict) = result.spend["verdict"].as_str() {
                truth.spend_attempted += 1;
                truth.spent += u64::from(verdict == "valid");
            }
            truth.mempool += u64::from(result.mempool.as_bool() == Some(true));
            truth.mined += u64::from(result.mined.as_bool() == Some(true));
        }
    }
    truth.stopped = cases.stopped;
    Overview {
        verdict: if cases.new > 0 { "new" } else { "explained" }.to_owned(),
        cases,
        ground_truth: truth,
        causes: causes(report),
        grid: grid(report),
    }
}

/// A case with a finding no rule matches is new. Otherwise a case that stopped before
/// a transaction is stopped, a case with findings is known, and the rest are clean.
fn case_kind(case: &Case) -> Kind {
    if case.findings.iter().any(|finding| !has_rule(finding)) {
        Kind::New
    } else if case.status == "error" {
        Kind::Stopped
    } else if !case.findings.is_empty() {
        Kind::Known
    } else {
        Kind::Clean
    }
}

/// A finding's state for the grid: new without a rule, stopped when its case stopped, else known.
fn finding_kind(case: &Case, finding: &Finding) -> Kind {
    if !has_rule(finding) {
        Kind::New
    } else if case.status == "error" {
        Kind::Stopped
    } else {
        Kind::Known
    }
}

fn has_rule(finding: &Finding) -> bool {
    finding.rule.as_deref().is_some_and(|rule| !rule.is_empty())
}

/// Findings grouped by rule. Rule-less findings group by class and reason, which names
/// the dissenting judge. Causes list new ones first, then the largest.
fn causes(report: &Report) -> Vec<Cause> {
    let mut groups: BTreeMap<String, Cause> = BTreeMap::new();
    for case in &report.cases {
        for finding in &case.findings {
            let template = identify(finding);
            let key = template.key.clone();
            let cause = groups.entry(key).or_insert(template);
            cause.findings += 1;
            if !cause.cases.contains(&case.id) {
                cause.cases.push(case.id.clone());
            }
            cause.stops_cases |= case.status == "error";
            add_place(&mut cause.places, &finding.provider, finding.role.as_deref().unwrap_or_default());
        }
    }
    let mut causes: Vec<Cause> = groups.into_values().collect();
    for cause in &mut causes {
        cause.places.sort_by(|a, b| b.count.cmp(&a.count).then(a.provider.cmp(&b.provider)).then(a.role.cmp(&b.role)));
    }
    causes.sort_by(|a, b| {
        (a.status != "new").cmp(&(b.status != "new")).then(b.findings.cmp(&a.findings)).then(a.key.cmp(&b.key))
    });
    causes
}

/// An empty cause for the finding's group, with the title and status the group shows.
fn identify(finding: &Finding) -> Cause {
    if has_rule(finding) {
        let rule = finding.rule.clone().unwrap_or_default();
        return Cause {
            key: rule.clone(),
            status: "known".to_owned(),
            title: spaced(&rule),
            detail: finding.reason.clone(),
            rule: Some(rule),
            ..Cause::default()
        };
    }
    let class = spaced(&finding.class);
    let title = match dissenter(&finding.reason) {
        Some((judge, verb)) => format!("{class}: {judge} {verb}"),
        None => class,
    };
    Cause {
        key: format!("{}|{}", finding.class, finding.reason),
        status: "new".to_owned(),
        title,
        detail: finding.reason.clone(),
        ..Cause::default()
    }
}

/// The judge and verb of a reason such as "caravan rejects: ...", or None.
fn dissenter(reason: &str) -> Option<(&str, &str)> {
    let mut words = reason.split_whitespace();
    let judge = words.next()?;
    let verb = words.next()?.trim_end_matches(':');
    (verb == "rejects" || verb == "accepts").then_some((judge, verb))
}

fn spaced(text: &str) -> String {
    text.replace('-', " ")
}

fn add_place(places: &mut Vec<Place>, provider: &str, role: &str) {
    match places.iter_mut().find(|place| place.provider == provider && place.role == role) {
        Some(place) => place.count += 1,
        None => places.push(Place { provider: provider.to_owned(), role: role.to_owned(), count: 1 }),
    }
}

/// Provider by role cells. A cell takes the worst kind of its findings, and a provider
/// that ran a role without a finding there is clean. Roles and providers are sorted.
fn grid(report: &Report) -> Grid {
    let mut cells: BTreeMap<(String, String), (Kind, u64)> = BTreeMap::new();
    for case in &report.cases {
        for hop in case.hops.iter().filter(|hop| hop.status != "skipped") {
            if let Some(provider) = &hop.provider {
                cells.entry((provider.clone(), hop.role.clone())).or_insert((Kind::Clean, 0));
            }
        }
        for finding in &case.findings {
            let key = (finding.provider.clone(), finding.role.clone().unwrap_or_default());
            let cell = cells.entry(key).or_insert((Kind::None, 0));
            cell.0 = cell.0.max(finding_kind(case, finding));
            cell.1 += 1;
        }
    }
    let mut roles: Vec<String> = cells.keys().map(|(_, role)| role.clone()).collect();
    roles.sort_by_key(|role| (ROLE_ORDER.iter().position(|known| *known == role).unwrap_or(usize::MAX), role.clone()));
    roles.dedup();
    let mut providers: Vec<String> = cells.keys().map(|(provider, _)| provider.clone()).collect();
    providers.dedup();
    let rows = providers
        .into_iter()
        .map(|provider| {
            let cells = roles
                .iter()
                .map(|role| {
                    let (kind, count) = cells.get(&(provider.clone(), role.clone())).copied().unwrap_or((Kind::None, 0));
                    GridCell { role: role.clone(), kind, count }
                })
                .collect();
            GridRow { provider, cells }
        })
        .collect();
    Grid { roles, rows }
}

/// The run id, or the file's name for a report that does not record one.
pub fn run_id(run: &Run, report: &Report) -> String {
    if report.run_id.is_empty() {
        run.name()
    } else {
        report.run_id.clone()
    }
}

/// The run picker lists this many of the newest runs.
const PICKER_RUNS: usize = 10;

/// The runs the picker lists: the newest few, in the order given (newest first).
pub fn picker_runs(runs: &[Run]) -> &[Run] {
    &runs[..runs.len().min(PICKER_RUNS)]
}

/// The run's one-line summary: mode, seed for a fuzz run, case count and start time.
pub fn picker_label(report: &Report) -> String {
    let mut parts = vec![mode_label(report)];
    if let (Some(fuzz), "fuzz") = (&report.fuzz, report.mode.as_str()) {
        parts.push(format!("seed {}", value_text(&fuzz.seed)));
    }
    parts.push(format!("{} cases", report.cases.len()));
    parts.push(v2_history::started_text(&report.started));
    parts.join(" · ")
}

/// Paints the overview for one run's report. Its clicks come back in the result.
pub fn show(ui: &mut egui::Ui, run: &Run, report: &Report, runs: &[Run], open_causes: &BTreeSet<String>) -> Actions {
    let overview = for_report(report);
    let mut actions = Actions::default();
    egui::Frame::group(ui.style()).show(ui, |ui| {
        ui.horizontal_wrapped(|ui| {
            run_picker(ui, run, report, runs, &mut actions);
            ui.weak(run_id(run, report));
            if ui.button(format!("All {} cases", overview.cases.total)).clicked() {
                actions.show_cases = true;
            }
            if ui.button("Open HTML report").clicked() {
                actions.open_html = true;
            }
        });
        verdict(ui, &overview);
        case_bar(ui, &overview);
        ui.columns(2, |columns| {
            causes_column(&mut columns[0], report, &overview.causes, open_causes, &mut actions);
            grid_column(&mut columns[1], &overview.grid);
        });
    });
    actions
}

/// The run selector: the newest runs, then a way to the full History.
fn run_picker(ui: &mut egui::Ui, run: &Run, report: &Report, runs: &[Run], actions: &mut Actions) {
    egui::ComboBox::from_id_salt("v2-run-picker").selected_text(picker_label(report)).show_ui(ui, |ui| {
        for other in picker_runs(runs) {
            let text = match &other.report {
                Ok(other_report) => picker_label(other_report),
                Err(_) => format!("{} (unreadable)", other.name()),
            };
            if ui.selectable_label(other.dir == run.dir, text).clicked() {
                actions.pick_run = Some(other.dir.clone());
            }
        }
        if ui.selectable_label(false, "More in History…").clicked() {
            actions.more_history = true;
        }
    });
}

fn verdict(ui: &mut egui::Ui, overview: &Overview) {
    let findings: u64 = overview.causes.iter().map(|cause| cause.findings).sum();
    let causes = overview.causes.len();
    if overview.verdict == "explained" {
        ui.colored_label(CLEAN, RichText::new("All findings explained").strong());
        ui.label(format!("Exit 0. {findings} findings come from {causes} known root causes."));
    } else {
        let new = overview.causes.iter().filter(|cause| cause.status == "new").count();
        let warn = ui.visuals().warn_fg_color;
        ui.colored_label(warn, RichText::new(format!("{new} new root causes need a look")).strong());
        ui.label(format!("Exit 1. {findings} findings come from {causes} root causes."));
    }
}

/// One bar with a segment per case kind, the counts under it, and the ground truth line.
fn case_bar(ui: &mut egui::Ui, overview: &Overview) {
    let counts = &overview.cases;
    let warn = ui.visuals().warn_fg_color;
    let (rect, _) = ui.allocate_exact_size(vec2(ui.available_width(), 14.0), Sense::hover());
    if counts.total > 0 {
        let mut left = rect.left();
        for (count, color) in [(counts.clean, CLEAN), (counts.known, KNOWN), (counts.stopped, STOPPED), (counts.new, warn)] {
            let width = rect.width() * count as f32 / counts.total as f32;
            if width > 0.0 {
                let segment = Rect::from_min_size(Pos2::new(left, rect.top()), vec2(width, rect.height()));
                ui.painter().rect_filled(segment, 2.0, color);
                left += width;
            }
        }
    }
    ui.horizontal_wrapped(|ui| {
        ui.colored_label(CLEAN, format!("{} clean", counts.clean));
        ui.colored_label(KNOWN, format!("{} known", counts.known));
        ui.colored_label(STOPPED, format!("{} stopped", counts.stopped));
        ui.colored_label(warn, format!("{} new", counts.new));
    });
    ui.label(RichText::new(ground_truth_line(&overview.ground_truth)).weak());
}

/// The ground truth under the case bar. Spend, mempool and mined appear when a run has them.
fn ground_truth_line(truth: &GroundTruth) -> String {
    let mut line = format!(
        "{}/{} script valid · {}/{} found by receivers · {} stopped before a transaction",
        truth.script_valid, truth.script_total, truth.found, truth.found_expected, truth.stopped
    );
    let mut extra = Vec::new();
    if truth.spend_attempted > 0 {
        extra.push(format!("{}/{} spent", truth.spent, truth.spend_attempted));
    }
    if truth.mempool > 0 {
        extra.push(format!("{} in mempool", truth.mempool));
    }
    if truth.mined > 0 {
        extra.push(format!("{} mined", truth.mined));
    }
    if extra.is_empty() {
        line.push_str(" · spend, mempool: not in this run");
    } else {
        line.push_str(" · ");
        line.push_str(&extra.join(" · "));
    }
    line
}

fn causes_column(ui: &mut egui::Ui, report: &Report, causes: &[Cause], open: &BTreeSet<String>, actions: &mut Actions) {
    ui.strong("Root causes");
    if causes.is_empty() {
        ui.label("No findings to explain.");
    }
    for cause in causes {
        let expanded = open.contains(&cause.key);
        ui.horizontal(|ui| {
            let color = status_color(ui.visuals(), &cause.status);
            badge(ui, &cause.status, color);
            if cause.stops_cases {
                badge(ui, "stops cases", STOPPED);
            }
            let plain = format!("{}: {}", cause.title, cause.detail);
            let title = ui.selectable_label(expanded, RichText::new(&cause.title).strong());
            crate::v2::copy_menu(&title, &plain);
            if title.clicked() {
                actions.toggle_cause = Some(cause.key.clone());
            }
            if ui.small_button("Copy").on_hover_text("Copy the title and detail").clicked() {
                ui.ctx().copy_text(plain);
            }
            ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                ui.label(RichText::new(format!("{} findings", cause.findings)).weak());
                ui.label(RichText::new(format!("{} cases", cause.cases.len())).weak());
            });
        });
        crate::v2::copyable(ui, RichText::new(&cause.detail).weak(), &cause.detail);
        if !expanded {
            continue;
        }
        ui.indent(cause.key.as_str(), |ui| {
            ui.label(where_text(&cause.places));
            if let Some(rule) = &cause.rule {
                ui.small(format!("Rule {rule}"));
            }
            for id in &cause.cases {
                ui.horizontal(|ui| {
                    if ui.small_button(id.as_str()).clicked() {
                        actions.case = Some(id.clone());
                    }
                    let label = report.cases.iter().find(|case| &case.id == id).map(|case| case.label.as_str());
                    if let Some(label) = label.filter(|label| !label.is_empty()) {
                        ui.label(RichText::new(label).weak());
                    }
                });
            }
        });
    }
}

pub fn status_color(visuals: &egui::Visuals, status: &str) -> Color32 {
    match status {
        "new" => visuals.warn_fg_color,
        "known" => KNOWN,
        _ => visuals.weak_text_color(),
    }
}

pub fn badge(ui: &mut egui::Ui, text: &str, color: Color32) {
    egui::Frame::new()
        .stroke(Stroke::new(1.0, color))
        .corner_radius(3.0)
        .inner_margin(egui::Margin::symmetric(4, 1))
        .show(ui, |ui| {
            ui.label(RichText::new(text).small().color(color));
        });
}

/// "At finalize, on btclib (26) and spdk (23)", one clause per role in the order given.
fn where_text(places: &[Place]) -> String {
    let mut roles: Vec<&str> = Vec::new();
    for place in places {
        if !roles.contains(&place.role.as_str()) {
            roles.push(place.role.as_str());
        }
    }
    let clauses: Vec<String> = roles
        .into_iter()
        .map(|role| {
            let parts: Vec<String> = places
                .iter()
                .filter(|place| place.role == role)
                .map(|place| format!("{} ({})", place.provider, place.count))
                .collect();
            let at = if role.is_empty() { "Without a role".to_owned() } else { format!("At {role}") };
            format!("{at}, on {}", join_and(&parts))
        })
        .collect();
    clauses.join(". ")
}

fn join_and(parts: &[String]) -> String {
    match parts {
        [] => String::new(),
        [only] => only.clone(),
        [init @ .., last] => format!("{} and {last}", init.join(", ")),
    }
}

fn grid_column(ui: &mut egui::Ui, grid: &Grid) {
    ui.strong("Where findings land");
    if grid.rows.is_empty() {
        ui.label("No provider ran in this run.");
        return;
    }
    egui::ScrollArea::horizontal().id_salt("v2-overview-grid-scroll").show(ui, |ui| {
        egui::Grid::new("v2-overview-grid").spacing([4.0, 4.0]).show(ui, |ui| {
            ui.label("");
            for role in &grid.roles {
                ui.small(if role.is_empty() { "-" } else { role.as_str() });
            }
            ui.end_row();
            for row in &grid.rows {
                ui.label(row.provider.as_str());
                for role in &grid.roles {
                    let (kind, count) = row
                        .cells
                        .iter()
                        .find(|cell| &cell.role == role)
                        .map_or((Kind::None, 0), |cell| (cell.kind, cell.count));
                    paint_cell(ui, &row.provider, role, kind, count);
                }
                ui.end_row();
            }
        });
    });
    legend(ui);
}

/// A painted cell with its count, or a faint dot for a provider that ran no such role.
fn paint_cell(ui: &mut egui::Ui, provider: &str, role: &str, kind: Kind, count: u64) {
    let (rect, response) = ui.allocate_exact_size(vec2(34.0, 20.0), Sense::hover());
    let warn = ui.visuals().warn_fg_color;
    let dot = ui.visuals().weak_text_color();
    let painter = ui.painter();
    match cell_color(kind, warn) {
        Some(color) => {
            painter.rect_filled(rect, 3.0, color);
            painter.text(rect.center(), Align2::CENTER_CENTER, count.to_string(), FontId::proportional(12.0), INK);
        }
        None => {
            painter.circle_filled(rect.center(), 1.5, dot);
        }
    }
    response.on_hover_text(format!("{provider} {role}: {count} findings"));
}

fn cell_color(kind: Kind, warn: Color32) -> Option<Color32> {
    match kind {
        Kind::None => None,
        Kind::Clean => Some(CLEAN),
        Kind::Known => Some(KNOWN),
        Kind::Stopped => Some(STOPPED),
        Kind::New => Some(warn),
    }
}

fn legend(ui: &mut egui::Ui) {
    let warn = ui.visuals().warn_fg_color;
    let weak = ui.visuals().weak_text_color();
    ui.horizontal_wrapped(|ui| {
        for (kind, text) in [(Kind::Clean, "clean"), (Kind::Known, "known"), (Kind::Stopped, "stopped"), (Kind::New, "new"), (Kind::None, "none")] {
            let (rect, _) = ui.allocate_exact_size(vec2(10.0, 10.0), Sense::hover());
            let painter = ui.painter();
            match cell_color(kind, warn) {
                Some(color) => {
                    painter.rect_filled(rect, 2.0, color);
                }
                None => {
                    painter.circle_stroke(rect.center(), 3.0, Stroke::new(1.0, weak));
                }
            }
            ui.small(text);
            ui.add_space(6.0);
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::v2_report;

    const OVERVIEW: &str = include_str!("../tests/fixtures/report-overview.json");
    const FUZZ: &str = include_str!("../tests/fixtures/report-fuzz.json");

    fn cause<'a>(overview: &'a Overview, key: &str) -> &'a Cause {
        overview.causes.iter().find(|cause| cause.key == key).unwrap()
    }

    #[test]
    fn overview_block_parses_with_the_schema_names() {
        let report = v2_report::parse(OVERVIEW).unwrap();
        let overview = report.overview.as_ref().unwrap();
        assert_eq!(overview.verdict, "explained");
        assert_eq!(overview.cases, CaseCounts { total: 3, clean: 1, known: 1, stopped: 1, new: 0 });
        assert_eq!(overview.ground_truth.script_valid, 2);
        assert_eq!(overview.ground_truth.found_expected, 2);
        let caravan = cause(overview, "caravan-rejects-finalized-psbt");
        assert_eq!(caravan.places, [Place { provider: "btclib".into(), role: "finalize".into(), count: 1 }]);
        assert!(!caravan.stops_cases);
        assert!(cause(overview, "btclib-refuses-cosigning-with-sighash-default").stops_cases);
        assert_eq!(overview.grid.roles, ["create", "contribute", "finalize"]);
        assert_eq!(overview.grid.rows[0].cells[1], GridCell { role: "contribute".into(), kind: Kind::Stopped, count: 1 });
        assert_eq!(report.cases[0].label, "Btclib creates, Coldcard signs, both receivers find their outputs");
    }

    #[test]
    fn computed_overview_matches_the_schema_block_for_the_same_cases() {
        let report = v2_report::parse(OVERVIEW).unwrap();
        let fallback = computed(&report);
        let stored = report.overview.as_ref().unwrap();
        assert_eq!(fallback.verdict, stored.verdict);
        assert_eq!(fallback.cases, stored.cases);
        assert_eq!(fallback.ground_truth, stored.ground_truth);
        assert_eq!(fallback.grid, stored.grid);
        assert_eq!(fallback.causes.len(), stored.causes.len());
        for expected in &stored.causes {
            assert_eq!(cause(&fallback, &expected.key), expected);
        }
    }

    #[test]
    fn fallback_buckets_a_rule_less_finding_as_new_and_names_the_dissenter() {
        let report = v2_report::parse(FUZZ).unwrap();
        let overview = computed(&report);
        assert_eq!(overview.verdict, "new");
        assert_eq!(overview.cases, CaseCounts { total: 2, clean: 1, known: 0, stopped: 0, new: 1 });
        assert_eq!(overview.causes.len(), 1);
        let new = &overview.causes[0];
        assert_eq!((new.status.as_str(), new.rule.as_deref(), new.findings), ("new", None, 1));
        assert_eq!(new.cases, ["fuzz-1234-0002"]);
        assert_eq!(new.places, [Place { provider: "coldcard".into(), role: "sign".into(), count: 1 }]);
        assert!(new.title.starts_with("judge split: "), "{}", new.title);
    }

    #[test]
    fn mode_label_prefers_the_report_then_maps_the_mode() {
        let mut report = v2_report::parse(OVERVIEW).unwrap();
        assert_eq!(mode_label(&report), "Random fuzz");
        report.mode_label.clear();
        assert_eq!(mode_label(&report), "Random fuzz");
        report.mode = "gate".into();
        assert_eq!(mode_label(&report), "Project gate (pairwise)");
    }

    #[test]
    fn where_text_groups_providers_under_each_role() {
        let places = [
            Place { provider: "btclib".into(), role: "finalize".into(), count: 26 },
            Place { provider: "spdk".into(), role: "finalize".into(), count: 23 },
        ];
        assert_eq!(where_text(&places), "At finalize, on btclib (26) and spdk (23)");
        assert_eq!(join_and(&["a", "b", "c"].map(String::from)), "a, b and c");
    }

    /// Opt-in check against the real fuzz run: `cargo test -- --ignored real_fuzz_report`.
    #[test]
    #[ignore]
    fn real_fuzz_report_falls_back_to_three_causes_by_rule() {
        let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).parent().unwrap();
        let path = root.join("artifacts/v2/20261021T034236Z-161ce4/report.json");
        let report = v2_report::parse(&std::fs::read_to_string(path).unwrap()).unwrap();
        let overview = computed(&report);
        assert_eq!(overview.cases, CaseCounts { total: 95, clean: 25, known: 59, stopped: 11, new: 0 });
        assert_eq!(overview.verdict, "explained");
        assert_eq!(overview.causes.len(), 3);
        let cases = |key: &str| cause(&overview, key).cases.len();
        assert_eq!(cases("caravan-rejects-finalized-psbt"), 49);
        assert_eq!(cases("btclib-refuses-cosigning-with-sighash-default"), 11);
        assert_eq!(cases("btclib-sighash-default-pre-0.1.4"), 25);
        assert_eq!(overview.ground_truth.script_valid, 84);
        assert_eq!(overview.ground_truth.found, 84);
    }
}
